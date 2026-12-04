"""孤儿页清理（默认 dry-run，`--apply` 才写库）。

孤儿页 = `pages.file_id IS NULL` 或 `0` 的行：出书是按 file_id 查页的，
这些记录永远不会进入任何成品，属于死数据。

2026-12-04 实测（output/batch_ocr.db）：
- 共 2731 条：`pending` 2353（从未识别，不花钱）、`done` 378（有正文，
  页号在正常文件记录里都有对应页，不是缺页）；
- 默认只删 `pending`（从未产生价值）；`done` 保留作事故证据，
  `--include-done` 才一起删。

安全措施：
1. `--apply` 先做**全量数据库备份**（SQLite backup API，不是复制文件）；
2. 待删行导出 JSONL 到 `output/quality_audit/`，可逐行重放恢复；
3. 删除在单事务内完成，失败整体回滚；
4. 删完复核：files 表行数、正常页数不变。

用法：
    python scripts\\cleanup_orphan_pages.py                # 只看计划
    python scripts\\cleanup_orphan_pages.py --apply        # 删 pending 孤儿页
    python scripts\\cleanup_orphan_pages.py --apply --include-done
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, "output", "batch_ocr.db")
AUDIT_DIR = os.path.join(ROOT, "output", "quality_audit")

_ORPHAN = "(file_id IS NULL OR file_id = 0)"


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _count(conn: sqlite3.Connection, where: str, params=()) -> int:
    return int(conn.execute(
        f"SELECT COUNT(*) FROM pages WHERE {where}", params).fetchone()[0])


def _plan(conn: sqlite3.Connection, include_done: bool) -> dict:
    statuses = ["pending"] + (["done"] if include_done else [])
    placeholders = ",".join("?" for _ in statuses)
    where = f"{_ORPHAN} AND ocr_status IN ({placeholders})"
    total = _count(conn, where, statuses)
    by_status = {
        row[0]: int(row[1])
        for row in conn.execute(
            f"SELECT ocr_status, COUNT(*) FROM pages WHERE {where}"
            f" GROUP BY ocr_status", statuses)
    }
    return {"where": where, "params": statuses, "total": total,
            "by_status": by_status}


def _backup(conn: sqlite3.Connection, db_path: str) -> str:
    path = db_path + f".backup_before_orphan_cleanup_{_stamp()}"
    dst = sqlite3.connect(path)
    try:
        conn.backup(dst)
    finally:
        dst.close()
    return path


def _dump_rows(conn: sqlite3.Connection, where: str, params: list) -> str:
    os.makedirs(AUDIT_DIR, exist_ok=True)
    path = os.path.join(AUDIT_DIR, f"orphan_pages_{_stamp()}.jsonl")
    conn.row_factory = sqlite3.Row
    rows = conn.execute(f"SELECT * FROM pages WHERE {where}", params)
    n = 0
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(dict(row), ensure_ascii=False) + "\n")
            n += 1
    return f"{path}（{n} 行）"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="孤儿页清理（默认 dry-run）")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--apply", action="store_true", help="真正执行删除")
    ap.add_argument("--include-done", action="store_true",
                    help="连 done 孤儿页一起删（默认保留作证据）")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print(f"数据库不存在：{args.db}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        files_before = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        normal_before = _count(conn, "file_id IS NOT NULL AND file_id > 0")
        plan = _plan(conn, args.include_done)

        print(f"数据库：{args.db}")
        print(f"待删孤儿页：{plan['total']} 条  {plan['by_status']}")
        print(f"参照：files {files_before} 行，正常页 {normal_before} 行")

        if not plan["total"]:
            print("没有需要清理的行。")
            return 0
        if not args.apply:
            print("\n[dry-run] 未做任何修改。确认后加 --apply。")
            return 0

        backup_path = _backup(conn, args.db)
        print(f"已备份数据库：{backup_path}")
        dump_path = _dump_rows(conn, plan["where"], plan["params"])
        print(f"待删行已导出：{dump_path}")

        with conn:
            deleted = conn.execute(
                f"DELETE FROM pages WHERE {plan['where']}", plan["params"]).rowcount
        print(f"已删除：{deleted} 行")

        files_after = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        normal_after = _count(conn, "file_id IS NOT NULL AND file_id > 0")
        orphan_after = _count(conn, _ORPHAN)
        print(f"复核：files {files_before}->{files_after}（应相等），"
              f"正常页 {normal_before}->{normal_after}（应相等），"
              f"剩余孤儿页 {orphan_after}")
        if files_after != files_before or normal_after != normal_before:
            print("警告：参照计数发生变化，请用备份核对！", file=sys.stderr)
            return 1
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
