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
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


class StateFileAuthorityTests(unittest.TestCase):
    """坑点 63 反向复发（11-25 实测）：状态文件与看门狗内存里的 mode 不同步。

    外部 `--set-mode` 是**另一个进程**执行的、只改文件；常驻看门狗内存里的 mode
    停在旧值 → 批次一掉就被按旧模式拉起（实测：文件=mineru、内存=local，
    云端批次被降级成本地链）。判据必须以文件为准。
    """

    def _state_file(self, tmp, payload):
        p = Path(tmp) / "state.json"
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return p

    def test_pick_mode_prefers_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._state_file(tmp, {"mode": "mineru"})
            with patch.object(cw, "STATE_FILE", p):
                self.assertEqual(cw.pick_mode({"mode": "local"}), "mineru")

    def test_pick_mode_falls_back_to_memory_when_file_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cw, "STATE_FILE", Path(tmp) / "missing.json"):
                self.assertEqual(cw.pick_mode({"mode": "local"}), "local")

    def test_pick_mode_defaults_to_mineru(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cw, "STATE_FILE", Path(tmp) / "missing.json"):
                self.assertEqual(cw.pick_mode({}), "mineru")

    def test_reload_state_keeps_other_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._state_file(tmp, {"mode": "mineru", "input": "D:/x"})
            with patch.object(cw, "STATE_FILE", p):
                got = cw.reload_state({"mode": "local", "last_probe": 5})
        self.assertEqual(got["mode"], "mineru")
        self.assertEqual(got["input"], "D:/x")

    def test_decision_cycle_must_run_inside_the_loop(self):
        """回归锁：卡住判定/探针/切链必须**每轮**跑，不能只在启动时跑一次。

        项目版曾把这段逻辑放在循环之外，之后 while 里只剩「批次掉了就拉起」，
        「失败即停手」「云端恢复自动切回」两条纪律等于没生效。
        """
        src = (ROOT / "scripts" / "cloud_watchdog.py").read_text(encoding="utf-8")
        loop_at = src.rindex("while True:")
        for marker in ("cloud_stuck_minutes(read_batch_log_tail()",
                       "pick_mode(state)",
                       "relaunch(mode, input_dir)"):
            hits = [i for i in range(len(src)) if src.startswith(marker, i)]
            self.assertTrue(any(i > loop_at for i in hits),
                            marker + " 必须落在 while 循环内至少出现一次")


if __name__ == "__main__":
    unittest.main()