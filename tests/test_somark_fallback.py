"""SoMark 作为 Xiaomi 前置云端替代的链路回归（2026-12-01 用户要求）。

约束：SoMark 既进默认自动分发池，也进 fallback_order 作 Xiaomi 前置替代；
文档级引擎不能进 router 的逐页链，所以 router 必须暂缓 xiaomi/rapid，
由 main 先整批救援失败页。
"""

from pathlib import Path
from unittest.mock import patch

import yaml

import main
from core.ocr_router import OCREngineRouter


class _FailingPrimary:
    engine_id = "primary"
    available = True
    per_page_supported = True
    document_level = False

    def ocr_image(self, image):
        return {"text": "", "error": "boom", "error_type": "server_error"}


class _PageFallback:
    def __init__(self, engine_id):
        self.engine_id = engine_id
        self.available = True
        self.calls = 0

    def ocr_image(self, image):
        self.calls += 1
        return {"text": "ok", "engine": self.engine_id}


class _DocFallback:
    engine_id = "somark"
    available = True
    document_level = True

    def ocr_document(self, filepath, page_nums, assets_dir=None):
        raise AssertionError("router 不应直接调用文档级前置替代")


def test_default_and_config_put_somark_before_xiaomi():
    assert main._DEFAULT_FALLBACK_ORDER[:2] == ["somark-ocr", "xiaomi-ocr"]
    cfg = yaml.safe_load(
        (Path(__file__).parents[1] / "config.yaml").read_text(encoding="utf-8"))
    order = cfg["ocr"]["engines"]["fallback_order"]
    assert order == ["somark-ocr", "xiaomi-ocr", "rapid-ocr"]


def test_router_defers_local_fallback_when_early_doc_chain_exists():
    xiaomi = _PageFallback("xiaomi")
    rapid = _PageFallback("rapid")
    router = OCREngineRouter(
        rapid_engine=rapid,
        primary_engine=_FailingPrimary(),
        primary_engine_id="primary",
        fallback_engines=[("xiaomi", xiaomi)],
        early_document_fallback=[_DocFallback()],
    )

    result = router.ocr_image(object())

    assert xiaomi.calls == 0, "SoMark 前置时应暂缓 Xiaomi"
    assert rapid.calls == 0
    assert result["error_type"] == "document_fallback_needed"
    assert result["early_document_fallback_needed"] is True
    assert result["local_chain_failed"] is False, "本地链还没跑，后续救援不能跳过"


def test_rescue_accepts_explicit_early_chain():
    doc = _DocFallback()
    ocr = OCREngineRouter(primary_engine=_FailingPrimary(), primary_engine_id="primary")

    with patch.object(main, "_document_ocr_pages", return_value=[1, 3]) as call:
        remaining, used_engine = main._rescue_with_document_fallback(
            object(), ocr, 1, "book.pdf", [1, 2, 3], {}, 150, 3, "book", "primary",
            chain=[doc], phase="小米前云端替代",
        )

    assert remaining == [2]
    assert used_engine == "somark"
    assert call.call_args.args[1] is doc


def test_create_router_wires_somark_before_local_chain():
    rapid = _PageFallback("rapid")
    xiaomi = _PageFallback("xiaomi")
    doc = _DocFallback()
    config = {
        "rapid": {"enabled": True},
        "xiaomi": {"enabled": True},
        "somark": {"enabled": True},
        "fallback_order": ["somark-ocr", "xiaomi-ocr", "rapid-ocr"],
    }
    cards = {
        "slots": {"ocr": "rapid-ocr"},
        "visual_cards": [
            {"id": "rapid-ocr", "extra": {}},
            {"id": "xiaomi-ocr", "extra": {}},
            {"id": "somark-ocr", "extra": {}},
        ],
    }

    with patch.object(main, "RapidOCREngine", return_value=rapid), \
            patch.object(main, "XiaomiOCREngine", return_value=xiaomi), \
            patch("core.extra_engines.build_extra_engines", return_value={"somark": doc}):
        router, _meta = main._create_ocr_router(
            config, cards, requested_card_id="rapid-ocr")

    assert router.early_document_fallbacks == [doc]
    assert [eid for eid, _ in router._fallbacks] == ["xiaomi"]


def test_auto_dispatcher_reads_lane_order_from_gui():
    """GUI 保存的 lane_order 必须同时驱动 AutoDispatchEngine。"""
    rapid = _PageFallback("rapid")
    xiaomi = _PageFallback("xiaomi")
    mineru = _DocFallback()
    mineru.engine_id = "mineru"
    somark = _DocFallback()
    config = {
        "rapid": {"enabled": True},
        "xiaomi": {"enabled": True},
        "auto_dispatch": {
            "document_order": ["mineru-ocr"],
            "lane_order": ["mineru-ocr", "somark-ocr"],
            "max_lanes": 2,
        },
    }
    cards = {
        "slots": {"ocr": "auto-ocr"},
        "visual_cards": [
            {"id": "auto-ocr", "extra": {"auto_dispatch": True}},
            {"id": "mineru-ocr", "extra": {}},
            {"id": "somark-ocr", "extra": {}},
        ],
    }

    with patch.object(main, "RapidOCREngine", return_value=rapid), \
            patch.object(main, "XiaomiOCREngine", return_value=xiaomi), \
            patch.object(main, "MinerUCloudEngine", return_value=mineru), \
            patch("core.extra_engines.build_extra_engines",
                  return_value={"somark": somark}):
        router, _meta = main._create_ocr_router(config, cards)

    assert router.primary_engine_id == "auto"
    assert [eid for eid, _ in router.primary.document_engines] == ["mineru", "somark"]
