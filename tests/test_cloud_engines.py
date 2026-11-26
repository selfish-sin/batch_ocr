"""讯飞 MaaS 逐页云引擎单测（2026-11-25）。

不打网络：只测协议细节与错误映射——这条线上「协议细节错了就静默丢页/丢 Key」。
"""
import base64
import io
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

from core.xf_ocr_adapter import MAX_TOKENS, XFOCREngine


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


class PerPageAccountSerialTests(unittest.TestCase):
    """逐页云的「一收一出」：同账号在飞页数由账号闸门封顶。"""

    def setUp(self):
        from core.account_gate import reset_gates
        reset_gates()
        self.addCleanup(reset_gates)

    @staticmethod
    def _concurrency_probe(status=200):
        """返回 (post 替身, 峰值并发统计)。"""
        lock = threading.Lock()
        state = {"now": 0, "peak": 0}

        def _post(*_a, **_kw):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            return MagicMock(status_code=status, text="",
                             json=lambda: {"choices": [{"message": {"content": "文本"},
                                                        "finish_reason": "stop"}],
                                           "usage": {}})
        return _post, state

    def test_inflight_one_serializes_requests(self):
        e = XFOCREngine(api_key="k", request_timeout=5, max_inflight=1)
        post, state = self._concurrency_probe()
        img = Image.new("RGB", (20, 20), "white")
        with patch("requests.post", side_effect=post):
            threads = [threading.Thread(target=e.ocr_image, args=(img,))
                       for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(state["peak"], 1,
                         "max_inflight=1 时同一账号不允许两页同时上传")

    def test_inflight_two_allows_two_but_not_more(self):
        e = XFOCREngine(api_key="k", request_timeout=5, max_inflight=2)
        post, state = self._concurrency_probe()
        img = Image.new("RGB", (20, 20), "white")
        with patch("requests.post", side_effect=post):
            threads = [threading.Thread(target=e.ocr_image, args=(img,))
                       for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(state["peak"], 2)


if __name__ == "__main__":
    unittest.main()
