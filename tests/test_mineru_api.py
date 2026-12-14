"""MinerU 云客户端单元测试（不碰真实 API，全部本地/mock）。"""

import base64
import io
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.mineru_api import (MinerUApiError, MinerUCancelled, MinerUClient,
                             _build_chunk_pdf, _chunk_ranges, _parse_zip,
                             _ProgressFile)

# 1×1 透明 GIF：落盘/内嵌的测试要真图字节（_store_images 认魔数，epubcheck 认格式）
TINY_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")

API_KEY = "sk-test"


def _make_zip(payload: dict, name="content_list_v2.json") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, json.dumps(payload))
    return buf.getvalue()

class UploadHeartbeatTests(unittest.TestCase):
    """上传心跳（2026-11-25）：传的过程中要能在日志里看见进度，而不是只在结束时有一行。"""

    def test_len_reports_real_size_for_content_length(self):
        # requests 的 super_len 依赖 __len__ 算 Content-Length，包一层不能丢
        buf = io.BytesIO(b"x" * 100)
        self.assertEqual(len(_ProgressFile(buf, 100, "a.pdf")), 100)

    def test_heartbeat_logged_while_reading(self):
        data = b"x" * 1024
        body = _ProgressFile(io.BytesIO(data), len(data), "a.pdf", every_sec=0)
        with self.assertLogs("core.mineru_api", level="INFO") as cm:
            while body.read(256):
                pass
        self.assertTrue(any("MinerU 上传中 a.pdf" in line for line in cm.output))
        self.assertTrue(any("100%" in line for line in cm.output))


class PollHeartbeatTests(unittest.TestCase):
    """轮询期可观测性（2026-11-25）：等结果的几十分钟里必须能看出「在排队」还是「已死」。"""

    class _Clock:
        """假时钟：sleep 只推进时间，不真等——否则这条测试要跑满 task_timeout。"""

        def __init__(self):
            self.now = 1000.0

        def time(self):
            return self.now

        def sleep(self, sec):
            self.now += max(float(sec), 0.001)

    @staticmethod
    def _resp(state):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"data": {"extract_result": [{"state": state}]}}
        return resp

    def test_pending_logs_state_and_warns_not_scheduled(self):
        clock = self._Clock()
        c = MinerUClient(api_key=API_KEY, poll_interval=10,
                         poll_max_interval=10, task_timeout=1000)
        c._session = MagicMock()
        c._session.get.return_value = self._resp("pending")
        with patch("core.mineru_api.time", clock):
            with self.assertLogs("core.mineru_api", level="INFO") as cm:
                with self.assertRaises(MinerUApiError) as ctx:
                    c._poll_batch("batch-abc")
        joined = "\n".join(cm.output)
        self.assertIn("MinerU 解析中 batch-abc", joined, "必须有周期性状态心跳")
        self.assertIn("state=pending", joined)
        self.assertIn("疑似该 Key/账号不被调度", joined,
                      "连续 pending 超过 5 分钟要能指向坑点 67①，而不是干等")
        self.assertEqual(ctx.exception.error_type, "timeout")
        # pending 硬放弃（2026-11-25）：5 分钟不进 running 就放弃，不再等满总超时。
        # 消息必须带 batch id——事后能直接拿它去查云端。
        self.assertIn("batch-abc", str(ctx.exception))
        self.assertIn("pending", str(ctx.exception))
        self.assertIn("300", str(ctx.exception), "应写明 pending 放弃阈值")

    def test_running_does_not_trigger_not_scheduled_warning(self):
        """state=running 说明确实在解析，只是慢——不能误报「不被调度」。"""
        clock = self._Clock()
        c = MinerUClient(api_key=API_KEY, poll_interval=10,
                         poll_max_interval=10, task_timeout=400)
        c._session = MagicMock()
        c._session.get.return_value = self._resp("running")
        with patch("core.mineru_api.time", clock):
            with self.assertLogs("core.mineru_api", level="INFO") as cm:
                with self.assertRaises(MinerUApiError):
                    c._poll_batch("batch-run")
        joined = "\n".join(cm.output)
        self.assertIn("state=running", joined)
        self.assertNotIn("不被调度", joined)


