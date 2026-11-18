"""提示词资产化的离线回归。

锁三件事：
- 加载器对「缺文件 / 缺版本头 / 空正文」必须显式失败，不返回空串；
- $ 模板渲染不会被提示词里的 JSON 花括号干扰；
- 生产模块用的是文件里的正文（代码里不存在第二份副本，防止漂移）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.prompts import (  # noqa: E402
    PromptAssetError, clear_cache, get, list_assets, load, render)

_spec = importlib.util.spec_from_file_location(
    "prompt_eval", ROOT / "scripts" / "prompt_eval.py")
pe = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pe
assert _spec.loader is not None
_spec.loader.exec_module(pe)

_HEAD = "<!-- version: 3 | 2026-11-18 | 测试用 -->\n"


def _asset(td: str, name: str, body: str, header: str = _HEAD) -> Path:
    base = Path(td)
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{name}.md").write_text(header + body, encoding="utf-8")
    return base


class LoaderTests(unittest.TestCase):
    def test_real_assets_load(self):
        clear_cache()
        for name in ("xiaomi_ocr", "structure_system"):
            asset = load(name)
            self.assertGreaterEqual(asset.version, 1)
            self.assertTrue(asset.body.strip())
            self.assertIn("2026-", asset.header)

    def test_missing_file_raises(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(PromptAssetError):
                load("nope", base_dir=td)

    def test_missing_header_raises(self):
        with tempfile.TemporaryDirectory() as td:
            base = _asset(td, "x", "正文内容", header="")
            with self.assertRaises(PromptAssetError) as ctx:
                load("x", base_dir=base)
        self.assertIn("版本头", str(ctx.exception))

    def test_empty_body_raises(self):
        with tempfile.TemporaryDirectory() as td:
            base = _asset(td, "x", "\n\n")
            with self.assertRaises(PromptAssetError) as ctx:
                load("x", base_dir=base)
        self.assertIn("正文", str(ctx.exception))

    def test_render_keeps_json_braces(self):
        """提示词里全是 {"outline": ...} 示例，用 $ 模板才不会被当成占位符。"""
        body = '书名：$book_title\n材料：\n$material\n输出：\n{"a": 1}\n'
        with tempfile.TemporaryDirectory() as td:
            base = _asset(td, "t", body)
            out = render("t", base_dir=base, book_title="某书", material="正文")
        self.assertIn("书名：某书", out)
        self.assertIn('{"a": 1}', out)

    def test_render_missing_variable_raises(self):
        with tempfile.TemporaryDirectory() as td:
            base = _asset(td, "t", "书名：$book_title")
            with self.assertRaises(PromptAssetError):
                render("t", base_dir=base)


class ProductionWiringTests(unittest.TestCase):
    def test_xiaomi_engine_uses_file_body(self):
        clear_cache()
        from core import xiaomi_ocr_adapter as xa
        self.assertEqual(xa.DOC_PARSE_PROMPT, get("xiaomi_ocr"))

    def test_structure_uses_file_body(self):
        clear_cache()
        from core.generation import llm_structure as ls
        self.assertEqual(ls.SYSTEM_PROMPT, get("structure_system"))

    def test_structure_prompt_has_core_rules(self):
        """删规则会让评估失去意义——把关键约束锁成断言，改之前先想清楚。"""
        body = get("structure_system")
        for keyword in ("绝不臆造", "level", "outline", "JSON"):
            self.assertIn(keyword, body)


class SnapshotDiffTests(unittest.TestCase):
    def test_snapshot_lists_real_prompts(self):
        data = pe.snapshot()
        self.assertIn("xiaomi_ocr", data["prompts"])
        self.assertIn("structure_system", data["prompts"])
        self.assertEqual(len(data["prompts"]["xiaomi_ocr"]["sha256"]), 64)

    def test_identical_snapshots_have_no_diff(self):
        with tempfile.TemporaryDirectory() as td:
            pe.snapshot(Path(td))
            first = pe.snapshot(Path(td))
        self.assertEqual(pe.diff_snapshots(first, first), [])

    def test_body_change_is_reported_with_diff(self):
        old = {"prompts": {"p": {"version": 1, "note": "旧", "sha256": "a",
                                 "body": "第一行\n第二行"}}}
        new = {"prompts": {"p": {"version": 2, "note": "新", "sha256": "b",
                                 "body": "第一行\n改过的第二行"}}}
        lines = pe.diff_snapshots(old, new)
        joined = "\n".join(lines)
        self.assertIn("[变化] p v1 → v2", joined)
        self.assertIn("改过的第二行", joined)

    def test_added_and_removed_are_reported(self):
        old = {"prompts": {"old": {"version": 1, "sha256": "a", "body": "x"}}}
        new = {"prompts": {"new": {"version": 1, "sha256": "b", "body": "y"}}}
        joined = "\n".join(pe.diff_snapshots(old, new))
        self.assertIn("[新增] new", joined)
        self.assertIn("[删除] old", joined)


if __name__ == "__main__":
    unittest.main()
