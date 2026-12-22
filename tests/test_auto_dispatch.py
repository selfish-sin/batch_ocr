"""自动分发引擎（core/auto_dispatch.py）与装配接线。

锁三件事：
1. 分派顺序：云端文档级按候选顺序依次尝试（默认四家，另有自建云卡）；
2. **只有 0 产出才换下一家** —— 部分成功换人等于整本重传第二家、双倍计费；
3. 逐页路径不进本引擎（per_page_supported=False），由 router 的本地链接管。

多候选场景用 ``backup-ocr`` 替身（默认配置已有多家，替身仍用于锁住
「换下一家」逻辑，不依赖真实 Key）。
"""

import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import main
from core.auto_dispatch import AutoDispatchEngine
from core.database import Database
from core.ocr_router import OCREngineRouter


class FakeDocEngine:
    """文档级引擎替身：记录调用次数，按预设返回。"""

    document_level = True
    per_page_supported = False

    def __init__(self, engine_id, pages=None, errors=None, *, available=True,
                 error_type=None, raises=None, submitted=None,
                 submission_ids=None):
        self.engine_id = engine_id
        self.available = available
        self._pages = pages or {}
        self._errors = errors or {}
        self._error_type = error_type
        self._raises = raises
        self._submitted = submitted
        self._submission_ids = submission_ids
        self.calls = []
        self._usage = [{"engine": engine_id, "status": "ok", "extra": {}}]

    def ocr_document(self, filepath, page_nums, assets_dir=None):
        self.calls.append((filepath, list(page_nums), assets_dir))
        if self._raises:
            raise self._raises
        res = {"ok": bool(self._pages), "pages": dict(self._pages),
               "errors": dict(self._errors), "engine": self.engine_id}
        if self._error_type:
            res["error_type"] = self._error_type
        if self._submitted is not None:
            res["submitted"] = self._submitted
        if self._submission_ids is not None:
            res["submission_ids"] = list(self._submission_ids)
        return res

    def take_usage(self):
        items, self._usage = self._usage, []
        return items


