"""崩溃/强杀后的状态收口回归测试（2026-10-10 排查后新增）。

两个坑：

1. **processing 永不收敛**——文件状态机只往 done/error 推，全项目没有任何一处
   把 processing 推回去。进程被强杀后那本书永远停在 processing：GUI 任务清单
   只认 done/error（永远显示「剩余」），缓存面板只认 done（完全看不见），
   用户只能重新导入路径重跑。库里实测 10 本卡住。
2. **processed_pages 被重复计数**——救援链里 MinerU 补漏 / 主引擎重试 /
   paddle→rapid 最后救援会对同一页各再 `increment_processed` 一次，
   `increment_processed` 是裸 `+1` 不去重，实测 97 本 processed_pages > total_pages。

另含用量记账写库失败的隔离：记账是旁路，一次 WAL 锁超时不该让几百页识别白干。
"""

import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import main
from core.database import Database


class StaleProcessingReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def _add_file(self, status, age_hours=0):
        self.db._exec(
            "INSERT INTO files (path, filename, status, total_pages, processed_pages,"
            " stage_status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (f"/x/{status}{age_hours}.pdf", f"{status}{age_hours}.pdf", status,
             10, 0, "{}", "2026-01-01 00:00:00",
             (datetime.now() - timedelta(hours=age_hours)).isoformat()),
        )

    def test_stale_processing_reset_to_pending(self):
        """卡住 2 小时以上的 processing 必须复位为 pending（否则永远不收敛）。"""
        self._add_file("processing", age_hours=2)
        self._add_file("done", age_hours=2)
        self._add_file("error", age_hours=2)

        files_fixed, _, pending_fixed, _ = self.db.reconcile_stale_processing()

        self.assertEqual(files_fixed, 1)
        self.assertEqual(pending_fixed, 0)
        rows = [dict(r) for r in self.db._exec("SELECT status FROM files").fetchall()]
        self.assertEqual(sorted(r["status"] for r in rows),
                         ["done", "error", "pending"])

    def test_fresh_processing_left_alone(self):
        """刚置 processing 的（正在跑的批次）不能被误伤。"""
        self._add_file("processing", age_hours=0)
        files_fixed, _, _, _ = self.db.reconcile_stale_processing()
        self.assertEqual(files_fixed, 0)

    def test_stale_pending_marked_interrupted_error(self):
        """陈旧 pending（导入过但从没跑完）必须标 error(中断)：
        任务清单只认 done/error，pending 永远显示「剩余」且点不了重试
        （2026-11-10 库里实测 13 本，8 本来自被杀批次）。"""
        self._add_file("pending", age_hours=2)
        self._add_file("pending", age_hours=0)  # 刚导入、正在排队的不动

        _, _, pending_fixed, _ = self.db.reconcile_stale_processing()

        self.assertEqual(pending_fixed, 1)
        rows = {r["filename"]: dict(r) for r in self.db._exec(
            "SELECT filename, status, error_msg FROM files").fetchall()}
        self.assertEqual(rows["pending2.pdf"]["status"], "error")
        self.assertIn("interrupted", rows["pending2.pdf"]["error_msg"])
        self.assertEqual(rows["pending0.pdf"]["status"], "pending")

    def test_requeued_interrupted_file_still_runs(self):
        """被收口成 error 的书重新导入不受影响：run_recognize 照常置
        processing（收口不是终审，只是让状态可见、可重试）。"""
        self._add_file("pending", age_hours=2)
        self.db.reconcile_stale_processing()
        fid = self.db._exec("SELECT id FROM files WHERE filename='pending2.pdf'")\
            .fetchone()["id"]

        # 模拟重跑：run_recognize 的标准开场（main.py）
        self.db.update_file_status(fid, "processing")

        row = self.db.get_file_by_id(fid)
        self.assertEqual(row["status"], "processing")
        self.assertIsNone(row["error_msg"])

    def test_unfinished_run_marked_interrupted(self):
        """usage_runs 的 finish_run 只在正常返回后调用，被 kill 就永远 running。"""
        old = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        self.db._exec(
            "INSERT INTO usage_runs (run_id, status, started_at, file_count)"
            " VALUES ('r-old', 'running', ?, 1)", (old,))
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.db._exec(
            "INSERT INTO usage_runs (run_id, status, started_at, file_count)"
            " VALUES ('r-new', 'running', ?, 1)", (now,))

        _files, runs_fixed, _, _ = self.db.reconcile_stale_processing()

        self.assertEqual(runs_fixed, 1)
        self.assertEqual(
            self.db._exec("SELECT status FROM usage_runs WHERE run_id='r-old'")
            .fetchone()["status"], "interrupted")
        self.assertEqual(
            self.db._exec("SELECT status FROM usage_runs WHERE run_id='r-new'")
            .fetchone()["status"], "running")


class ProcessedPagesReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))

    def test_reconcile_syncs_counters_for_all_files(self):
        """批次启动的 reconcile 顺手把全库 processed_pages 校正成实际 done 页数：
        _sync_processed_pages 只覆盖新跑的书，历史书（坑点 33 的 97 本重复 +1，
        最离谱 182/112）会永远挂着脏计数，GUI 缓存面板直接显示这个数。"""
        self.db._exec(
            "INSERT INTO files (path, filename, status, total_pages, processed_pages,"
            " stage_status, created_at, updated_at)"
            " VALUES ('/x/a.pdf','a.pdf','done',112,182,'{}',"
            " '2026-01-01 00:00:00','2026-01-01 00:00:00')")
        fid = self.db._exec("SELECT id FROM files").fetchone()["id"]
        for pn in (1, 2, 3):
            self.db.add_page(fid, pn)
            self.db.update_page_ocr(fid, pn, "done", text="t", confidence=1.0)
        # 另一本 done=2、计数正确的不动
        self.db._exec(
            "INSERT INTO files (path, filename, status, total_pages, processed_pages,"
            " stage_status, created_at, updated_at)"
            " VALUES ('/x/b.pdf','b.pdf','done',2,2,'{}',"
            " '2026-01-01 00:00:00','2026-01-01 00:00:00')")
        fid2 = self.db._exec(
            "SELECT id FROM files WHERE filename='b.pdf'").fetchone()["id"]
        for pn in (1, 2):
            self.db.add_page(fid2, pn)
            self.db.update_page_ocr(fid2, pn, "done", text="t", confidence=1.0)

        _, _, _, counters_fixed = self.db.reconcile_stale_processing()

        self.assertEqual(counters_fixed, 1)
        self.assertEqual(self.db.get_file_by_id(fid)["processed_pages"], 3)
        self.assertEqual(self.db.get_file_by_id(fid2)["processed_pages"], 2)

    def _file_with_done_pages(self, done_pages, total=3, processed=0):
        self.db._exec(
            "INSERT INTO files (path, filename, status, total_pages, processed_pages,"
            " stage_status, created_at, updated_at)"
            " VALUES ('/x/b.pdf','b.pdf','processing',?,?,'{}','2026-01-01 00:00:00','2026-01-01 00:00:00')",
            (total, processed),
        )
        fid = self.db._exec("SELECT id FROM files ORDER BY id DESC LIMIT 1").fetchone()["id"]
        for pn in done_pages:
            self.db.add_page(fid, pn)
            self.db.update_page_ocr(fid, pn, "done", text="t", confidence=1.0)
        return fid

    def test_sync_sets_processed_to_actual_done_count(self):
        """重复 +1 后的脏计数要按实际 done 页数收口（库里实测 97 本 > 总页数）。"""
        fid = self._file_with_done_pages([1, 2], total=2, processed=7)

        done = main._sync_processed_pages(self.db, fid)

        self.assertEqual(done, 2)
        row = self.db.get_file_by_id(fid)
        self.assertEqual(row["processed_pages"], 2)

    def test_sync_survives_db_error(self):
        """收口失败不能把识别结果带崩（旁路操作）。"""
        fid = self._file_with_done_pages([1], total=1, processed=1)
        with patch.object(self.db, "get_done_pages", side_effect=RuntimeError("locked")):
            self.assertIsNone(main._sync_processed_pages(self.db, fid))


class UsageFlushIsolationTests(unittest.TestCase):
    def test_usage_write_failure_does_not_propagate(self):
        """记账写库失败必须被吞掉——调用点在 run_recognize 的 try/except 之外，
        抛出去就会让整本被标 error、输出环节不跑、识别白干。"""
        db = MagicMock()
        db.add_usage_calls_batch.side_effect = RuntimeError("database is locked")
        ocr = MagicMock()
        ocr.take_usage.return_value = [{"engine": "mineru", "status": "ok", "extra": "{}"}]

        written = main._flush_ocr_usage(db, ocr, fid=1)

        self.assertEqual(written, 0)


