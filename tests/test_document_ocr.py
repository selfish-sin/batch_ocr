"""run_recognize 文档级 OCR 分支测试（FakeEngine，不碰真实 OCR/MinerU）。"""

import contextlib
import io
import json
import os
import re
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

import main
from core.database import Database
from core.auto_dispatch import AutoDispatchEngine
from core.ocr_router import OCREngineRouter


class FakeDocEngine:
    """文档级引擎替身：ocr_document 返回预置结果，逐页 ocr_image 兜底。"""

    available = True
    document_level = True
    requires_single_worker = False
    engine_id = "fake-doc"

    def __init__(self, doc_result, page_text="p2-fallback"):
        self.doc_result = doc_result
        self.page_text = page_text
        self.ocr_document_calls = []
        self.ocr_image_calls = 0
        self._usage_log = []

    def ocr_document(self, filepath, page_nums, assets_dir=None):
        self.ocr_document_calls.append((filepath, list(page_nums)))
        return dict(self.doc_result)

    def ocr_image(self, image):
        self.ocr_image_calls += 1
        return {"text": self.page_text, "md_raw": self.page_text,
                "confidence": 0.9, "words": [], "engine": "fake-doc"}

    def take_usage(self):
        items = self._usage_log
        self._usage_log = []
        return items


def _make_router(engine):
    return OCREngineRouter(rapid_engine=None, primary_engine=engine,
                           primary_engine_id="mineru", fallback_engines=[])


def _img():
    return np.zeros((100, 100, 3), dtype=np.uint8)


class DocumentOcrBranchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def _run_recognize(self, engine):
        pdf = os.path.join(self.tmp, "book.pdf")
        router = (engine if isinstance(engine, OCREngineRouter)
                  else _make_router(engine))
        # 真实文件不需要存在：get_file_type 只认扩展名，页数/分类/渲染全 mock
        with patch("main.get_file_type", return_value="pdf"), \
             patch("main.get_pdf_page_count", return_value=3), \
             patch("main._classify_pdf_pages",
                   return_value=({}, {1, 2, 3}, "scanned_or_image_pdf", 0.0, {})), \
             patch("main.pdf_to_images",
                   return_value=iter([(1, _img()), (2, _img()), (3, _img())])), \
             patch("main._is_blank_page", return_value=False), \
             patch("main.is_low_quality_image", return_value=False):
            fid, _all_text, stats = main.run_recognize(
                self.db, router, pdf, self.tmp, max_retries=0)
        return fid, stats

    def test_doc_pages_written_empty_page_falls_to_per_page(self):
        engine = FakeDocEngine({
            "ok": True,
            "pages": {1: "md1", 3: "md3"},   # 页 2 空 → 留给逐页兜底
            "errors": {},
            "engine": "mineru",
        })
        fid, stats = self._run_recognize(engine)

        pdf = os.path.join(self.tmp, "book.pdf")
        # 云端整本只回页 1/3；页 2 未返回。补投默认关闭 → 只有这一次调用
        self.assertEqual(engine.ocr_document_calls, [(pdf, [1, 2, 3])])
        self.assertEqual(engine.ocr_image_calls, 1, "空页应走逐页兜底")

        p1 = self.db.get_page(fid, 1)
        p2 = self.db.get_page(fid, 2)
        p3 = self.db.get_page(fid, 3)
        self.assertEqual(p1["ocr_engine"], "mineru")
        self.assertEqual(p1["ocr_md_text"], "md1")
        self.assertEqual(p3["ocr_engine"], "mineru")
        self.assertEqual(p3["ocr_md_text"], "md3")
        self.assertEqual(p2["ocr_engine"], "fake-doc")
        self.assertEqual(p2["ocr_text"], "p2-fallback")
        self.assertEqual(self.db.get_file_by_id(fid)["status"], "done")
        self.assertEqual(stats["errors"], [])

    def test_submitted_unknown_result_does_not_retry_document_fallbacks(self):
        """未知提交状态须穿过 auto、整本兜底和逐页补漏边界。"""
        first = FakeDocEngine({
            "ok": False, "pages": {}, "errors": {}, "engine": "paddle-cloud",
            "error_type": "timeout", "submitted": True,
            "submission_ids": ["job-123"],
        })
        second = FakeDocEngine({
            "ok": True, "pages": {1: "cloud-md"}, "errors": {},
            "engine": "mineru",
        })
        auto = AutoDispatchEngine([("paddle-cloud", first), ("mineru", second)])
        router = OCREngineRouter(
            primary_engine=auto, primary_engine_id="auto",
            document_fallback=[first, second],
        )

        with patch("main._emit_event") as emit:
            _fid, stats = self._run_recognize(router)

        self.assertEqual(len(first.ocr_document_calls), 1)
        self.assertEqual(second.ocr_document_calls, [])
        self.assertEqual(stats["errors"], [1, 2, 3])
        self.assertTrue(any(
            "submitted_result_unknown" in c.kwargs.get("reason", "")
            for c in emit.call_args_list
        ))

    def test_direct_submitted_unknown_result_stops_document_fallback(self):
        primary = FakeDocEngine({
            "ok": False, "pages": {}, "errors": {}, "engine": "paddle-cloud",
            "error_type": "timeout", "submitted": True,
            "submission_ids": ["job-direct-123"],
        })
        primary.engine_id = "paddle-cloud"
        fallback = FakeDocEngine({
            "ok": True, "pages": {1: "fallback-md"}, "errors": {},
            "engine": "mineru",
        })
        fallback.engine_id = "mineru"
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="paddle-cloud",
            fallback_engines=[], document_fallback=[fallback],
        )

        with patch("main._emit_event") as emit:
            fid, _stats = self._run_recognize(router)

        self.assertEqual(len(primary.ocr_document_calls), 1)
        self.assertEqual(fallback.ocr_document_calls, [])
        self.assertTrue(any(
            "submitted_result_unknown" in call.kwargs.get("reason", "")
            for call in emit.call_args_list
        ))

    def test_partial_submitted_document_result_does_not_switch_cloud_provider(self):
        primary = FakeDocEngine({
            "ok": False, "pages": {1: "primary-page"},
            "errors": {2: "timeout: poll timed out", 3: "timeout: poll timed out"},
            "engine": "paddle-cloud", "submitted": True,
            "submission_ids": ["job-partial-123"],
        })
        primary.engine_id = "paddle-cloud"
        fallback = FakeDocEngine({
            "ok": True, "pages": {2: "fallback-page-2", 3: "fallback-page-3"},
            "errors": {}, "engine": "mineru",
        })
        fallback.engine_id = "mineru"
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="paddle-cloud",
            fallback_engines=[], document_fallback=[fallback],
        )

        with patch("main._DOC_FALLBACK_MIN_PAGES", 1), \
             patch("main._emit_event"):
            self._run_recognize(router)

        self.assertEqual(len(primary.ocr_document_calls), 1)
        self.assertEqual(fallback.ocr_document_calls, [],
                         "unresolved pages from an accepted job must not be uploaded to another cloud")

    def test_cancelled_submitted_task_is_reported_as_cancelled_not_unknown(self):
        first = FakeDocEngine({
            "ok": False, "pages": {}, "errors": {}, "engine": "paddle-cloud",
            "error_type": "cancelled", "submitted": True,
            "submission_ids": ["job-cancelled"],
        })
        second = FakeDocEngine({"ok": True, "pages": {1: "md"}, "errors": {},
                                "engine": "mineru"})
        page_fallback = FakePageEngine()
        auto = AutoDispatchEngine([("paddle-cloud", first), ("mineru", second)])
        router = OCREngineRouter(primary_engine=auto, primary_engine_id="auto",
                                  fallback_engines=[("rapid", page_fallback)],
                                  document_fallback=[first, second])

        with patch("main._emit_event") as emit:
            fid, stats = self._run_recognize(router)

        self.assertEqual(len(first.ocr_document_calls), 1)
        self.assertEqual(second.ocr_document_calls, [])
        self.assertEqual(page_fallback.calls, 0, "cancel must not continue through page fallbacks")
        self.assertTrue(stats.get("skipped"), "cancel must stop the current book")
        self.assertEqual(self.db.get_file_by_id(fid)["status"], "skipped")
        self.assertEqual(first.ocr_image_calls, 0, "cancel must stop per-page processing too")
        reasons = [c.kwargs.get("reason", "") for c in emit.call_args_list]
        self.assertTrue(any("cancelled" in reason and "job-cancelled" in reason
                            for reason in reasons))
        self.assertFalse(any("submitted_result_unknown" in reason for reason in reasons))

    def test_cancelled_document_fallback_marks_book_skipped(self):
        primary = FakeDocEngine({
            "ok": False, "pages": {}, "errors": {}, "engine": "primary-doc",
        })
        primary.engine_id = "primary-doc"
        fallback = FakeDocEngine({
            "ok": False, "pages": {}, "errors": {}, "engine": "mineru",
            "error_type": "cancelled", "submitted": True,
            "submission_ids": ["batch-cancelled"],
        })
        fallback.engine_id = "mineru"
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="primary-doc",
            fallback_engines=[], document_fallback=[fallback],
        )

        with patch("main._DOC_FALLBACK_MIN_PAGES", 1), \
             patch("main._emit_event"):
            fid, stats = self._run_recognize(router)

        self.assertEqual(len(primary.ocr_document_calls), 1)
        self.assertEqual(len(fallback.ocr_document_calls), 1)
        self.assertTrue(stats.get("skipped"))
        self.assertEqual(self.db.get_file_by_id(fid)["status"], "skipped")

    def test_cancelled_only_in_page_errors_marks_book_skipped(self):
        """取消常常只落在逐页 errors（顶层 error_type 为空）——仍须按「跳过」处理。

        两个云端 client 都把用户取消降级成 `errors[pn] = "cancelled: …"`
        （PaddleOCRClient.parse_pdf 的块级合并 / MinerUClient._merge），
        顶层 error_type 于是恒为空。若只认顶层，这里会被当成「结果未知」：
        不换云端是对的，但本书会继续逐页识别、最后记成 done 而不是 skipped。
        """
        primary = FakeDocEngine({
            "ok": False, "pages": {}, "engine": "paddle-cloud",
            "errors": {1: "cancelled: 用户请求跳过/停止，已中断云端解析",
                       2: "cancelled: 账号已停止提交（前块 已中断云端解析）",
                       3: "cancelled: 账号已停止提交（前块 已中断云端解析）"},
            "submitted": True, "submission_ids": ["job-cancel-in-errors"],
        })
        primary.engine_id = "paddle-cloud"
        fallback = FakeDocEngine({"ok": True, "pages": {1: "md"}, "engine": "mineru"})
        fallback.engine_id = "mineru"
        page_fallback = FakePageEngine()
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="paddle-cloud",
            fallback_engines=[("rapid", page_fallback)],
            document_fallback=[fallback],
        )

        with patch("main._emit_event") as emit:
            fid, stats = self._run_recognize(router)

        self.assertEqual(fallback.ocr_document_calls, [],
                         "取消后不得再换第二家云端")
        self.assertEqual(page_fallback.calls, 0, "取消后不得继续逐页识别")
        self.assertTrue(stats.get("skipped"))
        self.assertEqual(self.db.get_file_by_id(fid)["status"], "skipped")
        reasons = [c.kwargs.get("reason", "") for c in emit.call_args_list]
        self.assertTrue(any("cancelled" in r and "job-cancel-in-errors" in r
                            for r in reasons))
        self.assertFalse(any("submitted_result_unknown" in r for r in reasons))

    def test_doc_garbage_page_fails_quality_gate_falls_to_per_page(self):
        """MinerU 回填页明显乱码 → 文本质检不过不落库，留给逐页兜底（坑点23 同判据）。"""
        engine = FakeDocEngine({
            "ok": True,
            "pages": {
                1: "第一章 绪论，这是正常的回填内容足够长。",
                2: "\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd",  # 乱码
                3: "第三章 正常内容。",
            },
            "errors": {},
            "engine": "mineru",
        })
        fid, stats = self._run_recognize(engine)

        p1 = self.db.get_page(fid, 1)
        p2 = self.db.get_page(fid, 2)
        p3 = self.db.get_page(fid, 3)
        self.assertEqual(p1["ocr_engine"], "mineru", "正常页照常落库")
        self.assertEqual(p3["ocr_engine"], "mineru")
        self.assertEqual(p2["ocr_engine"], "fake-doc", "乱码页应留给逐页兜底")
        self.assertEqual(p2["ocr_text"], "p2-fallback")
        self.assertEqual(stats["errors"], [])

    def test_doc_total_failure_all_pages_via_per_page(self):
        engine = FakeDocEngine({
            "ok": False,
            "pages": {},
            "errors": {1: "network_error: x", 2: "network_error: x", 3: "network_error: x"},
            "engine": "mineru",
        })
        fid, stats = self._run_recognize(engine)

        self.assertEqual(engine.ocr_image_calls, 3, "全失败应全部走逐页兜底")
        for pn in (1, 2, 3):
            p = self.db.get_page(fid, pn)
            self.assertEqual(p["ocr_status"], "done")
            self.assertEqual(p["ocr_engine"], "fake-doc")
        self.assertEqual(stats["errors"], [])

    def test_doc_total_failure_switches_to_document_fallback(self):
        """主引擎整本 0 产出 → 先换下一家文档级云端，而不是直接逐页。

        2026-11-26：Paddle 375 页全 500 后直接掉 xiaomi 逐页，17 分钟才出结果。
        """
        primary = FakeDocEngine({
            "ok": False, "pages": {},
            "errors": {pn: "server_error: HTTP 500" for pn in (1, 2, 3)},
            "engine": "paddle-cloud",
        })
        fallback = FakeDocEngine({
            "ok": True, "pages": {1: "m1", 2: "m2", 3: "m3"},
            "errors": {}, "engine": "mineru",
        })
        fallback.engine_id = "mineru"
        router = OCREngineRouter(
            rapid_engine=None, primary_engine=primary,
            primary_engine_id="paddle-cloud", fallback_engines=[],
            document_fallback=[fallback])
        fid, _stats = self._run_recognize(router)

        self.assertEqual(len(primary.ocr_document_calls), 1)
        self.assertEqual(len(fallback.ocr_document_calls), 1,
                         "整本 0 产出应换下一家文档级云端")
        self.assertEqual(fallback.ocr_document_calls[0][1], [1, 2, 3],
                         "只传剩余未完成页，不重复上传")
        self.assertEqual(primary.ocr_image_calls, 0)
        self.assertEqual(fallback.ocr_image_calls, 0,
                         "云端换成功就不该再走逐页")
        for pn in (1, 2, 3):
            self.assertEqual(self.db.get_page(fid, pn)["ocr_engine"], "mineru")

    def test_rescue_skips_engine_already_tried(self):
        """2.7 兜底救援不能重复试 2.5 已整本试过的同一家（MinerU pending 时白等两轮）。"""
        tried = FakeDocEngine({"ok": True, "pages": {}, "errors": {},
                               "engine": "mineru"})
        tried.engine_id = "mineru"
        primary = FakeDocEngine({"ok": True, "pages": {}, "errors": {},
                                 "engine": "paddle-cloud"})
        router = OCREngineRouter(
            rapid_engine=None, primary_engine=primary,
            primary_engine_id="paddle-cloud", fallback_engines=[],
            document_fallback=[tried])
        pdf = os.path.join(self.tmp, "book.pdf")
        fid = self.db.add_file(pdf, total_pages=3)["id"]
        res, _used = main._rescue_with_document_fallback(
            self.db, router, fid, pdf, [1, 2], {}, 150, 3, "book",
            "paddle-cloud", skip_ids=["mineru"])
        self.assertEqual(res, [1, 2])
        self.assertEqual(tried.ocr_document_calls, [],
                         "本次已试过的引擎不能再传一遍")

    def test_doc_branch_skipped_without_document_level(self):
        engine = FakeDocEngine({
            "ok": True,
            "pages": {1: "md1", 2: "md2", 3: "md3"},
            "errors": {},
            "engine": "mineru",
        })
        engine.document_level = False
        router = OCREngineRouter(rapid_engine=None, primary_engine=engine,
                                 primary_engine_id="fake-doc", fallback_engines=[])
        pdf = os.path.join(self.tmp, "book.pdf")
        with patch("main.get_file_type", return_value="pdf"), \
             patch("main.get_pdf_page_count", return_value=3), \
             patch("main._classify_pdf_pages",
                   return_value=({}, {1, 2, 3}, "scanned_or_image_pdf", 0.0, {})), \
             patch("main.pdf_to_images",
                   return_value=iter([(1, _img()), (2, _img()), (3, _img())])), \
             patch("main._is_blank_page", return_value=False), \
             patch("main.is_low_quality_image", return_value=False):
            fid, _all_text, stats = main.run_recognize(
                self.db, router, pdf, self.tmp, max_retries=0)

        self.assertEqual(engine.ocr_document_calls, [], "非文档级引擎不应走文档分支")
        self.assertEqual(engine.ocr_image_calls, 3)

    def test_flush_usage_carries_page_num(self):
        """文档级引擎整文档记一条 usage：page_num 透传（NULL），extra.batch_pages 保留。"""
        class FakeOcr:
            def take_usage(self):
                return [{"engine": "mineru", "model": "vlm", "stage": "recognize",
                         "elapsed_sec": 1.0, "status": "ok", "page_num": None,
                         "extra": {"batch_pages": 3}}]

        self.db.start_run("test-run-id")
        main._CURRENT_RUN_ID = "test-run-id"
        n = main._flush_ocr_usage(self.db, FakeOcr(), fid=1)
        self.assertEqual(n, 1)
        row = self.db.conn.execute(
            "SELECT * FROM usage_calls ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNone(row["page_num"])
        self.assertIn("batch_pages", row["extra"])


class FailingEngine:
    """逐页总是失败的引擎（模拟 GLM 挂了）。"""

    available = True
    document_level = False
    engine_id = "glm"

    def __init__(self):
        self.ocr_image_calls = 0
        self._usage_log = []

    def ocr_image(self, image):
        self.ocr_image_calls += 1
        return {"text": "", "error": "glm down", "error_type": "network_error",
                "confidence": 0, "words": [], "engine": "glm"}

    def take_usage(self):
        items = self._usage_log
        self._usage_log = []
        return items


def _run_recognize_with(db, router, tmp):
    pdf = os.path.join(tmp, "book.pdf")
    with patch("main.get_file_type", return_value="pdf"), \
         patch("main.get_pdf_page_count", return_value=3), \
         patch("main._classify_pdf_pages",
               return_value=({}, {1, 2, 3}, "scanned_or_image_pdf", 0.0, {})), \
         patch("main.pdf_to_images",
               return_value=iter([(1, _img()), (2, _img()), (3, _img())])), \
         patch("main._is_blank_page", return_value=False), \
         patch("main.is_low_quality_image", return_value=False):
        fid, _all_text, stats = main.run_recognize(db, router, pdf, tmp, max_retries=0)
    return fid, stats


class FakePageEngine:
    """逐页引擎替身（模拟 paddle/rapid 兜底）。"""

    available = True

    def __init__(self, text="paddle-rescue", engine="paddleocr"):
        self.text = text
        self.engine = engine
        self.calls = 0

    def ocr_image(self, image):
        self.calls += 1
        return {"text": self.text, "md_raw": self.text, "confidence": 0.9,
                "words": [], "engine": self.engine}


class DocumentFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def test_document_fallback_rescues_error_pages(self):
        """主引擎逐页全失败 → 页 error → 文档级兜底救援 → done(engine=mineru)。"""
        failing = FailingEngine()
        doc_fb = FakeDocEngine({
            "ok": True,
            "pages": {1: "r1", 2: "r2", 3: "r3"},
            "errors": {},
            "engine": "mineru",
        })
        router = OCREngineRouter(rapid_engine=None, primary_engine=failing,
                                 primary_engine_id="glm", fallback_engines=[],
                                 document_fallback=doc_fb)
        fid, stats = _run_recognize_with(self.db, router, self.tmp)

        self.assertGreater(failing.ocr_image_calls, 0, "主引擎应先被逐页调用")
        self.assertEqual(doc_fb.ocr_document_calls, [(os.path.join(self.tmp, "book.pdf"), [1, 2, 3])])
        for pn in (1, 2, 3):
            p = self.db.get_page(fid, pn)
            self.assertEqual(p["ocr_status"], "done")
            self.assertEqual(p["ocr_engine"], "mineru")
        self.assertEqual(stats["errors"], [], "救援后不应有 error 页")

    def test_document_fallback_engages_before_loop_when_breaker_open(self):
        """熔断开（主引擎不可用）→ 前置钩子：整本直接走文档级，主引擎 0 次调用。"""
        failing = FailingEngine()
        doc_fb = FakeDocEngine({
            "ok": True,
            "pages": {1: "r1", 2: "r2", 3: "r3"},
            "errors": {},
            "engine": "mineru",
        })
        router = OCREngineRouter(rapid_engine=None, primary_engine=failing,
                                 primary_engine_id="glm", fallback_engines=[],
                                 document_fallback=doc_fb)
        router._cb_fail_count = 5
        router._cb_open_until = time.monotonic() + 100  # 熔断打开

        with patch("main.time.sleep"):  # 冷却等待不真睡（熔断恢复 100s 是测试值）
            fid, stats = _run_recognize_with(self.db, router, self.tmp)

        self.assertEqual(failing.ocr_image_calls, 0, "熔断时整本走文档级，主引擎不应被逐页调用")
        self.assertEqual(doc_fb.ocr_document_calls, [(os.path.join(self.tmp, "book.pdf"), [1, 2, 3])])
        for pn in (1, 2, 3):
            p = self.db.get_page(fid, pn)
            self.assertEqual(p["ocr_status"], "done")
            self.assertEqual(p["ocr_engine"], "mineru")
        self.assertEqual(stats["errors"], [])

    def test_local_chain_rescues_before_document_fallback(self):
        """本地链先救（2026-11-25 重构）：paddle 能救的页绝不上云，云端 0 次调用。

        旧行为是「主引擎一失败就交 MinerU」，本地引擎全程闲置；7 页小缺口
        白等 20 分钟云端队列。新顺序：主引擎 → 本地逐页链 → 云端文档级。
        """
        failing = FailingEngine()
        doc_fb = FakeDocEngine({
            "ok": True, "pages": {1: "r1"}, "errors": {}, "engine": "mineru",
        })
        paddle = FakePageEngine(text="paddle-rescue", engine="paddleocr")
        router = OCREngineRouter(rapid_engine=None, primary_engine=failing,
                                 primary_engine_id="glm",
                                 fallback_engines=[("paddleocr", paddle)],
                                 document_fallback=doc_fb)
        fid, stats = _run_recognize_with(self.db, router, self.tmp)

        self.assertEqual(doc_fb.ocr_document_calls, [],
                         "本地链已救回的页不许再上云（白烧额度与墙钟）")
        self.assertEqual(paddle.calls, 3, "三页都应先由本地链接管")
        for pn in (1, 2, 3):
            self.assertEqual(self.db.get_page(fid, pn)["ocr_engine"], "paddleocr")
        self.assertEqual(self.db.get_file_by_id(fid)["status"], "done")
        self.assertEqual(stats["errors"], [])

    def test_document_fallback_chain_runs_in_order_after_local_fails(self):
        """本地链全败 → 文档级链按顺序：paddle-cloud 先，mineru 只接它救不回的页。"""
        failing = FailingEngine()
        paddle_cloud = FakeDocEngine({
            "ok": True, "pages": {1: "c1"}, "errors": {}, "engine": "paddle-cloud",
        })
        mineru = FakeDocEngine({
            "ok": True, "pages": {1: "m1", 2: "m2", 3: "m3"},
            "errors": {}, "engine": "mineru",
        })
        router = OCREngineRouter(rapid_engine=None, primary_engine=failing,
                                 primary_engine_id="glm", fallback_engines=[],
                                 document_fallback=[paddle_cloud, mineru])
        fid, stats = _run_recognize_with(self.db, router, self.tmp)

        pdf = os.path.join(self.tmp, "book.pdf")
        self.assertEqual(paddle_cloud.ocr_document_calls, [(pdf, [1, 2, 3])],
                         "第一顺位应拿到全部失败页")
        self.assertEqual(mineru.ocr_document_calls, [(pdf, [2, 3])],
                         "第二顺位只接第一顺位没救回的页，不重复上传")
        self.assertEqual(self.db.get_page(fid, 1)["ocr_engine"], "paddle-cloud")
        self.assertEqual(self.db.get_page(fid, 2)["ocr_engine"], "mineru")
        self.assertEqual(stats["errors"], [])

    def test_primary_cooldown_waits_then_recovers_without_mineru(self):
        """GLM 429 冷却中：轮询等恢复继续用 GLM，不整本走 MinerU（省额度）。"""
        class CooldownEngine(FailingEngine):
            def __init__(self):
                super().__init__()
                self.cooldown_until = time.time() + 0.2

            @property
            def available(self):
                return time.time() >= self.cooldown_until

            def ocr_image(self, image):
                self.ocr_image_calls += 1
                if not self.available:
                    return {"text": "", "error": "cooldown", "error_type": "cooldown",
                            "confidence": 0, "words": [], "engine": "glm"}
                return {"text": f"recovered-{self.ocr_image_calls}", "md_raw": "",
                        "confidence": 0.9, "words": [], "engine": "glm"}

        engine = CooldownEngine()
        doc_fb = FakeDocEngine({"ok": True, "pages": {}, "errors": {}, "engine": "mineru"})
        router = OCREngineRouter(rapid_engine=None, primary_engine=engine,
                                 primary_engine_id="glm", fallback_engines=[],
                                 document_fallback=doc_fb)
        with patch("main._RECOVERY_POLL_INTERVAL", 0.05):
            fid, stats = _run_recognize_with(self.db, router, self.tmp)

        self.assertEqual(doc_fb.ocr_document_calls, [], "冷却恢复后不应整本走 MinerU")
        for pn in (1, 2, 3):
            self.assertEqual(self.db.get_page(fid, pn)["ocr_engine"], "glm")
        self.assertEqual(stats["errors"], [])

    def test_primary_recovery_exceeds_wait_cap_goes_mineru(self):
        """预计恢复超过等待上限 → 不等待，整本直接走文档级兜底（白等不如早切）。"""
        class SlowEngine(FailingEngine):
            def __init__(self):
                super().__init__()
                self.cooldown_until = time.time() + 600  # 恢复要 10 分钟

            @property
            def available(self):
                return time.time() >= self.cooldown_until

            def ocr_image(self, image):
                self.ocr_image_calls += 1
                return {"text": "", "error": "cooldown", "error_type": "cooldown",
                        "confidence": 0, "words": [], "engine": "glm"}

        engine = SlowEngine()
        doc_fb = FakeDocEngine({"ok": True,
                                "pages": {1: "r1", 2: "r2", 3: "r3"},
                                "errors": {}, "engine": "mineru"})
        router = OCREngineRouter(rapid_engine=None, primary_engine=engine,
                                 primary_engine_id="glm", fallback_engines=[],
                                 document_fallback=doc_fb,
                                 document_fallback_wait_seconds=60)  # 上限 60s < 恢复 600s
        with patch("main.time.sleep"):
            fid, stats = _run_recognize_with(self.db, router, self.tmp)

        self.assertEqual(doc_fb.ocr_document_calls,
                         [(os.path.join(self.tmp, "book.pdf"), [1, 2, 3])],
                         "超上限不等待直接整本切 MinerU")
        for pn in (1, 2, 3):
            self.assertEqual(self.db.get_page(fid, pn)["ocr_engine"], "mineru")
        self.assertEqual(stats["errors"], [])


class QuotaErrorEngine(FailingEngine):
    """额度耗尽的主引擎：每次调用都返回 quota_error。"""

    def ocr_image(self, image):
        self.ocr_image_calls += 1
        return {"text": "", "error": "quota exceeded", "error_type": "quota_error",
                "confidence": 0, "words": [], "engine": "glm"}


class PermanentErrorNoRetryTests(unittest.TestCase):
    """永久错误（key 缺失/鉴权/额度）重试必败：每页只调一次，立即断出交兜底。

    2026-08-27 修复：之前 document_fallback_needed 标记会吃满 max_retries，
    额度耗尽时一本书每页先烧 3 次必败 GLM 调用才交给 MinerU。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def _run(self, router, max_retries):
        pdf = os.path.join(self.tmp, "book.pdf")
        with patch("main.get_file_type", return_value="pdf"), \
             patch("main.get_pdf_page_count", return_value=3), \
             patch("main._classify_pdf_pages",
                   return_value=({}, {1, 2, 3}, "scanned_or_image_pdf", 0.0, {})), \
             patch("main.pdf_to_images",
                   return_value=iter([(1, _img()), (2, _img()), (3, _img())])), \
             patch("main._is_blank_page", return_value=False), \
             patch("main.is_low_quality_image", return_value=False), \
             patch("main.time.sleep"):
            fid, _all_text, stats = main.run_recognize(
                self.db, router, pdf, self.tmp, max_retries=max_retries)
        return fid, stats

    def test_quota_error_wrapped_by_document_fallback_no_retry(self):
        """有文档级兜底：quota_error 包成 document_fallback_needed → 每页 1 次调用。"""
        engine = QuotaErrorEngine()
        doc_fb = FakeDocEngine({"ok": True,
                                "pages": {1: "r1", 2: "r2", 3: "r3"},
                                "errors": {}, "engine": "mineru"})
        router = OCREngineRouter(rapid_engine=None, primary_engine=engine,
                                 primary_engine_id="glm", fallback_engines=[],
                                 document_fallback=doc_fb)

        # max_retries=3：修复前这里会是 3 页 × 4 次 = 12 次调用
        fid, stats = self._run(router, max_retries=3)

        self.assertEqual(engine.ocr_image_calls, 3, "永久错误应每页只调 1 次")
        self.assertEqual(doc_fb.ocr_document_calls,
                         [(os.path.join(self.tmp, "book.pdf"), [1, 2, 3])],
                         "全部失败页应整批交文档级兜底")
        for pn in (1, 2, 3):
            p = self.db.get_page(fid, pn)
            self.assertEqual(p["ocr_status"], "done")
            self.assertEqual(p["ocr_engine"], "mineru")
        self.assertEqual(stats["errors"], [])

    def test_quota_error_raw_no_retry_without_document_fallback(self):
        """无文档级兜底：裸 quota_error 同样立即断出，页保留 error 可见。"""
        engine = QuotaErrorEngine()
        router = OCREngineRouter(rapid_engine=None, primary_engine=engine,
                                 primary_engine_id="glm", fallback_engines=[])

        fid, stats = self._run(router, max_retries=5)

        self.assertEqual(engine.ocr_image_calls, 3, "裸永久错误也应每页只调 1 次")
        for pn in (1, 2, 3):
            self.assertEqual(self.db.get_page(fid, pn)["ocr_status"], "error")

    def test_transient_error_still_retries(self):
        """非永久错误（网络抖动）保留原有重试行为：每页重试满 max_retries+1 次。

        熔断阈值临时调高排除干扰——真实场景里网络型连续失败会在默认阈值
        （5 次）处被熔断器接管整本切文档级兜底，那是另一层保护。
        """
        engine = FailingEngine()  # network_error
        doc_fb = FakeDocEngine({"ok": True,
                                "pages": {1: "r1", 2: "r2", 3: "r3"},
                                "errors": {}, "engine": "mineru"})
        router = OCREngineRouter(rapid_engine=None, primary_engine=engine,
                                 primary_engine_id="glm", fallback_engines=[],
                                 document_fallback=doc_fb,
                                 cb_failure_threshold=99)

        self._run(router, max_retries=2)

        self.assertEqual(engine.ocr_image_calls, 9, "瞬时错误应每页重试满 3 次")


class DocDegradeAndAccountingTests(unittest.TestCase):
    """主引擎降级事件 + 云端额度「消费即落账」（2026-10-10 实跑教训）。

    方剂学 160 页：云端块上传写超时 → 整本退回本地逐页链（每页 ~7s），
    用户只看到「跑得特别慢」不知道为什么；且那一本烧掉的云端份数因为进程
    被中途终止，在 usage_calls 里一条都没有 → 额度显示凭空少一截。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def _run(self, engine):
        """跑一遍 run_recognize，返回 (fid, ocr_degraded 事件列表)。"""
        pdf = os.path.join(self.tmp, "book.pdf")
        buf = io.StringIO()
        with patch("main.get_file_type", return_value="pdf"), \
             patch("main.get_pdf_page_count", return_value=3), \
             patch("main._classify_pdf_pages",
                   return_value=({}, {1, 2, 3}, "scanned_or_image_pdf", 0.0, {})), \
             patch("main.pdf_to_images",
                   return_value=iter([(1, _img()), (2, _img()), (3, _img())])), \
             patch("main._is_blank_page", return_value=False), \
             patch("main.is_low_quality_image", return_value=False), \
             contextlib.redirect_stdout(buf):
            fid, _text, _stats = main.run_recognize(
                self.db, _make_router(engine), pdf, self.tmp, max_retries=0)
        events = [json.loads(m.group(1)) for m in
                  re.finditer(r"\[EVENT\]\s+(\{.*\})", buf.getvalue())]
        return fid, [e for e in events if e.get("event") == "ocr_degraded"]

    def test_total_cloud_failure_emits_degrade_event(self):
        engine = FakeDocEngine({
            "ok": False, "pages": {},
            "errors": {1: "network_error: 上传失败（180MB，已等 1800s）: write timed out",
                       2: "network_error: 上传失败（180MB，已等 1800s）: write timed out",
                       3: "network_error: 上传失败（180MB，已等 1800s）: write timed out"},
            "engine": "mineru"})
        _fid, evs = self._run(engine)
        self.assertEqual(len(evs), 1, "整本云端解析 0 成功必须发降级事件")
        self.assertFalse(evs[0]["permanent"], "网络故障不是「必须人工处理」")
        self.assertIn("逐页链", evs[0]["reason"])

    def test_permanent_error_is_flagged_permanent(self):
        """额度/Key/鉴权 → permanent=True，GUI 据此弹「需要你处理」。"""
        engine = FakeDocEngine({"ok": False, "pages": {},
                                "errors": {1: "quota_error: 额度已用尽"},
                                "error_type": "quota_error", "engine": "mineru"})
        _fid, evs = self._run(engine)
        self.assertEqual(len(evs), 1)
        self.assertTrue(evs[0]["permanent"])

    def test_success_emits_no_event(self):
        engine = FakeDocEngine({"ok": True,
                                "pages": {1: "内容一", 2: "内容二", 3: "内容三"},
                                "errors": {}, "engine": "mineru"})
        _fid, evs = self._run(engine)
        self.assertEqual(evs, [], "正常成功不该打扰用户")

    def test_partial_page_failure_does_not_alert(self):
        """只掉几页（其余页成功）不算降级，不弹通知——避免天天误报。"""
        self.assertIsNone(main._doc_degrade_reason({"ok": True}, {}, {1, 2, 3}, 3))

    def test_shortfall_pages_reported_separately_from_failures(self):
        """云端「没返回」的页要与「显式失败」分开报。

        820（中医基础理论）实跑：93 页请求回来 83 页，日志只写
        「成功 83 页，失败 0 页」——剩下 10 页静默转本地逐页链，一本里混进
        两种引擎的排版风格，用户看日志会以为整本都是云端解析的。
        """
        engine = FakeDocEngine({"ok": True, "pages": {1: "内容一"},
                                "errors": {}, "engine": "mineru"})
        with self.assertLogs("main", level="INFO") as cap:
            self._run(engine)
        joined = "\n".join(cap.output)
        self.assertIn("成功 1 页", joined)
        self.assertIn("未返回 2 页（转逐页兜底）", joined)

    def test_usage_written_right_after_cloud_call(self):
        """云端调用一返回就落账：此后即便整本被中断，份数也留在账上。"""
        self.db.start_run("test-run-id")
        main._CURRENT_RUN_ID = "test-run-id"
        engine = FakeDocEngine({"ok": True,
                                "pages": {1: "内容一", 2: "内容二", 3: "内容三"},
                                "errors": {}, "engine": "mineru"})
        engine._usage_log = [{"engine": "mineru", "model": "vlm", "stage": "recognize",
                              "elapsed_sec": 1.0, "status": "ok", "page_num": None,
                              "extra": {"batch_pages": 3, "chunks": 2}}]
        fid, _evs = self._run(engine)
        rows = list(self.db.conn.execute(
            "SELECT extra FROM usage_calls WHERE file_id=?", (fid,)))
        self.assertEqual(len(rows), 1, "云端提交份数必须落到 usage_calls")
        self.assertIn("chunks", rows[0]["extra"])

    def test_usage_not_double_counted_by_router(self):
        """落账点提前后，路由收尾再 drain 不得把同一条记两遍。"""
        self.db.start_run("test-run-id")
        main._CURRENT_RUN_ID = "test-run-id"
        engine = FakeDocEngine({"ok": True,
                                "pages": {1: "内容一", 2: "内容二", 3: "内容三"},
                                "errors": {}, "engine": "mineru"})
        engine._usage_log = [{"engine": "mineru", "model": "vlm", "stage": "recognize",
                              "elapsed_sec": 1.0, "status": "ok", "page_num": None,
                              "extra": {"batch_pages": 3}}]
        fid, _evs = self._run(engine)
        n = self.db.conn.execute(
            "SELECT count(*) c FROM usage_calls WHERE file_id=?", (fid,)).fetchone()["c"]
        self.assertEqual(n, 1)


class CancelledDetectionTests(unittest.TestCase):
    """`_is_cancelled`：取消可能出现在顶层 error_type，也可能只落在逐页 errors。"""

    def test_top_level_cancelled_with_suffix(self):
        self.assertTrue(main._is_cancelled({"error_type": "cancelled: 用户请求停止"}))

    def test_page_level_cancelled_only(self):
        self.assertTrue(main._is_cancelled(
            {"errors": {2: "cancelled: 账号已停止提交（前块 …）"}}))

    def test_explicit_flag(self):
        self.assertTrue(main._is_cancelled({"cancelled": True}))

    def test_other_errors_are_not_cancelled(self):
        self.assertFalse(main._is_cancelled({"error_type": "timeout: poll timed out"}))
        self.assertFalse(main._is_cancelled({"errors": {1: "quota_error: 额度用尽"}}))
        self.assertFalse(main._is_cancelled({}))

    def test_cancelled_result_is_not_uncertain(self):
        res = {"pages": {}, "submitted": True, "submission_ids": ["job-1"],
               "errors": {1: "cancelled: 用户请求停止"}}
        self.assertFalse(main._document_result_uncertain(res))


if __name__ == "__main__":
    unittest.main()
