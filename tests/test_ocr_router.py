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
            120,
        )
        rapid_router = OCREngineRouter(primary_engine=engine, primary_engine_id="rapid")
        self.assertEqual(rapid_router.get_recommended_dpi(1), 200)
        self.assertEqual(rapid_router.get_recommended_dpi(250), 150)
        paddle_router = OCREngineRouter(primary_engine=engine, primary_engine_id="paddleocr")
        self.assertEqual(paddle_router.get_recommended_dpi(1), 150)

    def test_card_render_dpi_overrides_engine_default(self):
        """卡片「OCR 精度」显式 DPI 覆盖引擎内置默认（模型通用，本地引擎同样吃）。"""
        engine = FakeEngine({"text": "ok"})
        engine.render_dpi = 240
        router = OCREngineRouter(primary_engine=engine, primary_engine_id="glm")
        self.assertEqual(router.get_recommended_dpi(1), 240)

        paddle = FakeEngine({"text": "ok"})
        paddle.render_dpi = 200
        paddle_router = OCREngineRouter(primary_engine=paddle, primary_engine_id="paddleocr")
        self.assertEqual(paddle_router.get_recommended_dpi(1), 200)

    def test_invalid_card_render_dpi_falls_back_to_default(self):
        """0 / 非法覆盖值一律回落引擎内置默认，不改变既有口径。"""
        engine = FakeEngine({"text": "ok"})
        router = OCREngineRouter(primary_engine=engine, primary_engine_id="glm")
        for bad in (0, "0", "", "abc", None):
            with self.subTest(bad=bad):
                engine.render_dpi = bad
                self.assertEqual(router.get_recommended_dpi(1), 120)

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

    # ── OCR 质量门（2026-08-26 新增：GLM 乱码文本视同识别失败走兜底）──

    def test_assess_ocr_quality_unit(self):
        """质量检测启发式：合法页（中文/公式/表格/竖排符号）放行，乱码页拦截。"""
        from core.ocr_router import assess_ocr_quality

        for good in [
            "第一章 绪论\n中医基础理论是研究人体生理、病理的学科。",
            "（一）辨病辨证\n1. 表证：恶寒、发热、脉浮。\n2. 里证：但热不寒。",
            "x₁ + x₂ = 10\ny = αx + β（公式页）",
            "| 项目 | 数值 |\n| 甲 | 12 |\n| 乙 | 34 |",
            "《黄帝内经》素问·上古天真论",
        ]:
            ok, reason = assess_ocr_quality(good)
            self.assertTrue(ok, f"误伤合法页: {good!r} -> {reason}")

        for bad in [
            "\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd",
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "\x00\x01\x02 控制符内容",
            "。。。。。\n。。。。。\n。。。。。",
            "ⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫⅫ",
        ]:
            ok, reason = assess_ocr_quality(bad)
            self.assertFalse(ok, f"未拦截乱码: {bad!r} -> {reason}")

        # 太短的页不判（章题页/插图页合法）
        ok, reason = assess_ocr_quality("目录")
        self.assertTrue(ok, f"短页被误伤: {reason}")

    def test_assess_ocr_quality_truncation_detection(self):
        """截断/漏识别检测（带图像）：正文密度的页只输出十几个字符 → 判漏识别。"""
        import numpy as np
        from core.ocr_router import assess_ocr_quality

        def _page(dark_ratio):
            img = np.full((600, 400), 255, dtype=np.uint8)  # 白底
            dark_rows = int(round(dark_ratio * 600))
            img[100:100 + dark_rows, 40:360] = 0  # 顶部一块横条模拟正文区
            return img

        dense = _page(0.15)   # 正文页典型密度
        sparse = _page(0.02)  # 章题/扉页
        image_page = _page(0.55)  # 整页插图/照片

        # 正文密度 + 输出极少 → 截断
        ok, reason = assess_ocr_quality("这是开头一行。", image=dense)
        self.assertFalse(ok, f"漏识别页未拦截: {reason}")
        self.assertIn("truncated_page", reason)

        # 稀疏页 + 输出少 → 合法（章题页）
        ok, reason = assess_ocr_quality("第三章", image=sparse)
        self.assertTrue(ok, f"稀疏页被误伤: {reason}")

        # 插图页（暗密度超区间上限）+ 输出只有图注 → 合法
        ok, reason = assess_ocr_quality("图1-1 经络循行示意图", image=image_page)
        self.assertTrue(ok, f"插图页被误伤: {reason}")

        # 正文密度 + 输出正常 → 合法
        ok, reason = assess_ocr_quality(
            "第一章 绪论\n中医基础理论是研究人体生理、病理的学科，内容较为系统。", image=dense
        )
        self.assertTrue(ok, f"正常页被误伤: {reason}")

        # 不传图像 → 截断检测不生效（纯文本路径不受影响）
        ok, reason = assess_ocr_quality("这是开头一行。")
        self.assertTrue(ok, f"无图像时不应判截断: {reason}")

        # 非图像对象（如 object()）不崩
        ok, reason = assess_ocr_quality("这是开头一行。", image=object())
        self.assertTrue(ok, f"非图像对象不应误伤: {reason}")

    def test_quality_gate_rejects_garbage_then_document_fallback(self):
        """GLM 返回乱码文本（无报错）→ 有文档级兜底时交 MinerU 补漏，不直接掉 paddle。"""
        primary = FakeEngine({"text": "嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯", "confidence": 0.95})
        paddle = FakeEngine({"text": "paddle", "confidence": 0.9})
        doc_fb = FakeEngine({"text": "n/a"})
        router = OCREngineRouter(
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
            document_fallback=doc_fb,
        )

        result = router.ocr_image(object())

        self.assertEqual(result["error_type"], "document_fallback_needed")
        self.assertIn("low_quality", result["error"])
        self.assertEqual(paddle.calls, 0, "乱码页应先交文档级补漏")

    def test_quality_gate_rejects_garbage_then_local_fallback(self):
        """无文档级兜底：乱码 GLM 页掉 paddle→rapid 逐页链。"""
        primary = FakeEngine({"text": "。。。。。\n。。。。。\n。。。。。", "confidence": 0.95})
        paddle = FakeEngine({"text": "paddle ok", "confidence": 0.9})
        router = OCREngineRouter(
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
        )

        result = router.ocr_image(object())

        self.assertEqual(result["engine"], "paddleocr")
        self.assertEqual(result["fallback_error_type"], "low_quality")
        self.assertEqual(primary.calls, 1)

    def test_quality_gate_passes_normal_text(self):
        """正常中文页不被质量门拦截。"""
        text = "第一章 绪论\n这是正常的中文正文内容，用于验证质量门不会误伤。"
        primary = FakeEngine({"text": text, "confidence": 0.95})
        router = OCREngineRouter(primary_engine=primary, primary_engine_id="glm")

        result = router.ocr_image(object())

        self.assertEqual(result["text"], text)
        self.assertEqual(primary.calls, 1)

    def test_quality_gate_disabled(self):
        """quality_gate_enabled=False：乱码文本原样返回，不触发兜底。"""
        text = "\ufffd\ufffd\ufffd 乱码文本"
        primary = FakeEngine({"text": text, "confidence": 0.95})
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="glm", quality_gate_enabled=False
        )

        result = router.ocr_image(object())

        self.assertEqual(result["text"], text)

    def test_quality_gate_covers_non_glm_primary(self):
        """2026-08-27 推广：paddle 主引擎输出同样过纯文本质量门，乱码掉兜底链。"""
        text = "\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd"
        paddle = FakeEngine({"text": text, "confidence": 0.9})
        rapid = FakeEngine({"text": "rapid ok", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=paddle, primary_engine_id="paddleocr"
        )

        result = router.ocr_image(object())

        self.assertEqual(result["engine"], "rapid")
        self.assertEqual(result["fallback_from"], "paddleocr")
        self.assertEqual(result["fallback_error_type"], "low_quality")
        self.assertEqual(paddle.calls, 1)

    def test_quality_gate_intercepts_garbage_fallback_result(self):
        """兜底层返回乱码（如 GLM 挂掉后 paddle 救援也乱）：拦下继续下一层。"""
        primary = FakeEngine({"text": "", "error": "down", "error_type": "network_error"})
        paddle = FakeEngine({"text": "嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯 嗯", "confidence": 0.9})
        rapid = FakeEngine({"text": "rapid 输出了正常的中文正文内容可以过关", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
        )

        result = router.ocr_image(object())

        self.assertEqual(result["engine"], "rapid")
        self.assertEqual(result["fallback_from"], "paddleocr")
        self.assertEqual(paddle.calls, 1)
        self.assertEqual(rapid.calls, 1)

    def test_quality_gate_all_layers_garbage_returns_low_quality(self):
        """整链都乱码：最后一层也被拦 → 返回 low_quality 失败页（留给救援链）。"""
        garbage = "\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd"
        primary = FakeEngine({"text": "", "error": "down", "error_type": "network_error"})
        paddle = FakeEngine({"text": garbage, "confidence": 0.9})
        rapid = FakeEngine({"text": "aaaaaaaaaaaaaaaaaaaaaaaaaa", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
        )

        result = router.ocr_image(object())

        self.assertEqual(result["error_type"], "low_quality")
        self.assertIn("low_quality_ocr", result["error"])
        self.assertEqual(result["engine"], "rapid", "最后被拦的层是 rapid")

    def test_quality_gate_rapid_primary_direct_return(self):
        """rapid 主引擎直通语义不变：乱码被门转败后仍直接返回（无熔断/无链内兜底）。"""
        rapid = FakeEngine({"text": "\ufffd" * 10, "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid, primary_engine=rapid, primary_engine_id="rapid"
        )

        result = router.ocr_image(object())

        self.assertEqual(rapid.calls, 1)
        self.assertEqual(result["error_type"], "low_quality")
        self.assertNotIn("fallback_from", result)
        usage = router.take_usage()
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0]["status"], "error")

    def test_fallback_only_gate_intercepts_garbage(self):
        """ocr_fallback_only（文档级补漏后的最后救援）同样过质量门。"""
        primary = FakeEngine({"text": "glm ok", "confidence": 0.9})
        paddle = FakeEngine({"text": "。。。\n。。。\n。。。", "confidence": 0.9})
        rapid = FakeEngine({"text": "rapid 干净内容足够长能通过门槛检查通过", "confidence": 0.7})
        router = OCREngineRouter(
            rapid_engine=rapid,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
        )

        result = router.ocr_fallback_only(object())

        self.assertEqual(result["engine"], "rapid")
        self.assertEqual(result["fallback_from"], "paddleocr")

    def test_truncation_detection_stays_glm_only(self):
        """带图截断检测只对 GLM 生效：paddle 主引擎短文本+正文密度图不判截断。"""
        import numpy as np

        img = np.full((600, 400), 255, dtype=np.uint8)
        img[100:190, 40:360] = 0  # 正文页典型暗密度
        text = "这是开头一行。"  # <12 内容字符：GLM 会被判 truncated_page
        paddle = FakeEngine({"text": text, "confidence": 0.9})
        router = OCREngineRouter(primary_engine=paddle, primary_engine_id="paddleocr")

        result = router.ocr_image(img)

        self.assertEqual(result["text"], text)

    def test_low_quality_counts_toward_circuit_breaker(self):
        """连续乱码页视同引擎质量故障计入熔断：阈值到达后跳过主引擎。"""
        primary = FakeEngine({"text": "乱" * 40, "confidence": 0.95})
        router = OCREngineRouter(primary_engine=primary, primary_engine_id="glm")
        router._cb_threshold = 2

        router.ocr_image(object())  # fail 1
        router.ocr_image(object())  # fail 2 → 熔断
        self.assertEqual(router._cb_fail_count, 2)
        self.assertGreater(router._cb_open_until, 0)

        # 熔断开 → 不再调主引擎，直接返回失败（无文档级兜底时走 fallback 链）
        primary.result = {"text": "第3次 内容", "confidence": 0.95}
        result = router.ocr_image(object())
        self.assertEqual(primary.calls, 2, "熔断开后不应再调主引擎")
        self.assertEqual(result["error_type"], "circuit_breaker")


class PreheatLocalServersTests(unittest.TestCase):
    """批次开始前后台预热 hy llama-server：空操作/已在运行跳过/未运行拉起。"""

    def test_noop_without_hunyuan_engine(self):
        router = OCREngineRouter()
        router.preheat_local_servers()  # 空操作，不抛
        time.sleep(0.2)

    def test_preheat_skips_when_already_running(self):
        from unittest.mock import MagicMock
        eng = MagicMock()
        eng.available = True
        OCREngineRouter(hunyuan_engine=eng).preheat_local_servers()
        time.sleep(0.3)
        eng.ensure_server.assert_not_called()

    def test_preheat_starts_server_when_down(self):
        from unittest.mock import MagicMock
        eng = MagicMock()
        eng.available = False
        OCREngineRouter(hunyuan_engine=eng).preheat_local_servers()
        time.sleep(0.3)
        eng.ensure_server.assert_called_once()


class DocumentLevelPrimaryTests(unittest.TestCase):
    """文档级主引擎（MinerU 云）没有逐页接口，逐页路径不得调用它。

    2026-10-10 实测：逐页循环每页调一次 MinerU.ocr_image → 恒 internal_error →
    连续 5 次推爆熔断 → 30s→60s 冷却空转，整本几百页卡在半开试探里。
    """

    class _DocEngine(FakeEngine):
        document_level = True
        per_page_supported = False  # MinerUCloudEngine 的真实契约：只有整文档接口

        def ocr_image(self, _image):
            self.calls += 1
            return {"text": "", "confidence": 0, "words": [], "engine": "mineru",
                    "error": "MinerU 是文档级引擎，不走逐页 OCR",
                    "error_type": "internal_error"}

    def test_per_page_path_skips_document_level_primary(self):
        primary = self._DocEngine({})
        paddle = FakeEngine({"text": "paddle result", "confidence": 0.9})
        rapid = FakeEngine({"text": "rapid result", "confidence": 0.7})
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="mineru",
            fallback_engines=[("paddleocr", paddle)], rapid_engine=rapid,
        )

        result = router.ocr_image(object())

        self.assertEqual(primary.calls, 0, "文档级主引擎不该被逐页调用")
        self.assertEqual(result["text"], "paddle result")
        self.assertEqual(result["fallback_error_type"], "document_level_only")

    def test_skips_never_trip_circuit_breaker(self):
        """整本几百页逐页调用不得推爆熔断（熔断只统计真实引擎故障）。"""
        primary = self._DocEngine({})
        paddle = FakeEngine({"text": "paddle result", "confidence": 0.9})
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="mineru",
            fallback_engines=[("paddleocr", paddle)],
        )

        for _ in range(30):
            router.ocr_image(object())

        self.assertEqual(router._cb_fail_count, 0)
        self.assertEqual(router._cb_open_count, 0)
        self.assertEqual(paddle.calls, 30)


if __name__ == "__main__":
    unittest.main()
