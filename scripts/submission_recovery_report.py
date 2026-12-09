"""云端提交账本盘点（**只读**，默认零网络）。

列出 `ocr_submissions` 里尚未收口的提交，回答一个问题：
「这 29 条 submitted 里，哪些还能按任务 ID 把结果捞回来，哪些已经没救了？」

默认只读数据库与 model_cards.json，不发任何网络请求：
    python scripts\\submission_recovery_report.py
    python scripts\\submission_recovery_report.py --json

判据：
- 引擎有 recover_document_submission → 可尝试恢复（还需任务 ID 非空、租约过期）；
- 引擎已不在 model_cards.json / 适配器无恢复接口 → 建议标 lost 并记账；
- 租约未过期（lease_until 在未来）→ 可能有别的进程正在拉，先别动。

真正联网取回不在本脚本范围内（需要 Key 与额度）；确认清单后再走
`main._recover_cloud_submissions` 的正常重跑路径。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, "output", "batch_ocr.db")
CARDS = os.path.join(ROOT, "model_cards.json")

# 有 recover_document_submission 的引擎：单一事实源在 core.ocr_chains。
sys.path.insert(0, ROOT)
from core.ocr_chains import RECOVERABLE_SUBMISSION_ENGINES as RECOVERABLE_ENGINES  # noqa: E402


def _read_rows(db_path: str) -> list[dict]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT id, submission_id, file_id, engine, status, pages_json,"
            " submitted_at, last_polled_at, poll_attempts, billing_units,"
            " lease_until, owner"
            " FROM ocr_submissions WHERE status IN ('submitted','unknown')"
            " ORDER BY submitted_at")
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _configured_engines() -> set[str]:
    """model_cards.json 里出现过的引擎 id（判断账号是否还在配置里）。"""
    try:
        raw = json.loads(open(CARDS, encoding="utf-8").read())
    except (OSError, ValueError):
        return set()
    ids: set[str] = set()
    for card in (raw.get("struct_cards", {}).get("cards") or []):
        eid = str(card.get("engine") or card.get("id") or "").strip()
        if eid:
            ids.add(eid)
    return ids


def _parse_pages(raw) -> list[int]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out = []
    for p in data:
        try:
            out.append(int(p))
        except (TypeError, ValueError):
            continue
    return out


def classify(row: dict, configured: set[str], now: float) -> tuple[str, str]:
    """返回 (处置建议, 原因)。"""
    sid = str(row.get("submission_id") or "")
    engine = str(row.get("engine") or "")
    if not sid:
        return "lost", "没有任务 ID，远端无从回取"
    if engine not in RECOVERABLE_ENGINES:
        return "lost", f"引擎 {engine or '?'} 不支持按任务 ID 回取"
    if engine not in configured and configured:
        return "lost", f"引擎卡片 {engine} 已不在 model_cards.json"
    lease = float(row.get("lease_until") or 0)
    if lease > now:
        return "wait", f"租约未过期（还剩 {int(lease - now)}s），可能有进程正在拉"
    if int(row.get("poll_attempts") or 0) >= 3:
        return "lost", "已尝试恢复 3 次仍无结果"
    return "recover", "可尝试按任务 ID 取回（不重新上传、不新增计费）"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="云端提交账本只读盘点")
    ap.add_argument("--db", default=DEFAULT_DB, help="数据库路径（只读打开）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print(f"数据库不存在：{args.db}", file=sys.stderr)
        return 2
    rows = _read_rows(args.db)
    configured = _configured_engines()
    now = time.time()
    report = []
    for row in rows:
        advice, reason = classify(row, configured, now)
        report.append({
            "id": row["id"],
            "engine": row.get("engine"),
            "file_id": row.get("file_id"),
            "submission_id": row.get("submission_id"),
            "pages": _parse_pages(row.get("pages_json")),
            "submitted_at": row.get("submitted_at"),
            "last_polled_at": row.get("last_polled_at"),
            "poll_attempts": row.get("poll_attempts"),
            "billing_units": row.get("billing_units"),
            "advice": advice,
            "reason": reason,
        })

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"未收口提交：{len(report)} 条（数据库 {args.db}）")
    if not report:
        return 0
    print(f"{'缓存ID':>6} {'引擎':<14} {'页数':>5} {'已计费':>5} "
          f"{'提交时间':<20} {'处置':<8} 原因")
    for item in report:
        print(f"{item['id']:>6} {str(item['engine']):<14} {len(item['pages']):>5} "
              f"{str(item['billing_units'] or 0):>5} "
              f"{str(item['submitted_at'] or '')[:19]:<20} "
              f"{item['advice']:<8} {item['reason']}")
    counts: dict[str, int] = {}
    for item in report:
        counts[item["advice"]] = counts.get(item["advice"], 0) + 1
    print("\n汇总：" + "，".join(f"{k} {v} 条" for k, v in sorted(counts.items())))
    print("提示：本脚本只读不写；确认后可正常重跑该书，main._recover_cloud_submissions "
          "会先按任务 ID 取结果。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
