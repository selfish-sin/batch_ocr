"""SoMark 作为 Xiaomi 前置云端替代的链路回归（2026-12-01 用户要求）。

约束：SoMark 既进默认自动分发池，也进 fallback_order 作 Xiaomi 前置替代；
文档级引擎不能进 router 的逐页链，所以 router 必须暂缓 xiaomi/rapid，
由 main 先整批救援失败页。
"""

import contextlib
import io
import json
import logging
import re
from pathlib import Path
from unittest.mock import patch

import numpy as np
import yaml

import main
from core.database import Database
from core.ocr_router import OCREngineRouter


class _FailingPrimary:
    engine_id = "primary"
    available = True
    per_page_supported = True
    document_level = False

    def ocr_image(self, image):
        return {"text": "", "error": "boom", "error_type": "server_error"}


class _DocPrimary:
    """文档级主引擎：只有 ocr_document，逐页路径必须直接交给 main 整批救援。"""

    engine_id = "mineru"
    available = True
    per_page_supported = False
    document_level = True

    def ocr_image(self, image):
        raise AssertionError("文档级主引擎没有逐页接口")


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


def test_document_primary_defers_local_fallback_when_early_doc_chain_exists():
    xiaomi = _PageFallback("xiaomi")
    rapid = _PageFallback("rapid")
    router = OCREngineRouter(
        rapid_engine=rapid,
        primary_engine=_DocPrimary(),
        primary_engine_id="mineru",
        fallback_engines=[("xiaomi", xiaomi)],
        early_document_fallback=[_DocFallback()],
    )

    result = router.ocr_image(object())

    assert xiaomi.calls == 0, "文档级主引擎的缺口页由 main 整批交 SoMark"
    assert rapid.calls == 0
    assert result["error_type"] == "document_fallback_needed"
    assert result["early_document_fallback_needed"] is True
    assert result["local_chain_failed"] is False, "本地链还没跑，后续救援不能跳过"


def test_per_page_primary_keeps_local_chain_with_early_doc_chain():
    """逐页主引擎没有整批救援阶段，质量门失败页必须由本地链接住。

    2026-12-04 财政学：xf-ocr 质量门拦下 3 页后没人接，页标 error、engine 空。
    """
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

    assert xiaomi.calls == 1, "逐页主引擎失败页应直接走本地 xiaomi"
    assert result.get("text") == "ok"
    assert result.get("engine") == "xiaomi"


def test_per_page_primary_reports_local_chain_failed_after_fallbacks():
    """本地链真的跑过且全败 → main 不再重跑同一条链，直接断出交文档补漏。"""

    class _FailPage:
        engine_id = "xiaomi"
        available = True

        def ocr_image(self, image):
            return {"text": "", "error": "bad", "error_type": "low_quality"}

    router = OCREngineRouter(
        primary_engine=_FailingPrimary(),
        primary_engine_id="primary",
        fallback_engines=[("xiaomi", _FailPage())],
        early_document_fallback=[_DocFallback()],
    )

    result = router.ocr_image(object())

    assert result["error_type"] == "document_fallback_needed"
    assert result["local_chain_failed"] is True
    assert "early_document_fallback_needed" not in result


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


def _run_somark_pipeline(tmp_path, primary, somark, xiaomi, max_retries=2):
    """离线跑真实 OCREngineRouter + run_recognize 全流程（文档级主引擎+SoMark前置）。"""
    db = Database(str(tmp_path / "t.db"))
    pdf = str(tmp_path / "book.pdf")
    rapid = _PageFallback("rapid")
    router = OCREngineRouter(
        rapid_engine=rapid,
        primary_engine=primary,
        primary_engine_id=getattr(primary, "engine_id", "mineru"),
        fallback_engines=[("xiaomi", xiaomi)],
        early_document_fallback=somark,
    )
    router.document_fallback_wait_seconds = 0.0
    img = np.zeros((100, 100, 3), dtype=np.uint8)
    buf = io.StringIO()
    with patch("main.get_file_type", return_value="pdf"), \
         patch("main.get_pdf_page_count", return_value=3), \
         patch("main._classify_pdf_pages",
               return_value=({}, {1, 2, 3}, "scanned_or_image_pdf", 0.0, {})), \
         patch("main.pdf_to_images",
               return_value=iter([(1, img), (2, img), (3, img)])), \
         patch("main._is_blank_page", return_value=False), \
         patch("main.is_low_quality_image", return_value=False), \
         contextlib.redirect_stdout(buf):
        fid, _text, stats = main.run_recognize(
            db, router, pdf, str(tmp_path), max_retries=max_retries)
    events = [json.loads(m.group(1)) for m in
              re.finditer(r"\[EVENT\]\s+(\{.*\})", buf.getvalue())]
    return db, fid, stats, events


