"""T7 单测（mock）：图片编码缩放 / 提示词注入 / 429 / 敏感分类 / md 清洗 / 记账。"""

import base64
import json
import unittest

from PIL import Image

from core.vlm_ocr_adapter import DEFAULT_OCR_PROMPT, VLMOcrEngine


def engine(**kw):
    base = {"api_key": "k", "base_url": "https://vlm.test/v1", "model": "m",
            "qpm": 1_000_000, "max_concurrent": 4}
    base.update(kw)
    return VLMOcrEngine(**base)


class FakeResp:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text or (json.dumps(json_data, ensure_ascii=False)
                             if json_data is not None else "")

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


def ok_resp(content):
    return FakeResp(200, {"choices": [{"message": {"content": content}}],
                          "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                                    "total_tokens": 150}})


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None, proxies=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def img(w=4000, h=2000):
    return Image.new("RGB", (w, h), (200, 200, 200))


class TestImageEncoding(unittest.TestCase):
    def test_resize_long_edge(self):
        eng = engine()
        url = eng._image_to_data_url(img())
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        raw = base64.b64decode(url.split(",", 1)[1])
        out = Image.open(__import__("io").BytesIO(raw))
        self.assertLessEqual(max(out.size), 2000)
        self.assertEqual(out.format, "JPEG")

    def test_small_image_kept(self):
        eng = engine()
        url = eng._image_to_data_url(img(w=500, h=300))
        raw = base64.b64decode(url.split(",", 1)[1])
        out = Image.open(__import__("io").BytesIO(raw))
        self.assertEqual(out.size, (500, 300))

    def test_alpha_converted_to_rgb(self):
        eng = engine()
        rgba = Image.new("RGBA", (100, 100), (0, 0, 0, 255))
        url = eng._image_to_data_url(rgba)
        raw = base64.b64decode(url.split(",", 1)[1])
        out = Image.open(__import__("io").BytesIO(raw))
        self.assertEqual(out.mode, "RGB")


class TestOcrImage(unittest.TestCase):
    def _patch_session(self, eng, responses):
        s = FakeSession(responses)
        eng._session = s
        return s

    def test_prompt_and_payload(self):
        eng = engine()
        s = self._patch_session(eng, [ok_resp("## 第一章\n正文")])
        r = eng.ocr_image(img(w=100, h=100))
        # clean_publish_markdown 规范化尾部换行
        self.assertEqual(r["text"].strip(), "## 第一章\n正文")
        self.assertEqual(r["engine"], "vlm")
        payload = s.calls[0]["json"]
        parts = payload["messages"][0]["content"]
        self.assertEqual(parts[1]["type"], "text")
        self.assertEqual(parts[1]["text"], DEFAULT_OCR_PROMPT)
        self.assertTrue(parts[0]["image_url"]["url"].startswith("data:image/jpeg"))
        self.assertEqual(parts[0]["image_url"]["detail"], "high")
        self.assertEqual(payload["temperature"], 0.0)
        self.assertEqual(payload["max_tokens"], 8192)
        self.assertTrue(s.calls[0]["url"].endswith("/chat/completions"))

    def test_custom_prompt_override(self):
        eng = engine(prompt="自定义提示词")
        s = self._patch_session(eng, [ok_resp("x")])
        eng.ocr_image(img(w=10, h=10))
        parts = s.calls[0]["json"]["messages"][0]["content"]
        self.assertEqual(parts[1]["text"], "自定义提示词")

    def test_md_cleaned(self):
        eng = engine()
        self._patch_session(eng, [ok_resp("正文。\n【接上页】内容\n")])
        r = eng.ocr_image(img(w=10, h=10))
        self.assertNotIn("【接上页】", r["text"])
        self.assertIn("正文", r["text"])

    def test_429_classified(self):
        eng = engine()
        self._patch_session(eng, [FakeResp(429, text="rate limited")])
        r = eng.ocr_image(img(w=10, h=10))
        self.assertEqual(r["error_type"], "rate_limited")
        self.assertEqual(r["engine"], "vlm")

    def test_sensitive_classified(self):
        eng = engine()
        self._patch_session(eng, [FakeResp(400, text="content violates policy")])
        r = eng.ocr_image(img(w=10, h=10))
        self.assertEqual(r["error_type"], "sensitive_content")

    def test_empty_content(self):
        eng = engine()
        self._patch_session(eng, [ok_resp("   ")])
        r = eng.ocr_image(img(w=10, h=10))
        self.assertEqual(r["error_type"], "empty_response")

    def test_missing_config_unavailable(self):
        eng = engine(api_key="")
        self.assertFalse(eng.available)
        r = eng.ocr_image(img(w=10, h=10))
        self.assertEqual(r["error_type"], "missing_api_key")

    def test_usage_accounting(self):
        eng = engine()
        self._patch_session(eng, [ok_resp("正文")])
        eng.ocr_image(img(w=10, h=10))
        usage = eng.take_usage()
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0]["status"], "ok")
        self.assertEqual(usage[0]["total_tokens"], 150)
        self.assertEqual(eng.take_usage(), [])


if __name__ == "__main__":
    unittest.main()
