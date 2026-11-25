"""MinerU 当日额度聚合测试（Database 直测 + GUI 文案纯函数）。

2026-10-08 更正：**计费单位是「文件份数」不是「页」**——MinerU 后台显示
「今日解析文件数 / 5000」，一次任务提交扣 1 份，与该文件页数无关（实测
8 页书提交即扣 1 份）。展示口径改用 `get_mineru_daily_files`（COUNT 提交数）；
旧的 `get_mineru_daily_pages`（SUM batch_pages）保留但不再用于额度展示。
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


class MineruDailyFilesTests(unittest.TestCase):
    """2026-10-08 起展示口径 = **文件份数**（MinerU 按文件计费，不按页）。

    一次任务提交 = 1 份，与该文件多少页无关：8 页的书与 190 页的书都扣 1 份。
    旧 `get_mineru_daily_pages`（SUM batch_pages）保留但不再用于展示。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def test_counts_submissions_not_pages(self):
        _insert_call(self.db, "mineru", '{"batch_pages": 8}', "2026-08-27 10:00:00")
        _insert_call(self.db, "mineru", '{"batch_pages": 190}', "2026-08-27 12:30:00")
        # 别的引擎、别的日期都不算
        _insert_call(self.db, "glm", '{"chars": 500}', "2026-08-27 13:00:00")
        _insert_call(self.db, "mineru", '{"batch_pages": 999}', "2026-08-26 09:00:00")

        self.assertEqual(self.db.get_mineru_daily_files("2026-08-27"), 2,
                         "2 次提交 = 2 份，与 batch_pages 8/190 无关")
        self.assertEqual(self.db.get_mineru_daily_files("2030-01-01"), 0)

    def test_counts_failed_submissions_too(self):
        """失败任务同样可能已占用配额，按已用示警更安全（与旧口径一致）。"""
        _insert_call(self.db, "mineru", '{"batch_pages": 5}', "2026-08-27 10:00:00",
                     status="error")
        self.assertEqual(self.db.get_mineru_daily_files("2026-08-27"), 1)

    def test_no_arg_defaults_to_today(self):
        """无参调用（GUI 用量页 + CLI 开始前/完成汇总）聚合本地今天。"""
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        _insert_call(self.db, "mineru", '{"batch_pages": 50}', now)
        _insert_call(self.db, "mineru", '{"batch_pages": 999}', "2020-01-01 09:00:00")
        self.assertEqual(self.db.get_mineru_daily_files(), 1)

    def test_no_arg_binds_one_param(self):
        """回归坑点 25：params=None 是「不绑参数」，SQL 带 ? 会 0 绑定抛错。

        不读 `inspect.getsource`：它走 `linecache`，全量跑时会被其它测试
        提前读入并缓存的版本污染，导致断言偶发失败（2026-11-25 实测：
        单跑/文件内跑通过，全量跑报 `(day,)` 找不到）。直接读源码文件取该函数段。
        """
        from pathlib import Path
        import core.database as dbmod
        src = Path(dbmod.__file__).read_text(encoding="utf-8")
        start = src.index("def get_mineru_daily_files")
        body = src[start:start + 1500]
        self.assertIn("(day,)", body,
                      "必须恒绑定 1 个参数，不能传 None")

    def test_multi_chunk_counts_each_submitted_file(self):
        """一条 usage = 一次文档级调用，但内部可能提交多份（190 页切 2 块、
        超 200MB 按体积二分切块、重试重传）——每份都扣额度，不能只按条数算。"""
        _insert_call(self.db, "mineru",
                     '{"batch_pages": 380, "chunks": 2}', "2026-08-27 10:00:00")
        _insert_call(self.db, "mineru",
                     '{"batch_pages": 112, "chunks": 2}', "2026-08-27 11:00:00")
        _insert_call(self.db, "mineru",
                     '{"batch_pages": 8, "chunks": 1}', "2026-08-27 12:00:00")

        self.assertEqual(self.db.get_mineru_daily_files("2026-08-27"), 5,
                         "2+2+1 份，而不是按 usage 条数算 3")

    def test_legacy_row_without_chunks_counts_as_one(self):
        """老行没有 chunks 字段（本次修复前写入的），回落 1 份而不是 0。"""
        _insert_call(self.db, "mineru", '{"batch_pages": 190}', "2026-08-27 10:00:00")
        self.assertEqual(self.db.get_mineru_daily_files("2026-08-27"), 1)

    def test_broken_extra_counts_as_one_not_zero(self):
        """坏 JSON 的行不能被 json_extract 炸掉，也不能算 0（保守计 1）。"""
        _insert_call(self.db, "mineru", "{not-json", "2026-08-27 10:00:00")
        _insert_call(self.db, "mineru", '{"chunks": 3}', "2026-08-27 11:00:00")
        self.assertEqual(self.db.get_mineru_daily_files("2026-08-27"), 4)


