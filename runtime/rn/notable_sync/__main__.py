"""CLI entrypoint for one-way MySQL -> DingTalk Notable sync."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from threading import Event

from rn.notable_sync.client import (
    DingTalkTokenProvider,
    NotableApiError,
    NotableClient,
    resolve_union_id,
)
from rn.notable_sync.mcp_client import McpNotableClient
from rn.notable_sync.reader import IntakeReadOnlyReader
from rn.notable_sync.sync import NotableSyncEngine


def _build_reader() -> IntakeReadOnlyReader:
    import pymysql

    host = os.environ["RN_INTAKE_HOST"].strip()
    port = int(os.environ.get("RN_INTAKE_PORT", "3306"))
    user = os.environ["RN_INTAKE_USER"].strip()
    password = os.environ["RN_INTAKE_PASSWORD"]
    database = os.environ["RN_INTAKE_DATABASE"].strip()

    def factory():
        return pymysql.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            database=database,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=True,
            connect_timeout=5,
            read_timeout=30,
        )

    storage_dir = (os.environ.get("RESUME_INTAKE_STORAGE_DIR") or "").strip() or None
    return IntakeReadOnlyReader(factory, storage_dir=storage_dir)


def _build_client() -> NotableClient | McpNotableClient:
    base_id = (os.environ.get("DINGTALK_NOTABLE_BASE_ID") or "").strip()
    mcp_url = (os.environ.get("DINGTALK_NOTABLE_MCP_URL") or "").strip()
    if mcp_url:
        if not base_id:
            raise NotableApiError("NOTABLE_TARGET_CONFIG_MISSING")
        return McpNotableClient(base_id, mcp_url)

    operator_id = (os.environ.get("DINGTALK_NOTABLE_OPERATOR_ID") or "").strip()
    staff_id = (os.environ.get("DINGTALK_NOTABLE_OPERATOR_STAFF_ID") or "").strip()
    tokens = DingTalkTokenProvider(
        os.environ["DINGTALK_CLIENT_ID"],
        os.environ["DINGTALK_CLIENT_SECRET"],
    )
    if not operator_id and staff_id:
        operator_id = resolve_union_id(staff_id, tokens)
    if not base_id or not operator_id:
        raise NotableApiError("NOTABLE_TARGET_CONFIG_MISSING")
    return NotableClient(
        base_id,
        operator_id,
        tokens,
    )


def _sync_failed(summary):
    return bool(summary.get("attachments", {}).get("failed") or summary.get("rejected_transitions"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync recruiterdev MySQL and Policy 2.0 <-> DingTalk Notable")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Read sources and print counts/columns only (no DingTalk calls)")
    mode.add_argument("--once", action="store_true", help="Run a single sync cycle and exit")
    mode.add_argument("--watch", action="store_true", help="Run periodically (default every 3600s)")
    parser.add_argument("--policy-only", action="store_true", help="Sync only 岗位Policy表 (no MySQL connection required)")
    args = parser.parse_args(argv)

    if args.policy_only:
        from rn.notable_sync.policy_sync import PolicyNotableSyncEngine
        from rn.resume_screening.decision.policy_registry import PolicyRegistry

        registry = PolicyRegistry()
        if args.dry_run:
            summary = PolicyNotableSyncEngine(registry).sync_once(direction="both", dry_run=True)
            print(json.dumps(summary, ensure_ascii=False))
            return 0
        try:
            engine = PolicyNotableSyncEngine(registry, _build_client())
            if args.once:
                summary = engine.sync_once(direction="both", dry_run=False)
                print(json.dumps(summary, ensure_ascii=False))
                return int(_sync_failed(summary))
        except Exception as exc:
            print(f"[policy-sync] error={type(exc).__name__}:{exc}", file=sys.stderr, flush=True)
            return 1

        raw_interval = (os.environ.get("RN_POLICY_SYNC_INTERVAL_SECONDS") or "").strip()
        try:
            interval = max(30, int(raw_interval)) if raw_interval else 120
        except ValueError:
            interval = 120
        stop = Event()
        signal.signal(signal.SIGINT, lambda _s, _f: stop.set())
        signal.signal(signal.SIGTERM, lambda _s, _f: stop.set())
        while not stop.is_set():
            try:
                summary = engine.sync_once(direction="both", dry_run=False)
                print(json.dumps(summary, ensure_ascii=False), flush=True)
            except Exception as exc:
                print(f"[policy-sync] error={type(exc).__name__}:{exc}", file=sys.stderr, flush=True)
            stop.wait(interval)
        return 0

    reader = _build_reader()
    if args.dry_run:
        summary = NotableSyncEngine(reader).sync_once(dry_run=True)
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    try:
        from rn.notable_sync.policy_sync import PolicyNotableSyncEngine
        from rn.resume_screening.decision.policy_registry import PolicyRegistry

        client = _build_client()
        policy_engine = PolicyNotableSyncEngine(PolicyRegistry(), client)
        engine = NotableSyncEngine(reader, client)
        if args.once:
            policy_summary = None
            try:
                policy_summary = policy_engine.sync_once(direction="both", dry_run=False)
            except Exception as exc:
                print(f"[policy-sync] error={type(exc).__name__}:{exc}", file=sys.stderr, flush=True)
            summary = engine.sync_once(dry_run=False)
            if policy_summary is not None:
                summary["policy_sync"] = policy_summary
            print(json.dumps(summary, ensure_ascii=False))
            return int(policy_summary is None or _sync_failed(policy_summary))
    except Exception as exc:
        print(f"[notable-sync] error={type(exc).__name__}:{exc}", file=sys.stderr, flush=True)
        return 1

    raw_interval = (os.environ.get("RN_NOTABLE_SYNC_INTERVAL_SECONDS") or "").strip()
    try:
        interval = max(60, int(raw_interval)) if raw_interval else 3600
    except ValueError:
        interval = 3600

    stop = Event()

    def _stop(_sig, _frame):
        stop.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    while not stop.is_set():
        try:
            policy_summary = None
            try:
                policy_summary = policy_engine.sync_once(direction="both", dry_run=False)
            except Exception as exc:
                print(f"[policy-sync] error={type(exc).__name__}:{exc}", file=sys.stderr, flush=True)
            summary = engine.sync_once(dry_run=False)
            if policy_summary is not None:
                summary["policy_sync"] = policy_summary
            print(json.dumps(summary, ensure_ascii=False), flush=True)
        except Exception as exc:
            print(f"[notable-sync] error={type(exc).__name__}:{exc}", file=sys.stderr, flush=True)
        stop.wait(interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
