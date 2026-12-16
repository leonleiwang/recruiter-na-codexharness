"""Precompute whole-JD MaxP candidate rankings over structural résumé chunks."""
from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from match.llm.bailian import BailianTransport
from match.policy_evidence.contracts import sha256_json, sha256_text
from match.policy_evidence.redactor import private_resume_line_numbers, redact_text
from match.policy_evidence.source import contains_sensitive_text
from match.resume.segments import build_resume_segments


MODEL = "qwen3.7-text-embedding"
DIMENSIONS = 1024
INDEX_VERSION = "rn-vector-recall/2"
MAX_CHUNK_BODY_CHARS = 1800


def _whole_jd(snapshot: dict[str, Any]) -> str:
    return "\n\n".join(source["content"] for source in snapshot["sources"] if source["kind"] == "jd")


def _route_key(snapshot: dict[str, Any]) -> str:
    return sha256_json([snapshot["snapshot_sha256"], _whole_jd(snapshot)])


def _resume_text(row: dict[str, Any]) -> str:
    return str(row.get("raw_text") or "").strip()


def _resume_chunks(row: dict[str, Any]) -> list[str]:
    text = redact_text(_resume_text(row))["redacted_text"]
    name = str(row.get("name") or "").strip()
    if name:
        text = text.replace(name, "<NAME>")
    if not text.strip():
        return []
    segments = build_resume_segments(
        text, redacted=True, experience_evidence=True, excluded_line_numbers=private_resume_line_numbers(text),
    )["segments"]
    groups: dict[tuple, tuple[str, list[str]]] = {}
    for segment in segments:
        section, body = segment["section"], segment["text"]
        if (segment.get("segment_kind") == "experience_date" or section in {"basic", "interests", "job_intent"}
                or not body.strip() or contains_sensitive_text(body)):
            continue
        context = segment.get("context_label") or ""
        if contains_sensitive_text(context):
            context = ""
        if section in {"work", "internship", "project", "education"}:
            anchor = segment.get("experience_id") or segment.get("context_start")
            key = (section, anchor if anchor is not None else segment["segment_id"])
        elif section in {"skills", "certificates"}:
            key = (section,)
        else:
            key = (section, segment["segment_id"])
        groups.setdefault(key, (context, []))[1].append(body)

    chunks = []
    for context, bodies in groups.values():
        parts: list[str] = []
        size = 0
        for body in bodies:
            pieces = [body]
            if len(body) > MAX_CHUNK_BODY_CHARS:
                sentences = re.split(r"(?<=[。；！？\n])", body)
                pieces = [part[i:i + MAX_CHUNK_BODY_CHARS] for part in sentences
                          for i in range(0, len(part), MAX_CHUNK_BODY_CHARS)]
            for piece in pieces:
                if not piece.strip():
                    continue
                if parts and size + len(piece) > MAX_CHUNK_BODY_CHARS:
                    chunks.append("\n".join(filter(None, [context, *parts])))
                    parts, size = [], 0
                parts.append(piece.strip())
                size += len(piece)
        if parts:
            chunks.append("\n".join(filter(None, [context, *parts])))
    return list(dict.fromkeys(chunk for chunk in chunks if not contains_sensitive_text(chunk)))


def _embed(texts: list[str], transport: BailianTransport) -> dict[str, list[float]]:
    vectors = {}
    for start in range(0, len(texts), 20):
        batch = texts[start:start + 20]
        response = transport.post("embeddings", {
            "model": MODEL, "dimensions": DIMENSIONS, "encoding_format": "float", "input": batch,
        }, timeout_seconds=60)
        items = sorted(response["data"], key=lambda item: item["index"])
        if response["model"] != MODEL or [item["index"] for item in items] != list(range(len(batch))):
            raise ValueError("VECTOR_RECALL_EMBEDDING_RESPONSE_INVALID")
        for text, item in zip(batch, items):
            vector = item["embedding"]
            if len(vector) != DIMENSIONS or any(type(value) not in (int, float) for value in vector):
                raise ValueError("VECTOR_RECALL_EMBEDDING_RESPONSE_INVALID")
            norm = math.sqrt(sum(value * value for value in vector))
            if not math.isfinite(norm) or not norm:
                raise ValueError("VECTOR_RECALL_EMBEDDING_RESPONSE_INVALID")
            vectors[text] = [value / norm for value in vector]
    return vectors


