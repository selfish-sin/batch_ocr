"""新增两个云引擎的单测（2026-11-25）：PaddleOCR 云（文档级）与讯飞 MaaS（逐页）。

不打网络：只测协议细节与错误映射——这两条线上都是「协议细节错了就静默丢页/丢 Key」。
"""
import base64
import io
import json
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

from core.paddleocr_api import (MAX_PAGES_PER_JOB, PaddleApiError, PaddleOCRClient,
                               _failed_state_error_type, _status_error_type)
from core.paddleocr_cloud_adapter import PaddleCloudEngine
from core.xf_ocr_adapter import MAX_TOKENS, XFOCREngine


class PaddleClientTests(unittest.TestCase):
    def _client(self):
        return PaddleOCRClient(token="t", poll_interval=1, task_timeout=30)

    def test_chunk_pages_never_exceeds_cloud_cap(self):
        """云端对 >100 页的文件静默丢弃多余页——切块上限必须被压到 100。"""
        self.assertEqual(self._client().chunk_pages, MAX_PAGES_PER_JOB)
        self.assertEqual(
            PaddleOCRClient(token="t", chunk_pages=190).chunk_pages, 100,
            "照抄 MinerU 的 190 会让每块后 90 页凭空消失")
        self.assertEqual(PaddleOCRClient(token="t", chunk_pages=0).chunk_pages, 100)

    def test_status_mapping(self):
        self.assertEqual(_status_error_type(401), "auth_error")
        self.assertEqual(_status_error_type(403), "auth_error")
        self.assertEqual(_status_error_type(429), "quota_error")
        self.assertEqual(_status_error_type(503), "server_error")
        self.assertEqual(_status_error_type(400), "bad_request")

    def test_failed_state_5xx_is_server_error(self):
        """服务端 500 被包成 state=failed 时必须判 server_error（要冷却）。

        归 task_failed 会落进「结构性错误不冷却」分支，导致后面的书
        每本都白传一次再失败（2026-11-26 实测）。
        """
        self.assertEqual(
            _failed_state_error_type("OCR服务请求失败，状态码 500"),
            "server_error")
        self.assertEqual(_failed_state_error_type("内部错误 HTTP 502 Bad Gateway"),
                         "server_error")
        self.assertEqual(_failed_state_error_type("识别结果格式非法"), "task_failed")
        self.assertEqual(_failed_state_error_type(None), "task_failed")

    def test_page_count_mismatch_is_rejected(self):
        """行序 = 页序：数量不符就整块失败，绝不按错位交付。"""
        c = self._client()
        results = [{"layoutParsingResults": [{"markdown": {"text": "a"}}]}]
        with self.assertRaises(PaddleApiError) as ctx:
            c._to_pages(results, [10, 11], None)
        self.assertEqual(ctx.exception.error_type, "invalid_response")

    def test_markdown_without_assets_strips_external_image_refs(self):
        c = self._client()
        res = {"layoutParsingResults": [{"markdown": {
            "text": "正文![](imgs/a.jpg)结尾",
            "images": {"imgs/a.jpg": "https://example.com/a.jpg"}}}]}
        md = c._page_markdown(res, assets_dir=None)
        self.assertNotIn("example.com", md)
        self.assertNotIn("imgs/a.jpg", md)
        self.assertIn("正文", md)

    def test_html_img_is_rewritten_to_markdown_ref(self):
        """PP-StructureV3 的图片是 `<img>` 标签，必须转成 markdown 图片语法。

        2026-11-25 实测：不转的话导出层 `own_image_names` 收不到引用（只认
        `![](images/<sha>)`），清洗层 R4 还会把 img/div 整条删掉——图片文件
        落盘了却永远进不了成品（静默无图）。
        """
        from core.paddleocr_api import _rewrite_html_images

        own = "images/" + "a" * 32 + ".png"
        md = ('<div style="text-align: center;">'
              '<img src="%s" alt="Image" width="33%%" /></div>' % own)
        out = _rewrite_html_images(md)
        self.assertIn("![](images/%s.png)" % ("a" * 32), out)
        self.assertNotIn("<img", out)
        # 外层 <div> 留给清洗层 R4 去标签，这里不做（职责分离）
        self.assertEqual(out, '<div style="text-align: center;">'
                              '![](images/%s.png)</div>' % ("a" * 32))

        # 非自有 src（空 / 外链 / 残留相对路径）整条删，不留坏引用
        self.assertEqual(_rewrite_html_images('<img src="" alt="Image" width="33%" />'), "")
        self.assertNotIn("<img", _rewrite_html_images('<p>正文</p><img src="imgs/a.jpg">'))

    def test_page_markdown_keeps_caption_and_drops_img_tag(self):
        c = self._client()
        res = {"layoutParsingResults": [{"markdown": {
            "text": '<div style="text-align: center;">'
                    '<img src="imgs/a.jpg" alt="Image" width="33%" /></div>'
                    "\n\n<div>图2-24 腹膜（正中矢状切面）</div>",
            "images": {}}}]}
        md = c._page_markdown(res, assets_dir=None)
        self.assertNotIn("<img", md)
        self.assertIn("图2-24 腹膜（正中矢状切面）", md)

    def test_missing_token_not_available(self):
        # 显式清掉环境变量：开发机 .env 里真有 token 时，这条不能假绿
        with patch.dict("os.environ", {"PADDLEOCR_API_TOKEN": ""}, clear=False):
            c = PaddleOCRClient(token="")
        self.assertFalse(c.available)
        with self.assertRaises(PaddleApiError) as ctx:
            c.parse_pdf("x.pdf", [1])
        self.assertEqual(ctx.exception.error_type, "missing_api_key")

    def test_parse_pdf_records_job_before_poll_error(self):
        c = self._client()
        with patch("core.paddleocr_api._build_chunk_pdf", return_value="chunk.pdf"), \
             patch("core.paddleocr_api._safe_remove"), \
             patch.object(c, "_submit", return_value="job-123"), \
             patch.object(c, "_poll", side_effect=PaddleApiError("poll failed", "timeout")):
            pages, errors = c.parse_pdf("book.pdf", [1])

        self.assertEqual(pages, {})
        self.assertTrue(errors[1].startswith("timeout:"))
        self.assertEqual(c.submission_ids_this_call, ["job-123"])
        self.assertEqual(c.submissions_this_call, 1)

    def test_submit_attempt_recorded_without_job_id(self):
        """上传/建任务请求已发出、响应丢了：拿不到 job_id 也算一次提交尝试。"""
        c = self._client()
        with patch("core.paddleocr_api._build_chunk_pdf", return_value="chunk.pdf"), \
             patch("core.paddleocr_api._safe_remove"), \
             patch.object(c, "_submit",
                          side_effect=PaddleApiError("读响应超时", "timeout")):
            pages, errors = c.parse_pdf("book.pdf", [1])

        self.assertEqual(pages, {})
        self.assertTrue(errors[1].startswith("timeout:"))
        self.assertEqual(c.submit_attempts_this_call, 1)
        self.assertEqual(c.submission_ids_this_call, [])


