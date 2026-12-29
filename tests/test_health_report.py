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

    def test_wait_seconds_is_no_longer_reported_as_noop(self):
        """2026-12-09：document_fallback_wait_seconds 真实生效，不再报已知无作用。"""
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
        self.assertNotIn("已知无作用配置 ocr.document_fallback_wait_seconds", by_name)
        self.assertNotIn("已知无作用配置 ocr.circuit_breaker", by_name)
        self.assertNotIn("已知无作用配置 ocr.engines.mineru.fallback", by_name)
        self.assertFalse([i for i in items if i.status == hr.FAIL],
                         "链策略键都真实生效，不该报故障")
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

    def test_paddle_vl_card_is_not_reported_retired(self):
        """「paddleocr-vl-1.8」含「paddleocr」，子串匹配会把它误报成退役卡。"""
        cfg = "slots:\n  ocr: paddleocr-vl-1.8\n"
        cards = _cards(visual_cards=[{"id": "paddleocr-vl-1.8", "name": "PaddleOCR-VL"}])
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_config(self._ctx(td, cfg, cards))
        self.assertFalse([i for i in items if "退役引擎" in i.name],
                         "飞桨 VL 是 2026-12-01 上线的现行引擎，不能报退役")

    def test_glm_card_is_reported_retired(self):
        cards = _cards(visual_cards=[{"id": "glm-ocr", "name": "GLM"}])
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_config(self._ctx(td, "slots: {}\n", cards))
        self.assertTrue(any("退役引擎 glm-ocr" in i.name for i in items))


class KeyAuditTests(unittest.TestCase):
    def test_pool_cards_map_to_pool_then_single_env(self):
        """体检能识别 MinerU/TeleOCR 的池变量（池优先、单 Key 兜底）。"""
        for cid in ("mineru-ocr", "teleocr-parse"):
            names = hr._CARD_KEY_ENVS[cid]
            self.assertEqual(names[1], names[0].replace("_KEYS", "_KEY"))
            card = {"id": cid}
            self.assertEqual(hr._card_key_env_names(card), list(names))

    def test_pool_config_recognized_for_card_declaring_single_env(self):
        """真实 teleocr 卡的 extra.api_key_env 指单把；只配池也不能误报缺 Key。"""
        card = {"id": "teleocr-parse", "name": "TeleOCR-Parse", "api_key": "",
                "extra": {"api_key_env": "TELEOCR_API_KEY", "api_protocol": "doc_async"}}
        self.assertEqual(hr._card_key_env_names(card),
                         ["TELEOCR_API_KEYS", "TELEOCR_API_KEY"])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root / "model_cards.json", _cards(visual_cards=[card]))
            items = hr.check_card_protocols(hr.Ctx(root=root, output_dir=root / "out",
                                                   env={"TELEOCR_API_KEYS": "k1,k2"}))
        protocol_items = [i for i in items if i.name.startswith("卡片协议")]
        self.assertEqual(len(protocol_items), 1)
        self.assertEqual(protocol_items[0].status, hr.OK)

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
                        "vendor/models/xiaomi-ocr-0/mmproj-xiaomiocr0-f16.gguf"):
                _write(root / rel, "x")
            items = hr.check_assets(hr.Ctx(root=root, output_dir=root / "output", env={}))
        by_name = {i.name: i for i in items}
        self.assertEqual(by_name["Xiaomi-OCR-0 资产"].status, hr.OK)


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