def build_vector_index(
    rows: Iterable[dict[str, Any]],
    policies: Sequence[dict[str, Any]],
    *,
    transport: BailianTransport,
) -> dict[str, Any]:
    segments_by_id: dict[int, list[str]] = {}
    fingerprints = {}
    seen = set()
    for row in rows:
        resume_id = row.get("_mysql_uid")
        if type(resume_id) is not int or resume_id <= 0 or resume_id in seen:
            raise ValueError("VECTOR_RECALL_INVALID_OR_DUPLICATE_MYSQL_ID")
        if not isinstance(row.get("raw_text"), str) or not isinstance(row.get("name"), str):
            raise ValueError("VECTOR_RECALL_REQUIRES_NAME_AND_RAW_TEXT")
        seen.add(resume_id)
        segments = _resume_chunks(row)
        if segments:
            segments_by_id[resume_id] = segments
            fingerprints[str(resume_id)] = sha256_text(_resume_text(row))
    queries = list(dict.fromkeys(_whole_jd(snapshot) for snapshot in policies))
    if not segments_by_id or not queries or any(not query.strip() or contains_sensitive_text(query) for query in queries):
        raise ValueError("VECTOR_RECALL_INDEX_INPUT_INVALID")
    texts = list(dict.fromkeys([*queries, *(s for parts in segments_by_id.values() for s in parts)]))
    vectors = _embed(texts, transport)
    query_ranks = {}
    for query in queries:
        query_vector = vectors[query]
        scores = {
            resume_id: max(sum(a * b for a, b in zip(query_vector, vectors[segment])) for segment in segments)
            for resume_id, segments in segments_by_id.items()
        }
        query_ranks[query] = sorted(scores, key=lambda resume_id: (-scores[resume_id], resume_id))
    return {
        "schema_version": INDEX_VERSION,
        "model": MODEL,
        "fingerprints": fingerprints,
        "rankings": {
            _route_key(snapshot): query_ranks[_whole_jd(snapshot)] for snapshot in policies
        },
        "skipped_resumes": len(seen) - len(fingerprints),
    }


def bailian_embedding_transport() -> BailianTransport:
    return BailianTransport(
        os.environ.get("MATCH_BAILIAN_BASE_URL", "").strip(),
        api_key=os.environ.get("DASHSCOPE_API_KEY", "").strip(),
    )


def vector_recall(
    index_path: Path, snapshot: dict[str, Any],
    resume_repo: Any, *, limit: int,
) -> list[dict[str, Any]]:
    index = json.loads(index_path.read_text(encoding="utf-8"))
    if index.get("schema_version") != INDEX_VERSION or index.get("model") != MODEL:
        raise ValueError("VECTOR_RECALL_INDEX_INVALID")
    ranked = index["rankings"].get(_route_key(snapshot))
    if not ranked:
        raise ValueError("VECTOR_RECALL_INDEX_POLICY_MISMATCH")
    ids = ranked[:limit]
    fingerprints = index["fingerprints"]
    if any(type(resume_id) is not int or resume_id <= 0 or str(resume_id) not in fingerprints for resume_id in ids):
        raise ValueError("VECTOR_RECALL_INDEX_INVALID")
    rows = {row["_mysql_uid"]: row for row in resume_repo.get_candidates_by_mysql_ids(ids)}
    return [
        rows[resume_id] for resume_id in ids
        if resume_id in rows and fingerprints.get(str(resume_id)) == sha256_text(_resume_text(rows[resume_id]))
    ]
