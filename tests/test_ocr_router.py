import unittest

from core.ocr_router import OCREngineRouter


class FakeEngine:
    def __init__(self, result, available=True, usage=None):
        self.result = result
        self.available = available
        self.calls = 0
        self.usage = list(usage or [])

    def ocr_image(self, _image):
        self.calls += 1
        return dict(self.result)

    def take_usage(self):
        usage = self.usage
        self.usage = []
        return usage


class OCREngineRouterTests(unittest.TestCase):
    def test_legacy_glm_constructor_still_prefers_glm(self):
        rapid = FakeEngine({"text": "rapid", "confidence": 0.8})
        glm = FakeEngine({"text": "glm", "md_raw": "# glm", "confidence": 0.95})
        router = OCREngineRouter(rapid, glm)

        result = router.ocr_image(object())

        self.assertEqual(result["text"], "glm")
        self.assertEqual(result["engine"], "glm")
        self.assertEqual(glm.calls, 1)
        self.assertEqual(rapid.calls, 0)

    def test_mineru_failure_falls_back_to_rapid(self):
        mineru = FakeEngine(
            {"text": "", "error": "offline", "error_type": "network_error", "engine": "mineru"},
            usage=[{"engine": "mineru", "status": "error", "_thread_id": 1}],
        )
        rapid = FakeEngine({"text": "fallback", "confidence": 0.7, "elapsed_sec": 0.1})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=mineru, primary_engine_id="mineru"
        )

        result = router.ocr_image(object())

        self.assertEqual(result["text"], "fallback")
        self.assertEqual(result["fallback_from"], "mineru")
        self.assertEqual(result["fallback_error_type"], "network_error")
        self.assertEqual(mineru.calls, 1)
        self.assertEqual(rapid.calls, 1)
        usage = router.take_usage()
        self.assertEqual([item["engine"] for item in usage], ["mineru", "rapid"])
        self.assertEqual(usage[1]["extra"]["fallback_from"], "mineru")

    def test_paddle_fallback_runs_before_rapid(self):
        primary = FakeEngine({"text": "", "error": "glm down", "error_type": "network_error"})
        paddle = FakeEngine({"text": "paddle result", "confidence": 0.9, "elapsed_sec": 0.2})
        rapid = FakeEngine({"text": "rapid result", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr-vl", paddle)],
        )

        result = router.ocr_image(object())

        self.assertEqual(result["engine"], "paddleocr-vl")
        self.assertEqual(paddle.calls, 1)
        self.assertEqual(rapid.calls, 0)

    def test_paddle_primary_requires_single_worker(self):
        paddle = FakeEngine({"text": "paddle"})
        paddle.requires_single_worker = True
        router = OCREngineRouter(
            primary_engine=paddle,
            primary_engine_id="paddleocr-vl",
        )
        self.assertTrue(router.requires_single_worker)

    def test_paddle_fallback_does_not_force_single_worker(self):
        """兜底链上的 Paddle 不强制全局单 worker（由主引擎决定）。"""
        primary = FakeEngine({"text": "ok"})
        paddle = FakeEngine({"text": "paddle"})
        paddle.requires_single_worker = True
        router = OCREngineRouter(
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr-vl", paddle)],
        )
        self.assertFalse(router.requires_single_worker)

    def test_rapid_primary_is_called_once_without_self_fallback(self):
        rapid = FakeEngine({"text": "", "error": "empty", "error_type": "empty_response"})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=rapid, primary_engine_id="rapid"
        )

        result = router.ocr_image(object())

        self.assertEqual(rapid.calls, 1)
        self.assertNotIn("fallback_from", result)
        usage = router.take_usage()
        self.assertEqual(len(usage), 1)
        self.assertTrue(usage[0]["extra"]["primary_engine"])

    def test_primary_engine_dpi(self):
        engine = FakeEngine({"text": "ok"})
        self.assertEqual(
            OCREngineRouter(primary_engine=engine, primary_engine_id="glm").get_recommended_dpi(1),
            100,
        )
        self.assertEqual(
            OCREngineRouter(primary_engine=engine, primary_engine_id="mineru").get_recommended_dpi(1),
            150,
        )
        rapid_router = OCREngineRouter(primary_engine=engine, primary_engine_id="rapid")
        self.assertEqual(rapid_router.get_recommended_dpi(1), 200)
        self.assertEqual(rapid_router.get_recommended_dpi(250), 150)
        paddle_router = OCREngineRouter(primary_engine=engine, primary_engine_id="paddleocr")
        self.assertEqual(paddle_router.get_recommended_dpi(1), 150)

    def test_circuit_breaker_half_open_probe_success(self):
        """半开状态：试探成功 → 完全重置熔断器。"""
        primary = FakeEngine({"text": "", "error": "down", "error_type": "network_error"})
        rapid = FakeEngine({"text": "fallback", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=primary, primary_engine_id="glm"
        )
        router._cb_threshold = 2
        router._cb_cooldown_sec = 0.05

        # 触发熔断
        router.ocr_image(object())  # fail 1
        router.ocr_image(object())  # fail 2 → 熔断
        self.assertGreater(router._cb_open_until, 0)

        # 冷却结束后进入半开
        import time as _time
        _time.sleep(0.06)

        # 试探成功 → 重置
        primary.result = {"text": "recovered", "confidence": 0.9}
        result = router.ocr_image(object())
        self.assertEqual(result["text"], "recovered")
        self.assertEqual(router._cb_fail_count, 0)
        self.assertFalse(router._cb_half_open)
        self.assertEqual(router._cb_open_until, 0.0)

    def test_circuit_breaker_half_open_probe_failure(self):
        """半开状态：试探失败 → 立即重新熔断，不给多次机会。"""
        primary = FakeEngine({"text": "", "error": "down", "error_type": "network_error"})
        rapid = FakeEngine({"text": "fallback", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=primary, primary_engine_id="glm"
        )
        router._cb_threshold = 2
        router._cb_cooldown_sec = 0.05

        # 触发熔断
        router.ocr_image(object())
        router.ocr_image(object())
        self.assertGreater(router._cb_open_until, 0)

        import time as _time
        _time.sleep(0.06)

        # 半开试探失败 → 立即重新熔断
        router.ocr_image(object())
        self.assertGreater(router._cb_open_until, 0)
        self.assertFalse(router._cb_half_open)
        # primary 只被调了 3 次（2 次触发 + 1 次试探），不是 5 次
        self.assertEqual(primary.calls, 3)


if __name__ == "__main__":
    unittest.main()