class PaddleEngineTests(unittest.TestCase):
    def test_engine_shape(self):
        e = PaddleCloudEngine(token="t")
        self.assertTrue(e.document_level, "文档级引擎不能进逐页 fallback 链")
        self.assertFalse(e.per_page_supported)
        self.assertTrue(e.requires_single_worker)
        self.assertTrue(e.available)

    def test_quota_error_cools_until_midnight(self):
        e = PaddleCloudEngine(token="t")
        e._mark_failure("quota_error")
        self.assertFalse(e.available, "额度用尽后当天不能再提交")

    def test_first_timeout_cooldown_is_long_enough(self):
        e = PaddleCloudEngine(token="t")
        e._mark_failure("timeout")
        self.assertFalse(e.available)
        remaining = e._cooldown_until - __import__("time").time()
        self.assertGreaterEqual(remaining, e.probe_task_timeout_sec - 5)

    def test_auth_error_is_fatal(self):
        e = PaddleCloudEngine(token="t")
        e._mark_failure("auth_error")
        self.assertFalse(e.available)

    def test_document_engine_rejects_page_interface(self):
        e = PaddleCloudEngine(token="t")
        res = e.ocr_image(None)
        self.assertEqual(res["error_type"], "internal_error")

    def test_failed_poll_returns_submission_metadata(self):
        e = PaddleCloudEngine(token="t")

        def fail_after_submit(*_args, **_kwargs):
            e.client.submission_ids_this_call = ["job-456"]
            raise PaddleApiError("poll failed", "timeout")

        with patch.object(e.client, "parse_pdf", side_effect=fail_after_submit):
            res = e.ocr_document("book.pdf", [1])

        self.assertTrue(res["submitted"])
        self.assertEqual(res["submission_ids"], ["job-456"])

    def test_attempt_without_job_id_still_counts_as_submitted(self):
        """只有提交尝试、没有 job_id 时也必须算「已提交」（防止换第二家双倍计费）。"""
        e = PaddleCloudEngine(token="t")

        def lost_response(*_args, **_kwargs):
            e.client.submit_attempts_this_call = 1
            raise PaddleApiError("读响应超时", "timeout")

        with patch.object(e.client, "parse_pdf", side_effect=lost_response):
            res = e.ocr_document("book.pdf", [1])

        self.assertTrue(res["submitted"])
        self.assertEqual(res["submission_ids"], [])