class CardProtocolAuditTests(unittest.TestCase):
    """卡片协议自洽（2026-12-08：连接测试 405 / 判分协议错配的回归）。"""

    def _ctx(self, td: str, cards: str, env: dict | None = None) -> hr.Ctx:
        root = Path(td)
        _write(root / "model_cards.json", cards)
        return hr.Ctx(root=root, output_dir=root / "output", env=env or {})

    def test_unknown_protocol_is_fail(self):
        cards = _cards(visual_cards=[{"id": "brand-new", "name": "新卡"}])
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_card_protocols(self._ctx(td, cards))
        self.assertTrue(any(i.status == hr.FAIL and "判不出接口协议" in i.detail
                            for i in items))

    def test_paddle_card_without_key_is_fail(self):
        cards = _cards(visual_cards=[{
            "id": "paddleocr-vl-1.8", "name": "PaddleOCR-VL",
            "base_url": "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs",
            "api_key_env": "PADDLE_AISTUDIO_TOKEN",
        }])
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_card_protocols(self._ctx(td, cards))
        paddle = next(i for i in items if "PaddleOCR-VL" in i.name)
        self.assertEqual(paddle.status, hr.FAIL)
        self.assertIn("PADDLE_AISTUDIO_TOKEN", paddle.fix)

    def test_paddle_card_with_key_is_ok(self):
        cards = _cards(visual_cards=[{
            "id": "paddleocr-vl-1.8", "name": "PaddleOCR-VL",
            "base_url": "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs",
            "api_key_env": "PADDLE_AISTUDIO_TOKEN",
        }])
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_card_protocols(
                self._ctx(td, cards, {"PADDLE_AISTUDIO_TOKEN": "t"}))
        paddle = next(i for i in items if "PaddleOCR-VL" in i.name)
        self.assertEqual(paddle.status, hr.OK)
        self.assertIn("doc_async", paddle.detail)

    def test_orchestrator_needs_no_key(self):
        cards = _cards(visual_cards=[{"id": "auto-ocr", "name": "自动分发"}])
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_card_protocols(self._ctx(td, cards))
        self.assertEqual(items[0].status, hr.OK)
        self.assertIn("orchestrator", items[0].detail)

    def test_card_without_adapter_is_fail(self):
        cards = _cards(visual_cards=[{
            "id": "custom_9", "name": "自建卡",
            "base_url": "https://somark.cn/api/v1",
            "extra": {"api_protocol": "doc_async"},
        }])
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_card_protocols(self._ctx(td, cards))
        self.assertTrue(any(i.status == hr.FAIL and "没有引擎适配器" in i.detail
                            for i in items))

    def test_judge_mode_mismatch_warns(self):
        cards = _cards(
            visual_cards=[{"id": "auto-ocr", "name": "自动分发"}],
            judge_cards=[{
                "id": "jev-judge", "type": "judge", "name": "判分卡",
                "model_id": "Hy4-flash", "api_key_env": "STRUCT_LLM_KEY_AMD",
                "extra": {"mode": "jev"},
            }],
            struct_cards={"layers": [
                {"name": "AMD", "model": "Hy4-flash", "api_key_env": "STRUCT_LLM_KEY_AMD"}]},
        )
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_card_protocols(
                self._ctx(td, cards, {"STRUCT_LLM_KEY_AMD": "k"}))
        judge = next(i for i in items if "判分卡" in i.name)
        self.assertEqual(judge.status, hr.WARN)
        self.assertIn("generic", judge.fix)

    def test_judge_referencing_deleted_layer_is_fail(self):
        """复刻 step-5 事故：卡片指向已删除的阶跃层。"""
        cards = _cards(
            visual_cards=[{"id": "auto-ocr", "name": "自动分发"}],
            judge_cards=[{
                "id": "page-review", "type": "page_review", "name": "整页复核",
                "model_id": "step-5", "api_key_env": "STRUCT_LLM_KEY_STEP",
                "base_url": "https://api.stepfun.com/v1",
            }],
            struct_cards={"layers": [
                {"name": "AMD", "model": "Hy4-flash", "api_key_env": "STRUCT_LLM_KEY_AMD"}]},
        )
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_card_protocols(
                self._ctx(td, cards, {"STRUCT_LLM_KEY_STEP": "k"}))
        review = next(i for i in items if "整页复核" in i.name)
        self.assertEqual(review.status, hr.FAIL)
        self.assertIn("已删除", review.detail)


class ChainConsistencyTests(unittest.TestCase):
    def _ctx(self, td: str, config_text: str) -> hr.Ctx:
        root = Path(td)
        _write(root / "config.yaml", config_text)
        _write(root / "model_cards.json", _cards())
        return hr.Ctx(root=root, output_dir=root / "output", env={})

    def test_inert_dispatch_entries_are_reported(self):
        cfg = (
            "ocr:\n"
            "  engines:\n"
            "    fallback_order: [\"somark-ocr\", \"xiaomi-ocr\", \"rapid-ocr\"]\n"
            "    auto_dispatch:\n"
            "      lane_order: [\"mineru-ocr\", \"xf-ocr\", \"siliconflow-ocr\"]\n"
            "      max_lanes: 2\n"
        )
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_chain_consistency(self._ctx(td, cfg))
        names = {i.name: i for i in items}
        self.assertIn("链上无效项 xf-ocr", names)
        self.assertEqual(names["链上无效项 xf-ocr"].status, hr.WARN)
        self.assertIn("链上无效项 siliconflow-ocr", names)

    def test_ok_chain_reports_summary(self):
        cfg = (
            "ocr:\n"
            "  engines:\n"
            "    fallback_order: [\"somark-ocr\", \"xiaomi-ocr\", \"rapid-ocr\"]\n"
            "    auto_dispatch:\n"
            "      lane_order: [\"mineru-ocr\"]\n"
            "      max_lanes: 1\n"
        )
        with tempfile.TemporaryDirectory() as td:
            items = hr.check_chain_consistency(self._ctx(td, cfg))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].status, hr.OK)
        self.assertIn("链路自洽", items[0].name)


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