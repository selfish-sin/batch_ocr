#!/usr/bin/env python
"""§8 回归验收脚本（K6）：db 有内容书 → v2 管线 → 硬门槛达线检查。

用法：
  python scripts/regress_v2.py                     # 全量（结构层读 model_cards/env）
  python scripts/regress_v2.py --sample 12         # 抽前 12 本快速验证
  python scripts/regress_v2.py --skip-baseline     # 跳过无 LLM 层基线（C4）

结构层配置：model_cards.json struct_cards.layers 或 .env 的
STRUCT_LLM_BASE_URL / STRUCT_LLM_API_KEY / STRUCT_LLM_MODEL。
输出 output/regression/{md,epub,reports,cache,summary.json}。
退出码 0=全指标达线，1=有不达标项（不许 T10 删除段）。
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

# 与 main.py 同步加载 .env（结构层 Key 在 STRUCT_LLM_*——不加载会全部降级）
from core.env_loader import load_env  # noqa: E402
load_env()

from core.epub_generator import EpubOptions  # noqa: E402
from core.generation.pipeline import GenerateOptions, generate  # noqa: E402
from core.generation.providers import load_struct_layers  # noqa: E402

# §8 通过线（按 108 本口径的比例，N 本书时按比例取整）
THRESHOLDS = {
    "epubcheck": 106 / 108,
    "structure": 104 / 108,
    "conservation": 106 / 108,
    "delivery": 100 / 108,
}


def books_with_content(db_path: str) -> list[dict]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "select f.id, f.path, f.filename from files f "
        "join pages p on p.file_id = f.id "
        "where (p.ocr_md_text is not null and length(trim(p.ocr_md_text)) > 0) "
        "   or (p.ocr_text is not null and length(trim(p.ocr_text)) > 0) "
        "group by f.id order by f.id"
    ).fetchall()
    books = []
    for r in rows:
        pages = [dict(p) for p in con.execute(
            "select * from pages where file_id = ? order by page_num", (r["id"],))]
        books.append({"fid": r["id"], "path": r["path"],
                      "name": r["filename"] or r["path"], "pages": pages})
    con.close()
    return books


def run_book(book: dict, out_dir: str, cache_dir: str, report_dir: str,
             *, structure: str = "llm") -> dict:
    stem = Path(book["name"]).stem
    opts = GenerateOptions(
        file_path=book["path"], cache_dir=cache_dir,
        structure=structure, epub=True,
        epub_options=EpubOptions(),
        save_report_path=str(Path(report_dir) / f"{stem}.json"),
    )
    result = generate(out_dir, stem, book["pages"], opts, None)
    return result["report"]


def structure_usable(report: dict) -> bool:
    """章结构可用：llm/glm_headings 章数 3-120（与质检门 sanity 上限一致——
    852 页书信集 89 章、82 章教材都是真实结构，原 3-80 线误杀）；no_chapters 合法。
    glm_headings 上限按页数放宽：标题锚点来自 OCR 实页、无 LLM 幻觉风险，
    680 页辞典 262 词条是真实结构；噪声书（平均每章不足 2 页）仍被拦。"""
    mode = report.get("structure_mode")
    n = len(report.get("chapters") or [])
    if mode == "llm":
        return 3 <= n <= 120
    if mode == "glm_headings":
        pages = ((report.get("stages") or {}).get("collect") or {}).get("pages") or 0
        return 3 <= n <= max(120, pages // 2)
    if mode == "no_chapters":
        return True  # 质检门合法性核查过
    return False


def main():
    ap = argparse.ArgumentParser(description="v2 回归验收（K6）")
    ap.add_argument("--db", default=str(_PROJECT_ROOT / "output" / "batch_ocr.db"))
    ap.add_argument("--out", default=str(_PROJECT_ROOT / "output" / "regression"))
    ap.add_argument("--sample", type=int, default=0, help="只跑前 N 本（0=全量）")
    ap.add_argument("--workers", type=int, default=1,
                    help="并行书数（默认 1 串行；3-4 可显著缩短总时长）")
    ap.add_argument("--skip-baseline", action="store_true", help="跳过无 LLM 层基线（C4）")
    args = ap.parse_args()

    out_dir = args.out
    cache_dir = str(Path(out_dir) / "cache")
    report_dir = Path(out_dir) / "reports"
    Path(report_dir).mkdir(parents=True, exist_ok=True)

    layers = load_struct_layers()
    print(f"[regress] 结构层: {len(layers)} 层 "
          + (f"({', '.join(l.display_name for l in layers)})" if layers else "（未配置→全降级）"))

    books = books_with_content(args.db)
    if args.sample:
        books = books[:args.sample]
    n = len(books)
    print(f"[regress] 有内容书 {n} 本 → {out_dir}")

    rows_by_name: dict[str, dict] = {}
    first_outlines: dict[str, list] = {}
    t0 = time.time()

    def _process_book(i: int, book: dict) -> dict:
        """单本回归（工作线程内跑），返回 row dict。书与书之间无共享可变状态。"""
        tb = time.time()
        try:
            report = run_book(book, out_dir, cache_dir, str(report_dir))
        except Exception as e:
            report = {"quality": {"overall": "review"}, "structure_mode": "crashed",
                      "conservation": {"ok": False, "ratio": 0.0}, "chapters": [],
                      "epubcheck": {"pass": False, "message": f"EXC {e}"},
                      "review_reasons": [f"管线异常: {e}"]}
        row = {
            "idx": i,
            "fid": book["fid"], "name": Path(book["name"]).stem,
            "mode": report.get("structure_mode"),
            "chapters": len(report.get("chapters") or []),
            "ratio": (report.get("conservation") or {}).get("ratio"),
            "epubcheck": bool((report.get("epubcheck") or {}).get("pass")),
            "overall": (report.get("quality") or {}).get("overall"),
            "usable": structure_usable(report),
            "toc_pages": len(((report.get("stages") or {}).get("evidence") or {})
                             .get("toc_pages") or []),
            "cache_hit": bool(report.get("cache_hit")),
            "reasons": report.get("review_reasons") or [],
            "_outline": report.get("outline_final") or [],
            "_secs": time.time() - tb,
        }
        return row

    from concurrent.futures import ThreadPoolExecutor, as_completed
    workers = max(1, min(args.workers, 8))
    rows = [None] * n
    done_count = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_process_book, i, book): (i, book)
                   for i, book in enumerate(books)}
        for fut in as_completed(futures):
            row = fut.result()
            rows[row["idx"]] = row
            rows_by_name[row["name"]] = row
            if row["idx"] < 5:
                first_outlines[row["name"]] = row.pop("_outline") or []
            else:
                row.pop("_outline", None)
            done_count += 1
            secs = row.pop("_secs")
            print(f"  [{done_count:>3}/{n}] {row['name'][:28]:<28} mode={row['mode']:<12} "
                  f"章={row['chapters']:<4} 守恒={row['ratio']:.3f} "
                  f"epubcheck={'OK' if row['epubcheck'] else 'FAIL'} "
                  f"交付={row['overall']} ({secs:.0f}s)", flush=True)

    # ── 缓存确定性（C2）：首轮 llm 模式的书重跑，大纲逐字节一致 + 零 LLM 调用 ──
    cache_checks = []
    for book in books[:5]:
        stem = Path(book["name"]).stem
        r1 = next(r for r in rows if r["name"] == stem)
        if r1["mode"] != "llm":
            continue  # 降级路径不写缓存，C2 检查不适用
        report2 = run_book(book, out_dir, cache_dir, str(report_dir))
        cache_checks.append({
            "name": stem, "cache_hit": bool(report2.get("cache_hit")),
            "llm_calls": len(report2.get("llm_calls") or []),
            "same_outline": (report2.get("outline_final") or []) == first_outlines[stem],
        })

    # ── no_chapters 防漏：有目录页证据的书不应被判无章节 ──
    toc_leak = [r["name"] for r in rows
                if r["toc_pages"] > 0 and r["mode"] == "no_chapters"]

    # ── 无 LLM 层基线（C4）：抽 8 本 structure=none，守恒与 epubcheck 仍须达标 ──
    baseline = []
    if not args.skip_baseline:
        step = max(1, n // 8)
        for book in books[::step][:8]:
            report = run_book(book, out_dir, cache_dir + "_baseline", str(report_dir),
                              structure="none")
            baseline.append({
                "name": Path(book["name"]).stem, "mode": report.get("structure_mode"),
                "conservation_ok": bool((report.get("conservation") or {}).get("ok")),
                "epubcheck": bool((report.get("epubcheck") or {}).get("pass")),
            })

    # ── 汇总与门槛 ──
    def count(key):
        return sum(1 for r in rows if r[key])

    summary = {
        "total": n, "elapsed_sec": int(time.time() - t0),
        "metrics": {
            "epubcheck": {"pass": count("epubcheck"),
                          "line": math.ceil(n * THRESHOLDS["epubcheck"])},
            "structure": {"pass": count("usable"),
                          "line": math.ceil(n * THRESHOLDS["structure"])},
            "conservation": {
                "pass": sum(1 for r in rows if (r["ratio"] or 0) >= 0.95),
                "line": math.ceil(n * THRESHOLDS["conservation"])},
            "delivery": {"pass": sum(1 for r in rows if r["overall"] == "pass"),
                         "line": math.ceil(n * THRESHOLDS["delivery"])},
        },
        "cache_checks": cache_checks,
        "toc_leak": toc_leak,
        "baseline_no_llm": baseline,
        "rows": rows,
    }
    verdicts = {
        k: (summary["metrics"][k]["pass"] >= summary["metrics"][k]["line"])
        for k in summary["metrics"]
    }
    verdicts["cache_determinism"] = all(
        c["cache_hit"] and c["llm_calls"] == 0 and c["same_outline"]
        for c in cache_checks) if cache_checks else True
    verdicts["no_chapters_guard"] = len(toc_leak) == 0
    if baseline:
        verdicts["baseline"] = all(b["conservation_ok"] and b["epubcheck"]
                                   for b in baseline)
    summary["verdicts"] = verdicts
    summary["all_pass"] = all(verdicts.values())

    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\n===== 回归汇总 =====")
    for k, m in summary["metrics"].items():
        mark = "✓" if verdicts[k] else "✗"
        print(f"  {mark} {k:<13} {m['pass']}/{n}（通过线 {m['line']}）")
    print(f"  {'✓' if verdicts['cache_determinism'] else '✗'} 缓存确定性(C2)")
    print(f"  {'✓' if verdicts['no_chapters_guard'] else '✗'} no_chapters 防漏"
          + (f"（误判: {toc_leak}）" if toc_leak else ""))
    if baseline:
        print(f"  {'✓' if verdicts['baseline'] else '✗'} 无LLM层基线(C4): "
              + "; ".join(f"{b['name'][:12]}守恒{'OK' if b['conservation_ok'] else 'FAIL'}"
                          f"/epub{'OK' if b['epubcheck'] else 'FAIL'}" for b in baseline))
    print(f"\n[regress] 总耗时 {summary['elapsed_sec']}s | summary → {out_dir}/summary.json")
    print(f"[regress] 结论: {'全部达线 ✓' if summary['all_pass'] else '有不达标项 ✗（不许 T10 删除段）'}")
    sys.exit(0 if summary["all_pass"] else 1)


if __name__ == "__main__":
    main()
