"""MinerU 云客户端单元测试（不碰真实 API，全部本地/mock）。"""

import io
import json
import os
import time
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from core.mineru_api import (MinerUApiError, MinerUClient,
                             _build_chunk_pdf, _chunk_ranges, _parse_zip)

API_KEY = "sk-test"


def _make_zip(payload: dict, name="content_list_v2.json") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, json.dumps(payload))
    return buf.getvalue()


class ParseZipTests(unittest.TestCase):
    def test_content_list_v2_real_format_list_of_lists(self):
        """真实 v2 结构：每页一个块列表，内容嵌在 content.paragraph_content[]。"""
        zip_bytes = _make_zip([
            [
                {"type": "paragraph",
                 "content": {"paragraph_content": [{"type": "text", "content": "Chapter One: Smoke Test"}]},
                 "bbox": [0, 0, 1, 1]},
                {"type": "page_header",
                 "content": {"page_header_content": [{"type": "text", "content": "running header"}]},
                 "bbox": [0, 0, 1, 1]},
            ],
            [
                {"type": "paragraph",
                 "content": {"paragraph_content": [{"type": "text", "content": "Body text of page two."}]},
                 "bbox": [0, 0, 1, 1]},
            ],
        ])
        pages = _parse_zip(zip_bytes)
        self.assertEqual(pages[0], "Chapter One: Smoke Test")  # page_header 丢弃
        self.assertEqual(pages[1], "Body text of page two.")

    def test_content_list_v2_grouped_by_page_dict(self):
        zip_bytes = _make_zip({
            "0": [{"type": "text", "text": "正文第一段"}],
            "1": [
                {"type": "text", "text": "第一章"},
                {"type": "table", "table_body": "<table><tr><td>a</td></tr></table>"},
            ],
        })
        pages = _parse_zip(zip_bytes)
        self.assertEqual(pages[0], "正文第一段")
        self.assertEqual(pages[1], "第一章\n\n<table><tr><td>a</td></tr></table>")

    def test_content_list_v1_flat_with_page_idx_and_furniture_dropped(self):
        zip_bytes = _make_zip([
            {"type": "text", "page_idx": 0, "text": "a"},
            {"type": "text", "page_idx": 0, "text": "b"},
            {"type": "header", "page_idx": 0, "text": "running header"},
            {"type": "page_number", "page_idx": 1, "text": "1"},
            {"type": "text", "page_idx": 2, "text": "c"},
        ], name="content_list.json")
        pages = _parse_zip(zip_bytes)
        self.assertEqual(pages[0], "a\n\nb")  # header 是页眉，丢弃
        self.assertEqual(pages[2], "c")
        self.assertEqual(pages.get(1, ""), "")  # 页 1 只有页码 → 空页

    def test_v2_list_of_page_containers(self):
        zip_bytes = _make_zip([
            {"page_idx": 0, "blocks": [{"type": "text", "text": "x"}]},
            {"page_idx": 1, "blocks": [{"type": "list", "list_items": ["i1", "i2"]}]},
        ], name="content_list_v2.json")
        pages = _parse_zip(zip_bytes)
        self.assertEqual(pages[0], "x")
        self.assertEqual(pages[1], "- i1\n- i2")

    def test_missing_content_list_raises(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("full.md", "no page markers here")
        with self.assertRaises(MinerUApiError):
            _parse_zip(buf.getvalue())


class ChunkTests(unittest.TestCase):
    def test_chunk_ranges(self):
        self.assertEqual(list(_chunk_ranges([1, 2, 3, 4, 5], 2)), [[1, 2], [3, 4], [5]])


class BuildChunkPdfTests(unittest.TestCase):
    def test_selects_only_needed_pages(self):
        import fitz
        import os
        import tempfile
        src = tempfile.mktemp(suffix=".pdf")
        doc = fitz.open()
        for i in range(3):
            page = doc.new_page()
            page.insert_text((72, 72), f"page {i+1}")
        doc.save(src)
        doc.close()
        try:
            tmp = _build_chunk_pdf(src, [1, 3])
            try:
                out = fitz.open(tmp)
                self.assertEqual(out.page_count, 2)
                self.assertIn("page 1", out[0].get_text())
                self.assertIn("page 3", out[1].get_text())
                out.close()
            finally:
                os.remove(tmp)
        finally:
            os.remove(src)


class ClientRequestFlowTests(unittest.TestCase):
    def _client(self):
        c = MinerUClient(api_key=API_KEY)
        c._session = MagicMock()
        return c

    def test_upload_urls_bad_status_raises_classified(self):
        c = self._client()
        c._session.post.return_value = MagicMock(status_code=401, text="unauthorized")
        with self.assertRaises(MinerUApiError) as ctx:
            c._request_upload_urls("demo.pdf", "abc")
        self.assertEqual(ctx.exception.error_type, "auth_error")

    def test_upload_urls_success(self):
        c = self._client()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"data": {"batch_id": "b1", "file_urls": ["https://up/1"]}}
        c._session.post.return_value = resp
        batch_id, url = c._request_upload_urls("demo.pdf", "abc")
        self.assertEqual(batch_id, "b1")
        self.assertEqual(url, "https://up/1")
        payload = c._session.post.call_args.kwargs["json"]
        self.assertEqual(payload["files"][0]["name"], "demo.pdf")
        self.assertEqual(payload["model_version"], "vlm")

    def test_poll_batch_done(self):
        c = self._client()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "data": {"extract_result": [
                {"file_name": "x.pdf", "state": "done", "full_zip_url": "https://zip/1"}]}
        }
        c._session.get.return_value = resp
        result = c._poll_batch("b1")
        self.assertEqual(result["full_zip_url"], "https://zip/1")

    def test_poll_batch_failed(self):
        c = self._client()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "data": {"extract_result": [{"state": "failed", "err_msg": "boom"}]}
        }
        c._session.get.return_value = resp
        with self.assertRaises(MinerUApiError) as ctx:
            c._poll_batch("b1")
        self.assertEqual(ctx.exception.error_type, "task_failed")

    def test_extract_chunk_retries_transient_task_failed(self):
        """云端瞬时故障（报错含 'try again later'）应带退避重试，不一次丢弃整块。

        2026-08-23/24 实测：云端抖动返回 "parsing failed, please try again later"，
        当时代码把它当不可重试，27 页整块被弃、退化成 paddle 逐页慢爬。
        """
        c = self._client()
        c._session.post.return_value = MagicMock(status_code=200, json=lambda: {
            "data": {"batch_id": "b1", "file_urls": ["https://up/1"]}})
        c._upload_file = MagicMock()
        c._download_zip = MagicMock(return_value=b"zip")
        with patch("core.mineru_api._parse_zip", return_value={0: "md0", 1: "md1"}), \
             patch("core.mineru_api._build_chunk_pdf", return_value="dummy.pdf"), \
             patch("core.mineru_api._safe_remove"), \
             patch("core.mineru_api.time.sleep"):
            c._poll_batch = MagicMock(side_effect=[
                MinerUApiError("parsing failed, please try again later", "task_failed"),
                {"full_zip_url": "https://zip/1"},
            ])
            out = c._extract_chunk("book.pdf", [5, 6])
        self.assertEqual(out, {5: "md0", 6: "md1"})
        self.assertEqual(c._poll_batch.call_count, 2)

    def test_extract_chunk_permanent_task_failed_no_retry(self):
        """云端确定性失败（无 'try again later' 措辞）不重试，直接抛。"""
        c = self._client()
        c._session.post.return_value = MagicMock(status_code=200, json=lambda: {
            "data": {"batch_id": "b1", "file_urls": ["https://up/1"]}})
        c._upload_file = MagicMock()
        with patch("core.mineru_api._build_chunk_pdf", return_value="dummy.pdf"), \
             patch("core.mineru_api._safe_remove"), \
             patch("core.mineru_api.time.sleep"):
            c._poll_batch = MagicMock(
                side_effect=MinerUApiError("invalid pdf file", "task_failed"))
            with self.assertRaises(MinerUApiError) as ctx:
                c._extract_chunk("book.pdf", [5])
        self.assertEqual(ctx.exception.error_type, "task_failed")
        self.assertEqual(c._poll_batch.call_count, 1)

    def test_parse_pdf_chunk_failure_aggregates_errors(self):
        c = MinerUClient(api_key=API_KEY, chunk_pages=2)  # [1,2] / [3] 两块
        with patch.object(c, "_extract_chunk", side_effect=[
            {1: "md1", 2: "md2"},                      # 块1 成功
            MinerUApiError("network", "network_error"),  # 块2 失败
        ]):
            pages, errors = c.parse_pdf("book.pdf", [1, 2, 3])
        self.assertEqual(pages, {1: "md1", 2: "md2"})
        self.assertIn(3, errors)
        self.assertIn("network_error", errors[3])

    def test_parse_pdf_chunks_run_in_parallel(self):
        """多块并行：两块各 sleep 0.3s，总耗时应远小于串行的 0.6s。"""
        import threading
        import time as _time

        c = MinerUClient(api_key=API_KEY, chunk_pages=2, max_concurrent=2)
        barrier = threading.Barrier(2, timeout=5)

        def fake_extract(pdf_path, chunk):
            # 两块都到达 barrier 才放行——串行执行必然超时炸掉，并行才会通过
            barrier.wait()
            _time.sleep(0.05)
            return {pn: f"md{pn}" for pn in chunk}

        with patch.object(c, "_extract_chunk", side_effect=fake_extract):
            t0 = _time.monotonic()
            pages, errors = c.parse_pdf("book.pdf", [1, 2, 3, 4])
            elapsed = _time.monotonic() - t0
        self.assertEqual(errors, {})
        self.assertEqual(pages, {1: "md1", 2: "md2", 3: "md3", 4: "md4"})
        self.assertLess(elapsed, 1.0, f"两块疑似未并行（耗时 {elapsed:.2f}s）")

    def test_parse_pdf_single_chunk_stays_serial(self):
        """单块不经线程池（无并行开销），结果不变。"""
        c = MinerUClient(api_key=API_KEY, chunk_pages=190, max_concurrent=2)
        with patch.object(c, "_extract_chunk", return_value={1: "md1"}) as m:
            pages, errors = c.parse_pdf("book.pdf", [1])
        self.assertEqual(pages, {1: "md1"})
        self.assertEqual(errors, {})
        m.assert_called_once_with("book.pdf", [1])

    def test_max_concurrent_wired_from_adapter(self):
        """engine 的 max_concurrent 必须透传到 client（之前只喂给空转的 limiter）。"""
        from core.mineru_cloud_adapter import MinerUCloudEngine
        eng = MinerUCloudEngine(api_key=API_KEY, max_concurrent=3)
        self.assertEqual(eng.client.max_concurrent, 3)

    def test_no_api_key_raises(self):
        # 显式清空环境变量：同进程其他测试可能 import main 触发 load_env 注入真实 key
        with patch.dict(os.environ, {"MINERU_API_KEY": ""}, clear=False):
            c = MinerUClient(api_key="")
            with self.assertRaises(MinerUApiError) as ctx:
                c.parse_pdf("book.pdf", [1])
            self.assertEqual(ctx.exception.error_type, "missing_api_key")