class XFEncodeTests(unittest.TestCase):
    def _engine(self):
        return XFOCREngine(api_key="k")

    def test_encode_returns_base64_png(self):
        img = Image.new("RGB", (40, 30), "white")
        b64, mime = self._engine()._encode(img)
        self.assertEqual(mime, "image/png")
        self.assertEqual(base64.b64decode(b64)[:8], b"\x89PNG\r\n\x1a\n")

    def test_encode_downscales_oversize_image(self):
        e = self._engine()
        e.max_image_side = 600
        img = Image.new("RGB", (3000, 1500), "white")
        b64, _ = e._encode(img)
        decoded = Image.open(io.BytesIO(base64.b64decode(b64)))
        self.assertLessEqual(max(decoded.size), 600)


class XFOCRTests(unittest.TestCase):
    def _engine(self):
        return XFOCREngine(api_key="k", request_timeout=5)

    @staticmethod
    def _resp(status=200, content="识别结果", finish="stop", usage=None):
        r = MagicMock(status_code=status)
        r.json.return_value = {
            "choices": [{"message": {"content": content},
                         "finish_reason": finish}],
            "usage": usage or {"prompt_tokens": 100, "completion_tokens": 10,
                               "total_tokens": 110},
        }
        r.text = "err"
        return r

    def test_success_returns_text(self):
        e = self._engine()
        with patch("requests.post", return_value=self._resp()) as post:
            res = e.ocr_image(Image.new("RGB", (20, 20), "white"))
        self.assertEqual(res["text"], "识别结果")
        self.assertEqual(res["engine"], "xf-ocr")
        self.assertNotIn("api_key", post.call_args.kwargs.get("json", {}))

    def test_auth_error_is_fatal(self):
        e = self._engine()
        with patch("requests.post", return_value=self._resp(status=401, content="")):
            res = e.ocr_image(Image.new("RGB", (20, 20), "white"))
        self.assertEqual(res["error_type"], "auth_error")
        self.assertFalse(e.available)

    def test_truncated_output_fails_page(self):
        """被 max_tokens 截断就交兜底，不交付半页。"""
        e = self._engine()
        with patch("requests.post",
                   return_value=self._resp(finish="length", content="半页")):
            res = e.ocr_image(Image.new("RGB", (20, 20), "white"))
        self.assertEqual(res["error_type"], "output_truncated")
        self.assertIn(str(MAX_TOKENS), res["error"])

    def test_429_cools_down_but_not_fatal(self):
        e = self._engine()
        with patch("requests.post", return_value=self._resp(status=429, content="")):
            res = e.ocr_image(Image.new("RGB", (20, 20), "white"))
        self.assertEqual(res["error_type"], "rate_limited")
        self.assertFalse(e.available)
        e._cooldown_until = 0
        self.assertTrue(e.available, "限流只是冷却，不该永久停用")

    def test_vl_marks_are_stripped_before_quality_gate(self):
        """xoppaddleocrv16 会把 `<|LOC_nnn|>` 定位标记漏进正文，必须先剥掉。

        2026-11-25 实网实测《人体解剖学》：p267 原始 16185 字符里 1376 个标记
        （剥掉后只剩 1057 字正常正文）。不剥的话质量门把标记归一化后当正文，
        同一 12 字窗命中几百次 → 整页误判 repetition_loop → 好页被拒。
        """
        e = self._engine()
        raw = "中国医学史<|LOC_193|><|LOC_169|><|LOC_640|>\n免疫学基础<|LOC_361|><|LOC_219|>"
        with patch("requests.post", return_value=self._resp(content=raw)):
            res = e.ocr_image(Image.new("RGB", (20, 20), "white"))
        self.assertEqual(res["text"], "中国医学史\n免疫学基础")
        self.assertNotIn("LOC_", res["text"])

    def test_marks_only_output_fails_without_cooldown(self):
        """全页只剩标记 = 这页没识别出东西：报错但不冷却（冷却会叠加熔断）。"""
        e = self._engine()
        with patch("requests.post",
                   return_value=self._resp(content="<|LOC_1|><|LOC_2|>")):
            res = e.ocr_image(Image.new("RGB", (20, 20), "white"))
        self.assertEqual(res["error_type"], "empty_result")
        self.assertTrue(e.available, "空结果不是服务端故障，不该进入冷却")

    def test_no_key_unavailable(self):
        with patch.dict("os.environ", {"XF_MAAS_API_KEY": ""}, clear=False):
            e = XFOCREngine(api_key="")
        self.assertFalse(e.available)
        self.assertEqual(e.ocr_image(None)["error_type"], "engine_unavailable")


if __name__ == "__main__":
    unittest.main()