def test_somark_quota_partial_skip_fallback_no_degrade_no_fake_retry(tmp_path, caplog):
    """复现 2026-12-29 现场：主云端留缺页 → SoMark 额度不足切片/失败 → 本地 Xiaomi 补齐。

    验收：兜底引擎额度失败不发 ocr_degraded、不写 DB 降级 WARN、不打部分页失败 WARNING；
    逐页结构性暂缓不空转重试，retry_count 不增，缺页一次被 Xiaomi 补齐。
    """
    class _PartialPrimary(_DocPrimary):
        def ocr_document(self, filepath, page_nums, assets_dir=None):
            return {
                "ok": True,
                "pages": {1: "第一页正文"},
                "errors": {2: "network_error: 云端块失败", 3: "network_error: 云端块失败"},
                "engine": "mineru",
            }

    class _QuotaSomark(_DocFallback):
        def __init__(self):
            self.doc_calls = []

        def ocr_document(self, filepath, page_nums, assets_dir=None):
            self.doc_calls.append(list(page_nums))
            return {
                "ok": False, "pages": {},
                "errors": {pn: "quota_error: SoMark 今日/本月免费额度剩余 0 页"
                           for pn in page_nums},
                "engine": "somark",
            }

    somark = _QuotaSomark()
    xiaomi = _PageFallback("xiaomi")
    primary = _PartialPrimary()
    with caplog.at_level(logging.INFO, logger="main"):
        db, fid, stats, events = _run_somark_pipeline(
            tmp_path, primary, somark, xiaomi, max_retries=2)

    assert somark.doc_calls == [[2, 3]], "2.5 后 SoMark 只被整批尝试一次"
    assert xiaomi.calls == 2, "结构性暂缓应直接跑 ocr_fallback_only 一次成功，不重复 3 次"
    assert stats["errors"] == []
    assert not [e for e in events if e.get("event") == "ocr_degraded"], (
        "兜底引擎 quota_error 不得发主引擎降级事件（原会触发 permanent=True 桌面误报）")
    db_logs = [r[0] for r in db.conn.execute(
        "SELECT message FROM logs WHERE file_id=? AND level IN ('WARN','WARNING')",
        (fid,)).fetchall()]
    assert not any("云端解析降级" in m for m in db_logs)
    for pn, expected_eng in ((1, "mineru"), (2, "xiaomi"), (3, "xiaomi")):
        page = db.get_page(fid, pn)
        assert page["ocr_status"] == "done"
        assert page["ocr_engine"] == expected_eng
        assert page["retry_count"] == 0, "结构性暂缓不得增加 retry_count"


def test_quota_partial_skip_errors_log_info_not_warning(tmp_path, caplog):
    """纯空白 / quota_partial_skip 页错误归并打 INFO，不刷「部分页失败」WARNING。"""
    eng = _DocFallback()
    eng.ocr_document = lambda *a, **kw: {
        "ok": True, "pages": {1: "正文"},
        "errors": {2: "quota_partial_skip: 剩余免费约 1 页", 3: "empty: 空白"},
        "engine": "somark",
    }
    with caplog.at_level(logging.INFO, logger="main"):
        main._document_ocr_pages(
            Database(str(tmp_path / "t.db")), eng, 1, "book.pdf", {1, 2, 3}, {},
            render_dpi=120, total_pages=3, filename="book", notify_degrade=False)
    assert any("云端未出 2 页" in r.message for r in caplog.records)
    assert not any("部分页失败" in r.message for r in caplog.records)


def test_untried_early_document_fallback_short_circuits_per_page_retries(tmp_path):
    """前置 SoMark 尚未整批尝试过（如主引擎不可用跳过 2.5）→ 逐页不空转，交 2.7 整批救援。"""
    class _UnavailablePrimary(_DocPrimary):
        available = False

        def ocr_document(self, filepath, page_nums, assets_dir=None):
            raise AssertionError("不可用主引擎不应被上传")

    class _OkSomark(_DocFallback):
        def __init__(self):
            self.doc_calls = []

        def ocr_document(self, filepath, page_nums, assets_dir=None):
            self.doc_calls.append(list(page_nums))
            return {
                "ok": True,
                "pages": {pn: f"SoMark 第{pn}页正文" for pn in page_nums},
                "errors": {}, "engine": "somark",
            }

    somark = _OkSomark()
    xiaomi = _PageFallback("xiaomi")
    with patch("main.time.sleep") as sleep_mock:
        db, fid, stats, _events = _run_somark_pipeline(
            tmp_path, _UnavailablePrimary(), somark, xiaomi, max_retries=2)

    assert somark.doc_calls == [[1, 2, 3]], "未试过的前置文档引擎应在 2.7 整批只传一次"
    assert xiaomi.calls == 0, "尚有未试前置文档引擎时不应在逐页池提前跑本地链"
    assert sleep_mock.call_count == 0, "结构性暂缓不得 sleep(0.5) 空转"
    assert stats["errors"] == []
    for pn in (1, 2, 3):
        page = db.get_page(fid, pn)
        assert page["ocr_status"] == "done"
        assert page["ocr_engine"] == "somark"
        assert page["retry_count"] == 0
