"""Idempotently backfill missing candidate/resume names from mail subject or filename."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "runtime") not in sys.path:
    sys.path.insert(0, str(ROOT / "runtime"))

from rn.resume_intake.db.facts import contacts
from rn.resume_intake.processing import extract_name_from_metadata


MISSING_NAMES_SQL = """
SELECT
    r.id AS resume_id,
    r.candidate_id,
    r.fact_sha256,
    c.name AS candidate_name,
    f.original_filename,
    m.subject
FROM candidate_resume r
JOIN candidates c ON c.id = r.candidate_id
LEFT JOIN applications a ON a.resume_id = r.id
LEFT JOIN mail_attachments f ON (f.resume_id = r.id OR f.application_id = a.id)
LEFT JOIN mail_receive_log m ON m.id = f.mail_id
WHERE r.name IS NULL OR TRIM(r.name) = ''
ORDER BY r.id ASC
"""


def backfill_missing_names(store: Any, *, apply: bool = False) -> dict[str, Any]:
    rows = store._run(lambda cur: (cur.execute(MISSING_NAMES_SQL), cur.fetchall())[1])
    seen_resume: set[int] = set()
    matched: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []

    for row in rows:
        rid = int(row["resume_id"])
        if rid in seen_resume:
            continue
        seen_resume.add(rid)
        subject = row.get("subject")
        filename = row.get("original_filename")
        name_from_subject = extract_name_from_metadata(subject=subject, filename=None)
        name_from_file = extract_name_from_metadata(subject=None, filename=filename)
        extracted = name_from_subject or name_from_file
        source = "subject" if name_from_subject else ("filename" if name_from_file else "")
        norm_name = contacts({"name": extracted})[0] if extracted else None
        if not extracted or not norm_name:
            unmatched.append({
                "resume_id": rid,
                "candidate_id": int(row["candidate_id"]),
                "subject": subject or "",
                "filename": filename or "",
            })
            continue

        entry: dict[str, Any] = {
            "resume_id": rid,
            "candidate_id": int(row["candidate_id"]),
            "extracted_name": extracted,
            "source": source,
            "updated": False,
        }
        if apply:
            fact_sha = str(row.get("fact_sha256") or "").strip()
            if not fact_sha:
                entry["error"] = "MISSING_FACT_SHA"
                matched.append(entry)
                continue
            facts = dict(store.artifacts.read(fact_sha))
            facts["name"] = extracted
            new_sha = store.artifacts.put(facts)

            def _apply_one(cur: Any) -> None:
                cur.execute(
                    "UPDATE candidate_resume "
                    "SET name=%s, artifact_key=%s, fact_sha256=%s, parse_revision=parse_revision+1 "
                    "WHERE id=%s AND (name IS NULL OR TRIM(name)='')",
                    (extracted, new_sha + ".json", new_sha, rid),
                )
                cur.execute(
                    "UPDATE candidates SET name=%s, name_norm=%s "
                    "WHERE id=%s AND (name IS NULL OR TRIM(name)='')",
                    (extracted, norm_name, int(row["candidate_id"])),
                )

            store._run(_apply_one)
            entry["new_fact_sha256"] = new_sha
            entry["updated"] = True
        matched.append(entry)

    return {
        "apply": apply,
        "scanned": len(seen_resume),
        "matched_count": len(matched),
        "unmatched_count": len(unmatched),
        "matched": matched,
        "unmatched": unmatched,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill missing candidate/resume names from mail metadata.")
    parser.add_argument("--apply", action="store_true", help="Write updates to MySQL and new immutable artifacts.")
    parser.add_argument("--dry-run", action="store_true", help="Preview matches without writing (default).")
    args = parser.parse_args(argv)
    apply = bool(args.apply and not args.dry_run)

    from rn.resume_intake.service import configured_store

    store = configured_store(os.environ)
    report = backfill_missing_names(store, apply=apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