class ErrorTypePropagationTests(unittest.TestCase):
    """错误类型必须原样传下去，不能靠从消息文本里猜（2026-10-08）。

    历史缺陷：适配器用 `errors[pn].split(":")[0]` 取 error_type，而真实消息
    常含冒号（如「上传失败 HTTP 429: rate limited」），会切出垃圾值；更糟的是
    非 MinerUApiError 原本写死 "unknown"，导致 quota_error 永远到不了
    _mark_failure，额度打满后当天每本书都白跑一次云端上传往返。
    """

    def test_parse_pdf_prefixes_real_error_type(self):
        """块失败时 errors 的值必须以真实 error_type 开头。"""
        c = MinerUClient(api_key=API_KEY)
        with patch.object(MinerUClient, "_extract_chunk",
                          side_effect=MinerUApiError("上传失败 HTTP 429: rate limited",
                                                     "rate_limited")):
            _pages, errors = c.parse_pdf("book.pdf", [1, 2])
        self.assertEqual(len(errors), 2)
        for msg in errors.values():
            self.assertTrue(msg.startswith("rate_limited: "), msg)

    def test_non_mineru_exception_is_internal_error(self):
        """非 MinerUApiError 不再退化成 unknown，标为 internal_error。"""
        c = MinerUClient(api_key=API_KEY)
        with patch.object(MinerUClient, "_extract_chunk",
                          side_effect=ValueError("boom")):
            _pages, errors = c.parse_pdf("book.pdf", [1])
        self.assertEqual(next(iter(errors.values())).split(":", 1)[0],
                         "internal_error")


