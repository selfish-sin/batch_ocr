"""存量数据异常盘点（**只读**，零网络、零写入）。

回答三个问题：
1. 孤儿页（pages.file_id 为 NULL/0）有多少、分布在哪些文件；
2. 识别成功但正文为空的页有多少、集中在哪些引擎；
3. 长期 pending 的页有多少、对应哪些书。

用法：
    python scripts\\data_anomaly_report.py
    python scripts\\data_anomaly_report.py --json

只读打开 `output/batch_ocr.db`，不建表、不迁移、不加写锁。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, "output", "batch_ocr.db")


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def collect(db_path: str) -> dict:
    conn = _connect(db_path)
    try:
        q = lambda sql, params=(): [dict(r) for r in conn.execute(sql, params)]
        orphans = q("SELECT COUNT(*) AS n FROM pages WHERE file_id IS NULL OR file_id=0")[0]["n"]
        orphan_by_file = q(
            "SELECT COALESCE(file_id, -1) AS file_id, COUNT(*) AS n FROM pages"
            " WHERE file_id IS NULL OR file_id=0 GROUP BY file_id ORDER BY n DESC")
        empty_done = q(
            "SELECT COUNT(*) AS n FROM pages WHERE ocr_status='done'"
            " AND (ocr_text IS NULL OR TRIM(ocr_text)='')")[0]["n"]
        empty_by_engine = q(
            "SELECT COALESCE(ocr_engine,'(none)') AS engine, COUNT(*) AS n FROM pages"
            " WHERE ocr_status='done' AND (ocr_text IS NULL OR TRIM(ocr_text)='')"
            " GROUP BY engine ORDER BY n DESC")
        pending = q("SELECT COUNT(*) AS n FROM pages WHERE ocr_status='pending'")[0]["n"]
        pending_books = q(
            "SELECT f.id, f.filename, f.status, COUNT(*) AS pending_pages FROM pages p"
            " JOIN files f ON f.id = p.file_id"
            " WHERE p.ocr_status='pending' GROUP BY f.id, f.filename, f.status"
            " ORDER BY pending_pages DESC")
        status = q("SELECT status, COUNT(*) AS n FROM files GROUP BY status")
        return {
            "db": db_path,
            "files": status,
            "pages": {"orphans": orphans, "empty_done": empty_done, "pending": pending},
            "orphans_by_file_id": orphan_by_file,
            "empty_by_engine": empty_by_engine,
            "pending_books": pending_books,
        }
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="存量数据异常只读盘点")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--top", type=int, default=15, help="pending 书清单条数")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print(f"数据库不存在：{args.db}", file=sys.stderr)
        return 2
    data = collect(args.db)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    print(f"数据库：{data['db']}")
    print("文件状态：" + "，".join(
        f"{r['status']} {r['n']}" for r in data["files"]))
    p = data["pages"]
    print(f"孤儿页（file_id NULL/0）：{p['orphans']}")
    print(f"done 但正文为空：{p['empty_done']}")
    print(f"pending：{p['pending']}")

    if data["empty_by_engine"]:
        print("\n空正文按引擎：")
        for r in data["empty_by_engine"]:
            print(f"  {r['engine']:<18} {r['n']}")
    if data["pending_books"]:
        print(f"\n待完成页最多的书（前 {args.top}）：")
        for r in data["pending_books"][: args.top]:
            print(f"  file_id={r['id']:<6} {r['status']:<8} "
                  f"pending={r['pending_pages']:<5} {r['filename']}")
    print("\n说明：本脚本只读；孤儿页/空正文页是否清理需人工确认后再动。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