class DispatchOrderTests(unittest.TestCase):
    def test_first_engine_with_pages_wins(self):
        first = FakeDocEngine("mineru", pages={1: "a", 2: "b"})
        second = FakeDocEngine("backup-ocr", pages={1: "x"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [2, 1], assets_dir="assets")

        self.assertEqual(res["engine"], "mineru")
        self.assertEqual(res["pages"], {1: "a", 2: "b"})
        self.assertEqual(len(first.calls), 1)
        self.assertEqual(first.calls[0][1], [1, 2], "页号应排序去重后提交")
        self.assertEqual(first.calls[0][2], "assets")
        self.assertEqual(second.calls, [], "第一家已出页，不许再传第二家")
        self.assertEqual(eng.last_engine_id, "mineru")

    def test_zero_output_switches_to_next_engine(self):
        first = FakeDocEngine("mineru", error_type="timeout")
        second = FakeDocEngine("backup-ocr", pages={3: "c"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [3])

        self.assertEqual(res["engine"], "backup-ocr")
        self.assertEqual(res["pages"], {3: "c"})
        self.assertEqual(len(first.calls), 1)
        self.assertEqual(len(second.calls), 1)
        self.assertEqual(eng.last_engine_id, "backup-ocr")

    def test_submitted_empty_result_switches_and_preserves_unknown_submission(self):
        first = FakeDocEngine(
            "mineru", error_type="timeout", submitted=True,
            submission_ids=["job-123"])
        second = FakeDocEngine("backup-ocr", pages={3: "c"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [3])

        self.assertEqual(second.calls[0][1], [3])
        self.assertEqual(res["engine"], "backup-ocr")
        self.assertTrue(res["ok"])
        self.assertEqual(res["pages"], {3: "c"})
        self.assertEqual(res["submission_ids"], ["job-123"])
        self.assertEqual(res["page_engines"], {3: "backup-ocr"})
        self.assertEqual(eng.last_engine_id, "backup-ocr")

    def test_submission_ids_alone_do_not_protect_against_switch(self):
        first = FakeDocEngine(
            "mineru", error_type="network_error",
            submission_ids=["job-456"])
        second = FakeDocEngine("backup-ocr", pages={1: "b"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [1])

        self.assertEqual(second.calls[0][1], [1])
        self.assertEqual(res["pages"], {1: "b"})
        self.assertEqual(res["submission_ids"], ["job-456"])

    def test_submitted_without_id_still_switches_provider(self):
        first = FakeDocEngine("mineru", error_type="timeout", submitted=True)
        second = FakeDocEngine("backup-ocr", pages={1: "b"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [1])

        self.assertEqual(second.calls[0][1], [1])
        self.assertEqual(res["pages"], {1: "b"})
        self.assertEqual(res["submission_ids"], [])

    def test_explicitly_not_submitted_empty_result_still_switches(self):
        first = FakeDocEngine("mineru", error_type="timeout", submitted=False)
        second = FakeDocEngine("backup-ocr", pages={3: "c"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [3])

        self.assertEqual(res["engine"], "backup-ocr")
        self.assertEqual(len(second.calls), 1)

    def test_partial_success_switches_only_missing_pages(self):
        """首家部分成功后，下一家只收到尚缺页，结果按页归属引擎。"""
        first = FakeDocEngine(
            "mineru", pages={1: "a"}, errors={2: "timeout: 单块超时"})
        second = FakeDocEngine("backup-ocr", pages={2: "b"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [1, 2])

        self.assertEqual(res["engine"], "backup-ocr")
        self.assertEqual(res["pages"], {1: "a", 2: "b"})
        self.assertEqual(second.calls[0][1], [2])
        self.assertEqual(res["page_engines"], {1: "mineru", 2: "backup-ocr"})

    def test_unavailable_engine_is_skipped(self):
        first = FakeDocEngine("mineru", pages={1: "a"}, available=False)
        second = FakeDocEngine("backup-ocr", pages={1: "b"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [1])

        self.assertEqual(res["engine"], "backup-ocr")
        self.assertEqual(first.calls, [])
        self.assertEqual(len(second.calls), 1)

    def test_cancelled_is_not_retried_elsewhere(self):
        first = FakeDocEngine("mineru", error_type="cancelled")
        second = FakeDocEngine("backup-ocr", pages={1: "b"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [1])

        self.assertEqual(res["engine"], "mineru")
        self.assertEqual(second.calls, [], "用户取消后不该继续提交云端任务")
        self.assertEqual(eng.last_engine_id, "")

    def test_cancelled_with_submission_id_keeps_cancelled_semantics(self):
        first = FakeDocEngine("mineru", error_type="cancelled", submitted=True,
                              submission_ids=["job-789"])
        second = FakeDocEngine("backup-ocr", pages={1: "b"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [1])

        self.assertEqual(second.calls, [])
        self.assertEqual(res["error_type"], "cancelled")
        self.assertNotIn("submission_state", res)

    def test_engine_exception_does_not_break_dispatch(self):
        first = FakeDocEngine("mineru", raises=RuntimeError("boom"))
        second = FakeDocEngine("backup-ocr", pages={1: "b"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [1])

        self.assertEqual(res["engine"], "backup-ocr")
        self.assertEqual(res["pages"], {1: "b"})

    def test_all_failed_returns_empty_pages_for_per_page_chain(self):
        first = FakeDocEngine("mineru", error_type="quota_error")
        second = FakeDocEngine("backup-ocr", error_type="quota_error")
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        res = eng.ocr_document("book.pdf", [1, 2])

        self.assertEqual(res["pages"], {})
        self.assertEqual(res["errors"], {}, "缺页统计交给上层按「未返回」口径讲")
        self.assertEqual(res["error_type"], "quota_error")
        self.assertEqual(res["tried"], ["mineru", "backup-ocr"])
        self.assertEqual(eng.last_engine_id, "")

    def test_no_backend_is_available_false_and_returns_nothing(self):
        eng = AutoDispatchEngine([])

        self.assertFalse(eng.has_backend)
        self.assertFalse(eng.available)
        res = eng.ocr_document("book.pdf", [1])
        self.assertEqual(res["pages"], {})
        self.assertEqual(res["engine"], "auto")

    def test_available_reflects_backends(self):
        eng = AutoDispatchEngine([
            ("mineru", FakeDocEngine("mineru", available=False)),
            ("backup-ocr", FakeDocEngine("backup-ocr", pages={1: "a"})),
        ])
        self.assertTrue(eng.available)
        eng2 = AutoDispatchEngine([
            ("mineru", FakeDocEngine("mineru", available=False)),
        ])
        self.assertFalse(eng2.available)

    def test_take_usage_aggregates_backends(self):
        first = FakeDocEngine("mineru", pages={1: "a"})
        second = FakeDocEngine("backup-ocr", pages={1: "b"})
        eng = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])

        items = eng.take_usage()

        self.assertEqual(sorted(i["engine"] for i in items),
                         ["backup-ocr", "mineru"])
        self.assertEqual(eng.take_usage(), [], "drain 后不重复计数")

    def test_per_page_path_is_delegated_to_router(self):
        eng = AutoDispatchEngine([("mineru", FakeDocEngine("mineru"))])
        self.assertFalse(eng.per_page_supported)
        res = eng.ocr_image(object())
        self.assertEqual(res["error_type"], "document_level_only")


class StubEngine:
    # 类型标记放类属性：子类（文档级替身）要能覆盖它们
    document_level = False
    per_page_supported = True
    requires_single_worker = False

    def __init__(self, *args, **kwargs):
        self.available = True
        self.init_error = None


class StubDocEngine(StubEngine):
    document_level = True
    per_page_supported = False
    requires_single_worker = True
    engine_id = "mineru"


class AutoDispatchWiringTests(unittest.TestCase):
    """_create_ocr_router 的装配：auto 卡 → 编排层主引擎，文档级兜底链留空。"""

    def _cards(self):
        return {
            "slots": {"ocr": "auto-ocr"},
            "visual_cards": [
                {"id": "auto-ocr", "name": "自动分发（云端主导）", "type": "visual",
                 "builtin": True,
                 "extra": {"auto_dispatch": True,
                           "document_order": ["mineru-ocr"]}},
                {"id": "mineru-ocr", "name": "MinerU 云", "api_key": "",
                 "extra": {}},
            ],
        }

    @patch("main.MinerUCloudEngine", StubDocEngine)
    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_auto_card_builds_dispatcher_as_primary(self):
        config = {"rapid": {"enabled": True}, "xiaomi": {"enabled": True},
                  "paddleocr": {"enabled": True}}
        with patch.dict(os.environ, {"MINERU_API_KEY": "k"}):
            router, meta = main._create_ocr_router(config, self._cards())

        self.assertEqual(router.primary_engine_id, "auto")
        self.assertIsInstance(router.primary, AutoDispatchEngine)
        self.assertTrue(router.document_level)
        self.assertFalse(router.primary_has_per_page)
        self.assertIsNotNone(meta.get("auto"))
        # 编排层自己排云端顺位，router 不再挂文档级兜底（否则整本重传第二家）
        self.assertEqual(router.document_fallbacks, [])
        self.assertEqual([eid for eid, _ in router.primary.document_engines],
                         ["mineru"])

    @patch("core.extra_engines.build_extra_engines")
    @patch("main.RapidOCREngine", StubEngine)
    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    def test_auto_card_registers_unisound_custom_card(self, build_extra):
        """后期新增的云知声卡没写 extra.engine，也能按端点进自动分发池。"""
        uni = StubDocEngine()
        uni.engine_id = "unisound"
        build_extra.return_value = {"unisound": uni}
        cards = self._cards()
        cards["visual_cards"].append({
            "id": "custom_unisound", "name": "云知声",
            "model_id": "U2-OCR", "base_url": "https://maas-api.unisound.com/v1",
            "api_key": "", "api_key_env": "CARD_KEY_UNISOUND_PROBE", "extra": {},
        })
        config = {
            "rapid": {"enabled": True}, "xiaomi": {"enabled": False},
            "paddleocr": {"enabled": False},
            "auto_dispatch": {"lane_order": ["custom_unisound"]},
        }
        with patch.dict(os.environ, {}, clear=True):
            router, _meta = main._create_ocr_router(config, cards)
        self.assertEqual(router.primary_engine_id, "auto")
        self.assertEqual([eid for eid, _ in router.primary.document_engines],
                         ["unisound"])

    @patch("main.MinerUCloudEngine", StubDocEngine)
    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.XiaomiOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_auto_card_without_cloud_keys_falls_back_to_per_page(self):
        """一家云端都没配时不假装可用：主引擎退回逐页链，批次照跑。"""
        config = {"rapid": {"enabled": True}, "xiaomi": {"enabled": True},
                  "paddleocr": {"enabled": True}}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MINERU_API_KEY", None)
            os.environ.pop("MINERU_API_KEYS", None)
            router, _meta = main._create_ocr_router(config, self._cards())

        self.assertNotEqual(router.primary_engine_id, "auto")
        self.assertEqual(router.primary_engine_id, "paddleocr")


class _PageEngine:
    """逐页兜底替身（本地链最后一层）。"""

    document_level = False
    per_page_supported = True
    available = True

    def __init__(self):
        self.calls = 0

    def ocr_image(self, image):
        self.calls += 1
        return {"text": "local-page", "md_raw": "local-page",
                "confidence": 0.9, "words": [], "engine": "rapid"}

    def take_usage(self):
        return []


class AutoDispatchEndToEndTests(unittest.TestCase):
    """run_recognize 真跑一遍：云端页落库引擎名必须是真实引擎，不是 auto。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def _run(self, auto_engine, page_engine):
        router = OCREngineRouter(
            rapid_engine=None, primary_engine=auto_engine,
            primary_engine_id="auto", fallback_engines=[("rapid", page_engine)],
            document_fallback=None)
        pdf = os.path.join(self.tmp, "book.pdf")
        blank = np.zeros((100, 100, 3), dtype=np.uint8)
        with patch("main.get_file_type", return_value="pdf"), \
             patch("main.get_pdf_page_count", return_value=3), \
             patch("main._classify_pdf_pages",
                   return_value=({}, {1, 2, 3}, "scanned_or_image_pdf", 0.0, {})), \
             patch("main.pdf_to_images",
                   return_value=iter([(1, blank), (2, blank), (3, blank)])), \
             patch("main._is_blank_page", return_value=False), \
             patch("main.is_low_quality_image", return_value=False):
            fid, _text, stats = main.run_recognize(
                self.db, router, pdf, self.tmp, max_retries=0)
        return fid, stats

    def test_cloud_pages_land_with_real_engine_name(self):
        cloud = FakeDocEngine("mineru",
                              pages={1: "第一页正文内容。", 3: "第三页正文内容。"})
        auto = AutoDispatchEngine([("mineru", cloud)])
        page = _PageEngine()

        fid, stats = self._run(auto, page)

        self.assertEqual(page.calls, 1, "未返回的页交给本地逐页链")
        self.assertEqual(self.db.get_page(fid, 1)["ocr_engine"], "mineru",
                         "落库必须是真实引擎，不能记成 auto")
        self.assertEqual(self.db.get_page(fid, 3)["ocr_engine"], "mineru")
        self.assertEqual(self.db.get_page(fid, 2)["ocr_engine"], "rapid")
        self.assertEqual(stats["errors"], [])
        rows = [dict(r) for r in self.db._exec(
            "SELECT message FROM logs WHERE file_id=? ORDER BY id", (fid,)).fetchall()]
        joined = "\n".join(r["message"] for r in rows)
        self.assertIn("mineru 文档级 OCR", joined)
        self.assertNotIn("auto 文档级 OCR", joined, "日志不许写死编排层名字")

    def test_first_cloud_zero_output_switches_to_second(self):
        first = FakeDocEngine("mineru", error_type="timeout")
        second = FakeDocEngine("backup-ocr", pages={1: "a", 2: "b", 3: "c"})
        auto = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])
        page = _PageEngine()

        fid, _stats = self._run(auto, page)

        self.assertEqual(len(first.calls), 1)
        self.assertEqual(len(second.calls), 1)
        self.assertEqual(page.calls, 0, "云端全回页，不该再走逐页链")
        self.assertEqual(self.db.get_page(fid, 1)["ocr_engine"], "backup-ocr")


def test_partial_success_surfaces_stop_error_type():
    """部分成功也必须把 quota_error 等止损类型透出，供上层冷却/熔断。"""
    first = FakeDocEngine("mineru", pages={1: "a"},
                          errors={2: "quota_error: 今日额度已用完"})
    second = FakeDocEngine("backup-ocr", pages={2: "b"})
    auto = AutoDispatchEngine([("mineru", first), ("backup-ocr", second)])
    res = auto.ocr_document("book.pdf", [1, 2])
    assert res["ok"] is True
    assert res["pages"] == {1: "a", 2: "b"}
    assert "quota_error" in res["stop_error_types"]
    assert res["error_type"] == "quota_error"


if __name__ == "__main__":
    unittest.main()
