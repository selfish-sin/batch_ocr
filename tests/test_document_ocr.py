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
                self.db, _make_router(engine), pdf, self.tmp, max_retries=0)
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

    def test_document_rescue_then_local_fallback_chain(self):
        """GLM 漏页 → MinerU 补漏（先）→ MinerU 仍漏的页 → paddle/rapid 逐页补（后）。"""
        failing = FailingEngine()
        doc_fb = FakeDocEngine({
            "ok": True,
            "pages": {1: "r1"},   # MinerU 只救出页 1，页 2/3 仍漏
            "errors": {},
            "engine": "mineru",
        })
        paddle = FakePageEngine(text="paddle-rescue", engine="paddleocr")
        router = OCREngineRouter(rapid_engine=None, primary_engine=failing,
                                 primary_engine_id="glm",
                                 fallback_engines=[("paddleocr", paddle)],
                                 document_fallback=doc_fb)
        fid, stats = _run_recognize_with(self.db, router, self.tmp)

        pdf = os.path.join(self.tmp, "book.pdf")
        # 补投默认关闭 → 云端只被调一次；页 2/3 仍漏，由 paddle 逐页补
        self.assertEqual(doc_fb.ocr_document_calls, [(pdf, [1, 2, 3])])
        self.assertEqual(paddle.calls, 2, "MinerU 漏的 2 页应走 paddle 补漏")
        p1 = self.db.get_page(fid, 1)
        p2 = self.db.get_page(fid, 2)
        p3 = self.db.get_page(fid, 3)
        self.assertEqual(p1["ocr_engine"], "mineru")
        self.assertEqual(p2["ocr_engine"], "paddleocr")
        self.assertEqual(p3["ocr_engine"], "paddleocr")
        self.assertEqual(self.db.get_file_by_id(fid)["status"], "done")
        self.assertEqual(stats["errors"], [], "两层补漏后不应有 error 页")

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


