"""Build an RRF vector recall snapshot from an approved, MySQL-ID-keyed export."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

from match.policy_evidence.policy_store import _atomic_write_json
from rn.resume_screening.decision.policy_registry import PolicyRegistry
from rn.resume_screening.decision.vector_recall import bailian_embedding_transport, build_vector_index


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("resumes", type=Path, help="Approved UTF-8 JSONL export with _mysql_uid, raw_text and name")
    parser.add_argument("output", type=Path, help="Private output ranking snapshot")
    args = parser.parse_args()
    registry = PolicyRegistry()
    policies = [
        (registry.store.load_snapshot(route.policy_id, version=route.version), route.vector_queries)
        for route in registry.routes()
    ]
    if not policies or any(not queries for _, queries in policies):
        parser.error("Every configured route must have a frozen Policy and vector_queries")
    if args.resumes.resolve() == args.output.resolve():
        parser.error("Input and output must be different files")
    with args.resumes.open(encoding="utf-8-sig") as stream:
        index = build_vector_index(
            (json.loads(line) for line in stream if line.strip()), policies,
            transport=bailian_embedding_transport(),
        )
    _atomic_write_json(args.output, index, allow_overwrite=True)
    print(f"Indexed {len(index['fingerprints'])} résumés and {len(index['rankings'])} policies; "
          f"skipped {index['skipped_resumes']} résumés without eligible segments.")


if __name__ == "__main__":
    main()