class MineruQuotaTextTests(unittest.TestCase):
    """文案口径：5000 份文件/天（2026-10-08 后台截图 + 真实调用实测更正）。"""

    def test_levels(self):
        self.assertEqual(mineru_quota_text(0), ("今日 MinerU：0 / 5,000 份", "ok"))
        self.assertEqual(
            mineru_quota_text(3999), ("今日 MinerU：3,999 / 5,000 份", "ok"))
        # 阈值 = cap * 0.8 = 4000，达线即 warn
        self.assertEqual(
            mineru_quota_text(4000),
            ("今日 MinerU：4,000 / 5,000 份（余额偏少）", "warn"))
        self.assertEqual(
            mineru_quota_text(5000),
            ("今日 MinerU：5,000 / 5,000 份（额度已用完，走本地引擎）", "full"))
        self.assertEqual(
            mineru_quota_text(6000),
            ("今日 MinerU：6,000 / 5,000 份（额度已用完，走本地引擎）", "full"))

    def test_bad_input_tolerated(self):
        text, level = mineru_quota_text(None)
        self.assertIn("0 / 5,000", text)
        self.assertEqual(level, "ok")

    def test_unit_is_files_not_pages(self):
        """口径防回归：文案不得再出现「页」，也不得再显示 1,000 上限。"""
        text, _ = mineru_quota_text(123)
        self.assertNotIn("页", text)
        self.assertIn("份", text)


class MineruQuotaRemainingTextTests(unittest.TestCase):
    """remaining=True 剩余视角（结算页/批次完成面板），阈值口径与已用视角一致。"""

    def test_levels(self):
        self.assertEqual(
            mineru_quota_text(0, remaining=True),
            ("MinerU 今日剩余：5,000 / 5,000 份", "ok"))
        self.assertEqual(
            mineru_quota_text(200, remaining=True),
            ("MinerU 今日剩余：4,800 / 5,000 份", "ok"))
        self.assertEqual(
            mineru_quota_text(3999, remaining=True),
            ("MinerU 今日剩余：1,001 / 5,000 份", "ok"))
        self.assertEqual(
            mineru_quota_text(4000, remaining=True),
            ("MinerU 今日剩余：1,000 / 5,000 份（余额偏少）", "warn"))
        self.assertEqual(
            mineru_quota_text(5000, remaining=True),
            ("MinerU 今日剩余：0 / 5,000 份（额度已用完，走本地引擎）", "full"))
        self.assertEqual(
            mineru_quota_text(6000, remaining=True),
            ("MinerU 今日剩余：0 / 5,000 份（额度已用完，走本地引擎）", "full"))

    def test_bad_input_tolerated(self):
        text, level = mineru_quota_text(None, remaining=True)
        self.assertIn("5,000 / 5,000", text)
        self.assertEqual(level, "ok")


