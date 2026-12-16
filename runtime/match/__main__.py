"""Expose the bundled Policy Evidence commands."""
from __future__ import annotations

import argparse

from match.policy_evidence.cli import dispatch_policy_command, register_policy_subparser


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m match")
    register_policy_subparser(parser.add_subparsers(dest="command", required=True))
    return dispatch_policy_command(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