class QuotaExhaustionBreakerTests(unittest.TestCase):
    """额度打满（每日 5000 份文件）后的行为：当天停用云端、次日自动恢复。"""

    def _engine(self):
        from core.mineru_cloud_adapter import MinerUCloudEngine
        return MinerUCloudEngine(api_key=API_KEY)

    def test_quota_error_takes_engine_out_of_service(self):
        e = self._engine()
        e._mark_failure("quota_error")
        self.assertFalse(e.available,
                         "额度打满后必须立刻不可用，否则每本书白跑一次云端往返")
        self.assertIsNone(e._fatal_error,
                          "不能永久停摆：额度按自然日重置，次日要自动恢复")

    def test_quota_cooldown_targets_next_midnight(self):
        e = self._engine()
        e._mark_failure("quota_error")
        remaining = e._cooldown_until - time.time()
        self.assertGreater(remaining, 0, "冷却必须是未来的绝对时间戳")
        self.assertLessEqual(remaining, 24 * 3600 + 5,
                             "最多冷却到次日零点，不该超过一天")

    def test_recovers_after_cooldown_expires(self):
        e = self._engine()
        e._mark_failure("quota_error")
        e._cooldown_until = time.time() - 1   # 模拟跨过零点
        self.assertTrue(e.available, "次日额度重置后应自动恢复云端解析")

    def test_auth_error_stays_permanent(self):
        """Token 失效是另一回事：永久停摆，等用户换 Key。"""
        e = self._engine()
        e._mark_failure("auth_error")
        self.assertFalse(e.available)
        self.assertEqual(e._fatal_error, "auth_error")

    def test_transient_error_uses_short_cooldown(self):
        e = self._engine()
        e._mark_failure("network_error")
        remaining = e._cooldown_until - time.time()
        self.assertGreater(remaining, 0)
        self.assertLess(remaining, 120, "瞬时故障只短暂冷却，不该按天锁")


