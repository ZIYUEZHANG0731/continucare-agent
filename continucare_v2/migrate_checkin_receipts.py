"""Reconcile immutable patient request receipts without sending report text to the shadow database."""

import argparse
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO

# Missing legacy metadata has different replay semantics from an explicit ordinary submission.
_RECORDED = """
    SELECT c.visit_id, c.request_id, c.id, c.at, c.by_patient, c.revision, c.trend, c.body,
           s.mode, s.schedule_id, s.day, x.source_checkin_id, x.source_amendment_id
    FROM followup_checkins c
    LEFT JOIN followup_checkin_submissions s ON s.checkin_id=c.id
    LEFT JOIN followup_checkin_reply_context x ON x.checkin_id=c.id
    ORDER BY c.visit_id, c.request_id"""
_CLOSED = "SELECT visit_id, request_id FROM followup_checkin_request_closures ORDER BY visit_id, request_id"


def _digest(kind: str, values: tuple) -> str:
    encoded = json.dumps(["checkin-receipts/v1", kind, *values], separators=(",", ":"), ensure_ascii=False)
    return sha256(encoded.encode()).hexdigest()


def snapshot(source: Path, output: BinaryIO | None = None) -> tuple[int, bytes]:
    """Take a single read snapshot for both terminal states. Unknown attempts have no receipt."""
    signature = sha256()
    total = 0
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        for state, query in (("recorded", _RECORDED), ("closed", _CLOSED)):
            for row in db.execute(query):
                if not row[0] or not row[1] or (state == "recorded" and not row[2]):
                    raise ValueError("Invalid check-in receipt")
                line = f"{_digest('key', row[:2])} {state} {_digest(state, row)}\n".encode("ascii")
                if output is not None:
                    output.write(line)
                signature.update(line)
                total += 1
    return total, signature.digest()


def reconcile(source: Path, command: list[str]) -> dict:
    # Release the source read transaction before waiting on Java or PostgreSQL.
    with TemporaryFile() as stream:
        expected = snapshot(source, stream)
        stream.seek(0)
        result = subprocess.run([*command, str(expected[0])], stdin=stream, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=True, timeout=180)
    counts = json.loads(result.stdout)
    counts["source_changed"] = snapshot(source) != expected
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="核对本机近况回执影子账本，默认不写目标表。")
    parser.add_argument("source", type=Path)
    parser.add_argument("--classpath", required=True, help="已编译的 Java 类和 PostgreSQL JDBC 驱动")
    parser.add_argument("--pg-port", type=int, required=True)
    parser.add_argument("--database", default="postgres")
    parser.add_argument("--user", required=True)
    parser.add_argument("--copy-missing", action="store_true", help="仅补齐缺失项，不覆盖冲突记录")
    args = parser.parse_args()
    command = ["java", "-cp", args.classpath, "CheckinReceiptLedger", str(args.pg_port), args.database,
               args.user, "copy" if args.copy_missing else "check"]
    try:
        counts = reconcile(args.source, command)
    except (sqlite3.Error, OSError, ValueError, subprocess.SubprocessError):
        print("近况回执核对未完成，请检查源库、Java 和本机 PostgreSQL 后重试。", file=sys.stderr)
        return 2
    print(json.dumps(counts))
    return int(any(counts[field] for field in ("missing", "conflicts", "unexpected", "source_changed")))


if __name__ == "__main__":
    raise SystemExit(main())
