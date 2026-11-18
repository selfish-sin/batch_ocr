"""结算页 / 结果面板的档位汇总（纯函数，不创建窗口）。"""
from __future__ import annotations

import unittest

import gui


class TierSummaryTests(unittest.TestCase):
    def test_parts_skip_zero_and_order_fixed(self):
        st = {"tiers": {"建议复核": 2, "良好": 12, "一般": 0}}
        self.assertEqual(gui.tier_summary_parts(st), ["良好 12", "建议复核 2"])

    def test_no_data_is_empty(self):
        self.assertEqual(gui.tier_summary_parts(None), [])
        self.assertEqual(gui.tier_summary_parts({}), [])
        self.assertEqual(gui.tier_summary_parts({"tiers": {}}), [])

    def test_unknown_tier_is_ignored(self):
        """只认三档；拼错的键不能出现在界面上（避免「未能检查 1」这类噪音）。"""
        self.assertEqual(gui.tier_summary_parts({"tiers": {"未能检查": 3}}), [])


if __name__ == "__main__":
    unittest.main()
