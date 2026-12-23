"""SQLite-backed short-term conversation memory for the Recruiter-Na Agent.

Turns are strictly scoped by ``(owner_staff_id, conversation_id)`` so one user
or conversation can never read another's history.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from rn.hiring_requests import DEFAULT_DB

_MAX_CONTENT_CHARS = 2000


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except Exception:
        return fallback


class ConversationMemoryStore:
    """Owner- and conversation-scoped turn history stored in SQLite."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        configured = db_path or os.environ.get("RECRUITER_REQUEST_DB") or DEFAULT_DB
        self.path = Path(configured)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agent_conversation_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_staff_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tool_calls_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_agent_turns_owner_conv
                    ON agent_conversation_turns(owner_staff_id, conversation_id, id DESC);
                """
            )

    def record_turn(
        self,
        owner_staff_id: str,
        conversation_id: str,
        role: str,
        content: str,
        *,
        tool_calls: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        owner = str(owner_staff_id or "").strip()
        if not owner:
            raise ValueError("OWNER_STAFF_ID_REQUIRED")
        role_value = str(role or "").strip().lower()
        if role_value not in {"user", "assistant"}:
            raise ValueError(f"INVALID_CONVERSATION_ROLE:{role}")
        conv = str(conversation_id or "").strip()
        text = str(content or "")
        if len(text) > _MAX_CONTENT_CHARS:
            text = text[:_MAX_CONTENT_CHARS]
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO agent_conversation_turns(
                    owner_staff_id, conversation_id, role, content,
                    tool_calls_json, metadata_json, created_at
                ) VALUES(?,?,?,?,?,?,?)""",
                (owner, conv, role_value, text, _j(tool_calls or []), _j(metadata or {}), _now()),
            )
            return int(cur.lastrowid or 0)

    def recent_turns(
        self,
        owner_staff_id: str,
        conversation_id: str,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        owner = str(owner_staff_id or "").strip()
        conv = str(conversation_id or "").strip()
        capped = max(1, int(limit))
        if not owner:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, role, content, tool_calls_json, metadata_json, created_at
                   FROM agent_conversation_turns
                   WHERE owner_staff_id=? AND conversation_id=?
                   ORDER BY id DESC
                   LIMIT ?""",
                (owner, conv, capped),
            ).fetchall()
        out = [
            {
                "id": int(row["id"]),
                "role": str(row["role"]),
                "content": str(row["content"]),
                "tool_calls": _loads(row["tool_calls_json"], []),
                "metadata": _loads(row["metadata_json"], {}),
                "created_at": str(row["created_at"]),
            }
            for row in reversed(rows)
        ]
        return out

    def clear(self, owner_staff_id: str, conversation_id: str) -> int:
        owner = str(owner_staff_id or "").strip()
        conv = str(conversation_id or "").strip()
        if not owner:
            return 0
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM agent_conversation_turns WHERE owner_staff_id=? AND conversation_id=?",
                (owner, conv),
            )
            return int(cur.rowcount or 0)
