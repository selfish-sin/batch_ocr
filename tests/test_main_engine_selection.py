import os
import unittest
from unittest.mock import patch

import main


class StubEngine:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.available = True
        self.init_error = None


class StubDocEngine(StubEngine):
    document_level = True
    requires_single_worker = True


class MainEngineSelectionTests(unittest.TestCase):
    def cards(self, card):
        return {"slots": {"ocr": card["id"]}, "visual_cards": [card]}

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_selects_glm_paddle_and_rapid_primaries(self):
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
        }
        cases = (
            ({"id": "glm-ocr", "model_id": "glm-ocr", "extra": {}}, "glm"),
            ({"id": "paddleocr", "model_id": "PP-OCRv5_mobile", "is_local": True, "extra": {}}, "paddleocr"),
            ({"id": "rapid-ocr", "is_local": True, "extra": {}}, "rapid"),
        )
        for card, expected in cases:
            with self.subTest(expected=expected):
                router, _meta = main._create_ocr_router(config, self.cards(card))
                self.assertEqual(router.primary_engine_id, expected)
                if expected == "rapid":
                    self.assertIs(router.primary, router.rapid)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_retired_mineru_card_migrates_to_paddleocr(self):
        """MinerU 已退役：显式请求 mineru 卡时解析为 paddleocr（中层）。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
        }
        cards = {
            "slots": {"ocr": "glm-ocr"},
            "visual_cards": [
                {"id": "glm-ocr", "name": "GLM-OCR", "model_id": "glm-ocr", "extra": {}},
                {"id": "paddleocr", "name": "PaddleOCR", "model_id": "PP-OCRv5_mobile", "is_local": True, "extra": {}},
            ],
        }

        router, meta = main._create_ocr_router(config, cards, requested_card_id="mineru")

        self.assertEqual(router.primary_engine_id, "paddleocr")
        self.assertIn("migrated", meta["config_source"])
        self.assertEqual(meta["card"]["id"], "paddleocr")

    @patch("main.PaddleOCREngine")
    @patch("main.RapidOCREngine")
    def test_invalid_explicit_card_is_rejected(self, rapid_engine, paddle_engine):
        with self.assertRaisesRegex(ValueError, "missing-card"):
            main._create_ocr_router(
                {"rapid": {"enabled": True}, "glm": {"enabled": True}, "paddleocr": {"enabled": True}},
                self.cards({"id": "glm-ocr", "extra": {}}),
                requested_card_id="missing-card",
            )
        rapid_engine.assert_not_called()
        paddle_engine.assert_not_called()

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_pure_cli_uses_persisted_slot_and_summary_has_no_secret(self):
        card = {
            "id": "glm-ocr",
            "name": "GLM-OCR",
            "model_id": "glm-ocr",
            "api_key": "must-not-appear",
            "extra": {},
        }
        router, meta = main._create_ocr_router(
            {"rapid": {"enabled": True}, "glm": {"enabled": True}, "paddleocr": {"enabled": True}},
            self.cards(card),
        )

        summary = main._format_ocr_config_summary(meta, router, rapid_ok=True, paddle_ok=True)

        self.assertEqual(meta["config_source"], "model_cards.json:slots.ocr")
        self.assertIn("card_id=glm-ocr", summary)
        self.assertIn("card_name=GLM-OCR", summary)
        self.assertIn("model_id=glm-ocr", summary)
        self.assertIn("primary=glm", summary)
        self.assertIn("rapid_fallback=ready", summary)
        self.assertNotIn("must-not-appear", summary)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubDocEngine)
    def test_mineru_cloud_card_selects_mineru_primary(self):
        """mineru-ocr 卡（有 key）→ 主引擎 mineru + document_level，且不进 fallback。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True},
        }
        card = {"id": "mineru-ocr", "model_id": "vlm",
                "api_key": "sk-test", "extra": {"model_version": "vlm", "chunk_pages": 190}}
        router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router.primary_engine_id, "mineru")
        self.assertTrue(router.document_level)
        self.assertTrue(router.requires_single_worker)
        self.assertNotIn("mineru", [eid for eid, _ in router._fallbacks])

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubEngine)
    def test_mineru_cloud_without_key_falls_back_to_paddle(self):
        """mineru-ocr 卡无 key（卡留空且环境变量空）→ 主引擎落 paddle，不报错。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": False},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True},
        }
        card = {"id": "mineru-ocr", "model_id": "vlm", "api_key": "", "extra": {}}
        with patch.dict(os.environ, {"MINERU_API_KEY": ""}, clear=False):
            router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router.primary_engine_id, "paddleocr")
        self.assertFalse(router.document_level)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubEngine)
    def test_mineru_fallback_config_sets_document_fallback(self):
        """mineru.fallback=true + glm 主引擎 + 有 key → router.document_fallback 挂上。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True, "fallback": True},
        }
        card = {"id": "glm-ocr", "model_id": "glm-ocr", "api_key": "sk-glm", "extra": {}}
        with patch.dict(os.environ, {"MINERU_API_KEY": "sk-mineru"}, clear=False):
            router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router.primary_engine_id, "glm")
        self.assertIsNotNone(router.document_fallback, "fallback=true 时应挂上文档级兜底")
        self.assertNotIn("mineru", [eid for eid, _ in router._fallbacks])

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_mineru_as_primary_has_no_document_fallback(self):
        """mineru 为主引擎时 document_fallback 为 None（不自我兜底）。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True, "fallback": True},
        }
        card = {"id": "mineru-ocr", "model_id": "vlm",
                "api_key": "sk-mineru", "extra": {}}
        with patch.dict(os.environ, {"MINERU_API_KEY": "sk-mineru"}, clear=False):
            router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router.primary_engine_id, "mineru")
        self.assertIsNone(router.document_fallback)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubEngine)
    def test_mineru_fallback_defaults_to_true(self):
        """mineru.fallback 缺省为 true：主引擎失败页先 MinerU 补漏（有 key 时）。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True},   # 无 fallback 键 → 默认 true
        }
        card = {"id": "glm-ocr", "model_id": "glm-ocr", "api_key": "sk-glm", "extra": {}}
        with patch.dict(os.environ, {"MINERU_API_KEY": "sk-mineru"}, clear=False):
            router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertIsNotNone(router.document_fallback, "缺省 fallback=true 应挂文档级兜底")

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    def test_fallback_order_config_is_honored(self):
        """fallback_order 配置决定逐页链顺序；主引擎自身不进链。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": False},
            "fallback_order": ["paddleocr", "glm-ocr", "rapid-ocr"],
        }
        cards = {
            "slots": {"ocr": "rapid-ocr"},
            "visual_cards": [
                {"id": "rapid-ocr", "is_local": True, "extra": {}},
                {"id": "glm-ocr", "name": "GLM-OCR", "model_id": "glm-ocr",
                 "api_key": "sk-glm", "extra": {}},
            ],
        }
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertEqual(ids, ["paddleocr", "glm"], "自定义顺序：paddle 先于 glm")

        # 缺省 fallback_order → 默认链（主引擎 rapid 不在链内）
        del config["fallback_order"]
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertEqual(ids, ["glm", "xiaomi", "paddleocr"],
                         "默认顺序：glm → xiaomi → paddle（09-30 接入 Xiaomi-OCR-0）")

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    def test_fallback_order_unknown_id_skipped_and_bad_type_falls_back(self):
        """未知 id 静默跳过；fallback_order 非列表时回退默认链。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": False},
            "fallback_order": ["missing-card", "glm-ocr", "paddleocr", "rapid-ocr"],
        }
        cards = {
            "slots": {"ocr": "rapid-ocr"},
            "visual_cards": [
                {"id": "rapid-ocr", "is_local": True, "extra": {}},
                {"id": "glm-ocr", "name": "GLM-OCR", "model_id": "glm-ocr",
                 "api_key": "sk-glm", "extra": {}},
            ],
        }
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertEqual(ids, ["glm", "paddleocr"],
                         "未知 id missing-card 被跳过；显式链序不含 xiaomi-ocr 则不进链")

        config["fallback_order"] = "glm-ocr,paddleocr"
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertEqual(ids, ["glm", "xiaomi", "paddleocr"], "非法 fallback_order 回退默认链")

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_circuit_breaker_config_flows_into_router(self):
        """config ocr.circuit_breaker 参数流入 router；缺省用默认 5/30s。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": False},
            "paddleocr": {"enabled": False},
            "mineru": {"enabled": False},
        }
        card = {"id": "rapid-ocr", "is_local": True, "extra": {}}
        router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router._cb_threshold, 5)
        self.assertEqual(router._cb_cooldown_sec, 30.0)

        router, _meta = main._create_ocr_router(
            config, self.cards(card),
            circuit_breaker_cfg={"failure_threshold": 2, "cooldown_seconds": 7.5,
                                 "max_cooldown_seconds": 40},
            document_fallback_wait_seconds=90,
        )
        self.assertEqual(router._cb_threshold, 2)
        self.assertEqual(router._cb_cooldown_sec, 7.5)
        self.assertEqual(router._cb_cooldown_cap, 40)
        self.assertEqual(router.document_fallback_wait_seconds, 90)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_card_precision_dpi_reaches_engine_and_router(self):
        """卡片「OCR 精度」的 render_dpi 注入引擎实例，并被 router 读取。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": False},
            "paddleocr": {"enabled": False},
            "mineru": {"enabled": False},
        }
        card = {"id": "rapid-ocr", "is_local": True, "extra": {"render_dpi": 240}}
        router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router.primary_engine_id, "rapid")
        self.assertEqual(router.primary.render_dpi, 240)
        self.assertEqual(router.get_recommended_dpi(10), 240)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_invalid_card_precision_dpi_keeps_engine_default(self):
        """非法 render_dpi 不注入，引擎保持内置默认口径（rapid 小书 200）。"""
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": False},
            "paddleocr": {"enabled": False},
            "mineru": {"enabled": False},
        }
        card = {"id": "rapid-ocr", "is_local": True, "extra": {"render_dpi": "high"}}
        router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(getattr(router.primary, "render_dpi", 0), 0)
        self.assertEqual(router.get_recommended_dpi(10), 200)



if __name__ == "__main__":
    unittest.main()