class KeyRotationTests(unittest.TestCase):
    """Key 池轮换（2026-11-25）：只在 key 级故障时换，服务端故障绝不换。"""

    def test_pool_from_explicit_list(self):
        c = MinerUClient(api_keys=["k1", "k2", "k3"])
        self.assertEqual(c.api_keys, ["k1", "k2", "k3"])
        self.assertEqual(c.api_key, "k1")
        self.assertTrue(c.available)

    def test_pool_from_env_comma_separated(self):
        with patch.dict(os.environ, {"MINERU_API_KEYS": "a, b ,c"}):
            c = MinerUClient()
        self.assertEqual(c.api_keys, ["a", "b", "c"])

    def test_single_key_env_still_works(self):
        env = {"MINERU_API_KEYS": "", "MINERU_API_KEY": "solo"}
        with patch.dict(os.environ, env):
            c = MinerUClient()
        self.assertEqual(c.api_keys, ["solo"])

    def test_rotate_moves_to_next_key(self):
        c = MinerUClient(api_keys=["k1", "k2"])
        self.assertTrue(c._rotate_key("auth_error"))
        self.assertEqual(c.api_key, "k2")

    def test_rotate_wraps_around(self):
        c = MinerUClient(api_keys=["k1", "k2"])
        c._rotate_key("x")
        c._rotate_key("x")
        self.assertEqual(c.api_key, "k1")

    def test_single_key_cannot_rotate(self):
        c = MinerUClient(api_keys=["only"])
        self.assertFalse(c._rotate_key("auth_error"))
        self.assertEqual(c.api_key, "only")

    def test_dead_key_is_skipped_and_marked(self):
        c = MinerUClient(api_keys=["k1", "k2"])
        c._mark_key_dead("quota_error")
        self.assertEqual(c.api_key, "k2")
        self.assertIn(0, c._dead_keys)

    def test_all_keys_dead_means_unavailable(self):
        c = MinerUClient(api_keys=["k1", "k2"])
        c._dead_keys.add(0)
        c._dead_keys.add(1)
        self.assertFalse(c.available)

    def test_key_level_errors_defined(self):
        from core.mineru_api import _KEY_LEVEL_ERRORS
        self.assertIn("auth_error", _KEY_LEVEL_ERRORS)
        self.assertIn("quota_error", _KEY_LEVEL_ERRORS)
        # 服务端级故障绝不在换 key 名单里（11-24：两把 key 同时 pending = 服务端停摆）
        for t in ("timeout", "server_error", "rate_limited", "unknown_mineru_error"):
            self.assertNotIn(t, _KEY_LEVEL_ERRORS)

    def test_fingerprint_never_shows_full_key(self):
        c = MinerUClient(api_keys=["sk-SECRETVALUE1234567890"])
        self.assertNotIn("SECRETVALUE", c.key_fingerprint)
        self.assertTrue(c.key_fingerprint.startswith("sk-SECRE"))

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

    # ── MinerU 没解析出来的表格页：必须落空串（交逐页兜底），不能拼出假正文 ──

    def test_empty_table_block_yields_empty_not_garbage(self):
        """空表块的正文是空串，不是 'images/simple_table' / 'table' 这种字段拼接物。

        实测（fid 824 方剂学、822 中医内科学）：扫描版表格页 MinerU 会返回
        **没有任何正文**的表块（v2: html 为空、image_source.path 只有 "images/"；
        v1: 无 table_body）。原先递归遍历所有 value，把这些结构字段拼成了页面正文，
        4~19 个字符又太短、绕过质量门，于是整页表格内容静默丢失。
        """
        v2 = _make_zip([[
            {"type": "table", "bbox": [88, 116, 902, 905], "content": {
                "image_source": {"path": "images/"}, "table_caption": [], "table_footnote": [],
                "html": "", "table_type": "simple_table", "table_nest_level": 1}},
            {"type": "page_number", "content": {"page_number_content": [
                {"type": "text", "content": "315"}]}},
        ]])
        self.assertEqual(_parse_zip(v2), {0: ""})  # 空 → 调用方视同未返回，走逐页兜底

        v1 = _make_zip([
            {"type": "table", "page_idx": 0, "img_path": "",
             "table_caption": [], "table_footnote": [], "bbox": [1, 2, 3, 4]},
        ], name="content_list.json")
        self.assertEqual(_parse_zip(v1), {0: ""})

    def test_parsed_table_not_prefixed_with_image_path(self):
        """解析成功的表：正文就是表格 HTML，不带 image_source 的裸路径前缀。"""
        zip_bytes = _make_zip([[
            {"type": "table", "content": {
                "image_source": {"path": "images/0254004b.jpg"},
                "table_caption": [], "table_footnote": [],
                "html": "<table><tr><td>清热剂</td></tr></table>"}},
        ]])
        self.assertEqual(_parse_zip(zip_bytes)[0], "<table><tr><td>清热剂</td></tr></table>")

    def test_page_aside_text_is_furniture(self):
        """v2 的 page_aside_text（侧栏「第四部分」）是版式噪声，不该变成页面正文。"""
        zip_bytes = _make_zip([[
            {"type": "page_aside_text", "content": {"page_aside_text_content": [
                {"type": "text", "content": "第四部分"}]}},
            {"type": "table", "content": {"image_source": {"path": "images/"}, "html": ""}},
        ]])
        self.assertEqual(_parse_zip(zip_bytes), {0: ""})

        v1_aside = _make_zip([
            {"type": "aside_text", "page_idx": 0, "text": "第四部分"},
        ], name="content_list.json")
        self.assertEqual(_parse_zip(v1_aside), {0: ""})

    # ── 行内公式：latex 字段必须变成 $..$，结构字段不得粘进正文 ──

    def test_inline_equation_keeps_dollar_delimiters(self):
        """公式条目 {latex, text_format, path} → $..$，且不粘 'latex'/'images/x' 噪声。

        实测（2026-11-29，fid 2435/2438 等 42 本）：每个公式后面都粘着
        `lateximages/07189c76`，全库 mineru 页 `$` 计数为 0——公式在入库前就
        失去了定界符，输出层只能把 `\\frac` 当噪声删掉。
        """
        zip_bytes = _make_zip([[
            {"type": "paragraph", "content": {"paragraph_content": [
                {"type": "text", "content": "能量 "},
                {"type": "equation", "latex": "\\frac{1}{2}mv^{2}",
                 "text_format": "latex", "path": "images/07189c76.jpg"},
                {"type": "text", "content": " 守恒。"},
            ]}},
        ]])
        page = _parse_zip(zip_bytes)[0]
        self.assertIn("$\\frac{1}{2}mv^{2}$", page)
        self.assertNotIn("latex", page)
        self.assertNotIn("images/07189c76", page)

    def test_block_equation_wrapped_once(self):
        """块级 equation 输出 $$..$$，不能出现 $$$（_walk_text 已包过一层 $）。"""
        zip_bytes = _make_zip([[
            {"type": "equation", "latex": "p_{M}(x) = \\inf_{\\alpha>0} \\alpha"},
        ]])
        page = _parse_zip(zip_bytes)[0]
        self.assertEqual(page, "$$p_{M}(x) = \\inf_{\\alpha>0} \\alpha$$")
        self.assertNotIn("$$$", page)

    def test_struct_fields_do_not_leak_without_latex(self):
        """没有 latex 字段时，text_format/path 也不许当正文。"""
        zip_bytes = _make_zip([[
            {"type": "text", "text": "正常正文"},
            {"type": "text", "text_format": "latex", "path": "images/a.jpg"},
        ]])
        page = _parse_zip(zip_bytes)[0]
        self.assertIn("正常正文", page)
        self.assertNotIn("images/a.jpg", page)

    # ── v2 页号是位置推出来的：页数对不上就必须改走 v1，不能整体错位 ──

    def _both_lists_zip(self):
        """同一个 ZIP 同时含 v2（少一页）与 v1（三页，块自带 page_idx）。"""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("x_content_list_v2.json", json.dumps([
                [{"type": "paragraph", "content": {"paragraph_content": [
                    {"type": "text", "content": "v2 第一页"}]}}],
                [{"type": "paragraph", "content": {"paragraph_content": [
                    {"type": "text", "content": "v2 第二页"}]}}],
            ]))
            zf.writestr("x_content_list.json", json.dumps([
                {"type": "text", "page_idx": 0, "text": "v1 第一页"},
                {"type": "text", "page_idx": 1, "text": "v1 第二页"},
                {"type": "text", "page_idx": 2, "text": "v1 第三页"},
            ]))
        return buf.getvalue()

    def test_v2_page_count_mismatch_prefers_v1(self):
        zip_bytes = self._both_lists_zip()
        pages = _parse_zip(zip_bytes, expected_pages=3)
        self.assertEqual(pages, {0: "v1 第一页", 1: "v1 第二页", 2: "v1 第三页"})

    def test_v2_page_count_match_keeps_v2(self):
        zip_bytes = self._both_lists_zip()
        self.assertEqual(_parse_zip(zip_bytes, expected_pages=2)[0], "v2 第一页")

    def test_v2_page_count_mismatch_without_v1_raises(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("x_content_list_v2.json", json.dumps([
                [{"type": "paragraph", "content": {"paragraph_content": [
                    {"type": "text", "content": "只有一页"}]}}],
            ]))
        with self.assertRaises(MinerUApiError):
            _parse_zip(buf.getvalue(), expected_pages=3)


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
        batch_id, url, key_used = c._request_upload_urls("demo.pdf", "abc")
        self.assertEqual(batch_id, "b1")
        self.assertEqual(url, "https://up/1")
        # 建任务用的 key 要回传：轮询必须钉在同一把上（跨账号查会 code=-60012）。
        # 比的是「实际发出去的 Authorization」——测试进程可能已被 conftest 灌入
        # 真实 MINERU_API_KEYS，不能假设池里就是 API_KEY。
        sent = c._session.post.call_args.kwargs["headers"]["Authorization"]
        self.assertEqual(sent, f"Bearer {key_used}")
        payload = c._session.post.call_args.kwargs["json"]
        self.assertEqual(payload["files"][0]["name"], "demo.pdf")
        self.assertEqual(payload["model_version"], "vlm")

    def test_poll_batch_uses_owner_key(self):
        """轮询钉在提交 key 上，不随 _key_index 漂移（2026-12-01 fb5099de 事故）。"""
        c = MinerUClient(api_keys=["k1", "k2"])
        c._session = MagicMock()
        done = MagicMock(status_code=200)
        done.json.return_value = {"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://zip/1"}]}}
        c._session.get.return_value = done
        c._poll_batch("b1", owner_key="k2")
        auth = c._session.get.call_args.kwargs["headers"]["Authorization"]
        self.assertEqual(auth, "Bearer k2")

    def test_poll_batch_key_error_marks_dead_without_switching(self):
        """归属 key 鉴权失败：判死它，但不拿别的 key 继续查这个 batch。"""
        c = MinerUClient(api_keys=["k1", "k2"])
        c._session = MagicMock()
        c._session.get.return_value = MagicMock(status_code=401, text="unauthorized")
        with self.assertRaises(MinerUApiError) as ctx:
            c._poll_batch("b1", owner_key="k1")
        self.assertEqual(ctx.exception.error_type, "auth_error")
        self.assertIn("batch b1", str(ctx.exception))
        self.assertIn(0, c._dead_keys)
        # 只打了一次接口：没换 k2 接着轮询
        self.assertEqual(c._session.get.call_count, 1)

    def test_poll_batch_nonzero_code_raises_task_not_found(self):
        """HTTP 200 + code=-60012 是「任务不属于本 key」，必须立刻失败而不是干等。"""
        c = MinerUClient(api_keys=["k1", "k2"])
        c._session = MagicMock()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"code": -60012, "msg": "task not found or expire"}
        c._session.get.return_value = resp
        with patch("core.mineru_api.time.sleep") as sleep:
            with self.assertRaises(MinerUApiError) as ctx:
                c._poll_batch("b1", owner_key="k2")
        self.assertEqual(ctx.exception.error_type, "task_not_found")
        self.assertIn("-60012", str(ctx.exception))
        self.assertEqual(sleep.call_count, 0)
        self.assertEqual(c._session.get.call_count, 1)

    def test_fetch_submission_resolves_owner_key(self):
        """恢复取回：第一把 key 看不到就换下一把探测，命中后用该 key 轮询。"""
        c = MinerUClient(api_keys=["k1", "k2"])
        c._session = MagicMock()
        not_found = MagicMock(status_code=200)
        not_found.json.return_value = {"code": -60012, "msg": "task not found or expire"}
        done = MagicMock(status_code=200)
        done.json.return_value = {"code": 0, "data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://zip/1"}]}}
        c._session.get.side_effect = [not_found, done, done]
        c._download_zip = MagicMock(return_value=b"zip")
        with patch("core.mineru_api._parse_zip_with_images",
                   return_value=({0: "md"}, {})):
            out = c.fetch_submission("b1", [7])
        self.assertEqual(out, {7: "md"})
        auths = [call.kwargs["headers"]["Authorization"]
                 for call in c._session.get.call_args_list]
        self.assertEqual(auths, ["Bearer k1", "Bearer k2", "Bearer k2"])

    def test_fetch_submission_no_key_owns_batch(self):
        """所有 key 都看不到这个 batch：报 task_not_found，不空转。"""
        c = MinerUClient(api_keys=["k1", "k2"])
        c._session = MagicMock()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"code": -60012, "msg": "task not found or expire"}
        c._session.get.return_value = resp
        with self.assertRaises(MinerUApiError) as ctx:
            c.fetch_submission("b1", [7])
        self.assertEqual(ctx.exception.error_type, "task_not_found")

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
        """多块并行：两块各 sleep 0.3s，总耗时应远小于串行的 0.6s。

        在飞上限必须显式放开（默认 1 = 账号串行）；这一条测的是「块内并行」
        这个能力本身还存在，不是默认行为。
        """
        import threading
        import time as _time

        c = MinerUClient(api_key=API_KEY, chunk_pages=2, max_concurrent=2,
                         max_inflight=2)
        barrier = threading.Barrier(2, timeout=5)

        def fake_extract(pdf_path, chunk, assets_dir=None):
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
        m.assert_called_once_with("book.pdf", [1], None)

    def test_max_concurrent_wired_from_adapter(self):
        """engine 的 max_concurrent 必须透传到 client（之前只喂给空转的 limiter）。"""
        from core.mineru_cloud_adapter import MinerUCloudEngine
        eng = MinerUCloudEngine(api_key=API_KEY, max_concurrent=3)
        self.assertEqual(eng.client.max_concurrent, 3)

    def test_no_api_key_raises(self):
        # 显式清空两个环境变量：同进程其他测试可能 import main 触发 load_env 注入真实 key；
        # 2026-11-25 起池（MINERU_API_KEYS）优先于单 key，只清 MINERU_API_KEY 会漏
        with patch.dict(os.environ, {"MINERU_API_KEY": "", "MINERU_API_KEYS": ""},
                        clear=False):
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


