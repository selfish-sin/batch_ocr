"""MinerU 当日页数额度聚合测试（Database 直测 + GUI 文案纯函数）。

MinerU 一条 usage = 一个文档块，页数藏在 extra.batch_pages——不聚合就
答不出「免费 1000 页/天还剩多少」（2026-08-27 修复可见性盲区）。
"""

import os
import tempfile
import unittest
from datetime import datetime, timezone

from core.database import Database

# gui.py 模块级 import 会拉起平台 hack（win32 console 隐藏）但不需要 Tk 实例，
# 纯函数可离线单测（与 tests/test_task_list_state.py 同口径）
from gui import mineru_quota_text


def _insert_call(db, engine, extra, created_at, status="ok", run_id="r1"):
    db._exec(
        "INSERT INTO usage_calls (run_id, file_id, page_num, engine, model, stage,"
        " prompt_tokens, completion_tokens, total_tokens, elapsed_sec, status,"
        " error_type, extra, created_at)"
        " VALUES (?, NULL, NULL, ?, 'm', 'recognize', NULL, NULL, NULL, 1.0, ?,"
        " NULL, ?, ?)",
        (run_id, engine, status, extra, created_at),
    )


class MineruDailyPagesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def test_sums_batch_pages_today_only(self):
        """只聚合今天的 MinerU batch_pages；其他引擎/其他日期不算。"""
        _insert_call(self.db, "mineru", '{"batch_pages": 190}', "2026-08-27 10:00:00")
        _insert_call(self.db, "mineru", '{"batch_pages": 27}', "2026-08-27 12:30:00")
        _insert_call(self.db, "glm", '{"chars": 500}', "2026-08-27 13:00:00")
        _insert_call(self.db, "mineru", '{"batch_pages": 999}',
                     "2026-08-26 09:00:00")  # 昨天

        pages = self.db.get_mineru_daily_pages("2026-08-27")
        self.assertEqual(pages, 217)

    def test_broken_extra_json_counts_zero(self):
        """坏 JSON / 缺 batch_pages 的行按 0 计，不拖垮整笔聚合。"""
        _insert_call(self.db, "mineru", "{not-json", "2026-08-27 10:00:00")
        _insert_call(self.db, "mineru", '{"fallback_from": "glm"}', "2026-08-27 11:00:00")
        _insert_call(self.db, "mineru", '{"batch_pages": 5}', "2026-08-27 12:00:00")

        self.assertEqual(self.db.get_mineru_daily_pages("2026-08-27"), 5)

    def test_error_status_still_counts(self):
        """失败任务也计额度（上传即可能消耗），按已用上限示警。"""
        _insert_call(self.db, "mineru", '{"batch_pages": 30}',
                     "2026-08-27 10:00:00", status="error")

        self.assertEqual(self.db.get_mineru_daily_pages("2026-08-27"), 30)

    def test_no_rows_returns_zero(self):
        self.assertEqual(self.db.get_mineru_daily_pages("2030-01-01"), 0)

    def test_no_arg_defaults_to_today(self):
        """无参调用（生产路径：GUI 用量页 + CLI 开始前/完成汇总）聚合本地今天。

        回归：08-27 前无参分支把 params 传成 None（0 绑定），SQL 带 ? 时
        抛 ProgrammingError 被上层 except 吞掉——三处真实调用全部失败。
        created_at 生产格式是 UTC，这里同口径插入。
        """
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        _insert_call(self.db, "mineru", '{"batch_pages": 50}', now)
        _insert_call(self.db, "mineru", '{"batch_pages": 999}',
                     "2026-01-01 09:00:00")  # 往日不计

        pages = self.db.get_mineru_daily_pages()  # 不带参数，走默认分支
        self.assertEqual(pages, 50)


class MineruQuotaTextTests(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(mineru_quota_text(0), ("今日 MinerU：0 / 1,000 页", "ok"))
        self.assertEqual(mineru_quota_text(799), ("今日 MinerU：799 / 1,000 页", "ok"))
        self.assertEqual(
            mineru_quota_text(800), ("今日 MinerU：800 / 1,000 页（余额偏少）", "warn"))
        self.assertEqual(
            mineru_quota_text(1000),
            ("今日 MinerU：1,000 / 1,000 页（额度已用完，走本地引擎）", "full"))
        self.assertEqual(
            mineru_quota_text(1234),
            ("今日 MinerU：1,234 / 1,000 页（额度已用完，走本地引擎）", "full"))

    def test_bad_input_tolerated(self):
        text, level = mineru_quota_text(None)
        self.assertIn("0 / 1,000", text)
        self.assertEqual(level, "ok")


class MineruQuotaRemainingTextTests(unittest.TestCase):
    """remaining=True 剩余视角（结算页/批次完成面板），阈值口径与已用视角一致。"""

    def test_levels(self):
        self.assertEqual(
            mineru_quota_text(0, remaining=True),
            ("MinerU 今日剩余：1,000 / 1,000 页", "ok"))
        self.assertEqual(
            mineru_quota_text(200, remaining=True),
            ("MinerU 今日剩余：800 / 1,000 页", "ok"))
        self.assertEqual(
            mineru_quota_text(800, remaining=True),
            ("MinerU 今日剩余：200 / 1,000 页（余额偏少）", "warn"))
        self.assertEqual(
            mineru_quota_text(1000, remaining=True),
            ("MinerU 今日剩余：0 / 1,000 页（额度已用完，走本地引擎）", "full"))
        self.assertEqual(
            mineru_quota_text(1234, remaining=True),
            ("MinerU 今日剩余：0 / 1,000 页（额度已用完，走本地引擎）", "full"))

    def test_bad_input_tolerated(self):
        text, level = mineru_quota_text(None, remaining=True)
        self.assertIn("1,000 / 1,000", text)
        self.assertEqual(level, "ok")


if __name__ == "__main__":
    unittest.main()
