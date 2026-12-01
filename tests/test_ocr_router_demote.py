"""DeepSeek 连续复读触发的「本书整本降级」回归。"""

import unittest

from core.ocr_router import OCREngineRouter


class FakeEngine:
    def __init__(self, result):
        self.result = dict(result)
        self.calls = 0
        self.available = True

    def ocr_image(self, _image):
        self.calls += 1
        return dict(self.result)

    def take_usage(self):
        return []


DEGENERATE = {
    "text": "", "error": "模型复读（16384 字，最大 token 已用尽）",
    "error_type": "degenerate_output", "engine": "deepseek",
}
GOOD_FALLBACK = {"text": "兜底正文", "confidence": 0.9, "engine": "xiaomi"}


class BookDemotionTests(unittest.TestCase):
    def _router(self):
        primary = FakeEngine(DEGENERATE)
        fallback = FakeEngine(GOOD_FALLBACK)
        router = OCREngineRouter(
            rapid_engine=fallback, primary_engine=primary,
            primary_engine_id="deepseek")
        return router, primary, fallback

    def test_three_degenerates_demote_primary_for_remaining_pages(self):
        router, primary, fallback = self._router()
        for _ in range(3):
            res = router.ocr_image(object())
            self.assertEqual(res["text"], "兜底正文")
            self.assertEqual(res["primary_error_type"], "degenerate_output")

        self.assertEqual(primary.calls, 3)
        self.assertEqual(router._cb_fail_count, 0)  # 页面质量问题不打爆熔断
        self.assertEqual(router._cb_quality_fails, 3)
        self.assertTrue(router._breaker.book_demoted)

        res = router.ocr_image(object())
        self.assertEqual(primary.calls, 3)  # 不再调用主引擎
        self.assertEqual(fallback.calls, 4)
        self.assertEqual(res["primary_error_type"], "book_demoted")

    def test_clear_restores_primary_for_next_book(self):
        router, primary, _ = self._router()
        for _ in range(3):
            router.ocr_image(object())
        self.assertTrue(router._breaker.book_demoted)

        router.clear_book_demotion()
        self.assertFalse(router._breaker.book_demoted)
        self.assertEqual(router._breaker.degenerate_in_book, 0)

        primary.result = {"text": "正常页", "confidence": 0.9}
        res = router.ocr_image(object())
        self.assertEqual(res["text"], "正常页")
        self.assertEqual(primary.calls, 4)

    def test_non_degenerate_failure_does_not_demote(self):
        router, primary, _ = self._router()
        primary.result = {"text": "", "error": "down", "error_type": "network_error",
                          "engine": "deepseek"}
        for _ in range(4):
            router.ocr_image(object())
        self.assertFalse(router._breaker.book_demoted)
        self.assertEqual(primary.calls, 4)

    def test_shared_worker_state_inherits_book_demotion(self):
        base, primary, fallback = self._router()
        for _ in range(3):
            base.ocr_image(object())

        mirror_primary = FakeEngine(DEGENERATE)
        mirror_fallback = FakeEngine(GOOD_FALLBACK)
        mirror = OCREngineRouter(
            rapid_engine=mirror_fallback, primary_engine=primary,
            primary_engine_id="deepseek")
        mirror.share_worker_state(base)

        mirror.ocr_image(object())
        self.assertEqual(primary.calls, 3)  # 镜像已继承降位，不再打主引擎
        self.assertEqual(mirror_fallback.calls, 1)


if __name__ == "__main__":
    unittest.main()