class ChunkSizeLimitTests(unittest.TestCase):
    """单文件 200MB 上限：上传前本地拦一道并自适应二分重切。

    2026-10-10 实测：253MB/112 页的高清扫描书被云端硬拒
    （task_failed: file size exceeds limit (200MB)），整本 0 成功。
    """

    def _client(self):
        c = MinerUClient(api_key=API_KEY)
        c._session.post = MagicMock(return_value=MagicMock(
            status_code=200, json=lambda: {
                "data": {"batch_id": "b", "file_urls": ["https://up/1"]}}))
        c._upload_file = MagicMock()
        return c

    @staticmethod
    def _fake_build(page_bytes):
        """每页 page_bytes 的假 chunk PDF（真落盘，让体积检查走真实 os.path.getsize）。"""
        def _build(_pdf, chunk):
            import tempfile
            fd, path = tempfile.mkstemp(suffix=".pdf")
            os.write(fd, b"\0" * (len(chunk) * page_bytes))
            os.close(fd)
            return path
        return _build

    def test_oversized_chunk_splits_by_pages_before_upload(self):
        """整块超 200MB → 按页二分重切，两半各自解析，页码映射不错位。"""
        c = self._client()
        bases = iter([[1], [3]])

        def _poll(_batch_id):
            base = next(bases)[0]
            return {"full_zip_url": f"https://z/{base}"}

        c._poll_batch = MagicMock(side_effect=_poll)
        c._download_zip = MagicMock(side_effect=lambda url: url.encode())
        limit = 3 * 1024 * 1024  # 每页 1MB → 4 页=4MB 超限，2 页=2MB 合规

        with patch("core.mineru_api._build_chunk_pdf", side_effect=self._fake_build(limit // 3)), \
             patch("core.mineru_api.MAX_FILE_BYTES", limit), \
             patch("core.mineru_api._parse_zip",
                   side_effect=lambda z: {i: f"md-{z.decode()}-{i}" for i in range(2)}), \
             patch("core.mineru_api._safe_remove"):
            pages = c._extract_chunk("book.pdf", [1, 2, 3, 4])

        self.assertEqual(pages, {
            1: "md-https://z/1-0", 2: "md-https://z/1-1",
            3: "md-https://z/3-0", 4: "md-https://z/3-1",
        })
        self.assertEqual(c._poll_batch.call_count, 2)

    def test_single_page_over_limit_fails_fast_without_upload(self):
        """单页就超限：二分无解，直接报永久性错误，不白跑上传往返。"""
        c = self._client()
        limit = 1 * 1024 * 1024

        with patch("core.mineru_api._build_chunk_pdf", side_effect=self._fake_build(limit * 2)), \
             patch("core.mineru_api.MAX_FILE_BYTES", limit), \
             patch("core.mineru_api._safe_remove"):
            with self.assertRaises(MinerUApiError) as ctx:
                c._extract_chunk("book.pdf", [7])

        self.assertEqual(ctx.exception.error_type, "bad_request")
        self.assertIn("200MB", str(ctx.exception))
        c._upload_file.assert_not_called()
        c._session.post.assert_not_called()

    def test_under_limit_chunk_uploads_unchanged(self):
        """不超限就走原路径，不做多余切分。"""
        c = self._client()
        c._poll_batch = MagicMock(return_value={"full_zip_url": "https://z/1"})
        c._download_zip = MagicMock(return_value=b"zip")
        limit = 4 * 1024 * 1024

        with patch("core.mineru_api._build_chunk_pdf", side_effect=self._fake_build(limit // 8)), \
             patch("core.mineru_api.MAX_FILE_BYTES", limit), \
             patch("core.mineru_api._parse_zip", return_value={0: "md"}), \
             patch("core.mineru_api._safe_remove"):
            pages = c._extract_chunk("book.pdf", [1, 2])

        self.assertEqual(pages, {1: "md", 2: ""})
        self.assertEqual(c._poll_batch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
