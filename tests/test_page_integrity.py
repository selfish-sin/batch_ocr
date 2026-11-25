"""页完整性校验回归测试（2026-11-25）。

覆盖三类问题：

1. 漏页——pages 表缺行 / 页号越界 / 重复 / 乱序，成品会静默少页；
2. 归位——本次识别成功的页必须真的写回对应 page_num 的 done 记录；
3. 去标记——状态已是 done 的页若还挂 ocr_failed 之类失败标记，必须清掉。
"""

import os
import tempfile
import unittest

import main
from core.database import Database
from core.page_integrity import (
    check_page_integrity,
    compress_page_nums,
    is_failure_mark,
)


def _page(pn, status="done", text="正文内容", md="", engine="xiaomi-ocr", err=None):
    return {
        "page_num": pn,
        "ocr_status": status,
        "ocr_text": text,
        "ocr_md_text": md,
        "ocr_engine": engine,
        "error_msg": err,
    }


class CheckPageIntegrityTests(unittest.TestCase):
    def test_complete_book_is_ok(self):
        r = check_page_integrity(3, [_page(1), _page(2), _page(3)])
        self.assertTrue(r["ok"], r["issues"])
        self.assertEqual(r["done"], 3)
        self.assertEqual(r["rows"], 3)

    def test_missing_rows_detected(self):
        """total_pages=5 但库里只有 3 行 → 漏 2 页。"""
        r = check_page_integrity(5, [_page(1), _page(2), _page(3)])
        self.assertFalse(r["ok"])
        self.assertEqual(r["missing"], [4, 5])
        self.assertTrue(any("缺 2 页记录" in s for s in r["issues"]))

    def test_out_of_range_page(self):
        r = check_page_integrity(3, [_page(1), _page(2), _page(3), _page(9)])
        self.assertEqual(r["out_of_range"], [9])
        self.assertFalse(r["ok"])

    def test_duplicate_page(self):
        r = check_page_integrity(2, [_page(1), _page(1), _page(2)])
        self.assertEqual(r["duplicates"], [1])
        self.assertFalse(r["ok"])

    def test_out_of_order(self):
        r = check_page_integrity(3, [_page(1), _page(3), _page(2)])
        self.assertTrue(r["out_of_order"])
        self.assertFalse(r["ok"])

    def test_pending_and_error_listed(self):
        r = check_page_integrity(
            3, [_page(1), _page(2, status="error", text="", err="ocr_failed"),
                _page(3, status="pending", text="")])
        self.assertEqual(r["error"], [2])
        self.assertEqual(r["pending"], [3])
        self.assertFalse(r["ok"])

    def test_done_but_empty_is_fake_success(self):
        """done + 空正文 + 非空白引擎 = 假成功，等于内容漏页。"""
        r = check_page_integrity(2, [_page(1), _page(2, text="", md="")])
        self.assertEqual(r["empty_done"], [2])
        self.assertFalse(r["ok"])

    def test_blank_engine_empty_is_normal(self):
        """空白页引擎的空正文是正常结果，不能误报。"""
        r = check_page_integrity(2, [_page(1), _page(2, text="", md="", engine="blank_skip")])
        self.assertTrue(r["ok"], r["issues"])

    def test_stale_failure_mark_detected(self):
        """页已 done 但 error_msg 仍是失败标记 → 视为未去标记。"""
        r = check_page_integrity(1, [_page(1, err="ocr_failed: timeout")])
        self.assertEqual(r["stale_marks"], [1])
        self.assertFalse(r["ok"])

    def test_fallback_note_is_not_failure_mark(self):
        """`..., fallback=pdf_text` 是降级说明（该页成功了），不算失败标记。"""
        r = check_page_integrity(
            1, [_page(1, err="ocr_failed(empty), fallback=pdf_text")])
        self.assertEqual(r["stale_marks"], [])
        self.assertTrue(r["ok"], r["issues"])

    def test_not_written_back(self):
        """本次识别成功（expected_done）但库里该页仍是 error → 未归位。"""
        r = check_page_integrity(
            2, [_page(1), _page(2, status="error", text="", err="ocr_failed")],
            expected_done={1, 2})
        self.assertEqual(r["not_written_back"], [2])
        self.assertFalse(r["ok"])

    def test_total_unknown_skips_missing_check(self):
        r = check_page_integrity(0, [_page(1), _page(2)])
        self.assertEqual(r["missing"], [])
        self.assertTrue(r["ok"], r["issues"])

    def test_compress_page_nums(self):
        self.assertEqual(compress_page_nums([1, 2, 3, 7, 9, 10]), "1-3, 7, 9-10")
        self.assertEqual(compress_page_nums([]), "")

    def test_is_failure_mark(self):
        self.assertTrue(is_failure_mark("pdf_render_failed"))
        self.assertTrue(is_failure_mark("ocr_failed"))
        self.assertFalse(is_failure_mark("ocr_failed(x), fallback=pdf_text"))
        self.assertFalse(is_failure_mark(None))
        self.assertFalse(is_failure_mark(""))


class ReportPageIntegrityTests(unittest.TestCase):
    """main 收尾校验：读库 → 清残留失败标记 → 报告仍存在的问题。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        self.fid = self.db.add_file(
            os.path.join(self.tmp, "book.pdf"), total_pages=3)["id"]
        for pn in (1, 2, 3):
            self.db.add_page(self.fid, pn)

    def test_clears_stale_marks_after_recovery(self):
        """打回后重新识别成功：状态 done + 正文有内容，残留失败标记要清掉。"""
        self.db.update_page_ocr(self.fid, 1, "done", text="正文一", engine="mineru")
        self.db.update_page_ocr(self.fid, 2, "done", text="正文二", engine="mineru")
        self.db.update_page_ocr(
            self.fid, 3, "error", error_msg="ocr_failed: timeout")
        # 模拟救援链已把第 3 页救回（写回原 page_num，但 error_msg 没清）
        self.db.update_page_ocr(self.fid, 3, "done", text="正文三", engine="rapid")

        r = main._report_page_integrity(
            self.db, self.fid, "book.pdf", total_pages=3)

        self.assertEqual(r["stale_marks"], [])
        self.assertTrue(r["ok"], r["issues"])
        page = self.db.get_page(self.fid, 3)
        self.assertEqual(page["ocr_status"], "done")
        self.assertIsNone(page["error_msg"])
        self.assertEqual(page["ocr_text"], "正文三")

    def test_missing_page_record_reported(self):
        """库里缺第 3 页记录时不能静默通过。"""
        self.db.update_page_ocr(self.fid, 1, "done", text="正文一", engine="mineru")
        self.db.update_page_ocr(self.fid, 2, "done", text="正文二", engine="mineru")
        self.db._exec(
            "DELETE FROM pages WHERE file_id=? AND page_num=3", (self.fid,))

        r = main._page_integrity(self.db, self.fid)

        self.assertEqual(r["missing"], [3])
        self.assertFalse(r["ok"])

    def test_success_pages_must_be_written_back(self):
        """本次识别成功页没落成 done → 明确报「未写回」。"""
        self.db.update_page_ocr(self.fid, 1, "done", text="正文一", engine="mineru")
        self.db.update_page_ocr(self.fid, 2, "done", text="正文二", engine="mineru")
        self.db.update_page_ocr(self.fid, 3, "error", error_msg="ocr_failed")

        r = main._page_integrity(self.db, self.fid, expected_done={1, 2, 3})

        self.assertEqual(r["not_written_back"], [3])
        self.assertFalse(r["ok"])


if __name__ == "__main__":
    unittest.main()
