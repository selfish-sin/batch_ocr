"""健康自检脚本的离线回归（只读、不联网、不碰生产 output）。

锁定四件事：
- 报告脱敏（用户名路径与项目根换占位符）；
- 「已知无作用配置」报警告不报失败（坑点 36 的口径）；
- 明文 Key / 主引擎卡片缺失要报失败（坑点 32 的口径）；
- 单项抛错只标「未能检查」，不影响其余项。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "health_report", ROOT / "scripts" / "health_report.py")
hr = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = hr
assert _spec.loader is not None
_spec.loader.exec_module(hr)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _cards(**kwargs) -> str:
    data = {"text_cards": [], "visual_cards": [], "struct_cards": {"layers": []}}
    data.update(kwargs)
    return json.dumps(data, ensure_ascii=False)


class SanitizeTests(unittest.TestCase):
    def test_user_path_and_root_are_replaced(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctx = hr.Ctx(root=root, output_dir=root / "output", env={})
            # 用字符串拼出被测文本，避免把本机真实路径写进测试
            user_path = "C:" + "\\Users\\alice\\books\\a.pdf"
            out = hr.sanitize(f"{user_path} | {root}", ctx)
        self.assertIn("<USERPROFILE>", out)
        self.assertIn("<PROJECT>", out)
        self.assertNotIn("alice", out)

    def test_empty_text_is_safe(self):
        ctx = hr.Ctx(root=Path("."), output_dir=Path("."), env={})
        self.assertEqual(hr.sanitize("", ctx), "")

    def test_no_key_value_is_ever_read_back(self):
        """Key 只判有无：渲染出来的文本里不能出现 env 的值。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root / "model_cards.json", _cards(struct_cards={"layers": [
                {"name": "L1", "base_url": "https://x/v1", "model": "m"}]}))
            ctx = hr.Ctx(root=root, output_dir=root / "out",
                         env={"STRUCT_LLM_API_KEY": "sk-top-secret"})
            items = hr.check_keys(ctx)
            rendered = hr.render_markdown(items, ctx)
        self.assertNotIn("sk-top-secret", rendered)


class ConfigAuditTests(unittest.TestCase):
    def _ctx(self, td: str, config_text: str, cards: str | None = None) -> hr.Ctx:
        root = Path(td)
        _write(root / "config.yaml", config_text)
        _write(root / "model_cards.json", cards if cards is not None else _cards())
        return hr.Ctx(root=root, output_dir=root / "output", env={})

    def test_known_noop_keys_warn_but_do_not_fail(self):
        cfg = (
            "ocr:\n"
            "  circuit_breaker:\n"
            "    failure_threshold: 5\n"
            "  document_fallback_wait_seconds: 120\n"
            "  engines:\n"
            "    mineru:\n"
            "      fallback: true\n"
        )
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_config(self._ctx(td, cfg))
        by_name = {i.name: i for i in items}
        # 2026-11-25 兜底链 v3 之后只剩这一条仍是「有条件生效」：
        # circuit_breaker 对逐页主引擎已生效、mineru.fallback 已决定是否进兜底链，
        # 两者都不再是死键，不该继续报「已知无作用」。
        self.assertEqual(
            by_name["已知无作用配置 ocr.document_fallback_wait_seconds"].status, hr.WARN)
        self.assertNotIn("已知无作用配置 ocr.circuit_breaker", by_name)
        self.assertNotIn("已知无作用配置 ocr.engines.mineru.fallback", by_name)
        self.assertFalse([i for i in items if i.status == hr.FAIL],
                         "已知无作用是设计取舍，不是故障")

    def test_missing_primary_card_is_fail(self):
        cfg = "slots:\n  ocr: mineru-ocr\n"
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_config(self._ctx(td, cfg))
        self.assertTrue(any(i.status == hr.FAIL and i.name == "主引擎卡片"
                            for i in items))

    def test_disabled_primary_card_is_fail(self):
        cfg = "slots:\n  ocr: mineru-ocr\n"
        cards = _cards(text_cards=[{"id": "mineru-ocr", "enabled": False}])
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_config(self._ctx(td, cfg, cards))
        self.assertTrue(any(i.status == hr.FAIL and "禁用" in i.detail for i in items))

    def test_retired_engine_residue_warns(self):
        cfg = "ocr:\n  engines:\n    fallback_order: [\"glm\", \"xiaomi-ocr\"]\n"
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_config(self._ctx(td, cfg))
        self.assertTrue(any("退役引擎" in i.name for i in items))

    def test_broken_yaml_is_fail_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_config(self._ctx(td, "ocr: [unclosed\n"))
        self.assertEqual([i.status for i in items], [hr.FAIL])


