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
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_selects_xiaomi_paddle_and_rapid_primaries(self):
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
            "paddleocr": {"enabled": True},
        }
        cases = (
            ({"id": "xiaomi-ocr", "model_id": "Xiaomi-OCR-0-Q8_0", "extra": {}}, "xiaomi"),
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
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_retired_mineru_card_migrates_to_paddleocr(self):
        """MinerU 已退役：显式请求 mineru 卡时解析为 paddleocr（中层）。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
            "paddleocr": {"enabled": True},
        }
        cards = {
            "slots": {"ocr": "xiaomi-ocr"},
            "visual_cards": [
                {"id": "xiaomi-ocr", "name": "Xiaomi-OCR-0", "model_id": "Xiaomi-OCR-0-Q8_0", "extra": {}},
                {"id": "paddleocr", "name": "PaddleOCR", "model_id": "PP-OCRv5_mobile", "is_local": True, "extra": {}},
            ],
        }

        router, meta = main._create_ocr_router(config, cards, requested_card_id="mineru")

        self.assertEqual(router.primary_engine_id, "paddleocr")
        self.assertIn("migrated", meta["config_source"])
        self.assertEqual(meta["card"]["id"], "paddleocr")

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_retired_glm_card_migrates_to_xiaomi(self):
        """GLM-OCR 已退役（2026-10-08 额度耗尽）：老 slots 与 --ocr-card 都迁到 xiaomi。

        卡片已从 model_cards.json 删除，若不迁移，老配置会直接报「无效 OCR 模型卡」。
        与 gui.py 的同名迁移必须一致。
        """
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
            "paddleocr": {"enabled": True},
        }
        cards = {
            "slots": {"ocr": "glm-ocr"},   # 老配置还没迁移的槽位
            "visual_cards": [
                {"id": "xiaomi-ocr", "name": "Xiaomi-OCR-0",
                 "model_id": "Xiaomi-OCR-0-Q8_0", "extra": {}},
            ],
        }

        router, meta = main._create_ocr_router(config, cards)
        self.assertEqual(router.primary_engine_id, "xiaomi")
        self.assertIn("migrated", meta["config_source"])
        self.assertIn("xiaomi-ocr", meta["config_source"])
        self.assertEqual(meta["card"]["id"], "xiaomi-ocr")

        router, meta = main._create_ocr_router(config, cards, requested_card_id="glm-ocr")
        self.assertEqual(router.primary_engine_id, "xiaomi")
        self.assertIn("migrated", meta["config_source"])

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_teleocr_card_enters_engine_map(self):
        """build_extra_engines 产物按卡片 id 注册，TeleOCR 才能当主引擎。"""
        fake = StubDocEngine()
        fake.engine_id = "teleocr-parse"
        fake.take_usage = lambda: []
        cards = self.cards({"id": "teleocr-parse", "extra": {
            "api_protocol": "doc_async"}})
        with patch("core.extra_engines.build_extra_engines",
                   return_value={"teleocr-parse": fake}):
            router, _meta = main._create_ocr_router(
                {"teleocr": {"enabled": True}}, cards)
        self.assertIs(router.primary, fake)
        self.assertEqual(router.primary_engine_id, "teleocr-parse")

    @patch("main.PaddleOCREngine")
    @patch("main.RapidOCREngine")
    def test_invalid_explicit_card_is_rejected(self, rapid_engine, paddle_engine):
        with self.assertRaisesRegex(ValueError, "missing-card"):
            main._create_ocr_router(
                {"rapid": {"enabled": True}, "xiaomi": {"enabled": True}, "paddleocr": {"enabled": True}},
                self.cards({"id": "xiaomi-ocr", "extra": {}}),
                requested_card_id="missing-card",
            )
        rapid_engine.assert_not_called()
        paddle_engine.assert_not_called()

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_pure_cli_uses_persisted_slot_and_summary_has_no_secret(self):
        card = {
            "id": "xiaomi-ocr",
            "name": "Xiaomi-OCR-0",
            "model_id": "Xiaomi-OCR-0-Q8_0",
            "api_key": "must-not-appear",
            "extra": {},
        }
        router, meta = main._create_ocr_router(
            {"rapid": {"enabled": True}, "xiaomi": {"enabled": True}, "paddleocr": {"enabled": True}},
            self.cards(card),
        )

        summary = main._format_ocr_config_summary(meta, router, rapid_ok=True, paddle_ok=True)

        self.assertEqual(meta["config_source"], "model_cards.json:slots.ocr")
        self.assertIn("card_id=xiaomi-ocr", summary)
        self.assertIn("card_name=Xiaomi-OCR-0", summary)
        self.assertIn("model_id=Xiaomi-OCR-0-Q8_0", summary)
        self.assertIn("primary=xiaomi", summary)
        self.assertIn("rapid_fallback=ready", summary)
        self.assertNotIn("must-not-appear", summary)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubDocEngine)
    def test_mineru_cloud_card_selects_mineru_primary(self):
        """mineru-ocr 卡（有 key）→ 主引擎 mineru + document_level，且不进 fallback。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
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
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubEngine)
    def test_mineru_cloud_without_key_falls_back_to_paddle(self):
        """mineru-ocr 卡无 key（卡留空且环境变量空）→ 主引擎落 paddle，不报错。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": False},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True},
        }
        card = {"id": "mineru-ocr", "model_id": "vlm", "api_key": "", "extra": {}}
        with patch.dict(os.environ, {"MINERU_API_KEY": ""}, clear=False):
            router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router.primary_engine_id, "paddleocr")
        self.assertFalse(router.document_level)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubEngine)
    def test_mineru_fallback_config_sets_document_fallback(self):
        """mineru.fallback=true + xiaomi 主引擎 + 有 key → router.document_fallback 挂上。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True, "fallback": True},
        }
        card = {"id": "xiaomi-ocr", "model_id": "Xiaomi-OCR-0-Q8_0", "extra": {}}
        with patch.dict(os.environ, {"MINERU_API_KEY": "sk-mineru"}, clear=False):
            router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router.primary_engine_id, "xiaomi")
        self.assertIsNotNone(router.document_fallback, "fallback=true 时应挂上文档级兜底")
        self.assertNotIn("mineru", [eid for eid, _ in router._fallbacks])

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_mineru_as_primary_has_no_document_fallback(self):
        """mineru 为主引擎时 document_fallback 为 None（不自我兜底）。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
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
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubEngine)
    def test_mineru_fallback_defaults_to_true(self):
        """mineru.fallback 缺省为 true：主引擎失败页先 MinerU 补漏（有 key 时）。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True},   # 无 fallback 键 → 默认 true
        }
        card = {"id": "xiaomi-ocr", "model_id": "Xiaomi-OCR-0-Q8_0", "extra": {}}
        with patch.dict(os.environ, {"MINERU_API_KEY": "sk-mineru"}, clear=False):
            router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertIsNotNone(router.document_fallback, "缺省 fallback=true 应挂文档级兜底")

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_fallback_order_config_is_honored(self):
        """fallback_order 配置决定逐页链顺序；主引擎自身不进链。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": False},
            "fallback_order": ["paddleocr", "xiaomi-ocr", "rapid-ocr"],
        }
        cards = {
            "slots": {"ocr": "rapid-ocr"},
            "visual_cards": [
                {"id": "rapid-ocr", "is_local": True, "extra": {}},
                {"id": "xiaomi-ocr", "name": "Xiaomi-OCR-0",
                 "model_id": "Xiaomi-OCR-0-Q8_0", "extra": {}},
            ],
        }
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertEqual(ids, ["paddleocr", "xiaomi"], "自定义顺序：paddle 先于 xiaomi")

        # 缺省 fallback_order → 默认链（主引擎 rapid 不在链内）
        del config["fallback_order"]
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertEqual(ids, ["xiaomi"],
                         "默认顺序：xiaomi → rapid；paddle 已于 2026-12-01 下线")

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_fallback_order_unknown_id_skipped_and_bad_type_falls_back(self):
        """未知 id 静默跳过；fallback_order 非列表时回退默认链。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": False},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": False},
            "fallback_order": ["missing-card", "xiaomi-ocr", "paddleocr", "rapid-ocr"],
        }
        cards = {
            "slots": {"ocr": "rapid-ocr"},
            "visual_cards": [
                {"id": "rapid-ocr", "is_local": True, "extra": {}},
                {"id": "xiaomi-ocr", "name": "Xiaomi-OCR-0",
                 "model_id": "Xiaomi-OCR-0-Q8_0", "extra": {}},
            ],
        }
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertEqual(ids, ["paddleocr"],
                         "未知 id missing-card 被跳过；xiaomi 未启用则不进链")

        config["fallback_order"] = "xiaomi-ocr,paddleocr"
        config["xiaomi"] = {"enabled": True}
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertEqual(ids, ["xiaomi"], "非法 fallback_order 回退默认链（paddle 已下线）")

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_circuit_breaker_config_flows_into_router(self):
        """config ocr.circuit_breaker 参数流入 router；缺省用默认 5/30s。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": False},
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
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_card_precision_dpi_reaches_engine_and_router(self):
        """卡片「OCR 精度」的 render_dpi 注入引擎实例，并被 router 读取。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": False},
            "paddleocr": {"enabled": False},
            "mineru": {"enabled": False},
        }
        card = {"id": "rapid-ocr", "is_local": True, "extra": {"render_dpi": 240}}
        router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(router.primary_engine_id, "rapid")
        self.assertEqual(router.primary.render_dpi, 240)
        self.assertEqual(router.get_recommended_dpi(10), 240)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_invalid_card_precision_dpi_keeps_engine_default(self):
        """非法 render_dpi 不注入，引擎保持内置默认口径（rapid 小书 200）。"""
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": False},
            "paddleocr": {"enabled": False},
            "mineru": {"enabled": False},
        }
        card = {"id": "rapid-ocr", "is_local": True, "extra": {"render_dpi": "high"}}
        router, _meta = main._create_ocr_router(config, self.cards(card))
        self.assertEqual(getattr(router.primary, "render_dpi", 0), 0)
        self.assertEqual(router.get_recommended_dpi(10), 200)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.MinerUCloudEngine", StubDocEngine)
    def test_mineru_primary_falls_back_to_local_chain(self):
        """MinerU 云当主引擎（2026-10-08 起）：不进逐页链，失败页由本地链接住。

        每日免费额度有限，打满后必须能干净地回落到本地小米——这是本项目
        「云端优先、本地兜底」架构的关键契约。
        """
        config = {
            "rapid": {"enabled": True},
            "xiaomi": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True},
        }
        card = {"id": "mineru-ocr", "model_id": "vlm",
                "api_key": "sk-test", "extra": {"model_version": "vlm"}}
        with patch.dict(os.environ, {"MINERU_API_KEY": "sk-mineru"}, clear=False):
            router, _meta = main._create_ocr_router(config, self.cards(card))

        self.assertEqual(router.primary_engine_id, "mineru")
        self.assertTrue(router.document_level)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertNotIn("mineru", ids, "文档级主引擎不能同时进逐页链")
        self.assertIn("xiaomi", ids, "额度打满后要能回落本地 Xiaomi")
        # 主引擎是 MinerU 时不能再把它当文档级兜底（会自我兜底）
        self.assertIsNone(router.document_fallback)


