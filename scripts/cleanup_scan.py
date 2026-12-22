#!/usr/bin/env python3
"""清理扫描器 —— 按 .trellis/spec/backend/cleanup-policy.md 的口径枚举候选。

**只报告，不删除。** 本脚本不执行任何写操作。

用法::

    .\\venv\\Scripts\\python.exe scripts\\cleanup_scan.py
    .\\venv\\Scripts\\python.exe scripts\\cleanup_scan.py --top 30

输出按 A（可删）/ B（需确认）/ C（禁删）三级分组。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# --- 保护区：代码依赖、用户资产、知识文档。命中即 C 级 -----------------------------
PROTECTED_PREFIXES = (
    "vendor",
    "venv",
    ".git",
    ".codegraph",
    "_jobs",
    "tools",
    "docs",
    ".trellis",
    ".agents",
    ".agent",
    ".claude",
    ".codebuddy",
    ".codex",
    ".zcode/plans",
)

# output/ 下的正式产物目录（与可删的测试残留区分开）
PROTECTED_OUTPUT_SUBDIRS = (
    "output/books",      # 成品：books/{markdown,txt,epub}
    "output/markdown",   # 旧布局，迁移遗留时同样受保护
    "output/epub",
    "output/txt",
    "output/usage",
    "output/assets",
    "output/structure_cache",
    "output/.output-ownership",
    "output/logs",
    "output/_custom",        # 人工整理稿（校对版/纯净版/cleaned），工具不读不写
    "output/quality_audit",  # 质量审计留档，docs 里有引用
)

# 下划线前缀 = 疑似历史备份/调试残留。空目录也归这里，**不自动判定为无用**。
UNDERSCORE_NAMES = (
    "_backup_rename_20260906",
    "_bench_page.png",
    "_bench_mid.png",
    "_worker_err.txt",
    "_worker_out.txt",
    "regression",
    "k3",
)

LOCK_STALE_DAYS = 7


def _rel(p: Path) -> str:
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)


def tracked_files() -> set[str]:
    """git 已跟踪的文件集合（逐文件，非逐目录）。"""
    try:
        out = subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-files"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        if out.returncode != 0:
            return set()
        return {line.strip() for line in out.stdout.splitlines() if line.strip()}
    except (OSError, subprocess.SubprocessError):
        return set()


def classify(p: Path, tracked: set[str]) -> tuple[str, str]:
    """返回 (级别, 理由)。级别 ∈ {A, B, C}。"""
    rel = _rel(p)
    parts = Path(rel).parts

    # 闸 1：git 跟踪 —— 无条件 C
    if rel in tracked:
        return "C", "git 已跟踪（入库即资产）"

    # 保护区
    if parts and parts[0] in PROTECTED_PREFIXES:
        return "C", "保护区目录"
    if any(rel.startswith(prefix) for prefix in PROTECTED_OUTPUT_SUBDIRS):
        return "C", "output 正式产物"

    # A 级：明确可再生
    name = p.name
    if name == "__pycache__" or name == ".pytest_cache":
        return "A", "Python 缓存（自动重建）"
    if p.suffix == ".pyc":
        return "A", "字节码缓存"
    if parts and parts[0] == ".zcode" and len(parts) > 1 and parts[1] == "tmp":
        return "A", "tmp 区未跟踪文件"
    if p.suffix == ".log":
        # 不按后缀一刀切（与 cleanup-policy「判定靠证据不靠命名」一致）：
        # output/ocr_work 下的运行日志是用户工作留档，归 B 待确认。
        if rel.startswith("output/_probe_pandoc/"):
            return "A", "探针日志（可重建）"
        return "B", "日志留档（按需确认）"
    if rel.startswith("output/.output-ownership/") and p.suffix == ".lock":
        age = (time.time() - p.stat().st_mtime) / 86400
        if age > LOCK_STALE_DAYS:
            return "A", f"过期 lock（{age:.0f} 天未动）"
        return "B", f"近期 lock（{age:.0f} 天内，可能是活任务）"

    # B 级：拿不准，问用户
    if any(name == u for u in UNDERSCORE_NAMES):
        return "B", "历史备份 / 测试残留候选（可能是用户想回查的产物）"

    return "B", "未识别，按需确认"


def scan() -> dict[str, list[tuple[str, str, str]]]:
    tracked = tracked_files()
    buckets: dict[str, list[tuple[str, str, str]]] = {"A": [], "B": [], "C": []}

    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        rel = _rel(p)
        if rel.startswith(("venv/", "vendor/", ".git/", ".codegraph/")):
            continue
        level, reason = classify(p, tracked)
        if level == "C" and len(buckets["C"]) > 60:
            continue  # C 级只需抽样，避免刷屏
        size = p.stat().st_size
        buckets[level].append((rel, reason, size))

    return buckets


def main() -> int:
    ap = argparse.ArgumentParser(description="清理候选扫描器（只读，不删除）")
    ap.add_argument("--top", type=int, default=25, help="每级最多显示多少条")
    args = ap.parse_args()

    print("扫描中……（只读，不做任何删除）\n")
    buckets = scan()

    labels = {
        "A": "A 级 · 可删（机器可判定）",
        "B": "B 级 · 需确认（问用户）",
        "C": "C 级 · 禁删（抽样）",
    }
    for level in ("A", "B", "C"):
        items = sorted(buckets[level], key=lambda x: -x[2])
        total_bytes = sum(i[2] for i in items)
        print(f"=== {labels[level]}：{len(items)} 项 / {total_bytes / 1024 / 1024:.1f} MB ===")
        for rel, reason, size in items[: args.top]:
            print(f"  [{reason}] {rel}  ({size / 1024:.1f} KB)")
        if len(items) > args.top:
            print(f"  …… 另有 {len(items) - args.top} 项")
        print()

    print("下一步：B 级需用户确认；确认后用可恢复删除通道执行")
    print(r'  & "C:\Users\21886\.minimax\bin\mavis-trash.cmd" -- <路径> ...')
    print("\n删除后必须核验：git diff --diff-filter=D HEAD 为空 + 核心模块可 import")
    return 0


if __name__ == "__main__":
    sys.exit(main())