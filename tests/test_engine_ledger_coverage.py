"""云端文档引擎的提交账本覆盖（2026-12-04 审查修复）。

此前只有 MinerU 真正做到「提交即落账 + 重启可回取」：
- SoMark / PaddleOCR-VL 连 set_submission_sink 都没有，崩溃必重传；
- Unisound 有 sink 但没 recover，账本里的 submitted 直接被标 lost；
- 三家用 submission_ids_this_call 实例属性，并发书会互相清空。

本文件锁住四条契约：接口存在、per-call 状态不落实例、sink 带页序、recover 可往返。
"""

import os
import tempfile
import unittest
from unittest.mock import MagicMock

import main
from core.paddleocr_vl_cloud import PaddleVLEngine
from core.somark_cloud import SoMarkEngine
from core.teleocr_cloud import TeleOCRParseEngine
from core.unisound_async_adapter import UnisoundAsyncEngine


def _struct_engines():
    return [SoMarkEngine(api_key="k"), PaddleVLEngine(token="t"),
            UnisoundAsyncEngine(api_key="k"), TeleOCRParseEngine(api_key="k")]


def _fake_image(td):
    """走文档级的 is_image 分支：不做 _build_chunk_pdf，client 全 mock。"""
    p = os.path.join(td, "page.png")
    with open(p, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
    return p


class _TempMixin:
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.img = _fake_image(self._td.name)


class TestLedgerInterfaceCoverage(unittest.TestCase):
    def test_all_doc_engines_expose_sink_and_recover(self):
        for eng in _struct_engines():
            with self.subTest(engine=eng.engine_id):
                self.assertTrue(callable(getattr(eng, "set_submission_sink", None)))
                self.assertTrue(callable(
                    getattr(eng, "recover_document_submission", None)))

    def test_no_instance_level_submission_ids(self):
        """并发书会互相清空的实例属性必须彻底删掉。"""
        for eng in _struct_engines():
            with self.subTest(engine=eng.engine_id):
                self.assertFalse(hasattr(eng, "submission_ids_this_call"))

    def test_submission_engines_recognises_third_party(self):
        """_submission_engines 只收有 recover 的引擎——三家都必须被收进来。"""
        router = MagicMock()
        router.primary = None
        router.early_document_fallbacks = []
        router.document_fallbacks = _struct_engines()
        ids = {e.engine_id for e in main._submission_engines(router)}
        self.assertEqual(ids, {"somark", "paddleocr-vl", "unisound",
                               "teleocr-parse"})


class TestSinkCarriesPageOrder(_TempMixin, unittest.TestCase):
    def test_somark_async_records_pages(self):
        eng = SoMarkEngine(api_key="k", async_over_bytes=1)
        eng.client = MagicMock()
        eng.client.submit_async.return_value = "task-1"
        eng.client.wait_async.return_value = {
            "result": {"outputs": {"markdown": "整本内容"}}}
        seen = []
        eng.set_submission_sink(seen.append)
        ids, recs = [], []
        # 直接调 _parse_one：走多页块，验证账本记的是完整块页序
        eng._parse_one(self.img, [3, 4, 5], ids, recs)
        self.assertEqual(ids, ["task-1"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["pages"], [3, 4, 5])
        self.assertEqual(seen[0]["submission_id"], "task-1")
        self.assertEqual(len(recs), 1)

    def test_somark_sync_success_marks_submitted(self):
        """同步解析没有 task_id，但确实消耗了一次按份计费。

        旧行为 submitted=False 会让上层以为「没提交」，把缺口页再传给第二家
        云端（双倍计费）。现在同步路径也先预写账本，结果标 final=True 供
        _finalize_submission_records 收口（全页 resolved / 缺页 lost）。
        """
        eng = SoMarkEngine(api_key="k", async_over_bytes=10**9)
        eng.client = MagicMock()
        eng.client.parse_sync.return_value = {"outputs": {"markdown": "同步结果"}}
        seen = []
        eng.set_submission_sink(seen.append)
        res = eng.ocr_document(self.img, [1, 2])
        self.assertTrue(res["submitted"])
        self.assertEqual(res["submission_ids"], [])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["pages"], [1])
        self.assertTrue(seen[0]["final"])
        self.assertNotIn("submission_id", seen[0])

    def test_unisound_records_pages(self):
        eng = UnisoundAsyncEngine(api_key="k")
        eng.client = MagicMock()
        eng.client.upload_file.return_value = "file-1"
        eng.client.create_task.return_value = "task-9"
        eng.client.wait.return_value = {"json_file_url": "http://x/j.json"}
        eng.client.fetch_json.return_value = {"pages": [{"page_number": 1, "content": "甲"}]}
        seen = []
        eng.set_submission_sink(seen.append)
        ids, recs = [], []
        eng._parse_one(self.img, [7, 8], ids, recs)
        self.assertEqual(ids, ["task-9"])
        self.assertEqual(seen[0]["pages"], [7, 8])


class TestRecoverRoundTrip(unittest.TestCase):
    def test_somark_recover_maps_pages(self):
        eng = SoMarkEngine(api_key="k")
        eng.client = MagicMock()
        eng.client.wait_async.return_value = {
            "result": {"outputs": {"markdown": "恢复内容"}}}
        got = eng.recover_document_submission("t1", [5, 6])
        self.assertTrue(got["ok"])
        self.assertIn(5, got["pages"])

    def test_paddle_recover_maps_pages(self):
        eng = PaddleVLEngine(token="t")
        eng.client = MagicMock()
        eng.client.wait.return_value = {"jsonUrl": "http://x/r.jsonl"}
        eng.client.download_jsonl.return_value = (
            '{"result": {"layoutParsingResults": [{"markdown": {"text": "第一页"}}]}}')
        got = eng.recover_document_submission("j1", [11, 12])
        self.assertTrue(got["ok"])
        self.assertIn(11, got["pages"])

    def test_unisound_recover_maps_pages(self):
        eng = UnisoundAsyncEngine(api_key="k")
        eng.client = MagicMock()
        eng.client.wait.return_value = {"json_file_url": "http://x/j.json"}
        eng.client.fetch_json.return_value = {"pages": [{"page_number": 1, "content": "甲"}]}
        got = eng.recover_document_submission("t9", [21, 22])
        self.assertTrue(got["ok"])
        self.assertIn(21, got["pages"])

    def test_recover_failure_does_not_raise(self):
        """恢复失败只回报，不能炸穿调用方。"""
        for eng in _struct_engines():
            with self.subTest(engine=eng.engine_id):
                eng.client = MagicMock()
                if hasattr(eng.client, "wait_async"):
                    eng.client.wait_async.side_effect = RuntimeError("boom")
                if hasattr(eng.client, "wait"):
                    eng.client.wait.side_effect = RuntimeError("boom")
                got = eng.recover_document_submission("x", [1])
                self.assertFalse(got["ok"])


if __name__ == "__main__":
    unittest.main()