class KeyAuditTests(unittest.TestCase):
    def test_plaintext_key_is_fail(self):
        cards = _cards(struct_cards={"layers": [
            {"name": "L1", "base_url": "https://x/v1", "model": "m",
             "api_key": "sk-plain"}]})
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root / "model_cards.json", cards)
            items = hr.check_keys(hr.Ctx(root=root, output_dir=root / "out", env={}))
        self.assertTrue(any(i.status == hr.FAIL and "明文" in i.name for i in items))
        self.assertFalse(any("sk-plain" in (i.detail + i.fix) for i in items),
                         "报告里不能回显 Key 值")

    def test_all_layers_missing_key_is_fail(self):
        cards = _cards(struct_cards={"layers": [
            {"name": "L1", "base_url": "https://x/v1", "model": "m"}]})
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root / "model_cards.json", cards)
            items = hr.check_keys(hr.Ctx(root=root, output_dir=root / "out", env={}))
        self.assertTrue(any(i.status == hr.FAIL and i.name == "结构恢复可用层"
                            for i in items))

    def test_env_backed_key_is_ok(self):
        cards = _cards(struct_cards={"layers": [
            {"name": "L1", "base_url": "https://x/v1", "model": "m",
             "api_key_env": "MY_KEY"}]})
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root / "model_cards.json", cards)
            items = hr.check_keys(hr.Ctx(root=root, output_dir=root / "out",
                                         env={"MY_KEY": "sk-x"}))
        self.assertTrue(any(i.status == hr.OK and "L1" in i.name for i in items))
        self.assertFalse([i for i in items if i.status == hr.FAIL])


class AssetTests(unittest.TestCase):
    def test_missing_assets_is_fail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "vendor").mkdir()
            items = hr.check_assets(hr.Ctx(root=root, output_dir=root / "output", env={}))
        self.assertTrue(any(i.status == hr.FAIL and "Xiaomi" in i.name for i in items))

    def test_complete_assets_is_ok(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for rel in ("vendor/llamacpp/llama-server.exe",
                        "vendor/llamacpp/ggml-cuda.dll",
                        "vendor/models/xiaomi-ocr-0/xiaomiocr0-Q8_0.gguf",
                        "vendor/models/xiaomi-ocr-0/mmproj-xiaomiocr0-f16.gguf",
                        "output/assets/fonts/LXGWWenKai-Regular.ttf",
                        "tools/epubcheck/epubcheck-5.3.0/epubcheck.jar"):
                _write(root / rel, "x")
            items = hr.check_assets(hr.Ctx(root=root, output_dir=root / "output", env={}))
        by_name = {i.name: i for i in items}
        self.assertEqual(by_name["Xiaomi-OCR-0 资产"].status, hr.OK)
        # java 是否在 PATH 取决于机器，这个用例只锁「jar 在就不该判失败」
        self.assertNotEqual(by_name["epubcheck"].status, hr.FAIL)

    def test_missing_epubcheck_is_fail(self):
        """坑点：jar 缺失时 validate_epub 会安静返回通过——静默降质必须报出来。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "vendor").mkdir()
            items = hr.check_assets(hr.Ctx(root=root, output_dir=root / "output", env={}))
        self.assertTrue(any(i.status == hr.FAIL and i.name == "epubcheck"
                            for i in items))


class DataTests(unittest.TestCase):
    def test_stale_processing_is_warned(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "output"
            out.mkdir()
            db = out / "batch_ocr.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, status TEXT)")
            conn.executemany("INSERT INTO files (status) VALUES (?)",
                             [("done",), ("processing",), ("pending",)])
            conn.commit()
            conn.close()
            items = hr.check_data(hr.Ctx(root=root, output_dir=out, env={}))
        names = {i.name: i for i in items}
        self.assertEqual(names["陈旧 processing 记录"].status, hr.WARN)
        self.assertEqual(names["待处理 pending 记录"].status, hr.WARN)

    def test_missing_output_dir_warns(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            items = hr.check_data(hr.Ctx(root=root, output_dir=root / "nope", env={}))
        self.assertEqual(items[0].status, hr.WARN)


class RenderTests(unittest.TestCase):
    def test_report_has_summary_and_fix_lines(self):
        ctx = hr.Ctx(root=Path("."), output_dir=Path("."), env={})
        items = [
            hr.Item(group="A", name="x", status=hr.OK, detail="正常"),
            hr.Item(group="A", name="y", status=hr.FAIL, detail="坏了", fix="这样修"),
        ]
        text = hr.render_markdown(items, ctx)
        self.assertIn("# batch_ocr 健康自检报告", text)
        self.assertIn("| 检查项 | 结论 | 说明 |", text)
        self.assertIn("### A", text)
        self.assertIn("修复：这样修", text)
        self.assertIn("未修改任何业务数据", text)


if __name__ == "__main__":
    unittest.main()
