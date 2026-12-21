"""Command-line entry point for HR mailbox intake."""

from __future__ import annotations

import argparse
import os
import json
import pymysql
import sys
from pathlib import Path
from typing import Sequence

from .config import ConfigError, load_config
from .mail_client import ImapCheckError, check_connection
from .service import collect_sample, run_worker, SyncError
from .scheduler import stop_on_signals
from .mail_parser import MailParseError
from .storage import BlobStorageError
from .state import ScanStateError


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="招聘娜简历邮箱采集")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--check", action="store_true", help="显式执行只读 IMAP 连通性检查")
    operation.add_argument("--once", action="store_true", help="执行一轮邮件扫描和附件采集")
    operation.add_argument("--watch", action="store_true", help="立即采集一轮，然后定时轮询")
    operation.add_argument("--sample-uid", type=int, help="指定单封邮件的 UID，在隔离目录验证附件和已读状态")
    parser.add_argument("--sample-dir", type=Path, help="与 --sample-uid 一同使用，指定尚不存在的隔离目录")
    parser.add_argument("--initialize-history", action="store_true", help="与 --once 一起显式初始化历史扫描")
    operation.add_argument("--ops", choices=["status", "errors", "verify", "retry", "reparse", "backfill",
                                            "pause", "resume", "recover", "restore"])
    parser.add_argument("--folder-id", type=int)
    parser.add_argument("--queue", choices=["scan", "mail", "file"], default="file")
    parser.add_argument("--ids", type=int, nargs="+")
    parser.add_argument("--operator")
    parser.add_argument("--reason")
    parser.add_argument("--apply", action="store_true", help="默认仅预览，显式执行受控操作")
    args = parser.parse_args(argv)
    if args.initialize_history and not args.once:
        parser.error("--initialize-history requires --once")
    if (args.sample_uid is None) != (args.sample_dir is None):
        parser.error("--sample-uid and --sample-dir must be used together")
    if not (args.ops or args.check or args.once or args.watch or args.sample_uid is not None):
        parser.print_help()
        return 0

    try:
        if args.ops:
            from .operations import operate
            from .service import configured_store
            result = operate(configured_store(os.environ), args.ops, folder_id=args.folder_id, queue=args.queue,
                             ids=args.ids, operator=args.operator, reason=args.reason, apply=args.apply)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        config = load_config(os.environ)
        if args.check:
            check_connection(config.mailbox)
            print("IMAP_CHECK_OK")
        elif args.sample_uid is not None:
            sample = collect_sample(config, args.sample_uid, args.sample_dir)
            print(
                f"IMAP_SAMPLE_CHECK seen=unchanged complete={sample.complete} skipped={sample.skipped}"
                f" retry={sample.retry} source_missing={sample.source_missing}"
            )
            return int(sample.complete != 1)
        else:
            with stop_on_signals() as stop:
                return run_worker(config, once=args.once, initialize_history=args.initialize_history, stop=stop)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    except (ImapCheckError, ScanStateError, SyncError, MailParseError, BlobStorageError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except pymysql.MySQLError:
        print("INTAKE_DATABASE_UNAVAILABLE", file=sys.stderr)
        return 1
    except OSError:
        print("INTAKE_LOCAL_IO_FAILED", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
