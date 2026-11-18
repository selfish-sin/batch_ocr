#!/usr/bin/env python3
"""存量成品离线体检 —— 只读扫描已交付的 Markdown，输出可 grep 的问题清单。

不做预览界面：几百本书的批量核对，「清单 + grep」比点开一本本看更快，
不碰 GUI、不重跑识别、不花额度。数据库只**只读**（源文件在不在盘、
未完成书清单），读不到就安静降级——体检永远不因为 DB 问题失败。

对应已经踩过的坑：
  - 坑点 51：云端「一页吞掉后面若干页」→ 同一段内容在成品里重复 2~3 次
    （方剂学实测 410 处完全重复的 6 行连续块），不报错、只是安静地重复
  - 坑点 44：整页复读机话（字符全合法，质量门拦不住）
  - 坑点 37/42/46：云端 HTML 表格标记、本地 <fcel> 方言、images/ 裸路径残留
  - 硬交付线：⚠️ 识别失败块 / 未处理页 / 空壳成品 / 图片死链
  - 源文件缺失标注：需重识别才修得好的书（识别未完成 / 重复块），
    源不在盘就是「修不了」，报告里要明说而不是混在 review 里（2026-11-10）

只扫 md：txt 是 md 的纯文本派生、epub 由同一次 generate 产出，
md 是唯一结构源，重复与残留在这里都能看到（避免同一本书报三遍）。

用法::

    python scripts\\audit_books.py
    python scripts\\audit_books.py --output-dir D:\\out --top 30 --window 6
    python scripts\\audit_books.py --no-write       # 只打屏幕，不落报告

报告写到 <output>/quality_audit/（cleanup-policy 的保护区，不进 Git）。
退出码恒为 0：体检结果不是构建失败，发现问题由人决定怎么处理。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = ROOT / "output"
# 判据本体在 core.quality_scan：交付线（pipeline）与本脚本共用同一份实现，
# 禁止各写一份（坑点 41 的教训）。sys.path 是因为本文件作为脚本直跑时
# __file__ 在 scripts/，项目根不在搜索路径里。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from core.quality_scan import (  # noqa: E402 - 依赖上面的 sys.path
    classify,
    content_lines,
    is_content_line,
    is_template_line,
    repeated_blocks,
    repeated_lines,
    scan_markdown,
)

# 归属体系第一次重生成时给重名书追加的「_12 位十六进制」后缀（core/output_identity）。
_OWNERSHIP_SUFFIX = re.compile(r"^(.*)_[0-9a-f]{12}$")


@dataclass
class BookFinding:
    name: str
    path: str
    chars: int = 0
    lines: int = 0
    repeated_blocks: int = 0
    repeated_blocks_at: list[int] = field(default_factory=list)
    repeated_lines: int = 0
    incomplete_marks: int = 0
    residues: dict[str, int] = field(default_factory=dict)
    dead_image_refs: int = 0
    severity: str = "ok"
    details: list[str] = field(default_factory=list)
    source_missing: bool | None = None





def scan_file(path: Path, window: int = 6) -> BookFinding:
    """扫一个 md 文件；读失败不静默，记成 review 并写进 details。"""
    finding = BookFinding(name=path.stem, path=str(path))
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        finding.severity = "unreadable"
        finding.details.append(f"读取失败: {type(exc).__name__}: {exc}")
        return finding
    result = scan_markdown(text, images_dir=path.parent / "images", window=window)
    for key, value in result.items():
        setattr(finding, key, value)

    # 分级口径与交付时同一份（core.quality_scan.classify）：
    # 同一本书在交付日志和离线报告里必须判得一样，否则用户没法对上账。
    finding.severity, finding.details = classify(result, window)
    return finding


def scan_books(output_dir: Path, window: int = 6) -> list[BookFinding]:
    md_dir = output_dir / "books" / "markdown"
    if not md_dir.is_dir():
        return []
    return [scan_file(p, window) for p in sorted(md_dir.glob("*.md"))]


# ---------- DB 只读富化（读不到就降级，绝不影响体检本身） ----------

def read_db_files(db_path: Path) -> list[dict] | None:
    """只读列出 files 行（含路径与状态）；DB 缺失/损坏返回 None。"""
    if not db_path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT f.id, f.path, f.filename, f.status, f.total_pages,"
                " f.processed_pages, f.error_msg FROM files f").fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def annotate_source_missing(findings: list[BookFinding],
                            db_files: list[dict] | None) -> None:
    """给需复核的书标「源文件缺失」。

    哈希后缀（归属体系重命名）剥掉后再按源文件名 stem 匹配——
    成品名带后缀、源文件名不带。没匹配到 DB 行的书保持 None（未知），
    比猜一个更诚实。
    """
    if not db_files:
        return
    by_stem: dict[str, list[dict]] = {}
    for row in db_files:
        by_stem.setdefault(Path(row["filename"]).stem, []).append(row)
    for f in findings:
        if f.severity != "review":
            continue
        m = _OWNERSHIP_SUFFIX.match(f.name)
        stem = m.group(1) if m else f.name
        rows = by_stem.get(stem)
        if not rows:
            continue
        f.source_missing = not any(
            r.get("path") and os.path.exists(r["path"]) for r in rows)


def unfinished_books(db_files: list[dict] | None, db_path: Path) -> list[dict]:
    """DB 视角的未完成书：状态不是 done、或仍有 pending/error 页。

    这些书不在体检主清单里（可能连成品都没有），但用户需要知道
    「哪些书没跑完、还救不救得回来」——2026-11-10 库里实测 13 本卡
    pending（8 本来自被杀批次），18 本带 ⚠️ 缺页标记，其中只有 1 本
    源文件还在盘上。
    """
    if not db_files:
        return []
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            page_rows = con.execute(
                "SELECT file_id, ocr_status, COUNT(*) n FROM pages"
                " GROUP BY file_id, ocr_status").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    pages: dict[int, dict[str, int]] = {}
    for r in page_rows:
        pages.setdefault(r["file_id"], {})[r["ocr_status"]] = r["n"]
    out = []
    for row in db_files:
        p = pages.get(row["id"], {})
        pend, err = p.get("pending", 0), p.get("error", 0)
        if row["status"] == "done" and not pend and not err:
            continue
        out.append({
            "filename": row["filename"], "status": row["status"],
            "total_pages": row["total_pages"] or 0,
            "done_pages": p.get("done", 0),
            "pending_pages": pend, "error_pages": err,
            "source_exists": bool(row.get("path") and os.path.exists(row["path"])),
            "error_msg": (row.get("error_msg") or "")[:90],
        })
    out.sort(key=lambda x: (x["source_exists"], x["filename"]))
    return out


def render_unfinished(unfinished: list[dict]) -> list[str]:
    lines = ["", "## 未完成书清单（数据库视角，体检主清单之外）", ""]
    lines.append("# 状态不是 done、或仍有 pending/error 页的书。源文件缺失的排前面——")
    lines.append("# 那些书要重识别才有救，先补源文件；源在盘的直接重跑（从已完成页续跑）。")
    lines.append("")
    for u in unfinished:
        src = "源在盘" if u["source_exists"] else "源缺失"
        lines.append(
            f"- [{u['status']}] {u['filename']}"
            f"（页 done/pending/error = {u['done_pages']}/{u['pending_pages']}"
            f"/{u['error_pages']}，{src}）")
        if u["error_msg"]:
            lines.append(f"    原因: {u['error_msg']}")
    lines.append("")
    return lines


def render_text(findings: list[BookFinding], window: int, output_dir: Path,
                unfinished: list[dict] | None = None) -> str:
    review = [f for f in findings if f.severity in ("review", "unreadable")]
    warn = [f for f in findings if f.severity == "warn"]
    lines = [
        f"# batch_ocr 存量成品体检  {datetime.now():%Y-%m-%d %H:%M:%S}",
        f"# 目录: {output_dir / 'books' / 'markdown'}",
        f"# 扫描 {len(findings)} 本：需复核 {len(review)} 本、提示 {len(warn)} 本（重复块窗口 {window} 行）",
        "# REVIEW = 清洗残留 / 识别未完成 / 空壳 / 图片死链 / 重复块 >= 5 处",
        "# WARN   = 少量重复块、整行复读（常是合法排版，按需再看）",
        "# 档位    = 良好 / 一般 / 建议复核 —— 与交付时同一判据（core.quality_scan），"
        "不落库、不自动改判",
        "# 判据是「可疑」不是「错」：不自动改任何成品，由人核对。",
        "",
    ]
    tier_of = {"ok": "良好", "warn": "一般",
               "review": "建议复核", "unreadable": "建议复核"}
    for f in findings:
        lines.append(f"[{f.severity.upper()}] {f.name}")
        lines.append(f"  文件: {f.path}")
        lines.append(f"  档位: {tier_of.get(f.severity, '建议复核')}"
                     f" | 字数={f.chars} 有效行={f.lines}")
        if f.severity == "review" and f.source_missing:
            lines.append("  - 源文件缺失：识别未完成/重复类问题需先补源文件才能修"
                         "（清洗残留类可从缓存重输出修复，不受影响）")
        for d in f.details:
            lines.append(f"  - {d}")
        lines.append("")
    if not findings:
        lines.append("（没有找到 md 成品）")
    if unfinished:
        lines.extend(render_unfinished(unfinished))
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="存量成品离线体检（只读，不重跑、不花额度）")
    ap.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT,
                    help="产物根目录（默认 ./output）")
    ap.add_argument("--window", type=int, default=6, help="重复块的行数（默认 6）")
    ap.add_argument("--top", type=int, default=20, help="控制台列出的需复核本数")
    ap.add_argument("--no-write", action="store_true", help="只打屏幕，不落报告")
    args = ap.parse_args(argv)
    if args.window < 2:
        ap.error("--window 至少 2")

    findings = scan_books(args.output_dir, args.window)
    db_path = args.output_dir / "batch_ocr.db"
    db_files = read_db_files(db_path)
    annotate_source_missing(findings, db_files)
    unfinished = unfinished_books(db_files, db_path)
    review = [f for f in findings if f.severity in ("review", "unreadable")]
    warn = [f for f in findings if f.severity == "warn"]
    print(f"扫描 {len(findings)} 本 md，需复核 {len(review)} 本、提示 {len(warn)} 本",
          flush=True)
    for f in review[:args.top]:
        print(f"  [{f.severity}] {f.name}: " + "; ".join(f.details), flush=True)
    if len(review) > args.top:
        print(f"  …另有 {len(review) - args.top} 本，见报告", flush=True)
    if unfinished:
        miss = sum(1 for u in unfinished if not u["source_exists"])
        print(f"未完成书 {len(unfinished)} 本（其中源文件缺失 {miss} 本），见报告末尾清单",
              flush=True)

    if not args.no_write:
        report_dir = args.output_dir / "quality_audit"
        try:
            report_dir.mkdir(parents=True, exist_ok=True)
            txt = report_dir / "books_audit.txt"
            js = report_dir / "books_audit.json"
            txt.write_text(render_text(findings, args.window, args.output_dir,
                                       unfinished=unfinished),
                           encoding="utf-8")
            js.write_text(json.dumps(
                {"generated_at": datetime.now().isoformat(timespec="seconds"),
                 "output_dir": str(args.output_dir), "window": args.window,
                 "total": len(findings), "review": len(review), "warn": len(warn),
                 "unfinished": unfinished,
                 "findings": [asdict(f) for f in findings]},
                ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"报告: {txt}", flush=True)
            print(f"报告: {js}", flush=True)
        except OSError as exc:
            print(f"[ERROR] 报告写入失败: {exc}", file=sys.stderr, flush=True)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
