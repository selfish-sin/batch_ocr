"""批量隔离回归测试：一本书未捕获异常不得中断后续书、不得静默丢失。

背景：run_recognize/run_output 的前置段（add_file/update_file_status 等）
在各自 try 之外，WAL 锁竞争等会抛出。旧串行循环无保护，一本抛错即中断，
后续书既不执行也不入库——凭空消失（用户实测 6 本只做了 3 本）。
"""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from core.database import Database
from main import run_workflow


def _make_recognize_mock(fail_file):
    """run_recognize 替身：对 fail_file 抛错，其余写 1 页 done 后正常返回。

    0 页门禁已把「识别 0 页」判成失败；这里的成功替身必须真的落一页，
    否则测的是失败路径，而不是「一本书抛错不影响其他书」。
    """
    def fake_run_recognize(db, ocr, filepath, output_dir, **kw):
        if filepath == fail_file:
            raise RuntimeError("database is locked")
        fr = db.add_file(filepath)
        fid = fr["id"]
        db.add_page(fid, 1)
        db.update_page_ocr(fid, 1, "done", text="mock", md_text="",
                           confidence=1.0, engine="mock", words=[])
        return fid, [], {"pages": 1, "engine": "mock", "time": "0s"}
    return fake_run_recognize


class BatchIsolationTests(unittest.TestCase):
    def _run(self, workers):
        tmp = tempfile.mkdtemp()
        db = Database(os.path.join(tmp, "t.db"))
        files = ["book1", "book2", "book3"]
        ocr = MagicMock()
        with patch("main.run_recognize", side_effect=_make_recognize_mock("book2")) as mock_rec:
            results = run_workflow(
                db, ocr, files, output_dir=tmp,
                stages=["recognize"], workers=workers,
            )
        return db, results, mock_rec

    def _by_file(self, results):
        return {r["file"]: r for r in results}

    def test_serial_one_book_raising_does_not_drop_rest(self):
        db, results, mock_rec = self._run(workers=1)
        self.assertEqual(len(results), 3, "全部 3 本书都必须有结果，不得因一本抛错而丢失")
        self.assertEqual(mock_rec.call_count, 3, "串行循环不得提前中断：3 本都应被尝试")

        by = self._by_file(results)
        self.assertNotIn("error", by["book1"])
        self.assertNotIn("error", by["book3"])
        self.assertIn("uncaught", by["book2"]["error"])

        # 失败书必须落库为 error，而非凭空消失
        row = db.get_file_by_path("book2")
        self.assertIsNotNone(row, "失败书应有 DB 行")
        self.assertEqual(row["status"], "error")
        self.assertIn("uncaught", row["error_msg"])

    def test_concurrent_one_book_raising_does_not_drop_rest(self):
        db, results, mock_rec = self._run(workers=2)
        self.assertEqual(len(results), 3, "并发路径同样不得丢失书")
        self.assertEqual(mock_rec.call_count, 3)

        by = self._by_file(results)
        self.assertNotIn("error", by["book1"])
        self.assertNotIn("error", by["book3"])
        self.assertIn("uncaught", by["book2"]["error"])

        row = db.get_file_by_path("book2")
        self.assertIsNotNone(row, "并发路径失败书也应落库为 error，而非卡在 pending/processing")
        self.assertEqual(row["status"], "error")

    def test_add_file_select_miss_raises_instead_of_none(self):
        """add_file 在 INSERT 后取不回记录时必须上抛（带诊断），不得返回 None。

        2026-08-20/08-24 实测：返回 None 会让 main.py:464 fr["id"] 崩成
        'NoneType' object is not subscriptable，整批崩溃。
        """
        db = Database(os.path.join(tempfile.mkdtemp(), "t.db"))
        with patch.object(db, "get_file_by_path", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                db.add_file("/tmp/book.pdf")
        self.assertIn("add_file", str(ctx.exception))
        self.assertIn("/tmp/book.pdf", str(ctx.exception))

    def test_add_file_select_transient_miss_retries_and_succeeds(self):
        """SELECT 瞬时落空（如 WAL 竞争）应重试取回，而不是直接崩。"""
        db = Database(os.path.join(tempfile.mkdtemp(), "t.db"))
        real = db.get_file_by_path
        calls = {"n": 0}

        def flaky(path):
            calls["n"] += 1
            if calls["n"] <= 1:
                return None
            return real(path)

        with patch.object(db, "get_file_by_path", side_effect=flaky):
            row = db.add_file("/tmp/book2.pdf")
        self.assertIsNotNone(row)
        self.assertEqual(row["path"], "/tmp/book2.pdf")
        self.assertGreaterEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
