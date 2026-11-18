"""批次前预览的离线回归：份数估计与文案单一出口。

坑点 41 的教训是「同一口径多个出口，改一个漏一个」，所以预览文案集中在
main.format_batch_preview 一个函数里，这里直接锁住输出行。
"""
from __future__ import annotations

import unittest
from pathlib import Path

import main


def _files(*names: str) -> list[str]:
    return [str(Path("D:/books") / n) for n in names]


class EstimateBatchPlanTests(unittest.TestCase):
    def test_small_pdfs_cost_one_submission_each(self):
        files = _files("a.pdf", "b.pdf", "c.pdf")
        pages = dict(zip(files, (8, 20, 100)))
        plan = main.estimate_batch_plan(
            files, pages, sizes={f: 1024 for f in files}, cap=5000, used=0)
        self.assertEqual(plan["total_pages"], 128)
        self.assertEqual(plan["est_submissions"], 3)
        self.assertEqual(plan["chunked"], [])
        self.assertEqual(plan["remaining"], 5000)
        self.assertEqual(plan["shortfall"], 0)

    def test_pages_over_190_and_bytes_over_200mb(self):
        f = _files("big.pdf")[0]
        plan = main.estimate_batch_plan([f], {f: 191},
                                        sizes={f: 201 * 1024 * 1024}, cap=5000)
        self.assertEqual(plan["est_submissions"], 2)  # ceil(191/190)=2, ceil(201/200)=2
        self.assertEqual(plan["chunked"][0][0], "big.pdf")

    def test_volume_can_dominate_page_count(self):
        """坑点 39：扫描件页均体积方差极大，只按页数切会漏。"""
        f = _files("scans.pdf")[0]
        plan = main.estimate_batch_plan([f], {f: 10},
                                        sizes={f: 401 * 1024 * 1024}, cap=5000)
        self.assertEqual(plan["est_submissions"], 3)

    def test_images_and_per_page_primary_cost_no_cloud_submissions(self):
        files = _files("a.pdf", "scan.png")
        pages = {f: 10 for f in files}
        plan = main.estimate_batch_plan(files, pages, sizes={}, cap=5000)
        self.assertEqual(plan["est_submissions"], 1)  # 图片走逐页本地链
        per_page = main.estimate_batch_plan(
            files, pages, sizes={}, cap=5000, document_level=False)
        self.assertEqual(per_page["est_submissions"], 0)

    def test_quota_shortfall_is_computed(self):
        files = _files(*(f"b{i}.pdf" for i in range(5)))
        plan = main.estimate_batch_plan(
            files, {f: 8 for f in files}, sizes={}, cap=10, used=8)
        self.assertEqual(plan["est_submissions"], 5)
        self.assertEqual(plan["remaining"], 2)
        self.assertEqual(plan["shortfall"], 3)

    def test_missing_size_falls_back_to_pages_without_crashing(self):
        """源文件已被移走 / 体积取不到时只按页数估，预览绝不能挡住批次。"""
        f = _files("gone.pdf")[0]
        plan = main.estimate_batch_plan([f], {f: 400}, cap=5000)
        self.assertEqual(plan["est_submissions"], 3)  # ceil(400/190)


class FormatPreviewTests(unittest.TestCase):
    def test_document_level_preview_lists_books_pages_and_chunked(self):
        f = _files("big.pdf")
        plan = main.estimate_batch_plan(
            f, {f[0]: 400}, sizes={f[0]: 401 * 1024 * 1024}, cap=5000)
        lines = main.format_batch_preview(plan)
        joined = "\n".join(lines)
        self.assertIn("1 本 / 共 400 页", joined)
        self.assertIn("预计提交约 3 份", joined)
        self.assertIn("需切块 1 本", joined)
        self.assertIn("big.pdf", joined)
        self.assertIn("粗估", joined)  # 明确是下界，不伪装成精确计费

    def test_per_page_primary_preview_says_no_cloud_cost(self):
        f = _files("a.pdf")
        plan = main.estimate_batch_plan(
            f, {f[0]: 10}, sizes={}, cap=5000, document_level=False)
        joined = "\n".join(main.format_batch_preview(plan))
        self.assertIn("不消耗云端额度", joined)
        self.assertNotIn("预计提交约", joined)