class UsageSummaryReportTests(unittest.TestCase):
    """CLI 资源报告（output/usage/{run_id}.md）里 MinerU 口径防回归。

    2026-10-10 实跑事故：`_print_usage_summary` 写 markdown 报告时仍引用已删除的
    `mineru_pages`（10-08 改口径时只改了 stdout 那段）→ 只要本次运行用过 MinerU
    就在收尾处 `NameError` 崩掉（820 中医基础理论 112 页跑完后 rc=1）。识别/输出
    其实都成功了，用户看到的是「跑完却报错」。只测 DB 聚合漏掉了这条路径。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        self.out = os.path.join(self.tmp, "out")
        os.makedirs(self.out, exist_ok=True)

    def test_report_with_mineru_rows_does_not_crash(self):
        from main import _print_usage_summary

        self.db.start_run("r-mineru", cli_args=["--input", "x"], stages={"recognize": "done"})
        _insert_call(self.db, "mineru", '{"batch_pages": 112, "chunks": 2}',
                     datetime.now().isoformat(), run_id="r-mineru")
        _insert_call(self.db, "xiaomi", "{}", datetime.now().isoformat(), run_id="r-mineru")

        path = _print_usage_summary(self.db, "r-mineru", self.out)

        self.assertIsNotNone(path, "用过 MinerU 的运行必须能正常写出报告")
        report = open(path, encoding="utf-8").read()
        self.assertIn("5000 份", report)
        self.assertIn("190 页/块", report, "必须说清按块计份，否则预算会算少（2026-11-25）")
        self.assertNotIn("今日 MinerU 页数", report,
                         "口径已改为份数，报告里不得再出现按页计费的 MinerU 行")


class CloudDailyUsageTests(unittest.TestCase):
    """2026-11-25：额度统计不再只有 MinerU，三个云引擎单位不同（份/页/页）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def test_units_per_engine(self):
        _insert_call(self.db, "mineru",
                     '{"batch_pages": 380, "chunks": 2}', "2026-08-27 10:00:00")
        _insert_call(self.db, "paddle-cloud",
                     '{"batch_pages": 100, "chunks": 1}', "2026-08-27 10:05:00")
        _insert_call(self.db, "paddle-cloud",
                     '{"batch_pages": 47, "chunks": 1}', "2026-08-27 10:10:00")
        _insert_call(self.db, "xf-ocr", '{"chars": 900}', "2026-08-27 11:00:00")
        _insert_call(self.db, "xf-ocr", '{"chars": 800}', "2026-08-27 11:01:00")
        _insert_call(self.db, "paddle-cloud",
                     '{"batch_pages": 999}', "2026-08-26 10:00:00")   # 昨天不算

        usage = self.db.get_cloud_daily_usage("2026-08-27")
        self.assertEqual(usage["mineru"]["chunks"], 2)
        self.assertEqual(usage["paddle-cloud"]["pages"], 147,
                         "Paddle 按页：100 + 47，不能按条数算 2")
        self.assertEqual(usage["xf-ocr"]["calls"], 2, "讯飞一次调用 = 一页")

    def test_empty_day_returns_empty_dict(self):
        self.assertEqual(self.db.get_cloud_daily_usage("2030-01-01"), {})


class CloudQuotaTextTests(unittest.TestCase):
    """三引擎额度行：单位带名字，绝不做总和。"""

    def test_defaults(self):
        from gui import cloud_quota_text
        text, level = cloud_quota_text({})
        self.assertIn("MinerU 剩余 5,000/5,000 份", text)
        self.assertIn("Paddle 剩余 20,000/20,000 页", text)
        self.assertIn("讯飞 今日 0 页", text)
        self.assertIn("限免", text)
        self.assertEqual(level, "ok")

    def test_paddle_full(self):
        from gui import cloud_quota_text
        text, level = cloud_quota_text({"paddle-cloud": {"pages": 20000}})
        self.assertEqual(level, "full")
        self.assertIn("Paddle 剩余 0/20,000 页", text)

    def test_mineru_warn_threshold(self):
        from gui import cloud_quota_text
        _text, level = cloud_quota_text({"mineru": {"chunks": 4000}})
        self.assertEqual(level, "warn")


if __name__ == "__main__":
    unittest.main()
