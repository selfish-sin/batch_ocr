"""提示词快照与变更对比（改提示词前后必须留记录）。

能力边界要说清：
- 本工具只做**快照 + 文本 diff**：版本号、全文、sha256、行级变化。
- **不做效果评估**：效果要跑真实样本（花额度，还要人看结构是否合理），
  这里不假装能做。改完提示词后的正确流程见下方「推荐流程」。

用法::

    python scripts\\prompt_eval.py --snapshot
    python scripts\\prompt_eval.py --diff out\\a.json out\\b.json

推荐流程：
1. 改前 `--snapshot` 存一份基线（默认落 output/quality_audit/）。
2. 改提示词 → 再 `--snapshot` → `--diff 旧 新`，确认改动就是你想改的那几行。
3. 用 GUI 对 3~5 本代表性书（有章节教材 / 无章节 / 高噪声）跑「文档生成」，
   看结构模式与需复核清单有没有退化；退化就回滚（git checkout 该文件）。
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.prompts import PROMPTS_DIR, PromptAssetError, load  # noqa: E402

DEFAULT_OUTPUT = ROOT / "output"


def snapshot(prompts_dir: Path = PROMPTS_DIR) -> dict:
    """把所有提示词导出为可比较的 JSON 结构。"""
    entries = {}
    for path in sorted(prompts_dir.glob("*.md")):
        try:
            asset = load(path.stem, base_dir=prompts_dir)
        except PromptAssetError as exc:
            entries[path.stem] = {"error": str(exc)}
            continue
        entries[path.stem] = {
            "version": asset.version,
            "updated": asset.updated,
            "note": asset.note,
            "sha256": hashlib.sha256(asset.body.encode("utf-8")).hexdigest(),
            "body": asset.body,
        }
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dir": str(prompts_dir),
        "prompts": entries,
    }


def diff_snapshots(old: dict, new: dict) -> list[str]:
    """返回人话差异行；完全一致返回空列表。"""
    old_p = old.get("prompts") or {}
    new_p = new.get("prompts") or {}
    lines: list[str] = []

    for name in sorted(set(new_p) - set(old_p)):
        lines.append(f"[新增] {name} v{new_p[name].get('version', '?')}")
    for name in sorted(set(old_p) - set(new_p)):
        lines.append(f"[删除] {name}")
    for name in sorted(set(old_p) & set(new_p)):
        a, b = old_p[name], new_p[name]
        if "error" in a or "error" in b:
            lines.append(f"[异常] {name}: {a.get('error') or b.get('error')}")
            continue
        if a.get("sha256") == b.get("sha256"):
            continue
        lines.append(
            f"[变化] {name} v{a.get('version','?')} → v{b.get('version','?')}"
            f"（{b.get('note','')}）")
        diff = difflib.unified_diff(
            (a.get("body") or "").splitlines(),
            (b.get("body") or "").splitlines(),
            fromfile=f"{name}@旧", tofile=f"{name}@新", lineterm="", n=2)
        lines.extend("  " + line for line in diff)
    return lines


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="提示词快照与变更对比（不跑样本、不花额度）")
    ap.add_argument("--snapshot", action="store_true", help="生成当前提示词快照")
    ap.add_argument("--diff", nargs=2, metavar=("旧", "新"), help="对比两份快照 JSON")
    ap.add_argument("--prompts-dir", type=Path, default=PROMPTS_DIR)
    ap.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--no-write", action="store_true", help="只打屏幕，不落文件")
    args = ap.parse_args(argv)

    if args.snapshot:
        data = snapshot(args.prompts_dir)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        report = args.output_dir / "quality_audit" / f"prompt_snapshot_{stamp}.json"
        if not args.no_write:
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        for name, entry in data["prompts"].items():
            if "error" in entry:
                print(f"  {name}: 解析失败 - {entry['error']}")
            else:
                print(f"  {name:<18} v{entry['version']}  {entry['sha256'][:12]}"
                      f"  {entry['note']}")
        print(f"快照已写入：{report}" if not args.no_write else "（未落盘）")
        return 0

    if args.diff:
        try:
            old = json.loads(Path(args.diff[0]).read_text(encoding="utf-8"))
            new = json.loads(Path(args.diff[1]).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"读取快照失败：{type(exc).__name__}: {exc}")
            return 2
        lines = diff_snapshots(old, new)
        if not lines:
            print("两份快照完全一致（没有提示词变化）")
            return 0
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        report = args.output_dir / "quality_audit" / f"prompt_diff_{stamp}.md"
        text = "\n".join([
            f"# 提示词变更对比 {stamp}",
            f"# 旧：{args.diff[0]}",
            f"# 新：{args.diff[1]}",
            "# 注意：这里只是文本 diff；效果退化与否要靠真实样本跑一遍看结构。",
            "",
            *lines,
            "",
        ])
        print(text)
        if not args.no_write:
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(text, encoding="utf-8")
            print(f"对比报告已写入：{report}")
        return 0

    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