class EstimateEtaTests(unittest.TestCase):
    """耗时与降级本数：开跑前要能回答「多久」和「哪几本会变慢」。"""

    def test_eta_scales_with_pages_and_books(self):
        f = _files("a.pdf")
        plan = main.estimate_batch_plan(
            [f[0]], {f[0]: 100}, sizes={f[0]: 1024}, cap=5000,
            sec_per_page=3.0, sec_per_book=10.0)
        self.assertEqual(plan["est_seconds"], 100 * 3 + 10)

    def test_degrade_counts_whole_books(self):
        """额度只够 2 份、要 3 份 → 整本降级 1 本（文档级引擎不按页降）。"""
        files = _files("a.pdf", "b.pdf", "c.pdf")
        plan = main.estimate_batch_plan(
            files, {f: 8 for f in files}, sizes={}, cap=2, used=0)
        self.assertEqual(plan["est_submissions"], 3)
        self.assertEqual(plan["degrade_books"], 1)

    def test_no_degrade_when_quota_covers(self):
        files = _files("a.pdf")
        plan = main.estimate_batch_plan(
            files, {f: 8 for f in files}, sizes={}, cap=5)
        self.assertEqual(plan["degrade_books"], 0)

    def test_preview_mentions_eta_and_degrade(self):
        files = _files("a.pdf", "b.pdf", "c.pdf")
        plan = main.estimate_batch_plan(
            files, {f: 8 for f in files}, sizes={}, cap=2,
            sec_per_page=6.0, sec_per_book=20.0, history_runs=4)
        joined = "\n".join(main.format_batch_preview(plan))
        self.assertIn("预计耗时约", joined)
        self.assertIn("额度不足", joined)
        self.assertIn("1 本", joined)
        self.assertIn("历史 4 批均值", joined)   # 有样本时说明依据，不伪装成精确值


class HistoryPaceTests(unittest.TestCase):
    def test_median_of_recent_runs(self):
        class _Db:
            def list_runs(self, limit=20):
                return [
                    {"total_pages": 100, "elapsed_sec": 200, "status": "ok"},   # 2.0
                    {"total_pages": 100, "elapsed_sec": 400, "status": "ok"},   # 4.0
                    {"total_pages": 100, "elapsed_sec": 300, "status": "ok"},   # 3.0
                ]

        sec, n = main.history_sec_per_page(_Db())
        self.assertEqual(n, 3)
        self.assertAlmostEqual(sec, 3.0)

    def test_error_runs_are_ignored(self):
        """中途崩掉的批次耗时不可比，不能污染均值。"""

        class _Db:
            def list_runs(self, limit=20):
                return [
                    {"total_pages": 100, "elapsed_sec": 100, "status": "error"},
                    {"total_pages": 100, "elapsed_sec": 600, "status": "ok"},
                ]

        sec, n = main.history_sec_per_page(_Db())
        self.assertEqual(n, 1)
        self.assertAlmostEqual(sec, 6.0)

    def test_read_failure_falls_back_to_default(self):
        class _Db:
            def list_runs(self, limit=20):
                raise RuntimeError("database is locked")

        sec, n = main.history_sec_per_page(_Db())
        self.assertEqual(n, 0)
        self.assertEqual(sec, main.DEFAULT_SEC_PER_PAGE)

    def test_no_samples_falls_back_to_default(self):
        class _Db:
            def list_runs(self, limit=20):
                return []

        sec, n = main.history_sec_per_page(_Db())
        self.assertEqual(n, 0)
        self.assertEqual(sec, main.DEFAULT_SEC_PER_PAGE)


if __name__ == "__main__":
    unittest.main()