class TimeoutCooldownTests(unittest.TestCase):
    """一次任务超时已经值 20 分钟墙钟：冷却不能只有 30 秒（2026-11-25 实测）。"""

    def _engine(self):
        from core.mineru_cloud_adapter import MinerUCloudEngine
        return MinerUCloudEngine(api_key=API_KEY)

    def test_first_timeout_cools_down_at_least_probe_window(self):
        e = self._engine()
        e._mark_failure("timeout")
        self.assertFalse(e.available, "超时后必须立刻停用云端，下一本书才不白等")
        remaining = e._cooldown_until - time.time()
        self.assertGreaterEqual(remaining, e.probe_task_timeout_sec - 5,
                                "首次超时的冷却至少按探测轮询上限算，不能是 30s")

    def test_streak_escalates_but_capped(self):
        e = self._engine()
        for _ in range(6):
            e._mark_failure("timeout")
        remaining = e._cooldown_until - time.time()
        self.assertLessEqual(remaining, e.timeout_cooldown_cap_sec + 5,
                             "连续超时只能指数退避到封顶，不能无限增长")

    def test_success_resets_streak(self):
        e = self._engine()
        e._mark_failure("timeout")
        e._exit_probe_mode()
        self.assertEqual(e._timeout_streak, 0)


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

    def test_network_error_type_survives_whitelist(self):
        """network_error 不能被白名单改写成 unknown——那会命中不了任何
        冷却分支，等于「每本书都白跑一次完整上传往返才失败」（10-10 排查）。"""
        from core.mineru_cloud_adapter import _KNOWN_ERROR_TYPES
        for et in ("network_error", "endpoint_error", "sensitive_content",
                   "unknown_mineru_error", "cancelled"):
            self.assertIn(et, _KNOWN_ERROR_TYPES)

    def test_partial_success_still_trips_quota_cooldown(self):
        """多块书里有一块额度打满 → 必须立刻冷却，不能等整本全灭才发现。"""
        e = self._engine()
        e.client.parse_pdf = MagicMock(return_value=(
            {1: "md"},
            {2: "quota_error: 今日额度已用尽"},
        ))
        res = e.ocr_document("book.pdf", [1, 2])
        self.assertTrue(res["ok"], "有一页成功仍算部分成功")
        self.assertFalse(e.available, "同批出现 quota_error 必须立刻止损")

    def test_partial_success_trips_auth_stop(self):
        e = self._engine()
        e.client.parse_pdf = MagicMock(return_value=(
            {1: "md"}, {2: "auth_error: token 无效"},
        ))
        e.ocr_document("book.pdf", [1, 2])
        self.assertEqual(e._fatal_error, "auth_error")

    def test_unavailable_early_return_records_zero_submission(self):
        """引擎不可用时一次 API 都没发，不能算进已用额度（虚高）。"""
        e = self._engine()
        e._mark_failure("auth_error")  # 触发 available=False
        e.ocr_document("book.pdf", [1, 2])
        usage = e.take_usage()
        self.assertEqual(usage[0]["extra"]["chunks"], 0)

    def test_cancel_does_not_cooldown(self):
        """用户中断不是故障：不得冷却、不得永久停摆。"""
        e = self._engine()
        e._mark_failure("cancelled")
        self.assertTrue(e.available)
        self.assertIsNone(e._fatal_error)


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

        def _poll(_batch_id, *_args, **_kwargs):
            # *_args/**kwargs：_extract_chunk 还会传提交记录与归属 key，替身不关心
            base = next(bases)[0]
            return {"full_zip_url": f"https://z/{base}"}

        c._poll_batch = MagicMock(side_effect=_poll)
        c._download_zip = MagicMock(side_effect=lambda url: url.encode())
        limit = 3 * 1024 * 1024  # 每页 1MB → 4 页=4MB 超限，2 页=2MB 合规

        with patch("core.mineru_api._build_chunk_pdf", side_effect=self._fake_build(limit // 3)), \
             patch("core.mineru_api.MAX_FILE_BYTES", limit), \
             patch("core.mineru_api._parse_zip",
                   side_effect=lambda z, **kw: {i: f"md-{z.decode()}-{i}" for i in range(2)}), \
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

    def test_submission_counter_tracks_chunks_and_retries(self):
        """实际提交份数（含重试重传）要被数出来——计费按份，usage 按文档记一条。"""
        c = self._client()
        c._poll_batch = MagicMock(return_value={"full_zip_url": "https://z/1"})
        c._download_zip = MagicMock(return_value=b"zip")
        limit = 1024 * 1024 * 1024  # 放很大，强制走「按页数切块」路径
        with patch("core.mineru_api._build_chunk_pdf", side_effect=self._fake_build(1024)), \
             patch("core.mineru_api.MAX_FILE_BYTES", limit), \
             patch("core.mineru_api._parse_zip", return_value={}), \
             patch("core.mineru_api._safe_remove"):
            c.parse_pdf("book.pdf", [1, 2, 3])  # chunk_pages 默认 190 → 单块
        self.assertEqual(c.submissions_this_call, 1, "单块 = 1 份")

        c2 = MinerUClient(api_key=API_KEY, chunk_pages=2)  # [1,2] / [3] 两块
        c2._request_upload_urls = MagicMock(return_value=("b", "https://up/1", API_KEY))
        c2._upload_file = MagicMock()
        c2._poll_batch = MagicMock(return_value={"full_zip_url": "https://z/1"})
        c2._download_zip = MagicMock(return_value=b"zip")
        with patch("core.mineru_api._build_chunk_pdf", side_effect=self._fake_build(1024)), \
             patch("core.mineru_api._parse_zip", return_value={}), \
             patch("core.mineru_api._safe_remove"):
            c2.parse_pdf("book.pdf", [1, 2, 3])
        self.assertEqual(c2.submissions_this_call, 2, "两块 = 2 份，不是 1")

    def test_submission_ids_survive_poll_timeout(self):
        c = self._client()
        c._request_upload_urls = MagicMock(return_value=("batch-123", "https://up/1", API_KEY))
        c._upload_file = MagicMock()
        c._poll_batch = MagicMock(side_effect=MinerUApiError("poll timed out", "timeout"))
        with patch("core.mineru_api._build_chunk_pdf", side_effect=self._fake_build(1024)), \
             patch("core.mineru_api.MAX_FILE_BYTES", 1024 * 1024 * 1024), \
             patch("core.mineru_api._safe_remove"):
            pages, errors = c.parse_pdf("book.pdf", [1])

        self.assertEqual(pages, {})
        self.assertTrue(errors[1].startswith("timeout:"))
        self.assertEqual(c.submission_ids_this_call, ["batch-123"])

    def test_submission_ids_are_isolated_between_concurrent_calls(self):
        c = MinerUClient(api_key=API_KEY, max_concurrent=1)
        gate = Barrier(2)

        def extract(path, chunk, assets_dir=None):
            c.submission_ids_this_call.append(path)
            gate.wait(timeout=2)
            return {chunk[0]: "md"}

        def parse(path):
            pages, errors = c.parse_pdf(path, [1])
            return pages, errors, list(c.submission_ids_this_call)

        with ThreadPoolExecutor(max_workers=2) as pool:
            with patch.object(c, "_extract_chunk", side_effect=extract):
                left = pool.submit(parse, "left.pdf")
                right = pool.submit(parse, "right.pdf")
                left_result = left.result(timeout=3)
                right_result = right.result(timeout=3)

        self.assertEqual(left_result[2], ["left.pdf"])
        self.assertEqual(right_result[2], ["right.pdf"])

    def test_submit_attempt_counted_before_job_id(self):
        """建任务请求已发出、响应却丢了：拿不到 batch_id 也必须记成「已提交」。

        计费边界是「请求已发出」——服务端此时可能已建出任务并扣掉一份额度，
        上层若据此判「没提交」就会再传第二家（双倍计费）。
        """
        c = self._client()
        c._request_upload_urls = MagicMock(
            side_effect=MinerUApiError("读响应超时", "timeout"))
        with patch("core.mineru_api._build_chunk_pdf", side_effect=self._fake_build(1024)), \
             patch("core.mineru_api._safe_remove"):
            pages, errors = c.parse_pdf("book.pdf", [1])

        self.assertEqual(pages, {})
        self.assertTrue(errors[1].startswith("timeout:"))
        self.assertEqual(c.submit_attempts_this_call, 1, "请求发出即算一次提交尝试")
        self.assertEqual(c.submission_ids_this_call, [], "响应丢了，没有 batch_id")

    def test_adapter_marks_submitted_when_only_attempt_is_known(self):
        from core.mineru_cloud_adapter import MinerUCloudEngine

        engine = MinerUCloudEngine(api_key=API_KEY)

        def lost_response(*_args, **_kwargs):
            engine.client.submit_attempts_this_call = 1
            raise MinerUApiError("读响应超时", "timeout")

        with patch.object(engine.client, "parse_pdf", side_effect=lost_response):
            result = engine.ocr_document("book.pdf", [1])

        self.assertTrue(result["submitted"], "只有尝试、没有 ID 也算已提交")
        self.assertEqual(result["submission_ids"], [])

    def test_adapter_returns_submission_metadata_after_poll_failure(self):
        from core.mineru_cloud_adapter import MinerUCloudEngine

        engine = MinerUCloudEngine(api_key=API_KEY)

        def fail_after_submit(*_args, **_kwargs):
            engine.client.submission_ids_this_call = ["batch-456"]
            raise MinerUApiError("poll timed out", "timeout")

        with patch.object(engine.client, "parse_pdf", side_effect=fail_after_submit):
            result = engine.ocr_document("book.pdf", [1])

        self.assertTrue(result["submitted"])
        self.assertEqual(result["submission_ids"], ["batch-456"])


class SplitResilienceTests(unittest.TestCase):
    """体积二分重切的健壮性：一侧坏掉不能连坐另一侧。"""

    def _client(self):
        c = MinerUClient(api_key=API_KEY)
        c._request_upload_urls = MagicMock(return_value=("b", "https://up/1", API_KEY))
        c._upload_file = MagicMock()
        c._poll_batch = MagicMock(return_value={"full_zip_url": "https://z/1"})
        c._download_zip = MagicMock(return_value=b"zip")
        return c

    def test_one_half_failing_keeps_other_half_pages(self):
        """左半有个单页超限 → 抛错；右半完全合规，必须照样出结果。"""
        c = self._client()

        def _build(_pdf, chunk):
            import tempfile
            # 每页 2MB（[2] 特殊：单页就 4MB，必定超 3MB 上限）
            huge = 4 * 1024 * 1024 if chunk == [2] else 2 * 1024 * 1024 * len(chunk)
            fd, path = tempfile.mkstemp(suffix=".pdf")
            os.write(fd, b"\0" * huge)
            os.close(fd)
            return path

        with patch("core.mineru_api._build_chunk_pdf", side_effect=_build), \
             patch("core.mineru_api.MAX_FILE_BYTES", 3 * 1024 * 1024), \
             patch("core.mineru_api._parse_zip", return_value={}), \
             patch("core.mineru_api._safe_remove"):
            pages, errors = c.parse_pdf("book.pdf", [1, 2, 3, 4])

        self.assertEqual(sorted(pages), [1, 3, 4],
                         "右半 [3,4] 与左半合规页 [1] 的结果必须保住")
        self.assertEqual(sorted(errors), [2], "只有真正超限的那页记 error")
        self.assertTrue(errors[2].startswith("bad_request:"))

    def test_page_idx_missing_raises_instead_of_collapsing_to_page0(self):
        """块缺 page_idx → 抛 invalid_response，不能全塌到第 0 页。

        塌到 0 会让「第 1 页 = 整本书正文、其余页空串」，每页都有内容、
        质量门还过得去 → 静默产出一本错位的书。
        """
        zip_bytes = _make_zip([{"type": "text", "text": "无页码的正文"}],
                              name="content_list.json")
        with self.assertRaises(MinerUApiError) as ctx:
            _parse_zip(zip_bytes)
        self.assertEqual(ctx.exception.error_type, "invalid_response")

    def test_out_of_range_page_index_raises(self):
        """返回的页基准是 1 基/块外页 → 抛错，别整体错位一页照发。"""
        c = self._client()
        c._poll_batch = MagicMock(return_value={"full_zip_url": "https://z/1"})
        c._download_zip = MagicMock(return_value=b"zip")
        with patch("core.mineru_api._build_chunk_pdf", return_value="dummy.pdf"), \
             patch("core.mineru_api._file_size", return_value=1024), \
             patch("core.mineru_api._parse_zip", return_value={1: "a", 2: "b"}), \
             patch("core.mineru_api._safe_remove"):
            with self.assertRaises(MinerUApiError) as ctx:
                c._extract_chunk("book.pdf", [1, 2])
        self.assertEqual(ctx.exception.error_type, "invalid_response")
        self.assertIn("越界", str(ctx.exception))

    def test_timeout_is_not_retried(self):
        """轮询超时已等满 task_timeout，再重试就是单块 3×20 分钟且零进度。"""
        c = self._client()
        c._poll_batch = MagicMock(
            side_effect=MinerUApiError("MinerU 任务轮询超时（1200s）", "timeout"))
        with patch("core.mineru_api._build_chunk_pdf", return_value="dummy.pdf"), \
             patch("core.mineru_api._file_size", return_value=1024), \
             patch("core.mineru_api._safe_remove"), \
             patch("core.mineru_api.time.sleep"):
            with self.assertRaises(MinerUApiError):
                c._extract_chunk("book.pdf", [1])
        self.assertEqual(c._poll_batch.call_count, 1, "超时不重试")

    def test_cancel_check_aborts_polling(self):
        """用户点「跳过/停止」→ 轮询中途中断，且类型为 cancelled 不重试。"""
        c = MinerUClient(api_key=API_KEY, cancel_check=lambda: True)
        c._request_upload_urls = MagicMock(return_value=("b", "https://up/1", API_KEY))
        c._upload_file = MagicMock()
        c._session.get = MagicMock(return_value=MagicMock(status_code=200, json=lambda: {
            "data": {"extract_result": [{"state": "running"}]}}))
        with patch("core.mineru_api.time.sleep"):
            with self.assertRaises(MinerUCancelled) as ctx:
                c._poll_batch("b1")
        self.assertEqual(ctx.exception.error_type, "cancelled")


class UploadTimeoutAndSplitTests(unittest.TestCase):
    """2026-10-10 实测（27学霸笔记—方剂学 160 页 / 354MB → 二分两半各 ~180MB）：
    固定写超时 (30, 600) 下两半都在 ~5.4 分钟后报
    ``('Connection aborted.', TimeoutError('The write operation timed out'))``，
    整块被判死 → 160 页全退回本地逐页慢爬（每页 ~7s 且带表格转义垃圾）。
    """

    def test_upload_timeout_grows_with_size_but_stays_bounded(self):
        c = MinerUClient(api_key=API_KEY)
        small = c._upload_timeout(1 * 1024 * 1024)
        big = c._upload_timeout(180 * 1024 * 1024)
        self.assertEqual(small[1], c._UPLOAD_MIN_TIMEOUT, "小文件给下限就够")
        self.assertGreater(big[1], 600, "180MB 必须比原来固定的 600s 更宽")
        self.assertLessEqual(big[1], c._UPLOAD_MAX_TIMEOUT, "再慢也要封顶")

    def test_upload_streams_file_object_not_whole_bytes(self):
        """180MB 读进内存在多块并行时会顶爆内存；文件对象仍带 Content-Length。"""
        c = MinerUClient(api_key=API_KEY)
        seen = {}

        def _put(url, data=None, timeout=None, proxies=None):
            seen["data"], seen["timeout"] = data, timeout
            return MagicMock(status_code=200)

        c._session.put = MagicMock(side_effect=_put)
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".pdf")
        try:
            os.write(fd, b"\0" * 4096)
            os.close(fd)
            c._upload_file("https://up/1", path)
        finally:
            os.unlink(path)
        # 仍是流式：传的是包装后的文件对象（带 __len__ 让 requests 算 Content-Length），
        # 不是把整块读成 bytes（2026-11-25 加进度心跳后包了一层）。
        self.assertIsInstance(seen["data"], _ProgressFile, "必须流式发送文件对象")
        self.assertEqual(len(seen["data"]), 4096)
        self.assertEqual(seen["timeout"], c._upload_timeout(4096))

    def test_upload_failure_error_carries_size_and_elapsed(self):
        """失败信息要能定性「链路慢」还是「云端不收」——带体积与等待时长。"""
        c = MinerUClient(api_key=API_KEY)
        c._session.put = MagicMock(side_effect=OSError("write timed out"))
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".pdf")
        try:
            os.write(fd, b"\0" * 4096)
            os.close(fd)
            with self.assertRaises(MinerUApiError) as ctx:
                c._upload_file("https://up/1", path)
        finally:
            os.unlink(path)
        self.assertIn("0MB", str(ctx.exception))
        self.assertIn("已等", str(ctx.exception))

    def _client(self):
        c = MinerUClient(api_key=API_KEY)
        c._request_upload_urls = MagicMock(return_value=("b", "https://up/1", API_KEY))
        c._poll_batch = MagicMock(return_value={"full_zip_url": "https://z/1"})
        c._download_zip = MagicMock(return_value=b"zip")
        return c

    def test_big_chunk_upload_failure_splits_instead_of_rewaiting(self):
        """大块上传失败 → 切半，而不是把同一段超时再等一遍。"""
        c = self._client()
        c._upload_file = MagicMock(side_effect=[
            MinerUApiError("上传失败（180MB，已等 1800s，写超时上限 1800s）: timed out",
                           "network_error"),
            MagicMock(), MagicMock(),
        ])
        size = 180 * 1024 * 1024  # 超过切分阈值、但在 200MB 硬上限内
        with patch("core.mineru_api._build_chunk_pdf", return_value="dummy.pdf"), \
             patch("core.mineru_api._file_size", return_value=size), \
             patch("core.mineru_api._parse_zip", return_value={0: "a", 1: "b"}), \
             patch("core.mineru_api._safe_remove"), \
             patch("core.mineru_api.time.sleep"):
            pages = c._extract_chunk("book.pdf", [1, 2, 3, 4])
        self.assertEqual(sorted(pages), [1, 2, 3, 4], "两半的结果都要保住")
        self.assertEqual(c._poll_batch.call_count, 2, "只重新解析两半，不重跑整块")
        self.assertEqual(c._upload_file.call_count, 3, "整块 1 次 + 两半各 1 次")

    def test_small_chunk_upload_failure_retries_same_size(self):
        """小块（体积不是瓶颈）上传抖动照旧退避重试，不做无谓切分。"""
        c = self._client()
        c._upload_file = MagicMock(side_effect=[
            MinerUApiError("上传失败（2MB，已等 120s）: connection reset",
                           "network_error"),
            MagicMock(),
        ])
        with patch("core.mineru_api._build_chunk_pdf", return_value="dummy.pdf"), \
             patch("core.mineru_api._file_size", return_value=2 * 1024 * 1024), \
             patch("core.mineru_api._parse_zip", return_value={0: "a"}), \
             patch("core.mineru_api._safe_remove"), \
             patch("core.mineru_api.time.sleep"):
            pages = c._extract_chunk("book.pdf", [1, 2])
        self.assertEqual(pages, {1: "a", 2: ""})
        self.assertEqual(c._upload_file.call_count, 2)
        self.assertEqual(c._poll_batch.call_count, 1)


