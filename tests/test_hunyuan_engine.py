# -*- coding: utf-8 -*-
"""HunyuanOCR 本地引擎单测：归一化 / 错误路径 / mock 成功路径 / 装配顺序。

不依赖真实 llama-server（成功路径用线程内 http.server 打桩）。
"""

import json
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import main
from core.hunyuan_ocr_adapter import HunyuanOCREngine, _normalize_circled


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class NormalizeCircledTests(unittest.TestCase):
    def test_variants_from_real_runs(self):
        cases = {
            "$ {}^{①} $": "①",
            "$ ^{\\textcircled{1}} $": "①",
            r"$ \textcircled{2} $": "②",
            "$ {\\text{③}} $": "③",
            # 真实跑分里 \t 被 JSON 转义成 TAB 的变体
            "$\textcircled{12}$": "⑫",
            "前文$ {}^{①} $后文": "前文①后文",
        }
        for src, want in cases.items():
            with self.subTest(src=src):
                self.assertEqual(_normalize_circled(src), want)

    def test_real_formula_untouched(self):
        src = "质能方程 $E=mc^2$ 与 $\\frac{a}{b}$ 保持原样"
        self.assertEqual(_normalize_circled(src), src)


class EncodeImageTypeTests(unittest.TestCase):
    """送图编码必须兼容兜底链传入的全部图片类型（回归锁，2026-09-18）。

    背景：fallback-only 救援传的是 fitz 渲染/preprocess_image 产出的 numpy
    数组，`_encode_image` 早期只认 PIL/bytes/路径，遇 ndarray 落到
    `open(ndarray)` 抛 TypeError → error_type=invalid_image，hunyuan 这一层
    每次都被跳过（实测 6 次刷日志，最后靠 paddle 才救回）。
    口径须与 glm._image_to_base64 / paddle._save_image 一致。
    """

    @staticmethod
    def _engine():
        return HunyuanOCREngine(port=_free_port(), auto_start=False)

    def test_ndarray_input_encodes_as_png(self):
        import base64

        import numpy as np
        arr = np.full((40, 30, 3), 255, dtype=np.uint8)
        b64, fmt = self._engine()._encode_image(arr)
        self.assertEqual(fmt, "png")
        self.assertEqual(base64.b64decode(b64)[:8], b"\x89PNG\r\n\x1a\n")

    def test_pil_bytes_path_inputs_still_work(self):
        import os
        import tempfile

        from PIL import Image
        eng = self._engine()
        img = Image.new("RGB", (30, 40), "white")
        self.assertEqual(eng._encode_image(img)[1], "png")          # PIL
        self.assertEqual(eng._encode_image(b"\x89PNG-fake")[1], "png")  # bytes
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "t.png")
            img.save(path)
            self.assertEqual(eng._encode_image(path)[1], "png")     # 路径

    def test_ndarray_respects_card_jpeg_override(self):
        import numpy as np
        eng = self._engine()
        eng.image_format = "jpeg"
        arr = np.full((40, 30, 3), 255, dtype=np.uint8)
        self.assertEqual(eng._encode_image(arr)[1], "jpeg")


class _Handler(BaseHTTPRequestHandler):
    """打桩 llama-server：/health 200；/v1/chat/completions 回罐头内容。"""

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        body = {
            "choices": [{"message": {
                "content": "正文一段$ {}^{①} $。\n\n$ \\textcircled{1} $ 脚注内容。"}}],
            "usage": {"prompt_tokens": 2928, "completion_tokens": 42, "total_tokens": 2970},
        }
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class MockServerEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def _engine(self, **kw):
        eng = HunyuanOCREngine(port=self.port, auto_start=False, **kw)
        eng.server_exe = Path(__file__)   # 真实存在的文件，放行二进制存在性检查
        eng.model_path = Path(__file__)
        return eng

    def test_success_path_normalizes_and_records_usage(self):
        eng = self._engine()
        res = eng.ocr_image(b"\x89PNG-fake-bytes")
        self.assertIn("正文一段", res["text"])
        self.assertIn("①", res["text"])
        self.assertNotIn("$", res["text"])
        self.assertEqual(res["engine"], "hunyuan")
        self.assertEqual(res["confidence"], 0.95)
        self.assertEqual(res["md_raw"], res["text"])
        usage = eng.take_usage()
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0]["status"], "ok")
        self.assertEqual(usage[0]["engine"], "hunyuan")
        self.assertEqual(usage[0]["prompt_tokens"], 2928)
        self.assertEqual(usage[0]["completion_tokens"], 42)

    def test_server_down_returns_engine_unavailable(self):
        eng = HunyuanOCREngine(port=_free_port(), auto_start=False,
                               server_exe=str(__file__), model_path=str(__file__))
        res = eng.ocr_image(b"\x89PNG-fake-bytes")
        self.assertEqual(res["text"], "")
        self.assertEqual(res["error_type"], "engine_unavailable")
        usage = eng.take_usage()
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0]["status"], "error")
        self.assertEqual(usage[0]["error_type"], "engine_unavailable")

    def test_missing_binary_skips_before_request(self):
        eng = HunyuanOCREngine(port=_free_port(), auto_start=False,
                               server_exe="Z:/no/such/llama-server.exe",
                               model_path="Z:/no/such/model.gguf")
        res = eng.ocr_image(b"\x89PNG-fake-bytes")
        self.assertEqual(res["error_type"], "engine_unavailable")
        self.assertEqual(eng.take_usage()[0]["extra"]["reason"], "binary_or_weights_missing")


class AssemblyOrderTests(unittest.TestCase):
    """fallback 链顺序：xiaomi-ocr 必须在 paddleocr 之前（09-30 取代 hunyuan-ocr）。"""

    class _Stub:
        def __init__(self, *a, **k):
            self.available = True
            self.init_error = None

    @patch("main.PaddleOCREngine", _Stub)
    @patch("main.GLMOCREngine", _Stub)
    @patch("main.RapidOCREngine", _Stub)
    @patch("main.XiaomiOCREngine", _Stub)
    def test_xiaomi_before_paddle_in_default_chain(self):
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "xiaomi": {"enabled": True},
        }
        cards = {
            "slots": {"ocr": "glm-ocr"},
            "visual_cards": [{"id": "glm-ocr", "model_id": "glm-ocr", "extra": {}}],
        }
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertIn("xiaomi", ids)
        self.assertIn("paddleocr", ids)
        self.assertLess(ids.index("xiaomi"), ids.index("paddleocr"))

    @patch("main.PaddleOCREngine", _Stub)
    @patch("main.GLMOCREngine", _Stub)
    @patch("main.RapidOCREngine", _Stub)
    @patch("main.XiaomiOCREngine", _Stub)
    def test_xiaomi_disabled_falls_back_to_old_chain(self):
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "xiaomi": {"enabled": False},
        }
        cards = {
            "slots": {"ocr": "glm-ocr"},
            "visual_cards": [{"id": "glm-ocr", "model_id": "glm-ocr", "extra": {}}],
        }
        router, _meta = main._create_ocr_router(config, cards)
        ids = [eid for eid, _ in router._fallbacks]
        self.assertNotIn("xiaomi", ids)
        self.assertEqual(ids, ["paddleocr", "rapid"])

    def test_dpi_recommendation(self):
        eng = HunyuanOCREngine(port=_free_port(), auto_start=False)
        router = main.OCREngineRouter(primary_engine=eng, primary_engine_id="hunyuan")
        self.assertEqual(router.get_recommended_dpi(100), 120)


if __name__ == "__main__":
    unittest.main()
