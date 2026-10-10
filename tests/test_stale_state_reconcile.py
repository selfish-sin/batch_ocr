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

        files_fixed, _ = self.db.reconcile_stale_processing()

        self.assertEqual(files_fixed, 1)
        rows = [dict(r) for r in self.db._exec("SELECT status FROM files").fetchall()]
        self.assertEqual(sorted(r["status"] for r in rows),
                         ["done", "error", "pending"])

    def test_fresh_processing_left_alone(self):
        """刚置 processing 的（正在跑的批次）不能被误伤。"""
        self._add_file("processing", age_hours=0)
        files_fixed, _ = self.db.reconcile_stale_processing()
        self.assertEqual(files_fixed, 0)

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

        _files, runs_fixed = self.db.reconcile_stale_processing()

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


if __name__ == "__main__":
    unittest.main()