class ImageDeliveryTests(unittest.TestCase):
    """图片交付（引擎层）：块 → md 引用、按引用取字节、内容寻址落盘。

    MinerU 的图片名就是内容 sha256，ZIP 内路径 `images/<sha>.<ext>`。md 里落成
    `![](images/<sha>.<ext>)`，字节存到共享资产库 output/assets/images/。
    两个坑：①解析成功的表云端也会附一张裁剪图，落盘等于重复内容 → 只取 md 里
    真被引用的；②没解析出来的表块**只有图**，图能看、空页不能看 → 要落图。
    """

    SHA_A = "a" * 64
    SHA_B = "b" * 64

    def _zip_with_images(self, payload, images, name="content_list_v2.json"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(name, json.dumps(payload))
            for path, blob in images.items():
                zf.writestr(path, blob)
        return buf.getvalue()

    def test_image_block_yields_md_ref_with_caption(self):
        zb = self._zip_with_images([[
            {"type": "image",
             "content": {"image_source": {"path": f"images/{self.SHA_A}.jpg"},
                         "image_caption": [{"type": "text", "content": "图 1-1 示意图"}]}},
        ]], {f"images/{self.SHA_A}.jpg": b"JPEGDATA"})
        md = _parse_zip(zb)[0]
        self.assertEqual(md, f"![](images/{self.SHA_A}.jpg)\n\n图 1-1 示意图")

    def test_unparsed_table_with_crop_is_delivered_as_image(self):
        """空表块 + 云端给了整页裁剪图 → 落图（图里有表，空页里什么都没有）。"""
        zb = self._zip_with_images([[
            {"type": "table",
             "content": {"html": "", "image_source": {"path": f"images/{self.SHA_A}.jpg"}}},
        ]], {f"images/{self.SHA_A}.jpg": b"JPEGDATA"})
        self.assertEqual(_parse_zip(zb)[0], f"![](images/{self.SHA_A}.jpg)")

    def test_unparsed_table_without_crop_stays_empty(self):
        """空表块 + 空图路径（实测形态 `images/`）→ 仍落空串交逐页兜底。"""
        zb = self._zip_with_images([[
            {"type": "table", "content": {"html": "", "image_source": {"path": "images/"}}},
        ]], {})
        self.assertEqual(_parse_zip(zb)[0], "")

    def test_only_referenced_images_are_extracted(self):
        """只取 md 真引用到的图：未被引用的裁剪图不落盘（重复内容）。"""
        from core.mineru_api import _parse_zip_with_images
        zb = self._zip_with_images([[
            {"type": "paragraph", "content": {"paragraph_content": [
                {"type": "text", "content": "正文"}]}},
            {"type": "image",
             "content": {"image_source": {"path": f"images/{self.SHA_A}.jpg"}}},
        ]], {f"images/{self.SHA_A}.jpg": b"AAA", f"images/{self.SHA_B}.jpg": b"BBB"})
        md, images = _parse_zip_with_images(zb)
        self.assertIn(f"images/{self.SHA_A}.jpg", md[0])
        self.assertEqual(images, {0: {f"images/{self.SHA_A}.jpg": b"AAA"}})

    def test_store_images_is_content_addressed_and_idempotent(self):
        from core.mineru_api import _store_images
        ref = f"images/{self.SHA_A}.gif"
        with tempfile.TemporaryDirectory() as td:
            first = _store_images(td, {0: {ref: TINY_GIF}})
            second = _store_images(td, {0: {ref: TINY_GIF}})  # 同名同内容 → 跳过
            self.assertEqual((first, second), (1, 0))
            self.assertEqual((Path(td) / "images" / f"{self.SHA_A}.gif").read_bytes(),
                             TINY_GIF)

    def test_store_images_drops_non_image_bytes(self):
        """坏图/非图片不落盘：落进去 epubcheck 会 PKG-021 把整本判失败。

        引用因文件不存在在导出层被删掉，书照常交付——不能让一张坏图拖死交付线。
        """
        from core.mineru_api import _store_images
        ref = f"images/{self.SHA_A}.jpg"
        with tempfile.TemporaryDirectory() as td:
            written = _store_images(td, {0: {ref: b"not an image at all"}})
        self.assertEqual(written, 0)
        self.assertFalse((Path(td) / "images" / f"{self.SHA_A}.jpg").exists())

    def test_parse_pdf_threads_assets_dir_into_chunk(self):
        """assets_dir 必须一路传到真正落地的地方，否则图只在内存里存在过。"""
        c = MinerUClient(api_key=API_KEY)
        assets = os.path.join("root", "out", "assets")
        with patch("core.mineru_api._build_chunk_pdf", return_value="dummy.pdf"), \
             patch("core.mineru_api._file_size", return_value=1024), \
             patch.object(c, "_request_upload_urls", return_value=("b1", "u1", API_KEY)), \
             patch.object(c, "_upload_file"), patch.object(c, "_poll_batch",
                               return_value={"full_zip_url": "z"}), \
             patch.object(c, "_download_zip", return_value=b"ZIP"), \
             patch("core.mineru_api._parse_zip_with_images",
                   return_value=({0: "a"}, {0: {}})) as m, \
             patch("core.mineru_api._safe_remove"), \
             patch("core.mineru_api._store_images") as store:
            pages = c._extract_chunk("book.pdf", [1], assets_dir=assets)
        self.assertEqual(pages, {1: "a"})
        self.assertEqual(m.call_args.kwargs.get("expected_pages"), 1)
        store.assert_called_once()
        self.assertEqual(store.call_args.args[0], assets)


class AccountSerializationTests(unittest.TestCase):
    """账号级串行（2026-11-26）：同一账号任意时刻只允许一个任务在飞。

    背景：用户实测「服务端还没返回前一个文件的结果，就又上传下一个」，最后
    700+ 页全部失败。根因不是某一处并发参数，而是**没有任何账号级闸门**——
    多本书各持一个客户端，卡片 max_concurrent、块窗口、线程数都只在单实例内生效。
    """

    def setUp(self):
        from core.account_gate import reset_gates
        reset_gates()
        self.addCleanup(reset_gates)

    def _instrument(self, client, hold_sec=0.15):
        """把一次「上传→等结果→下载」换成可控的占位，记录并发峰值。"""
        import threading as _threading
        state = {"active": 0, "peak": 0, "events": []}
        lock = _threading.Lock()
        def enter(tag):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                state["events"].append(("start", tag))

        def leave(tag):
            with lock:
                state["active"] -= 1
                state["events"].append(("end", tag))

        def fake_upload(url, path):
            enter("upload")
            time.sleep(hold_sec)
            leave("upload")

        def fake_poll(batch_id, rec=None, **kw):
            enter("poll")
            time.sleep(hold_sec)
            leave("poll")
            return {"full_zip_url": "zip"}

        def fake_download(url):
            enter("download")
            time.sleep(hold_sec / 3)
            leave("download")
            return b"ZIP"

        client._request_upload_urls = MagicMock(return_value=("b1", "u1", API_KEY))
        client._upload_file = MagicMock(side_effect=fake_upload)
        client._poll_batch = MagicMock(side_effect=fake_poll)
        client._download_zip = MagicMock(side_effect=fake_download)
        return state

    def test_two_books_one_account_never_overlap(self):
        """两本书（两个客户端实例）同时开跑：同一账号的往返不得重叠。"""
        import threading as _threading
        books = [MinerUClient(api_key=API_KEY, chunk_pages=190, account="mineru-main"),
                 MinerUClient(api_key=API_KEY, chunk_pages=190, account="mineru-main")]
        states = [self._instrument(c) for c in books]

        def run(c):
            c._extract_chunk("book.pdf", [1])

        # patch 必须在主线程统一包住两个 worker：各线程各 patch 同一全局属性时，
        # 先退出的那个会把全局还原成真实现，另一个线程随即调用到真网络函数。
        with patch("core.mineru_api._build_chunk_pdf", return_value="d.pdf"), \
             patch("core.mineru_api._file_size", return_value=1024), \
             patch("core.mineru_api._parse_zip_with_images",
                   return_value=({0: "md"}, {})), \
             patch("core.mineru_api._safe_remove"):
            threads = [_threading.Thread(target=run, args=(c,)) for c in books]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
        # 两个实例共享同一把账号闸：任一刻只有一个在飞
        self.assertEqual(max(s["peak"] for s in states), 1)

    def test_multi_chunk_is_serial_when_inflight_is_one(self):
        """块并发配 4 也没用：在飞上限 1 时三块严格一个接一个。"""
        c = MinerUClient(api_key=API_KEY, chunk_pages=1, max_concurrent=4,
                         max_inflight=1)
        state = self._instrument(c, hold_sec=0.05)
        with patch("core.mineru_api._build_chunk_pdf", return_value="d.pdf"), \
             patch("core.mineru_api._file_size", return_value=1024), \
             patch("core.mineru_api._parse_zip_with_images",
                   return_value=({0: "md"}, {})), \
             patch("core.mineru_api._safe_remove"):
            pages, errors = c.parse_pdf("book.pdf", [1, 2, 3])
        self.assertEqual(errors, {})
        self.assertEqual(sorted(pages), [1, 2, 3])
        self.assertEqual(state["peak"], 1)
        # 三次完整往返（上传→轮询→下载）严格串联：顺序必须一模一样
        kinds = [e[1] for e in state["events"] if e[0] == "start"]
        self.assertEqual(kinds, ["upload", "poll", "download"] * 3)

    def test_retry_backoff_happens_outside_gate(self):
        """退避 sleep 不占闸：等 2s 时别的书可以进来，不被一起堵住。"""
        from core.account_gate import get_gate
        c = MinerUClient(api_key=API_KEY, account="mineru-main", max_inflight=1)
        gate = get_gate("mineru:mineru-main", 1)
        events = []

        def flaky(*a, **kw):
            events.append("attempt")
            raise MinerUApiError("busy", "rate_limited")

        c._submit_and_fetch = MagicMock(side_effect=flaky)
        with patch("core.mineru_api._build_chunk_pdf", return_value="d.pdf"), \
             patch("core.mineru_api._file_size", return_value=1024), \
             patch("core.mineru_api._safe_remove"), \
             patch("core.mineru_api.time.sleep") as sleeper:
            def during_sleep(_sec):
                # sleep 期间闸必须空闲（可被别的线程拿到）
                self.assertTrue(gate._sem.acquire(timeout=0.5))
                gate._sem.release()
            sleeper.side_effect = during_sleep
            with self.assertRaises(MinerUApiError):
                c._extract_chunk("book.pdf", [1])
        self.assertGreaterEqual(len(events), 2)


class AccountGateTests(unittest.TestCase):
    """core/account_gate 自身契约。"""

    def setUp(self):
        from core.account_gate import reset_gates
        reset_gates()
        self.addCleanup(reset_gates)

    def test_reentrant_on_same_thread(self):
        """二分重切是嵌套调用：同线程重复进入不能死锁。"""
        from core.account_gate import hold_account
        with hold_account("mineru", "acct", 1):
            with hold_account("mineru", "acct", 1):
                pass
        from core.account_gate import get_gate
        self.assertTrue(get_gate("mineru:acct", 1)._sem.acquire(timeout=0.2))
        get_gate("mineru:acct", 1)._sem.release()

    def test_capacity_hits_block_other_account(self):
        """不同账号（不同 key 池）互不阻塞。"""
        from core.account_gate import hold_account
        import threading as _threading
        got = []
        with hold_account("mineru", "acct-a", 1):
            t = _threading.Thread(
                target=lambda: [got.append(1),
                                hold_account("mineru", "acct-b", 1).__enter__()])
            t.start()
            t.join(timeout=2)
            self.assertEqual(got, [1])


class SubmissionLedgerGateTests(unittest.TestCase):
    """账本预留门禁：写不进去/同家未决页都必须在上传之前挡住。"""

    def _client(self, gate):
        c = MinerUClient(api_key=API_KEY)
        c.submission_sink = lambda rec, heartbeat=False: gate
        c._session = MagicMock()
        return c

    def _chunk_file(self):
        tmp = Path(tempfile.mkdtemp())
        chunk = tmp / "chunk.pdf"
        chunk.write_bytes(b"%PDF-1.4 fake chunk")
        return tmp, chunk

    def test_ledger_failure_blocks_chunk_before_upload(self):
        tmp, chunk = self._chunk_file()
        c = self._client({"ok": False, "error_type": "ledger_error"})
        with patch("core.mineru_api._build_chunk_pdf", return_value=str(chunk)):
            with self.assertRaises(MinerUApiError) as ctx:
                c._extract_chunk(str(tmp / "book.pdf"), [1])
        self.assertEqual(ctx.exception.error_type, "ledger_error")
        c._session.post.assert_not_called()
        self.assertEqual(c.submit_attempts_this_call, 0)
        self.assertEqual(c.submission_records_this_call, [])

    def test_same_engine_pending_pages_skip_chunk_without_retry(self):
        tmp, chunk = self._chunk_file()
        c = self._client({"ok": True, "pages": []})
        with patch("core.mineru_api._build_chunk_pdf", return_value=str(chunk)):
            with self.assertRaises(MinerUApiError) as ctx:
                c._extract_chunk(str(tmp / "book.pdf"), [1, 2])
        self.assertEqual(ctx.exception.error_type, "submission_pending")
        c._session.post.assert_not_called()
        self.assertEqual(c.submit_attempts_this_call, 0)

    def test_partial_reservation_abandons_chunk(self):
        tmp, chunk = self._chunk_file()
        seen = []

        def _sink(rec, heartbeat=False):
            seen.append(dict(rec))
            if rec.get("abandon"):
                return {"ok": True, "pages": []}
            rec["pages"] = [1]
            return {"ok": True, "pages": [1]}

        c = MinerUClient(api_key=API_KEY)
        c.submission_sink = _sink
        c._session = MagicMock()
        with patch("core.mineru_api._build_chunk_pdf", return_value=str(chunk)):
            with self.assertRaises(MinerUApiError) as ctx:
                c._extract_chunk(str(tmp / "book.pdf"), [1, 2])
        self.assertEqual(ctx.exception.error_type, "submission_pending")
        self.assertTrue(any(r.get("abandon") for r in seen))
        c._session.post.assert_not_called()

    def test_records_only_after_gate_passes(self):
        c = self._client({"ok": True, "pages": [1, 2]})
        rec, gate = c._begin_submission([1, 2])
        self.assertIsNone(gate)
        self.assertEqual(len(c.submission_records_this_call), 1)
        self.assertEqual(c.submission_records_this_call[0]["pages"], [1, 2])


if __name__ == "__main__":
    unittest.main()
