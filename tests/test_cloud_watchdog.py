"""cloud_watchdog 的纯函数回归（2026-11-25 随坑点 59/60 一并落库）。

锁三件事：
  1. 卡住判定只认批次日志里的「云端解析开始」+ 后续无完成标记，
     且不采信 DB 里跨批次遗留的陈旧 processing 行（那是 11-24 误报「卡了 488 分钟」的根因）。
  2. 探针预算闸门：间隔不够或当日次数用满 → 不许探。
  3. 预算账跨日自动清零、每次探针记账、last_probe 更新。
"""
from __future__ import annotations

import datetime
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("cloud_watchdog", ROOT / "scripts" / "cloud_watchdog.py")
cw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cw)


class CloudStuckDetectionTests(unittest.TestCase):
    def _now(self):
        return datetime.datetime(2026, 11, 25, 12, 0, 0)

    def test_no_start_marker_returns_none(self):
        lines = ["2026-11-25 10:00:00 [INFO] __main__: 别的日志",
                 "2026-11-25 11:00:00 [INFO] __main__: 别的日志"]
        self.assertIsNone(cw.cloud_stuck_minutes(lines, self._now()))

    def test_completion_after_start_means_not_stuck(self):
        lines = ["2026-11-25 11:00:00 [INFO] __main__: MinerU 云端解析开始：某书，385 页",
                 "2026-11-25 11:03:00 [INFO] __main__: MinerU 文档级 OCR: 成功 178 页，失败 0 页"]
        self.assertIsNone(cw.cloud_stuck_minutes(lines, self._now()))

    def test_fallback_marker_also_means_not_stuck(self):
        lines = ["2026-11-25 11:00:00 [INFO] __main__: MinerU 云端解析开始：某书",
                 "2026-11-25 11:20:00 [WARNING] __main__: 云端解析降级 → 已退回逐页链"]
        self.assertIsNone(cw.cloud_stuck_minutes(lines, self._now()))

    def test_no_completion_after_start_is_stuck(self):
        lines = ["2026-11-25 11:00:00 [INFO] __main__: MinerU 云端解析开始：某书，385 页"]
        mins = cw.cloud_stuck_minutes(lines, self._now(), stuck_min=12)
        self.assertIsNotNone(mins)
        self.assertAlmostEqual(mins, 60.0, delta=0.5)

    def test_below_threshold_is_not_stuck(self):
        lines = ["2026-11-25 11:55:00 [INFO] __main__: MinerU 云端解析开始：某书"]
        self.assertIsNone(cw.cloud_stuck_minutes(lines, self._now(), stuck_min=12))

    def test_unparsable_timestamp_returns_none(self):
        lines = ["MinerU 云端解析开始：某书（没有时间戳）"]
        self.assertIsNone(cw.cloud_stuck_minutes(lines, self._now()))
    def test_rescue_lines_are_ignored(self):
        lines = ['2026-11-25 11:00:00 [INFO] __main__: MinerU 云端解析开始：某书，385 页',
                 'rescue_batch.log: ===== v3 2026-11-25T09:29 | 某书 =====']
        mins = cw.cloud_stuck_minutes(lines, self._now(), stuck_min=12)
        self.assertAlmostEqual(mins, 60.0, delta=0.5)

    def test_is_rescue_line_matches_markers(self):
        self.assertTrue(cw._is_rescue_line('[STATUS] _rescue | 某书 | mode=llm'))
        self.assertTrue(cw._is_rescue_line('[STATUS] rescue_v4_20261125_093000'))
        self.assertFalse(cw._is_rescue_line('2026-11-25 11:00:00 [INFO] __main__: MinerU 云端解析开始：某书'))

    def test_chunk_level_mark_does_not_reset_book_timer(self):
        """单块回来（图片落盘）不算整本有结论：3 块书只回 1 块，其余卡住时仍要判卡住。"""
        lines = ['2026-11-25 10:05:11 [INFO] __main__: MinerU 云端解析开始：某书，390 页',
                 '2026-11-25 10:10:09 [INFO] core.mineru_api: MinerU 图片落盘 4 张']
        now = datetime.datetime(2026, 11, 25, 11, 0, 0)
        mins = cw.cloud_stuck_minutes(lines, now, stuck_min=12)
        self.assertIsNotNone(mins)
        self.assertAlmostEqual(mins, 54.8, delta=0.5)

    def test_book_done_mark_still_clears(self):
        lines = ['2026-11-25 10:05:11 [INFO] __main__: MinerU 云端解析开始：某书，390 页',
                 '2026-11-25 10:10:09 [INFO] core.mineru_api: MinerU 图片落盘 4 张',
                 '2026-11-25 10:20:00 [INFO] __main__: MinerU 文档级 OCR: 成功 388 页，失败 0 页']
        self.assertIsNone(cw.cloud_stuck_minutes(lines, self._now(), stuck_min=12))



class ProbeBudgetTests(unittest.TestCase):
    def test_gap_not_reached_blocks_probe(self):
        state = {"last_probe": 1000.0}
        budget = {"day": "2026-11-25", "count": 0}
        self.assertFalse(cw.probe_allowed(state, budget, 1000.0 + 60, 1800, 6))

    def test_gap_reached_allows_probe(self):
        state = {"last_probe": 1000.0}
        budget = {"day": "2026-11-25", "count": 2}
        self.assertTrue(cw.probe_allowed(state, budget, 1000.0 + 1800, 1800, 6))

    def test_daily_cap_blocks_probe(self):
        state = {"last_probe": 0.0}
        budget = {"day": "2026-11-25", "count": 6}
        self.assertFalse(cw.probe_allowed(state, budget, 999999.0, 1800, 6))

    def test_record_probe_counts_and_sets_last_probe(self):
        state = {"last_probe": 0.0}
        budget = {"day": "2026-11-25", "count": 0, "history": []}
        cw.record_probe(state, budget, True, "", 12345.0, "2026-11-25")
        self.assertEqual(budget["count"], 1)
        self.assertEqual(state["last_probe"], 12345.0)
        self.assertEqual(len(budget["history"]), 1)
        self.assertTrue(budget["history"][0]["up"])

    def test_record_probe_resets_count_on_new_day(self):
        state = {"last_probe": 0.0}
        budget = {"day": "2026-11-24", "count": 6, "history": [{"ts": "x"}]}
        cw.record_probe(state, budget, False, "timeout", 1.0, "2026-11-25")
        self.assertEqual(budget["day"], "2026-11-25")
        self.assertEqual(budget["count"], 1)
        self.assertEqual(len(budget["history"]), 1)


class ResolveInputTests(unittest.TestCase):
    def test_explicit_wins(self):
        self.assertEqual(cw.resolve_input("D:/x", {"input": "D:/y"}), "D:/x")

    def test_state_used_when_no_explicit(self):
        self.assertEqual(cw.resolve_input(None, {"input": "D:/y"}), "D:/y")


if __name__ == "__main__":
    unittest.main()