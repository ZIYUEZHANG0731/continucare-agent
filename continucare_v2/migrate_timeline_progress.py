from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .store import WorkflowError
from .timeline_progress import TimelineProgress, is_progress_hash

_BOOKMARKS = "SELECT scope, snapshot FROM timeline_progress ORDER BY scope"


def migrate(source: Path, endpoint: str, *, copy_missing: bool) -> dict[str, int]:
    progress = TimelineProgress(None, endpoint)
    counts = {"source": 0, "matching": 0, "missing": 0, "conflicts": 0, "copy_accepted": 0}
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        for scope, snapshot in db.execute(_BOOKMARKS):
            if not (is_progress_hash(scope) and is_progress_hash(snapshot)):
                raise ValueError("Invalid bookmark in source")
            counts["source"] += 1

        if counts["source"] == 0:
            progress.read("0" * 64)
        if copy_missing:
            for scope, snapshot in db.execute(_BOOKMARKS):
                if progress.read(scope):
                    continue
                try:
                    progress.save(scope, "", snapshot)
                except WorkflowError as exc:
                    if exc.status != 409:
                        raise
                else:
                    counts["copy_accepted"] += 1

        for scope, snapshot in db.execute(_BOOKMARKS):
            target = progress.read(scope)
            if target == snapshot:
                counts["matching"] += 1
            elif target:
                counts["conflicts"] += 1
            else:
                counts["missing"] += 1
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="核对 SQLite 阅读进度书签与 Java 服务。迁移期间暂停书签写入。")
    parser.add_argument("source", type=Path, help="包含 timeline_progress 的源 SQLite 数据库")
    parser.add_argument("--endpoint", required=True, help="本机 Java 阅读进度服务地址")
    parser.add_argument("--copy-missing", action="store_true", help="只复制目标中缺失的书签并重新核对")
    args = parser.parse_args()
    if not args.endpoint:
        parser.error("--endpoint 不能为空")
    try:
        counts = migrate(args.source, args.endpoint, copy_missing=args.copy_missing)
    except (sqlite3.Error, ValueError):
        print("无法读取有效的 SQLite 阅读进度书签。", file=sys.stderr)
        return 2
    except WorkflowError:
        print("Java 阅读进度服务不可用，迁移未完成。", file=sys.stderr)
        return 2
    print(json.dumps(counts))
    return int(bool(counts["missing"] or counts["conflicts"]))


if __name__ == "__main__":
    raise SystemExit(main())
