#!/usr/bin/env python3
"""存量成品「从缓存重输出」修复 —— 零 OCR 额度、零 LLM 调用。

修复对象（2026-11-10 体检盘点，audit_books 123 本需复核的构成）：
  - **清洗规则旧产物**：R3.5/R3.6 表格清洗（2026-10-10）之前产出的成品，
    带 html_table / bare_image_path 残留、图片死链——DB 里的页文本完好
    （抽查 fid 77：库里是正常中文+HTML 表格，成品却印着 HTML），
    重渲染即修。pipeline 六阶段不打开源 PDF（file_path 只用于封面同名图
    存在性检查与缓存 key），**源文件不在盘也能跑**；outline 缓存按
    「路径+每页内容 hash」命中，页没变就零 LLM。
  - **output 阶段失败但识别完整**的书（如 10-31 两本 EpubOptions 报错，
    封面 v2 落地前夜的 WIP 代码报的）。

明确不修（列出并跳过，写明原因）：
  - 重复块（坑点 51）：判据未修，重输出只会原样再来一遍
  - 识别未完整的书（⚠️ 页）：需要重识别，且多数源文件已不在盘

无归属旧副本（2026-10-07 归属体系之前产出）直接重生成会产出**第三份**
带哈希后缀的副本——所以先把旧成品搬进归档目录（可恢复搬移，
MANIFEST 记录原路径），再重生成，新成品拿回原名。

用法::

    python scripts/reoutput_books.py --dry-run          # 只列计划，不落盘
    python scripts/reoutput_books.py --dry-run --limit 5
    python scripts/reoutput_books.py --apply            # 真跑
    python scripts/reoutput_books.py --apply --include-error   # 连 error 状态可恢复的书一起

输出根目录默认 ./output（与 GUI/CLI 一致）。退出码：0=跑完（含个别失败），
1=前置条件不满足。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_OUTPUT = ROOT / "output"
FORMATS = ("md", "txt", "epub")
# 这些残留重渲染即修；识别未完成不属于本脚本（见模块 docstring）。
# 重复块在 --include-repeats 下纳入（assemble 双切修复后重输出即消）。
FIXABLE_RESIDUES = {"html_table", "table_marks", "xiaomi_dialect", "bare_image_path"}
# 与 audit_books.REPEAT_BLOCK_REVIEW_MIN 同口径（>=5 处才当高置信）
REPEAT_BLOCK_REVIEW_MIN = 5
_OWNERSHIP_SUFFIX = re.compile(r"^(.*)_[0-9a-f]{12}$")


def strip_suffix(name: str) -> str:
    m = _OWNERSHIP_SUFFIX.match(name)
    return m.group(1) if m else name


@dataclass
class Plan:
    """对一本书的动作计划（纯计算，可单测）。"""
    audit_name: str                 # 体检报告里的成品名
    stem: str                       # 源文件 stem（剥归属后缀）
    fid: int
    source_path: str                # DB 里的源路径（可能已不在盘）
    archive: list[str] = field(default_factory=list)  # 先归档的旧成品绝对路径
    regenerate: bool = True         # 是否重跑 run_output
    owned_stem: str | None = None   # 归属索引里登记的成品名（None=无归属）
    note: str = ""


def load_audit(audit_json: Path) -> list[dict]:
    data = json.loads(audit_json.read_text(encoding="utf-8"))
    return [f for f in data.get("findings", []) if f.get("severity") == "review"]


def select_fixable(findings: list[dict],
                   include_repeats: bool = False
                   ) -> tuple[list[dict], list[tuple[str, str]]]:
    """挑「重渲染可修」的复核书；返回 (入选, [(书名, 不修原因)])。

    include_repeats：把「重复块 >= REPEAT_BLOCK_REVIEW_MIN」的书也纳入——
    2026-11-10 修掉 assemble 末章未在附录起点收口的双切 bug 后，这类书
    从缓存重输出即可消除重复（outline 缓存命中，零 LLM）。默认关：调用方
    要显式选择修这一类。
    """
    picked, skipped = [], []
    for f in findings:
        residues = set((f.get("residues") or {}).keys())
        if f.get("incomplete_marks"):
            skipped.append((f["name"], "识别未完整（⚠️ 页），需重识别，本脚本不修"))
            continue
        if residues & FIXABLE_RESIDUES or f.get("dead_image_refs"):
            picked.append(f)
        elif include_repeats and f.get("repeated_blocks", 0) >= REPEAT_BLOCK_REVIEW_MIN:
            picked.append(f)
        # 不纳入的重复块书不列 skipped（那是默认范围外，不是"修不了"）
    return picked, skipped


def read_db_rows(db) -> dict[str, list[dict]]:
    """按源文件 stem 分组 DB 行。"""
    rows = db._exec(
        "SELECT id, path, filename, status, total_pages FROM files").fetchall()
    by_stem: dict[str, list[dict]] = {}
    for r in rows:
        d = dict(r)
        by_stem.setdefault(Path(d["filename"]).stem, []).append(d)
    return by_stem


def read_ownership(output_dir: Path) -> tuple[dict, set]:
    """(source_key -> stem, 已登记的 stem 集合)。索引损坏按空处理（重生成会重建）。"""
    idx_path = output_dir / ".output-ownership" / "index.json"
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
        return {k: v.get("stem") for k, v in data.items()}, {
            (v.get("stem") or "").casefold() for v in data.values()}
    except (OSError, ValueError, AttributeError):
        return {}, set()


def build_plans(findings: list[dict], db, output_dir: Path) -> list[Plan]:
    index, owned_stems = read_ownership(output_dir)
    rows_by_stem = read_db_rows(db)
    by_src: dict[str, Plan] = {}
    for f in findings:
        stem = strip_suffix(f["name"])
        rows = rows_by_stem.get(stem) or rows_by_stem.get(f["name"]) or []
        result = _plan_with_db(f, rows, output_dir, index, owned_stems, db)
        if not isinstance(result, Plan):
            print(f"  [跳过] {f['name']}: {result[1]}")
            continue
        # 同一源的新旧两份成品会各生成一条计划（旧副本归档 + 归属成品重生成），
        # 按源合并：归档列表并集，regenerate 或（任一条要重生成就重生成）
        existing = by_src.get(result.source_path)
        if existing is None:
            by_src[result.source_path] = result
            continue
        existing.archive = list(dict.fromkeys(existing.archive + result.archive))
        existing.regenerate = existing.regenerate or result.regenerate
        existing.note = "；".join(dict.fromkeys(
            x for x in (existing.note, result.note) if x))
    return list(by_src.values())


def _page_counts(db, fid) -> tuple[int, int, int, int]:
    """(页记录行数, done, pending, error) —— 一次 GROUP BY 拿全。"""
    rows = db._exec(
        "SELECT ocr_status, COUNT(*) AS n FROM pages WHERE file_id=?"
        " GROUP BY ocr_status", (fid,)).fetchall()
    counts = {r["ocr_status"]: r["n"] for r in rows}
    total = sum(counts.values())
    return total, counts.get("done", 0), counts.get("pending", 0), counts.get("error", 0)


def _plan_with_db(f, rows, output_dir, index, owned_stems, db):
    stem = strip_suffix(f["name"])
    if not rows:
        return None, "数据库无记录"
    owned = None
    for r in rows:
        key = os.path.normcase(str(Path(r["path"]).resolve()))
        if key in index:
            owned = r
            break
    row = owned or max(rows, key=lambda r: r.get("id", 0))
    total_rows, _done, pending, error = _page_counts(db, row["id"])
    if pending or error:
        return None, f"识别未完整（pending={pending}, error={error}），先重跑识别"
    if not total_rows:
        return None, "库中无页面记录"
    # 页记录整行缺失（识别中途崩了、add_page 没走完）同样不完整：
    # run_output 只按库里行渲染，缺行的书输出就是缺页书。
    total_pages = row.get("total_pages") or 0
    if total_pages > total_rows:
        return None, f"页记录缺失（库中 {total_rows}/{total_pages} 页），需重跑识别"

    key = os.path.normcase(str(Path(row["path"]).resolve()))
    owned_stem = index.get(key)
    plan = Plan(audit_name=f["name"], stem=stem, fid=row["id"],
                source_path=row["path"], owned_stem=owned_stem)

    flagged_is_owned = owned_stem is not None and owned_stem == f["name"]
    if not flagged_is_owned:
        plain_md = output_dir / "books" / "markdown" / f"{stem}.md"
        if plain_md.is_file():
            stem_taken_by_other = (
                stem.casefold() in owned_stems
                and (owned_stem or "").casefold() != stem.casefold())
            if stem_taken_by_other:
                plan.note = "原名已被其他源登记，重生成将带哈希后缀"
            else:
                for fmt, sub in (("md", "markdown"), ("txt", "txt"), ("epub", "epub")):
                    p = output_dir / "books" / sub / f"{stem}.{fmt}"
                    if p.is_file():
                        plan.archive.append(str(p))
        if owned_stem and owned_stem != f["name"]:
            plan.regenerate = False
            # 被标记的本身可能是早期哈希命名的孤儿副本（归属索引只认 owned_stem）：
            # 它不在上面按 stem 找的归档清单里，得自己归档自己，否则计划空转、
            # 打印「只归档旧副本」却什么都没动（中药学_790471519c0d 实测）。
            if _OWNERSHIP_SUFFIX.match(f["name"]):
                for fmt, sub in (("md", "markdown"), ("txt", "txt"), ("epub", "epub")):
                    p = output_dir / "books" / sub / f"{f['name']}.{fmt}"
                    if p.is_file() and str(p) not in plan.archive:
                        plan.archive.append(str(p))
            plan.note = (plan.note + "；" if plan.note else "") + \
                f"归属成品 {owned_stem} 未被标记，只归档旧副本"
    return plan


def error_recoverable_plans(db, output_dir: Path) -> list[Plan]:
    """error 状态但识别完整的书（output 阶段失败，重输出即恢复）。"""
    index, owned_stems = read_ownership(output_dir)
    rows = db._exec(
        "SELECT id, path, filename, status, total_pages FROM files"
        " WHERE status='error'").fetchall()
    plans = []
    for r in rows:
        d = dict(r)
        total_rows, _done, pending, error = _page_counts(db, d["id"])
        if not total_rows or pending or error:
            continue
        total_pages = d.get("total_pages") or 0
        if total_pages > total_rows:
            continue  # 页记录行都缺，同样不完整
        stem = Path(d["filename"]).stem
        key = os.path.normcase(str(Path(d["path"]).resolve()))
        plan = Plan(audit_name=stem, stem=stem, fid=d["id"],
                    source_path=d["path"], owned_stem=index.get(key),
                    note="error 状态但识别完整，重输出恢复")
        if plan.owned_stem != stem:
            for fmt, sub in (("md", "markdown"), ("txt", "txt"), ("epub", "epub")):
                p = output_dir / "books" / sub / f"{stem}.{fmt}"
                if p.is_file() and stem.casefold() not in owned_stems:
                    plan.archive.append(str(p))
        plans.append(plan)
    return plans


def archive_files(paths: list[str], archive_dir: Path) -> list[tuple[str, str]]:
    """可恢复搬移；返回 (原路径, 新路径) 清单。"""
    moved = []
    archive_dir.mkdir(parents=True, exist_ok=True)
    for src in paths:
        s = Path(src)
        if not s.is_file():
            continue
        dst = archive_dir / s.name
        i = 1
        while dst.exists():
            dst = archive_dir / f"{s.stem}_{i}{s.suffix}"
            i += 1
        s.rename(dst)
        moved.append((str(s), str(dst)))
    if moved:
        manifest = archive_dir / "MANIFEST.txt"
        with manifest.open("a", encoding="utf-8") as fh:
            for src, dst in moved:
                fh.write(f"{src} -> {dst}\n")
    return moved


def apply_plan(plan: Plan, db, output_dir: Path, archive_dir: Path,
               formats: list[str]) -> dict:
    """执行单个计划：归档 → 重输出 → 恢复状态。返回结果 dict。"""
    import main
    moved = archive_files(plan.archive, archive_dir) if plan.archive else []
    if not plan.regenerate:
        return {"ok": True, "archived": moved, "regenerated": False,
                "note": plan.note}
    try:
        fid, result = main.run_output(db, plan.source_path, str(output_dir),
                                      force=True, formats=formats)
    except Exception as exc:  # 单本失败不连坐整批
        return {"ok": False, "archived": moved, "regenerated": True,
                "error": f"run_output 异常: {exc}"}
    ok = bool(result.get("generated")) and not result.get("error")
    if ok:
        row = db.get_file_by_id(plan.fid)
        if row and row.get("status") == "error":
            db.update_file_status(plan.fid, "done")
    return {"ok": ok, "archived": moved, "regenerated": True,
            "generated": result.get("generated"),
            "error": result.get("error")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="存量成品从缓存重输出修复（零额度、零 LLM）")
    ap.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--audit-json", type=Path, default=None,
                    help="体检报告 JSON（默认 <output>/quality_audit/books_audit.json）")
    ap.add_argument("--include-error", action="store_true",
                    help="连「error 状态但识别完整」的书一起修")
    ap.add_argument("--include-repeats", action="store_true",
                    help="连「重复块 >=5 处」的书一起修（assemble 双切修复后"
                         "从缓存重输出即消；默认不修这一类）")
    ap.add_argument("--apply", action="store_true", help="真跑（默认干跑）")
    ap.add_argument("--dry-run", action="store_true",
                    help="显式干跑（默认即干跑，写出来只为意图明确）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 本（调试用）")
    ap.add_argument("--formats", default="md,txt,epub")
    args = ap.parse_args(argv)
    if args.apply and args.dry_run:
        print("[ERROR] --apply 与 --dry-run 互斥", file=sys.stderr)
        return 1
    formats = [x.strip() for x in args.formats.split(",") if x.strip()]

    output_dir = args.output_dir
    audit_json = args.audit_json or (output_dir / "quality_audit" / "books_audit.json")
    if not audit_json.is_file():
        print(f"[ERROR] 找不到体检报告: {audit_json}（先跑 scripts/audit_books.py）",
              file=sys.stderr)
        return 1
    db_path = output_dir / "batch_ocr.db"
    if not db_path.is_file():
        print(f"[ERROR] 找不到数据库: {db_path}", file=sys.stderr)
        return 1

    from core.database import Database
    db = Database(str(db_path))

    findings = load_audit(audit_json)
    picked, skipped = select_fixable(findings, include_repeats=args.include_repeats)
    print(f"体检复核 {len(findings)} 本：重渲染可修 {len(picked)} 本，"
          f"识别未完整跳过 {len(skipped)} 本"
          + ("（含重复块类）" if args.include_repeats else "（重复块类不在本脚本范围）"))

    plans = build_plans(picked, db, output_dir)
    if args.include_error:
        plans += error_recoverable_plans(db, output_dir)
    if args.limit:
        plans = plans[:args.limit]

    n_regen = sum(1 for p in plans if p.regenerate)
    n_archive = sum(1 for p in plans if p.archive)
    print(f"计划 {len(plans)} 本：重生成 {n_regen} 本、含归档 {n_archive} 本")
    for p in plans:
        acts = []
        if p.archive:
            acts.append(f"归档 {len(p.archive)} 个旧文件")
        acts.append("重生成" if p.regenerate else "仅归档（归属成品无需重生成）")
        if p.note:
            acts.append(p.note)
        print(f"  - {p.audit_name}: " + "；".join(acts))
    if not args.apply:
        print("（干跑：未做任何改动。加 --apply 执行。）")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    archive_dir = output_dir / "_custom" / f"archive_reoutput_{stamp}"
    ok = fail = 0
    failed_names = []
    for i, p in enumerate(plans, 1):
        print(f"[{i}/{len(plans)}] {p.audit_name} ...", flush=True)
        result = apply_plan(p, db, output_dir, archive_dir, formats)
        if result["ok"]:
            ok += 1
            extra = f"（归档 {len(result.get('archived', []))}）" if result.get("archived") else ""
            print(f"    OK{extra}", flush=True)
        else:
            fail += 1
            failed_names.append((p.audit_name, result.get("error")))
            print(f"    失败: {result.get('error')}", flush=True)
    print(f"完成：成功 {ok} 本、失败 {fail} 本"
          + (f"；归档目录 {archive_dir}" if archive_dir.exists() else ""))
    for name, err in failed_names:
        print(f"  [FAIL] {name}: {err}")
    print("下一步：重跑 python scripts/audit_books.py 复验残留是否清零。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
