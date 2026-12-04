"""页归属硬门禁（2026-12-04）。

防止 file_id 为空的页记录落进 pages：库里曾有 2353 条孤儿页，整本 397 页
因此被 0 页门禁误判为「引擎没产出」，白跑一轮后还要手工重跑。
"""

import sqlite3
import unittest

import main
from core.database import Database


class _TempDB(unittest.TestCase):
    def setUp(self):
        import os
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "guard.db"))

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()


class PageOwnershipTests(_TempDB):
    def test_add_page_rejects_none_file_id(self):
        with self.assertRaisesRegex(ValueError, "拒绝无效 file_id"):
            self.db.add_page(None, 1)
        self.assertEqual(self.db.orphan_page_count(), 0)

    def test_add_page_rejects_zero_and_string_file_id(self):
        for bad in (0, "1", True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.db.add_page(bad, 1)
        self.assertEqual(self.db.orphan_page_count(), 0)

    def test_add_page_does_not_swallow_sqlite_errors(self):
        original = self.db._exec

        def boom(sql, params=None):
            if "INSERT OR IGNORE INTO pages" in sql:
                raise sqlite3.OperationalError("database is locked")
            return original(sql, params)

        self.db._exec = boom
        with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
            self.db.add_page(7, 1)

    def test_add_file_requires_positive_int_id(self):
        self.db.get_file_by_path = lambda path: {"id": None, "path": path}
        with self.assertRaisesRegex(RuntimeError, "取不回有效记录"):
            self.db.add_file("D:/tmp/guard_book.pdf")

    def test_orphan_page_count_reads_only_null_rows(self):
        fid = self.db.add_file("D:/tmp/guard_normal.pdf")["id"]
        self.db.add_page(fid, 1)
        self.db._exec(
            "INSERT INTO pages (file_id, page_num) VALUES (NULL, 1)")
        self.assertEqual(self.db.orphan_page_count(), 1)


class RecognizeFidGuardTests(_TempDB):
    def test_recognize_stops_before_ocr_when_fid_invalid(self):
        path = self.tmp.name + "/book.txt"
        with open(path, "w", encoding="utf-8") as f:
            f.write("x")

        class StubDB:
            def add_file(self, p):
                return {"id": None, "path": p}

            def get_file_by_path(self, p):
                return None

        class StubOCR:
            def clear_book_demotion(self):
                pass

        with self.assertRaisesRegex(RuntimeError, "拿不到有效 file_id"):
            main.run_recognize(StubDB(), StubOCR(), path, self.tmp.name)


if __name__ == "__main__":
    unittest.main()
