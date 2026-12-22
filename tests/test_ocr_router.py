import time
import unittest
from unittest.mock import patch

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

    def test_breaker_open_still_tries_local_chain_before_document(self):
        """熔断开 + 配了文档级兜底：**仍先试本地链**（2026-11-25 重构）。

        旧行为是「熔断即 defer 给云端」，一本几百页会整体压在 MinerU 队列上，
        pending 时整条流水线停摆。新顺序：熔断只跳过主引擎，本地链照常接管。
        """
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

        self.assertEqual(result.get("text"), "paddle", "熔断时本地链应接管")
        self.assertEqual(primary.calls, 0, "熔断中主引擎不该被调用")
        self.assertEqual(paddle.calls, 1)
        self.assertEqual(rapid.calls, 0, "paddle 成功就不该继续往下")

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

    def test_primary_failure_prefers_local_chain_over_document(self):
        """主引擎单页失败 + 配了文档级兜底：**本地链先接住**（2026-11-25 重构）。

        旧行为是「主引擎一失败就交云端」，7 页小缺口白等 20 分钟云端队列；
        新顺序：主引擎 → 本地逐页链 → 云端文档级（本地能救就不烧云端额度）。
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

        self.assertEqual(result.get("text"), "paddle")
        self.assertEqual(primary.calls, 1)
        self.assertEqual(paddle.calls, 1, "本地链应先于云端接管")
        self.assertEqual(rapid.calls, 0)

    def test_local_chain_all_fail_marks_document_fallback(self):
        """本地链全败才打 document_fallback_needed，且带 local_chain_failed 标记。"""
        primary = FakeEngine({"text": "", "error": "glm empty", "error_type": "empty_result"})
        paddle = FakeEngine({"text": "", "error": "paddle empty",
                             "error_type": "empty_result"})
        doc_fb = FakeEngine({"text": "n/a"})
        router = OCREngineRouter(
            rapid_engine=None,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
            document_fallback=doc_fb,
        )

        result = router.ocr_image(object())

        self.assertEqual(result["error_type"], "document_fallback_needed")
        self.assertTrue(result.get("local_chain_failed"),
                        "标记给 main：本地链已跑过，别再逐页重试同一串引擎")
        self.assertEqual(paddle.calls, 1, "本地链确实被尝试过")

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

    # ── 复读机页（2026-10-10：整页复读同几句，字符全合法，上面几条门槛全拦不住）──

    def test_repetition_loop_detected(self):
        """真复读页必须拦下：全页合法汉字，只是同一句重复几百次。"""
        from core.ocr_router import assess_ocr_quality, is_repetition_loop

        # 带递增编号的中文复读（fid 449 抵抗的全球化 p33 GLM 实录形态）
        looped = "".join(
            f"（{i}）试管体表面有菌膜是细胞脱酒寡米类的政治社会凯识。" for i in range(300))
        ok, reason = assess_ocr_quality(looped)
        self.assertFalse(ok, "带编号的中文复读页未拦截")
        self.assertEqual(reason, "repetition_loop")

        # 复读单元比 12 字窗长（fid 619 布迪厄 关键概念 p275 MinerU 实录形态）：
        # 窗口计数只有几十次、覆盖率也不高，但整页就是一个句子在换编号
        long_unit = "Theorem 1.2. (A) " + "".join(
            "Let \\( \\mathcal{O}(%d) \\) be the set of all finite fields, respectively. " % i
            for i in range(80))
        self.assertTrue(is_repetition_loop(long_unit), "复读单元长于滑窗时漏判")
        self.assertFalse(assess_ocr_quality(long_unit)[0])

    def test_repetition_loop_spares_legit_repetitive_pages(self):
        """天然高重复的合法页不能误伤（全库实测合法页最高 13 次，判据线在 20 次）。"""
        from core.ocr_router import (_repetition_body, assess_ocr_quality,
                                     is_repetition_loop)

        # 目录页：每行标题不同，只有点引线相同（引线必须被剔掉；标题长度与引线长度
        # 按真实书页配比——引线太长会先被既有的「单字符刷屏」门槛拦下，那是另一条规则）
        titles = ["绪论", "阴阳五行学说", "藏象学说", "气血津液与经络", "病因病机",
                  "诊法概要", "八纲辨证", "气血津液辨证", "脏腑辨证", "卫气营血辨证",
                  "三焦辨证", "经络辨证", "防治原则", "养生与康复", "中药基本知识",
                  "方剂配伍", "内科常见病证", "妇科常见病证", "儿科常见病证", "针灸治疗"]
        tails = ["概述", "考辨", "辑要", "述评", "发微", "钩玄", "纂要", "通释", "类编", "举隅"]
        toc = "\n".join(
            f"第{i + 1}章 {titles[i % 20]}{tails[i % 10]}与临床运用"
            + "\u2009. . . . . ." + f" {i * 3}" for i in range(60))

        table = ("| 证型 | 主症 | 治法 | 方药 |\n| --- | --- | --- | --- |\n"
                 + "\n".join(f"| 风寒证{i} | 恶寒重 | 辛温解表 | 麻黄汤 |" for i in range(30)))
        html_table = ("<table><tr><th>项目</th><th>数值</th></tr>"
                      + "".join("<tr><td>甲</td><td>12</td></tr>" for _ in range(40))
                      + "</table>")

        # 书目页：连续条目共用同一丛书/出版社名（fid 116 重读马克思 p398 实录形态）
        refs = "\n".join(
            f"马克思18{60 + i}年{i % 12 + 1}月{i % 28 + 1}日致恩格斯，"
            f"马克思恩格斯全集第{i + 20}卷，中文1版，北京：人民出版社，"
            f"19{70 + i % 20}年，第{i + 3}页。" for i in range(14))

        # 考试填空页：成排点线与纯标点行（原 153 页误报的主源）
        exam = "\n".join(
            f"{i}. 太阳蓄血证兼表证的治疗法是先攻其里后解其表，方用桃核承气汤加减"
            f"\u2009. . . . . . . . . . . . . . . . . . . . . . . . . .\n"
            f"{i}0. ，·，·，·，·，·，·，·，·，·，·，·，·，·，·，·，·" for i in range(1, 25))

        # 纯数字表：数字行被「噪声行」规则整行剔除（数字流水天然高重复但不代表复读）
        numbers = "\n".join(
            " ".join(str((i * 7 + j) * 13 % 997) for j in range(12)) for i in range(30))

        # 数字密集的正常页（会计/统计类）：数字多、文字少——用压缩比当判据会误报，
        # 用窗口计数不会（窗口须含 ≥2 个非数字字符）
        dense = "\n".join(
            f"第{i + 1}条：期末余额 {i * 137 % 9000} 元，本期计提 {i * 29 % 700} 元，"
            f"累计折旧 {i * 53 % 5000} 元，账面价值 {i * 91 % 3000} 元。"
            for i in range(30))

        prose = ("第一章 绪论\n中医基础理论是研究人体生理、病理以及疾病的诊断和防治"
                 "等的一门学科，它是以中国古代哲学思想为基础，结合长期的医疗实践逐步"
                 "形成并发展起来的医学理论体系。\n\n"
                 "（一）整体观念\n整体就是统一性和完整性。中医学非常重视人体本身的"
                 "统一性、完整性及其与自然界的相互关系，认为人体是一个有机整体。"
                 "构成人体的各个组成部分之间，在结构上不可分割，在功能上相互协调、"
                 "互为补充，在病理上则相互影响。\n\n"
                 "（二）辨证论治\n辨证论治是中医认识疾病和治疗疾病的基本原则，是中医"
                 "学的基本特点之一。证，是机体在疾病发展过程中的某一阶段的病理概括，"
                 "反映了疾病发展过程中某一阶段的病理变化的本质。") * 3

        # 表格页：整行剔除是判据的一部分（rowspan 展开后同格值本来就重复），
        # 所以表格页的正文为空 → 天然放行；这里只锁「不误判」与「质量门放行」
        for name, page in [("markdown 表格", table), ("HTML 表格", html_table),
                           ("纯数字表", numbers)]:
            self.assertFalse(is_repetition_loop(page), f"误判复读：{name}")
            ok, reason = assess_ocr_quality(page)
            self.assertTrue(ok, f"质量门误伤：{name} -> {reason}")

        for name, page in [("目录页", toc), ("书目页", refs), ("考试填空页", exam),
                           ("数字密集页", dense), ("正常正文", prose)]:
            # 先确认样本真的过了长度门槛，否则测试会退化成「短页直接放行」的空断言
            self.assertGreaterEqual(len(_repetition_body(page)), 600, f"{name} 样本太短")
            self.assertFalse(is_repetition_loop(page), f"误判复读：{name}")
            ok, reason = assess_ocr_quality(page)
            self.assertTrue(ok, f"质量门误伤：{name} -> {reason}")

        # 太短的页直接放行（无重复空间）
        self.assertFalse(is_repetition_loop("（105）试管体表面有菌膜。"))

        # 已知漏网：纯数字复读（时间戳流水「1. 2024-04-24 14:00:11」重复几十行）。
        # 判据要求命中窗含 ≥2 个非数字字符，否则数字表会大批误报（实测 fid 322/276、
        # 104/694 这类数字页窗口全是数字）。全库 17.5 万页里这类只有 1 页（fid 699
        # p44），权衡后选择漏判——别为它把数字页全打成失败页。
        stamps = "\n".join(f"{i}. 2024-04-24 14:00:11" for i in range(80))
        self.assertFalse(is_repetition_loop(stamps), "若改判据请同步更新这条与 CONTEXT")



    def test_quality_gate_garbage_prefers_local_chain(self):
        """GLM 返回乱码文本（无报错）→ 先走本地链接住（2026-11-25 重构）。

        乱码/复读是**页面**属性，本地引擎同样能识别；旧逻辑把它直接推给云端，
        7 页小缺口也要走一趟上传往返。
        """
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

        self.assertEqual(result.get("text"), "paddle", "本地链应先接住乱码页")
        self.assertEqual(paddle.calls, 1)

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

    def test_fallback_only_passes_image_to_quality_gate(self):
        """补漏兜底链必须把 image 传给质量门，否则带图截断检测被绕过。"""
        primary = FakeEngine({"text": "glm ok", "confidence": 0.9})
        paddle = FakeEngine({"text": "paddle 正文内容足够长能通过门槛检查", "confidence": 0.9})
        router = OCREngineRouter(
            rapid_engine=None,
            primary_engine=primary,
            primary_engine_id="glm",
            fallback_engines=[("paddleocr", paddle)],
        )
        sentinel_image = object()
        seen = []
        with patch.object(router, "_gate_text_quality",
                          side_effect=lambda eid, text, image: seen.append(image) or None):
            router.ocr_fallback_only(sentinel_image)
        self.assertEqual(seen, [sentinel_image])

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

    def test_low_quality_alone_does_not_trip_infra_breaker(self):
        """质检不过首先是**页面**属性，不许直接推进基础设施熔断。

        2026-11-25 实测：xf-ocr 15 秒内 10 次 repetition_loop → 2 次熔断，
        后面正常页全被跳过，最后为救 1 页又整本重烧 MinerU 额度；而同一页
        xiaomi/paddleocr/rapid 三个独立引擎也全判复读——这是页面问题。
        """
        primary = FakeEngine({"text": "乱" * 40, "confidence": 0.95})
        router = OCREngineRouter(primary_engine=primary, primary_engine_id="glm")
        router._cb_threshold = 2

        for _ in range(10):
            result = router.ocr_image(object())
            self.assertEqual(result.get("error_type"), "low_quality")

        self.assertEqual(router._cb_fail_count, 0, "质检不过不计入基础设施熔断")
        self.assertEqual(router._cb_open_until, 0.0)
        self.assertEqual(primary.calls, 10, "主引擎仍应每页都被调用")

    def test_empty_result_does_not_trip_breaker(self):
        """逐页引擎「这页没吐字」(empty_result) 同 empty_response 口径，不计熔断。"""
        primary = FakeEngine({"text": "", "error": "no text", "error_type": "empty_result"})
        router = OCREngineRouter(primary_engine=primary, primary_engine_id="xf-ocr")
        router._cb_threshold = 2

        for _ in range(5):
            router.ocr_image(object())

        self.assertEqual(router._cb_fail_count, 0)
        self.assertEqual(router._cb_open_until, 0.0)
        self.assertEqual(primary.calls, 5)

    def test_low_quality_burst_eventually_trips_breaker(self):
        """整本持续崩坏仍是引擎问题：连续达到 quality_failure_limit 才熔断。"""
        primary = FakeEngine({"text": "乱" * 40, "confidence": 0.95})
        router = OCREngineRouter(primary_engine=primary, primary_engine_id="glm")
        router._cb_quality_limit = 3

        for _ in range(3):
            router.ocr_image(object())
        self.assertGreater(router._cb_open_until, 0)
        self.assertEqual(primary.calls, 3)

        router.ocr_image(object())
        self.assertEqual(primary.calls, 3, "熔断后不应再调主引擎")

    def test_success_resets_quality_failure_streak(self):
        """中间有成功页就说明引擎没坏：连续质检失败计数清零。"""
        primary = FakeEngine({"text": "乱" * 40, "confidence": 0.95})
        router = OCREngineRouter(primary_engine=primary, primary_engine_id="glm")
        router._cb_quality_limit = 3

        router.ocr_image(object())
        router.ocr_image(object())
        self.assertEqual(router._cb_quality_fails, 2)

        primary.result = {"text": "正常的一页正文内容", "confidence": 0.9}
        router.ocr_image(object())
        self.assertEqual(router._cb_quality_fails, 0)
        self.assertEqual(router._cb_open_until, 0.0)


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

    def test_structural_skip_logged_once_and_never_blames_primary(self):
        """结构性跳过：整批只说一次，且不得记成「从主引擎降级」。

        2026-11 实测：逐页路径每页打一行
        「OCR fallback: from=mineru to=xiaomi error_type=document_level_only
          error=per_page_unsupported: 主引擎无逐页接口，逐页路径跳过」——
        162 页刷 162 行，且**谎报**降级来源（mineru 压根没被调用过）。
        main._fb 见到 fallback_from 就记账，于是几百页凭空多出并不存在的
        「降级」记录，用量/诊断里会被误读成 MinerU 故障。
        """
        primary = self._DocEngine({})
        paddle = FakeEngine({"text": "paddle result", "confidence": 0.9})
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="mineru",
            fallback_engines=[("paddleocr", paddle)],
        )

        with self.assertLogs("core.ocr_router", level="INFO") as cap:
            results = [router.ocr_image(object()) for _ in range(5)]

        self.assertEqual(primary.calls, 0, "主引擎没有逐页接口，不该被调用")
        self.assertEqual(paddle.calls, 5, "五页都该由兜底引擎识别")
        self.assertIsNone(results[0]["fallback_from"], "结构性跳过不是降级，来源应为空")
        self.assertEqual(results[0]["fallback_error_type"], "document_level_only")
        lines = [r.getMessage() for r in cap.records]
        self.assertEqual(len([l for l in lines if "只支持整本解析" in l]), 1,
                         "整批只应说明一次，不该逐页重复")
        self.assertEqual([l for l in lines if "per_page_unsupported" in l], [])
        self.assertEqual([l for l in lines if "fallback: from=mineru" in l], [],
                         "不得谎报降级来源")

    def test_real_fallback_still_logged_per_page(self):
        """真降级（主引擎被调用后失败）必须照常逐页打 info，别被一起消音。"""
        primary = FakeEngine({"text": "", "confidence": 0,
                              "error": "network_error: boom",
                              "error_type": "network_error"})
        paddle = FakeEngine({"text": "paddle result", "confidence": 0.9})
        router = OCREngineRouter(
            primary_engine=primary, primary_engine_id="mineru",
            fallback_engines=[("paddleocr", paddle)],
        )

        with self.assertLogs("core.ocr_router", level="INFO") as cap:
            results = [router.ocr_image(object()) for _ in range(3)]

        self.assertEqual(primary.calls, 3)
        self.assertEqual(results[0]["fallback_from"], "mineru", "真降级要照实记来源")
        lines = [r.getMessage() for r in cap.records]
        self.assertEqual(
            len([l for l in lines if "OCR fallback: from=mineru to=paddleocr" in l]), 3,
            "真降级必须逐页可见")


if __name__ == "__main__":
    unittest.main()


class TestModelReasoningLeak:
    """MinerU 空白页幻觉：英文自述必须判不合格（2026-12-08 全库 78 页）。"""

    def test_real_hallucination_rejected(self):
        from core.ocr_router import assess_ocr_quality
        text = ("The Ground Truth image displays a single, solid horizontal line. "
                "According to Rule 2 (UNDERSCORE & LINE RULES), this is a stylistic "
                "or background line, not a placeholder underscore. Therefore, the OCR "
                "result must ignore it. The provided OCR content is \"____\", which "
                "consists of four underscores.")
        ok, reason = assess_ocr_quality(text)
        assert not ok and reason == "model_reasoning_leak"

    def test_normal_english_page_ok(self):
        from core.ocr_router import assess_ocr_quality
        text = ("The present study examines the constitution of meaning in Husserl's "
                "phenomenology. It argues that intentionality is not a relation between "
                "two entities but a structural feature of conscious life.")
        assert assess_ocr_quality(text)[0]

    def test_chinese_page_with_phrase_not_leak(self):
        from core.ocr_router import assess_ocr_quality
        text = ("这一段讨论 The Ground Truth image 这个术语在中文语境中的译法，"
                "并给出若干例句与解释，中文占绝对多数，不应被当成模型自述。")
        assert assess_ocr_quality(text)[0]
