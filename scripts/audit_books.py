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
MIN_CHARS = 200
MIN_LINES = 3
REPEAT_LINE_MIN_LEN = 20
REPEAT_LINE_MIN_COUNT = 20
# 只有 1~2 处重复块常是合法重复（引文重现、目录与正文重章名）。实跑 376 本
# 后按绝对数分级：>=5 处才当高置信，其余列为「提示」，不淹没真问题。
REPEAT_BLOCK_REVIEW_MIN = 5

# 合法的自有图片引用（内容哈希命名）。先摘掉再查裸路径，避免把好图当残留。
_OWN_IMAGE = re.compile(r"!\[[^\]]*\]\((images/([A-Za-z0-9._-]+))\)")
_INCOMPLETE = re.compile(
    r"⚠️?\s*识别失败|识别失败（页\s*\d+）|\[识别失败\]|\[未处理\]|识别未完成")
_RESIDUES: dict[str, re.Pattern[str]] = {
    "html_table": re.compile(r"</?(?:table|thead|tbody|tr|td|th)\b", re.I),
    "table_marks": re.compile(r"\b(?:complex_table|simple_table)\b"),
    "xiaomi_dialect": re.compile(r"(?:&lt;|<)(?:fcel|lcel|ucel|ecel|nl)(?:&gt;|>)", re.I),
    "bare_image_path": re.compile(r"images/[A-Za-z0-9._/-]+"),
}
# 归属体系第一次重生成时给重名书追加的「_12 位十六进制」后缀（core/output_identity）。
_OWNERSHIP_SUFFIX = re.compile(r"^(.*)_[0-9a-f]{12}$")
# 教材模板行：小标题（【实验室及其他检查】）、「一、诊断」序号标题、「1. 诊断」。
# 每节固定出现、6 行整块相同的组合在教材里是排版模板而非内容重复——中西医结合
# 内科学实跑 98 个「重复块」全是这种。整块过半是模板行时不计重复。
# 注意「第一章 绪论」这类章标题**不是**模板行（章号后不是顿号/句点），不能吃掉。
_TEMPLATE_LINE = re.compile(
    r"^(?:【[^】]*】|[一二三四五六七八九十百]{1,3}[、.．]|\d{1,2}[、.．])")
# 纯符号行（项目符号、分隔线残片）：无字母/汉字/数字，重复它们没有信息量。
_SYMBOL_ONLY = re.compile(r"^[^\w\u4e00-\u9fff]+$")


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


def content_lines(text: str) -> list[str]:
    """有效正文行：去首尾空白、丢空行与纯表格分隔行。

    重复块判据只比「实打实的文字行」，避免空行数量差异把同一段内容拆散。
    """
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.fullmatch(r"[|:\-\s]+", line):
            continue
        out.append(line)
    return out


def is_template_line(line: str) -> bool:
    """教材模板行（【…】小标题 / 「一、」「1.」序号标题）。"""
    return bool(_TEMPLATE_LINE.match(line))


def is_content_line(line: str) -> bool:
    """有实质内容的行：纯符号（`•`、`---`）与 3 字以内的碎片不算。

    重复块判据比的是「内容有没有重复」，项目符号行、表格列被拆出来的短碎片
    （`现值`/`未来现`/`金流量`）整块相同毫无信息量，却足以把书刷成 review。
    """
    return len(line) > 3 and not _SYMBOL_ONLY.match(line)


def repeated_blocks(lines: list[str], window: int = 6) -> tuple[int, list[int]]:
    """非重叠 window 行块的完全重复数，以及重复块首次出现的行号。

    用非重叠分块而不是滑窗：滑窗下相邻窗口错一行就近似相同，会把任何
    长段落都刷成「重复」。完全相同的 6 行块在正常正文里几乎不会出现。

    整块过半是模板行时跳过：教材每节固定的小标题/序号标题组合会整块相同，
    那是排版模板不是内容重复。整块过半是无实质内容的短碎片/纯符号行时同样跳过
    （谢林著作集 56 处「重复块」全是 6 个 `•`）。真实重复块夹一两行小标题
    或符号行仍照常检出。
    """
    seen: dict[str, int] = {}
    dup_lines: list[int] = []
    for i in range(0, len(lines) - window + 1, window):
        chunk = lines[i:i + window]
        if sum(1 for x in chunk if is_template_line(x)) > window // 2:
            continue
        if sum(1 for x in chunk if not is_content_line(x)) > window // 2:
            continue
        block = "\n".join(chunk)
        if block in seen:
            dup_lines.append(i + 1)
        else:
            seen[block] = i + 1
    return len(dup_lines), dup_lines