class LegacyDbMigrationTests(unittest.TestCase):
    """老输出目录下的库必须能打开。

    原先 `CREATE INDEX ... ON usage_calls(run_id)` 写在 executescript 里：
    老库只要缺 run_id 列就在建索引时当场抛 "no such column" → Database
    打不开，**连迁移都没机会跑**。现改为迁移补列之后再按需建索引。
    """

    def _legacy_db(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "old.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, "
                     "filename TEXT, status TEXT, total_pages INTEGER, "
                     "processed_pages INTEGER, error_msg TEXT, created_at TEXT, "
                     "updated_at TEXT)")
        conn.execute("CREATE TABLE pages (id INTEGER PRIMARY KEY, file_id INTEGER, "
                     "page_num INTEGER, ocr_status TEXT, ocr_text TEXT, "
                     "ocr_engine TEXT, confidence REAL, UNIQUE(file_id, page_num))")
        conn.execute("CREATE TABLE usage_calls (id INTEGER PRIMARY KEY, engine TEXT, "
                     "model TEXT, stage TEXT, prompt_tokens INTEGER, "
                     "completion_tokens INTEGER, total_tokens INTEGER, elapsed_sec REAL, "
                     "status TEXT, error_type TEXT, created_at TEXT)")
        conn.execute("INSERT INTO pages (file_id, page_num, ocr_status) "
                     "VALUES (1, 1, 'error')")
        conn.commit()
        conn.close()
        return path

    def test_legacy_db_opens_and_migrates(self):
        db = Database(self._legacy_db())

        cols = {r[1] for r in db._exec("PRAGMA table_info(pages)").fetchall()}
        self.assertIn("retry_count", cols)
        ucols = {r[1] for r in db._exec("PRAGMA table_info(usage_calls)").fetchall()}
        self.assertTrue({"run_id", "file_id", "extra"} <= ucols)

    def test_page_retry_works_on_legacy_db(self):
        """缺列的老库里页级重试不该抛 OperationalError。"""
        db = Database(self._legacy_db())
        db.increment_page_retry(1, 1)
        self.assertEqual(db.get_page(1, 1)["retry_count"], 1)

    def test_indexes_still_created_on_new_db(self):
        tmp = tempfile.mkdtemp()
        db = Database(os.path.join(tmp, "new.db"))
        idx = {r[0] for r in
               db._exec("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        self.assertIn("idx_usage_calls_run", idx)
        self.assertIn("idx_usage_calls_engine", idx)


class MineruPrimaryConfigTests(unittest.TestCase):
    """MinerU 作**主引擎**后的配置口径核查（2026-10-10）。

    MinerU 当初是按「失败页的兜底引擎」设计的，换成主引擎后有几处设定对不上：
    额度只显示不参与决策、熔断三键对文档级主引擎全程无效、MinerU 自己的
    瞬时冷却写死不可配、卡片里缺主引擎最该调的参数。
    """

    def test_daily_cap_is_single_source(self):
        """额度上限单点：gui / main 引用同一个常量，不再各写一份 5000。"""
        from core.mineru_api import DAILY_FILE_CAP
        import gui
        self.assertEqual(gui.MINERU_DAILY_FILE_CAP, DAILY_FILE_CAP)
        self.assertEqual(main._mineru_daily_cap(), DAILY_FILE_CAP)

    def test_batch_warns_when_quota_cannot_cover_batch(self):
        """主引擎时代每本书都扣额度：批次规模 > 剩余额度必须预警。

        额度此前只被 print 出来、从不影响任何决策（注释还写着它是
        「整本切不切 MinerU 的决策依据」，但代码里没有任何分支读它）。
        """
        import inspect
        src = inspect.getsource(main.run_workflow)
        self.assertIn("get_mineru_daily_files", src)
        self.assertIn("改走本地逐页链", src,
                      "额度不足时必须明确告知会降级本地链，而不是只打印一个数字")

    def test_transient_cooldown_is_configurable(self):
        """MinerU 作主引擎时熔断三键不生效（不进逐页状态机），
        故瞬时冷却必须是自己的口，且真的被用上。"""
        from core.mineru_cloud_adapter import MinerUCloudEngine
        e = MinerUCloudEngine(api_key="sk-test", transient_cooldown_sec=90.0)
        e._mark_failure("server_error")
        remaining = e._cooldown_until - time.time()
        self.assertGreater(remaining, 60)
        self.assertLess(remaining, 120)

    def test_card_exposes_primary_only_knobs(self):
        """切块页数与任务超时是主引擎最该调的参数，必须在卡片里可配，
        不能只能改代码默认值。"""
        import json
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)),
                               "model_cards.json"), encoding="utf-8") as fh:
            cards = json.load(fh)
        card = next(c for c in cards["visual_cards"] if c["id"] == "mineru-ocr")
        for key in ("chunk_pages", "task_timeout", "qpm", "max_concurrent"):
            self.assertIn(key, card["extra"], f"mineru-ocr 卡缺 {key}")

    def test_config_yaml_documents_mineru_primary_knobs(self):
        """config.yaml 里 MinerU 段要有额度上限与瞬时冷却两个主引擎旋钮。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        text = open(os.path.join(root, "config.yaml"), encoding="utf-8").read()
        self.assertIn("daily_file_cap:", text)
        self.assertIn("transient_cooldown_seconds:", text)


if __name__ == "__main__":
    unittest.main()