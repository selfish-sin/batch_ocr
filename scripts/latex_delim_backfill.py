#!/usr/bin/env python3
"""存量 LaTeX 公式定界符回填 —— 零 OCR 额度、零 LLM 调用。

为什么需要：MinerU 云端本来就返回 LaTeX，但 `core/mineru_api._walk_text` 曾把
`latex` 字段当普通文本拼出来，定界符 `$` 一个都没生成（全库 mineru 页 `$` 计数为 0），
每个公式后面还粘着 `latex` + 图片路径。解析层已修（新 OCR 直接正确），存量 1652 页
只能就地回填：按残留的 `latex` 结束标记反推公式范围，包成 `$..$`。

变换只调用 `core.text_utils.delimit_bare_latex`（与清洗层 R10 同一个函数），
**不跑 clean_publish_markdown**——清理会改动正文，超出本脚本职责。

用法::

    python scripts/latex_delim_backfill.py                  # dry-run，抽 20 页打印前后对照
    python scripts/latex_delim_backfill.py --sample 40
    python scripts/latex_delim_backfill.py --file-id 2435 --apply   # 先单本试
    python scripts/latex_delim_backfill.py --apply --all            # 全量

退出码：0=正常（含 dry-run），1=前置条件不满足。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.text_utils import delimit_bare_latex  # noqa: E402

DEFAULT_DB = ROOT / "output" / "batch_ocr.db"
BACKUP_SUFFIX = ".backup_before_latex_backfill.db"

# 候选页：mineru 页且文本里出现了 LaTeX 痕迹
_SELECT = """
SELECT file_id, page_num, ocr_text, ocr_md_text
FROM pages
WHERE ocr_engine = 'mineru'
  AND (ocr_md_text LIKE '%latex%' OR ocr_md_text LIKE '%\\frac%'
       OR ocr_md_text LIKE '%\\begin{%' OR ocr_md_text LIKE '%\\mathrm%'
       OR ocr_md_text LIKE '%\\text{%')
"""


def _count_formulas(text: str) -> int:
    """粗算公式条数：成对的 $ 除以 2（$$ 也算一对）。"""
    return text.count("$") // 2


def main() -> int:
    ap = argparse.ArgumentParser(description="回填存量 MinerU 页的 LaTeX 定界符")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 路径")
    ap.add_argument("--file-id", type=int, action="append", default=None,
                    help="只处理指定 file_id，可重复")
    ap.add_argument("--all", action="store_true",
                    help="处理全部候选页（默认也是全部，显式写出来更清楚）")
    ap.add_argument("--sample", type=int, default=20, help="dry-run 打印多少页对照")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少页（0=不限）")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只预览）")
    ap.add_argument("--no-backup", action="store_true", help="跳过写库前备份（不推荐）")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"[X] 数据库不存在: {db_path}")
        return 1

    import sqlite3
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    file_filter = ""
    params: list = []
    if args.file_id:
        file_filter = f" AND file_id IN ({','.join('?' * len(args.file_id))})"
        params = list(args.file_id)

    sql = _SELECT + file_filter + " ORDER BY file_id, page_num"
    rows = conn.execute(sql, params).fetchall()
    if args.limit:
        rows = rows[:args.limit]
    print(f"候选页: {len(rows)}  （file_id: {len({r['file_id'] for r in rows})} 本）")

    changed = []
    for r in rows:
        raw = (r["ocr_md_text"] or r["ocr_text"] or "")
        if not raw:
            continue
        new = delimit_bare_latex(raw)
        if new != raw:
            changed.append((r["file_id"], r["page_num"], raw, new))

    total_new = sum(_count_formulas(n) for _, _, _, n in changed)
    print(f"需要改动: {len(changed)} 页 / 约 {total_new} 条公式；未变 {len(rows) - len(changed)} 页")

    if not changed:
        print("没有可回填的内容（可能已经跑过）。")
        return 0

    if not args.apply:
        for fid, pn, raw, new in changed[:args.sample]:
            print(f"\n===== file_id={fid} page={pn} =====")
            print("--- 回填前 ---")
            print(raw[:500])
            print("--- 回填后 ---")
            print(new[:500])
        print(f"\n（dry-run，仅打印前 {min(args.sample, len(changed))} 页；"
              f"确认无误后加 --apply 写库）")
        return 0

    backup = db_path.with_name(db_path.stem + BACKUP_SUFFIX)
    if args.no_backup:
        print("[!] 已跳过备份（--no-backup）")
    elif backup.exists():
        print(f"[i] 备份已存在，跳过: {backup}")
    else:
        print(f"备份中: {backup}")
        shutil.copy2(db_path, backup)

    # 写库走 Database._exec（项目约定：所有写操作单点），且 ocr_text 与 ocr_md_text
    # 同值更新——实测两字段内容相同，只改一个会在下次 OCR 覆盖时打架。
    from core.database import Database
    db = Database(str(db_path))
    ok = 0
    for fid, pn, _raw, new in changed:
        db._exec("UPDATE pages SET ocr_text=?, ocr_md_text=? "
                 "WHERE file_id=? AND page_num=?", (new, new, fid, pn))
        ok += 1
        if ok % 200 == 0:
            print(f"  已写入 {ok}/{len(changed)} 页…")
    print(f"完成：{ok} 页已回填（{total_new} 条公式）。")
    print("下一步：python main.py --input <书路径> --stages output --force --formats md,epub,txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
