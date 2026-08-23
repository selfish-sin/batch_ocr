import time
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

    def test_primary_failure_falls_back_to_rapid(self):
        primary = FakeEngine(
            {"text": "", "error": "offline", "error_type": "network_error", "engine": "primary"},
            usage=[{"engine": "primary", "status": "error", "_thread_id": 1}],
        )
        rapid = FakeEngine({"text": "fallback", "confidence": 0.7, "elapsed_sec": 0.1})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=primary, primary_engine_id="primary"
        )

        result = router.ocr_image(object())

        self.assertEqual(result["text"], "fallback")
        self.assertEqual(result["fallback_from"], "primary")
        self.assertEqual(result["fallback_error_type"], "network_error")
        self.assertEqual(primary.calls, 1)
        self.assertEqual(rapid.calls, 1)
        usage = router.take_usage()
        self.assertEqual([item["engine"] for item in usage], ["primary", "rapid"])
        self.assertEqual(usage[1]["extra"]["fallback_from"], "primary")

    def test_paddle_fallback_runs_before_rapid(self):
        primary = FakeEngine({"text": "", "error": "glm down", "error_type": "network_error"})
        paddle = FakeEngine({"text": "paddle result", "confidence": 0.9, "elapsed_sec": 0.2})
        rapid = FakeEngine({"text": "rapid result", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
        )

        result = router.ocr_image(object())

        self.assertEqual(result["engine"], "paddleocr")
        self.assertEqual(paddle.calls, 1)
        self.assertEqual(rapid.calls, 0)

    def test_paddle_primary_requires_single_worker(self):
        paddle = FakeEngine({"text": "paddle"})
        paddle.requires_single_worker = True
        router = OCREngineRouter(
            primary_engine=paddle,
            primary_engine_id="paddleocr",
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
            fallback_engines=[("paddleocr", paddle)],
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

    def test_circuit_breaker_defaults(self):
        router = OCREngineRouter(
            rapid_engine=None, primary_engine=FakeEngine({"text": "x"}), primary_engine_id="x"
        )
        self.assertEqual(router._cb_threshold, 5)
        self.assertEqual(router._cb_cooldown_sec, 30.0)

    def test_empty_response_does_not_trip_circuit_breaker(self):
        """内容软拒绝（返回200但正文空）不是引擎故障，不应触发熔断。

        2026-08-24 修复：sensitive_content 早已排除，empty_response（软拒绝）
        仍会计入熔断，敏感书一页接一页被拒会瞬间打满熔断来回抖动。
        """
        import threading
        primary = FakeEngine({"text": "", "error": "empty", "error_type": "empty_response"})
        rapid = FakeEngine({"text": "fallback", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=primary, primary_engine_id="glm"
        )
        router._cb_threshold = 2

        for _ in range(5):
            router.ocr_image(object())

        self.assertEqual(router._cb_fail_count, 0)
        self.assertEqual(router._cb_open_until, 0.0)
        self.assertEqual(primary.calls, 5)

    def test_take_usage_includes_document_fallback(self):
        """文档级兜底（MinerU 云）用量必须随 take_usage 落库。

        2026-08-24 修复账本漏洞：08-18 接入后 document_fallback 从未进
        take_usage，云端 MinerU 用量从未写进 usage_calls。
        """
        import threading
        primary = FakeEngine({"text": "ok", "confidence": 0.9})
        doc = FakeEngine({"text": ""}, usage=[{
            "engine": "mineru", "model": "vlm", "stage": "recognize",
            "elapsed_sec": 1.0, "status": "ok", "page_num": None,
            "extra": {"batch_pages": 27}, "_thread_id": threading.get_ident(),
        }])
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="glm",
            document_fallback=doc,
        )
        router.set_usage_context(42)

        usage = router.take_usage()

        mineru_items = [item for item in usage if item["engine"] == "mineru"]
        self.assertEqual(len(mineru_items), 1)
        self.assertEqual(mineru_items[0]["extra"]["batch_pages"], 27)
        # 用量上下文（file_id）要能附着到 document_fallback 条目上
        self.assertEqual(mineru_items[0].get("file_id"), 42)

    def test_circuit_breaker_params_configurable(self):
        """构造器 cb_failure_threshold/cb_cooldown_sec 生效（可覆盖默认 5/30s）。"""
        primary = FakeEngine({"text": "", "error": "down", "error_type": "network_error"})
        rapid = FakeEngine({"text": "fallback", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=primary, primary_engine_id="glm",
            cb_failure_threshold=3, cb_cooldown_sec=0.05,
        )
        self.assertEqual(router._cb_threshold, 3)
        self.assertEqual(router._cb_cooldown_sec, 0.05)

        # 3 次连续失败（默认 5 次）即触发熔断
        router.ocr_image(object())
        router.ocr_image(object())
        self.assertEqual(router._cb_open_until, 0.0)
        router.ocr_image(object())
        self.assertGreater(router._cb_open_until, 0)

    def test_circuit_breaker_cooldown_backs_off_and_resets(self):
        """反复熔断冷却翻倍（30→60→120…）；试探成功完全重置（含打开次数）。"""
        primary = FakeEngine({"text": "", "error": "down", "error_type": "network_error"})
        rapid = FakeEngine({"text": "fallback", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=primary, primary_engine_id="glm",
            cb_failure_threshold=2, cb_cooldown_sec=0.2,
        )
        # 第一次熔断：冷却 0.2s
        router.ocr_image(object())
        router.ocr_image(object())
        self.assertEqual(router._cb_open_count, 1)
        self.assertAlmostEqual(router._cb_open_until - time.monotonic(), 0.2, delta=0.1)

        # 冷却结束 → 半开试探失败 → 重新熔断：冷却翻倍 0.4s
        time.sleep(0.25)
        router.ocr_image(object())
        self.assertEqual(router._cb_open_count, 2)
        self.assertAlmostEqual(router._cb_open_until - time.monotonic(), 0.4, delta=0.1)

        # 再冷却 → 试探成功 → 完全重置（fail_count / open_count 归零）
        time.sleep(0.45)
        primary.result = {"text": "recovered", "confidence": 0.9}
        result = router.ocr_image(object())
        self.assertEqual(result["text"], "recovered")
        self.assertEqual(router._cb_open_count, 0)
        self.assertEqual(router._cb_fail_count, 0)
        self.assertFalse(router._cb_half_open)

    def test_circuit_breaker_cooldown_caps(self):
        """熔断冷却翻倍封顶 _cb_cooldown_cap（默认 300s）。"""
        router = OCREngineRouter(
            rapid_engine=None, primary_engine=FakeEngine({"text": "x"}),
            primary_engine_id="x", cb_cooldown_sec=2.0, cb_cooldown_cap=5.0,
        )
        router._cb_open_count = 1
        self.assertEqual(router._cb_next_cooldown(), 2.0)
        router._cb_open_count = 2
        self.assertEqual(router._cb_next_cooldown(), 4.0)
        router._cb_open_count = 3
        self.assertEqual(router._cb_next_cooldown(), 5.0, "超过 cap 封顶")

    def test_breaker_open_with_document_fallback_returns_marker(self):
        """熔断开 + 配了 document_fallback：跳过本地 fallback，返回救援标记。"""
        primary = FakeEngine({"text": "", "error": "down", "error_type": "network_error"})
        paddle = FakeEngine({"text": "paddle", "confidence": 0.9})
        rapid = FakeEngine({"text": "rapid", "confidence": 0.7})
        doc_fb = FakeEngine({"text": "n/a"})
        router = OCREngineRouter(
            rapid_engine=rapid,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
            document_fallback=doc_fb,
        )
        router._cb_fail_count = 5
        router._cb_open_until = time.monotonic() + 100

        result = router.ocr_image(object())

        self.assertEqual(result["error_type"], "document_fallback_needed")
        self.assertEqual(primary.calls, 0)
        self.assertEqual(paddle.calls, 0, "有文档级兜底时熔断不应再试 paddle")
        self.assertEqual(rapid.calls, 0)

    def test_breaker_open_without_document_fallback_falls_back(self):
        """熔断开但没有文档级兜底：维持现状，走本地 fallback。"""
        primary = FakeEngine({"text": "", "error": "down", "error_type": "network_error"})
        paddle = FakeEngine({"text": "paddle", "confidence": 0.9})
        router = OCREngineRouter(
            rapid_engine=None,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
        )
        router._cb_fail_count = 5
        router._cb_open_until = time.monotonic() + 100

        result = router.ocr_image(object())

        self.assertEqual(result["engine"], "paddleocr")
        self.assertEqual(paddle.calls, 1)

    def test_primary_ok_reflects_availability_and_breaker(self):
        ok = FakeEngine({"text": "x"})
        router = OCREngineRouter(rapid_engine=None, primary_engine=ok, primary_engine_id="x")
        self.assertTrue(router.primary_ok)

        router._cb_open_until = time.monotonic() + 100
        self.assertFalse(router.primary_ok, "熔断开时 primary_ok=False")

        router._cb_open_until = 0.0
        self.assertTrue(router.primary_ok)

        ok.available = False
        self.assertFalse(router.primary_ok, "引擎不可用时 primary_ok=False")

    def test_primary_recovery_seconds(self):
        """主引擎恢复等待秒数：熔断/引擎冷却分别折算，0 = 无需等待。"""
        router = OCREngineRouter(
            rapid_engine=None, primary_engine=FakeEngine({"text": "x"}), primary_engine_id="x"
        )
        self.assertEqual(router.primary_recovery_seconds, 0.0)

        router._cb_open_until = time.monotonic() + 10
        self.assertAlmostEqual(router.primary_recovery_seconds, 10.0, delta=1.0)

        router._cb_open_until = 0.0
        router.primary.cooldown_until = time.time() + 7
        self.assertAlmostEqual(router.primary_recovery_seconds, 7.0, delta=1.0)

        # 熔断与冷却并存 → 取较长者
        router.primary.cooldown_until = time.time() + 7
        router._cb_open_until = time.monotonic() + 12
        self.assertAlmostEqual(router.primary_recovery_seconds, 12.0, delta=1.0)

    def test_primary_failure_with_document_fallback_defers_to_rescue(self):
        """主引擎单页失败（非熔断）+ 配了文档级兜底：不试 paddle/rapid，返回补漏标记。

        GLM 断页漏页时应先交 MinerU 文档级补漏，而不是直接掉到 paddle/rapid。
        """
        primary = FakeEngine({"text": "", "error": "glm empty", "error_type": "empty_result"})
        paddle = FakeEngine({"text": "paddle", "confidence": 0.9})
        rapid = FakeEngine({"text": "rapid", "confidence": 0.7})
        doc_fb = FakeEngine({"text": "n/a"})
        router = OCREngineRouter(
            rapid_engine=rapid,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
            document_fallback=doc_fb,
        )

        result = router.ocr_image(object())

        self.assertEqual(result["error_type"], "document_fallback_needed")
        self.assertIn("primary_failed", result["error"])
        self.assertEqual(primary.calls, 1)
        self.assertEqual(paddle.calls, 0, "GLM 失败页应先交文档级补漏，不直接掉 paddle")
        self.assertEqual(rapid.calls, 0)

    def test_ocr_fallback_only_skips_primary(self):
        """ocr_fallback_only：只用本地链（paddle→rapid），不碰主引擎。"""
        primary = FakeEngine({"text": "glm ok", "confidence": 0.9})
        paddle = FakeEngine({"text": "", "error": "paddle down", "error_type": "internal_error"})
        rapid = FakeEngine({"text": "rapid rescue", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
        )

        result = router.ocr_fallback_only(object())

        self.assertEqual(primary.calls, 0, "fallback-only 不应调主引擎")
        self.assertEqual(result["text"], "rapid rescue")
        self.assertEqual(result["fallback_from"], "paddleocr", "链内 fallback_from 语义不变")


if __name__ == "__main__":
    unittest.main()
