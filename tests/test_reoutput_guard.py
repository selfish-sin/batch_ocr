"""GUI「从缓存重输出」的护栏与续跑透明度回归（2026-10-10）。

两个坑：

1. **半成品书能被当成成品重输出**——`_reoutput_one` 用 `get_all_pages`（含
   pending/error 页）且不检查文件整体状态，93 页没识别的书照样"重输出成功"、
   还会标 output=done，用户拿到一本缺九成的书。这与项目既有的硬交付线第④条
   「识别完整（pending/error 均为 0）才算 pass」是同一口径。
2. **续跑成本口径**——文档级引擎只上传未完成页，但按**块**（190 页/块）计份；
   早期文案写成「整本上传、计 1 份」，预算会算少一个数量级（2026-11-25 修正）。
"""

import os
import tempfile
import unittest

import gui
import main
from core.database import Database


class _FakeGUI:
    """只提供 _reoutput_one 真正用到的方法，避免拉起 Tk。"""

    def __init__(self):
        self.logs = []

    def _append_log(self, text, tag=""):
        self.logs.append((text, tag))


class ReoutputGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        source = os.path.join(self.tmp, "book.pdf")
        with open(source, "wb") as fh:
            fh.write(b"pdf")
        self.fid = self.db.add_file(source, total_pages=3)["id"]
        for pn in (1, 2, 3):
            self.db.add_page(self.fid, pn)

    def test_blocks_when_pages_unrecognized(self):
        """只识别了 1 页的书，重输出必须被拦下并说清原因。"""
        self.db.update_page_ocr(self.fid, 1, "done", text="正文", engine="mineru")

        ok, msg = gui.BatchOCRGUI._reoutput_one(
            _FakeGUI(), self.db, self.fid, os.path.join(self.tmp, "book.pdf"),
            "book.pdf", self.tmp, ["md"])

        self.assertFalse(ok)
        self.assertIn("未识别完成", msg)
        self.assertIn("pending=2", msg)

    def test_blocks_on_error_pages_too(self):
        self.db.update_page_ocr(self.fid, 1, "done", text="正文", engine="mineru")
        self.db.update_page_ocr(self.fid, 2, "error", error_msg="识别失败")

        ok, msg = gui.BatchOCRGUI._reoutput_one(
            _FakeGUI(), self.db, self.fid, os.path.join(self.tmp, "book.pdf"),
            "book.pdf", self.tmp, ["md"])

        self.assertFalse(ok)
        self.assertIn("error=1", msg)

    def test_all_pages_done_passes_guard(self):
        """全部识别完成时不该被拦（护栏只数没识别成的页）。"""
        for pn in (1, 2, 3):
            self.db.update_page_ocr(self.fid, pn, "done",
                                    text=f"第{pn}页正文内容，足够长以便成书。",
                                    engine="mineru")
        self.db.update_file_status(self.fid, "done")

        # 不真跑管线，只验证「没被护栏拦下」：空缓存也会被后续校验拒绝，
        # 但 msg 必须是「无 OCR 完成的页面」而不是「未识别完成」。
        ok, msg = gui.BatchOCRGUI._reoutput_one(
            _FakeGUI(), self.db, self.fid, os.path.join(self.tmp, "book.pdf"),
            "book.pdf", self.tmp, ["md"])

        self.assertNotIn("未识别完成", msg)


class ResumeTransparencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        source = os.path.join(self.tmp, "book.pdf")
        with open(source, "wb") as fh:
            fh.write(b"pdf")
        self.fid = self.db.add_file(source, total_pages=112)["id"]

    def test_resume_logs_only_remaining_pages_and_chunk_cost(self):
        """续跑只上传未完成页；提示要按「块」讲份数，别再说整本/1 份（2026-11-25 修正）。"""
        class _Engine:
            def ocr_document(self, filepath, page_nums, assets_dir=None):
                return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru"}

        self.db.update_page_ocr(self.fid, 1, "done", text="x", engine="mineru")
        self.db.set_processed_pages(self.fid, 19)

        main._document_ocr_pages(
            self.db, _Engine(), self.fid, os.path.join(self.tmp, "book.pdf"),
            {1, 2, 3}, {}, render_dpi=150, total_pages=112, filename="book.pdf")

        rows = [dict(r) for r in self.db._exec(
            "SELECT message FROM logs WHERE file_id=? ORDER BY id", (self.fid,)
        ).fetchall()]
        joined = "\n".join(r["message"] for r in rows)
        self.assertIn("续跑", joined)
        self.assertIn("只上传未完成的 3 页", joined)
        self.assertIn("19/112", joined)
        self.assertIn("约 1 份额度", joined)
        self.assertNotIn("整本上传", joined)

    def test_fresh_run_does_not_log_resume_notice(self):
        """首次识别不该出现续跑提示（processed_pages=0）。"""
        class _Engine:
            def ocr_document(self, filepath, page_nums, assets_dir=None):
                return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru"}

        main._document_ocr_pages(
            self.db, _Engine(), self.fid, os.path.join(self.tmp, "book.pdf"),
            {1, 2, 3}, {}, render_dpi=150, total_pages=112, filename="book.pdf")

        rows = [dict(r) for r in self.db._exec(
            "SELECT message FROM logs WHERE file_id=?", (self.fid,)
        ).fetchall()]
        self.assertNotIn("续跑", "\n".join(r["message"] for r in rows))


class CrossPathDuplicateTests(unittest.TestCase):
    """跨目录同名重复（2026-11-25）：换目录会重新建档，已有 done 记录必须能查到。"""

    def test_find_done_same_name_across_dirs(self):
        tmp = tempfile.mkdtemp()
        db = Database(os.path.join(tmp, "t.db"))
        old = os.path.join(tmp, "old", "book.pdf")
        new = os.path.join(tmp, "new", "book.pdf")
        os.makedirs(os.path.dirname(old)); os.makedirs(os.path.dirname(new))
        for p in (old, new):
            open(p, "wb").write(b"pdf")
        old_id = db.add_file(old, total_pages=10)["id"]
        new_id = db.add_file(new, total_pages=10)["id"]
        db.update_file_status(old_id, "done")

        hits = db.find_done_same_name("book.pdf", exclude_path=new)
        self.assertEqual([h["id"] for h in hits], [old_id])
        # 自己的 done 记录不算重复
        self.assertEqual(db.find_done_same_name("book.pdf", exclude_path=old), [])


if __name__ == "__main__":
    unittest.main()