class MinerUResubmitTests(unittest.TestCase):
    """第二级补投：整本没返回的页打包重投（2026-11-11 实测后新增）。

    实测依据：云端对**整页表格**在块大时集体吐空壳——中医内科学 162 页的块
    里 43 页没返回（43/43 都是表）；同样这 43 页按 94MB 小块重投拿回 39%，
    内容更全（保留 rowspan/colspan）。更小的块对跨页续页无效，故只有这一级。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def _body(self, tag):
        # 每页内容互不相同但都足够长：太短过不了质量门，太雷同会被复读机检测拦
        return (f"{tag}：这一段用于测试云端补投的正文内容，讲述中医理论与临床要点。" * 4)

    def _prepare(self, n_pages=4):
        pdf = os.path.join(self.tmp, "book.pdf")
        fid = self.db.add_file(pdf)["id"]
        for pn in range(1, n_pages + 1):
            self.db.add_page(fid, pn)
        return fid, pdf, set(range(1, n_pages + 1))

    def _run(self, engine, fid, pdf, pnums):
        return main._document_ocr_pages(
            self.db, engine, fid, pdf, pnums, {}, render_dpi=150,
            total_pages=len(pnums), filename="book.pdf")

    def test_missing_pages_are_resubmitted(self):
        class SeqEngine(FakeDocEngine):
            def __init__(self, first, second):
                super().__init__({})
                self._seq = [first, second]

            def ocr_document(self, filepath, page_nums, assets_dir=None):
                self.ocr_document_calls.append(list(page_nums))
                r = self._seq[min(len(self.ocr_document_calls) - 1, len(self._seq) - 1)]
                return {"ok": bool(r.get("pages")), "pages": dict(r.get("pages") or {}),
                        "errors": {}, "engine": "mineru"}

        fid, pdf, pnums = self._prepare()
        # 第一遍：表格页（3、4）空壳；第二遍补投把它们拿回来
        engine = SeqEngine(
            {"pages": {1: self._body("页1"), 2: self._body("页2")}},
            {"pages": {3: self._body("页3"), 4: self._body("页4")}},
        )

        # 补投默认关闭（收益方差大，见 _mineru_resubmit_cfg），这里显式打开来测它
        with patch("main._mineru_resubmit_cfg", return_value=(True, 64)):
            written = self._run(engine, fid, pdf, pnums)

        self.assertEqual(len(engine.ocr_document_calls), 2, "应当补投一次")
        self.assertEqual(engine.ocr_document_calls[0], [1, 2, 3, 4], "第一次整本")
        self.assertEqual(engine.ocr_document_calls[1], [3, 4], "补投只投没返回的页")
        self.assertEqual(written, {1, 2, 3, 4})
        for pn in (3, 4):
            self.assertEqual(self.db.get_page(fid, pn)["ocr_engine"], "mineru")

    def test_resubmit_is_off_by_default(self):
        """补投默认关闭。

        表格页在书里是少数（实测 19%~49%），为它让每本书都多提交 1~2 份 +
        约 3 分钟不划算——而收益事前无法判断（内科学 39%、方剂学 2.5%）。
        """
        enabled, chunk = main._mineru_resubmit_cfg()
        self.assertFalse(enabled, "补投默认应为关")
        self.assertGreaterEqual(chunk, 1)

    def test_resubmit_can_be_disabled(self):
        class SeqEngine(FakeDocEngine):
            def ocr_document(self, filepath, page_nums, assets_dir=None):
                self.ocr_document_calls.append(list(page_nums))
                return {"ok": True, "pages": {1: self.body, 2: self.body},
                        "errors": {}, "engine": "mineru"}

        fid, pdf, pnums = self._prepare()
        engine = SeqEngine({})
        engine.body = self._body("页1")

        with patch("main._mineru_resubmit_cfg", return_value=(False, 64)):
            written = self._run(engine, fid, pdf, pnums)

        self.assertEqual(len(engine.ocr_document_calls), 1, "关闭后不该补投")
        self.assertEqual(written, {1, 2})

    def test_resubmit_failure_is_not_fatal(self):
        """补投是优化不是必需：云端再挂也不能让这一本出不来书。"""

        class BoomEngine(FakeDocEngine):
            def ocr_document(self, filepath, page_nums, assets_dir=None):
                self.ocr_document_calls.append(list(page_nums))
                if len(self.ocr_document_calls) >= 2:
                    raise RuntimeError("cloud down")
                return {"ok": True, "pages": {1: "占位"}, "errors": {}, "engine": "mineru"}

        fid, pdf, pnums = self._prepare()
        engine = BoomEngine({})

        # 补投默认关闭，这里显式打开来验证「补投挂了也不能影响出书」
        with patch("main._mineru_resubmit_cfg", return_value=(True, 64)):
            written = self._run(engine, fid, pdf, pnums)   # 不抛异常即达标

        self.assertEqual(written, {1}, "补投失败只影响未返回的页，已写的页要保住")
        self.assertEqual(len(engine.ocr_document_calls), 2)


class CloudMergeDedupTests(unittest.TestCase):
    """跨页表格被云端合并进表头页后，本地再认一遍必须被识别为重复并省略。

    2026-11-11 实测：云端第 17 页吐 12398 字（跨 17~23 页的整张表），
    本地对同页只认出约 1200 字。两份都落库 = 成品里同一张表出现两次。
    """

    def _cloud_page(self, *parts):
        return (1, "".join(parts))

    def test_detects_page_merged_into_earlier_cloud_page(self):
        part_a = "第一节 感冒 " + "风寒束表则恶寒重发热轻无汗鼻塞流清涕。" * 5
        part_b = "第二节 咳嗽 " + "风寒袭肺则咳嗽声重痰白稀薄兼恶寒。" * 5
        part_c = "第三节 哮病 " + "发作期以喉中哮鸣有声呼吸急促困难为特征。" * 5
        cloud = self._cloud_page(part_a, part_b, part_c)

        # 本地对「续页」只认出自己的那一段
        local = part_b
        self.assertEqual(main._covered_by_cloud_page(local, [cloud]), 1)

    def test_different_content_is_not_deduped(self):
        part_a = "第一节 感冒 " + "风寒束表则恶寒重发热轻无汗鼻塞流清涕。" * 5
        cloud = self._cloud_page(part_a)
        other = "第二节 咳嗽 " + "风寒袭肺则咳嗽声重痰白稀薄兼恶寒。" * 5
        self.assertIsNone(main._covered_by_cloud_page(other, [cloud]))

    def test_short_text_never_deduped(self):
        """表头碎片容易撞：短文本一律不判，宁可留重复也不丢内容。"""
        cloud = self._cloud_page("病名 分类 证型 治法 代表方")
        self.assertIsNone(main._covered_by_cloud_page("病名", [cloud]))

    def test_shorter_cloud_page_never_dedupes(self):
        """云端页更短 → 它不可能覆盖本地这页（本地可能更全）。"""
        text = "第一节 感冒 " + "风寒束表则恶寒重发热轻无汗鼻塞流清涕。" * 5
        self.assertIsNone(main._covered_by_cloud_page(text, [(1, "感冒")]))


if __name__ == "__main__":
    unittest.main()
