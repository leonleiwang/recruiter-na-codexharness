"""Bootstrap a fresh, dedicated schema. Never inherit legacy connection settings."""
import argparse
import os
from pathlib import Path
import re

import pymysql

MIGRATIONS = Path(__file__).resolve().parents[4] / "data/schema/intake"
TABLES = {"positions", "candidates", "candidate_resume", "applications", "mail_receive_log",
          "mail_attachments", "mailbox_sync_state", "mailbox_uid_scan"}


def check_database(name):
    if not re.fullmatch(r"(?:recruiterdev|hr_recruiting)(?:_[a-z0-9_]{1,48})?", name):
        raise ValueError("dedicated recruiterdev or hr_recruiting schema required")


def migrate(conn, database, direction):
    check_database(database)
    if direction not in ("up", "down"):
        raise ValueError(direction)
    # DDL implicitly commits. Only create fresh schemas, never adopt a partial installation.
    with conn.cursor() as cur:
        if direction == "up":
            cur.execute(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin")
        conn.select_db(database)
        if direction == "down":
            cur.execute("SELECT table_name,table_comment FROM information_schema.tables WHERE table_schema=%s",
                        (database,))
            if dict(cur.fetchall()) != dict.fromkeys(TABLES, "rn-intake/001"):
                raise ValueError("unknown schema")
            for catalog, owner in (("routines", "routine_schema"), ("events", "event_schema"),
                                   ("triggers", "trigger_schema")):
                cur.execute(f"SELECT 1 FROM information_schema.{catalog} WHERE {owner}=%s LIMIT 1", (database,))
                if cur.fetchone():
                    raise ValueError("unexpected schema objects")
            # Hold all tables through the empty check and atomic DROP, excluding concurrent writes.
            cur.execute("LOCK TABLES " + ",".join(f"{name} WRITE" for name in sorted(TABLES)))
            try:
                for name in sorted(TABLES):
                    cur.execute(f"SELECT 1 FROM {name} LIMIT 1")
                    if cur.fetchone():
                        raise ValueError("nonempty schema: archive and switch readers instead")
                cur.execute((MIGRATIONS / "001_down.sql").read_text(encoding="utf-8"))
            finally:
                cur.execute("UNLOCK TABLES")
            cur.execute(f"DROP DATABASE `{database}`")
            return
        script = (MIGRATIONS / f"001_{direction}.sql").read_text(encoding="utf-8")
        for statement in script.split(";"):
            if statement.strip():
                cur.execute(statement)



def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("direction", choices=("up", "down"))
    parser.add_argument("database")
    args = parser.parse_args()
    with pymysql.connect(host=os.environ["RN_MIGRATION_HOST"], port=int(os.environ["RN_MIGRATION_PORT"]),
                         user=os.environ["RN_MIGRATION_USER"], password=os.environ["RN_MIGRATION_PASSWORD"],
                         autocommit=True) as conn:
        migrate(conn, args.database, args.direction)


if __name__ == "__main__":
    main()