class WarmupScopeTests(unittest.TestCase):
    """PaddleOCR 预热范围：只预热当主引擎的 paddle（10-08 省掉每批 8~82s）。"""

    class _PaddleStub:
        def __init__(self, *a, **k):
            self.available = True
            self.calls = 0

        def ensure_ready(self):
            self.calls += 1
            return None

    class _DocStub(_PaddleStub):
        document_level = True

    class _XStub:
        def __init__(self, *a, **k):
            self.available = True

    def _router(self, primary_id, primary):
        r = main.OCREngineRouter()
        r.primary = primary
        r.primary_engine_id = primary_id
        return r

    def test_fallback_paddle_is_not_preheated(self):
        """paddle 只在兜底链里 → 不预热（它全历史仅 366 页，冷启动却要 8~82s）。"""
        paddle = self._PaddleStub()
        router = self._router("mineru", self._DocStub())
        router._fallbacks = [("paddleocr", paddle)]
        main._warmup_local_engines(router)
        self.assertEqual(paddle.calls, 0, "兜底 paddle 不该被预热")

    def test_primary_paddle_is_preheated(self):
        """paddle 是主引擎 → 照常预热（默认中层口径必须保持）。"""
        paddle = self._PaddleStub()
        router = self._router("paddleocr", paddle)
        router._fallbacks = []
        main._warmup_local_engines(router)
        self.assertEqual(paddle.calls, 1, "主引擎 paddle 仍需预热")

    def test_none_router_is_noop(self):
        main._warmup_local_engines(None)


def test_new_document_cards_route_as_primary(monkeypatch):
    monkeypatch.setenv("PADDLE_AISTUDIO_TOKEN", "paddle-token")
    monkeypatch.setenv("SOMARK_API_KEY", "somark-key")
    config = {
        "rapid": {"enabled": False},
        "paddleocr": {"enabled": False},
        "xiaomi": {"enabled": False},
        "mineru": {"enabled": False},
        "paddleocr_vl": {"enabled": True},
        "somark": {"enabled": True},
    }
    cards = {
        "slots": {"ocr": "paddleocr-vl-1.6"},
        "visual_cards": [
            {"id": "paddleocr-vl-1.6", "model_id": "PaddleOCR-VL-1.6",
             "extra": {}},
            {"id": "somark-ocr", "extra": {}},
        ],
    }
    router, _meta = main._create_ocr_router(config, cards)
    assert router.primary_engine_id == "paddleocr-vl"
    assert router.primary.document_level is True
    assert router.primary.chunk_pages == 25


if __name__ == "__main__":
    unittest.main()