def repeated_lines(lines: list[str]) -> int:
    """整行复读（坑点 44 的成品残留）。

    沿用坑点 44 的归一化口径：表格行、标题行、目录式短行先剔除。实跑 376 本
    发现，试卷每页重复的「| 得分 | 评卷人 |」、书签书里出现几十次的篇名都是
    合法排版，不是模型自回归复读；不排除会把一半以上的书刷成需复核。
    宁可漏报，不可刷屏。
    """
    candidates = (
        x for x in lines
        if len(x) >= REPEAT_LINE_MIN_LEN
        and "|" not in x
        and not x.startswith("#")
        and not re.match(r"^第[一二三四五六七八九十百\d]+[篇章节]", x)
    )
    counts = Counter(candidates)
    return sum(1 for c in counts.values() if c >= REPEAT_LINE_MIN_COUNT)


def scan_markdown(text: str, *, images_dir: Path | None = None,
                  window: int = 6) -> dict:
    """纯函数：扫描单本 md 文本，返回问题字段（不落盘、不抛异常）。"""
    lines = content_lines(text)
    without_images = _OWN_IMAGE.sub("", text)
    residues = {k: len(p.findall(without_images)) for k, p in _RESIDUES.items()}
    residues = {k: v for k, v in residues.items() if v}
    incomplete = len(_INCOMPLETE.findall(text))

    dead = 0
    for _, name in _OWN_IMAGE.findall(text):
        if images_dir is None or not (images_dir / name).is_file():
            dead += 1

    # 重复块同样只看纯文字段落：表格书每页重复的表头会刷出一堆假命中。
    # 行号仍是 content_lines 的有效行序号（不含空行），报告里已按此口径标注。
    # ★不要在行序列上预过滤纯符号/短碎片行：非重叠分块对行数极度敏感，
    # 删行让块边界整体平移，反而拼出新假重复（实测 review 30→35）。
    block_lines = [x for x in lines if "|" not in x and not x.startswith("#")]
    dup_blocks, dup_at = repeated_blocks(block_lines, window)
    dup_lines = repeated_lines(lines)
    chars = len(text.strip())
    return {
        "chars": chars,
        "lines": len(lines),
        "repeated_blocks": dup_blocks,
        "repeated_blocks_at": dup_at[:20],
        "repeated_lines": dup_lines,
        "incomplete_marks": incomplete,
        "residues": residues,
        "dead_image_refs": dead,
        "empty_shell": chars < MIN_CHARS or len(lines) < MIN_LINES,
    }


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

    high: list[str] = []   # 高置信：值得人立刻看
    low: list[str] = []    # 提示：可能是合法排版，别刷屏
    if result["empty_shell"]:
        high.append("疑似空壳（正文过短）")
    if result["repeated_blocks"]:
        n = result["repeated_blocks"]
        at = ",".join(str(x) for x in result["repeated_blocks_at"][:5])
        msg = f"连续 {window} 行块重复 {n} 处（有效行序号 {at}）"
        (high if n >= REPEAT_BLOCK_REVIEW_MIN else low).append(msg)
    if result["repeated_lines"]:
        low.append(f"整行复读 {result['repeated_lines']} 种（已排除表格/标题/目录行）")
    if result["incomplete_marks"]:
        high.append(f"识别未完成标记 {result['incomplete_marks']} 处")
    if result["residues"]:
        high.append("清洗残留 " + ", ".join(
            f"{k}={v}" for k, v in result["residues"].items()))
    if result["dead_image_refs"]:
        high.append(f"图片引用找不到文件 {result['dead_image_refs']} 处")
    finding.details = high + [f"（提示）{x}" for x in low]
    finding.severity = "review" if high else ("warn" if low else "ok")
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
        "# 判据是「可疑」不是「错」：不自动改任何成品，由人核对。",
        "",
    ]
    for f in findings:
        lines.append(f"[{f.severity.upper()}] {f.name}")
        lines.append(f"  文件: {f.path}")
        lines.append(f"  字数={f.chars} 有效行={f.lines}")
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
