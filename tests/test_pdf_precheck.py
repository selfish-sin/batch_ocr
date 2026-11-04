"""导入期 PDF 体检（precheck_pdf）——把「下载没下完就拖进来」挡在提交之前。

2026-10-16 实测事故：用户把下载到一半的 31.8MB PDF（读出 0 页、尾部无
%%EOF）拖进 GUI，导入零校验放行，子进程跑到一半才抛「PDF 页数为 0」，
而界面上只有日志区一行红字，用户全程不知道发生了什么（坑点 52）。

这些用例不只测「正常 PDF 放行」，还测**误判防线**：体检自身出错时必须
放行——把好书挡在门外比不体检更糟。
"""

import os
import tempfile
import unittest
from unittest import mock

from core.pdf_utils import precheck_pdf


def _make_pdf(path, n_pages=3):
    import fitz
    doc = fitz.open()
    for _ in range(n_pages):
        doc.new_page()
    doc.save(path)
    doc.close()


class PrecheckPdfTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _p(self, name):
        return os.path.join(self.tmp, name)

    def test_valid_pdf_passes(self):
        p = self._p("ok.pdf")
        _make_pdf(p, 3)
        ok, reason = precheck_pdf(p)
        self.assertTrue(ok, f"正常 PDF 应放行，实际原因：{reason}")
        self.assertEqual(reason, "")

    def test_zero_byte_file_blocked(self):
        p = self._p("empty.pdf")
        open(p, "wb").close()
        ok, reason = precheck_pdf(p)
        self.assertFalse(ok)
        self.assertIn("0 字节", reason)

    def test_truncated_download_blocked(self):
        """截断到一半：PyMuPDF 直接抛 FileDataError，走「打不开」分支。"""
        p = self._p("cut.pdf")
        _make_pdf(p, 5)
        with open(p, "rb") as f:
            data = f.read()
        with open(p, "wb") as f:
            f.write(data[:len(data) // 2])   # 只写前半截 = 下载中断的样子
        ok, reason = precheck_pdf(p)
        self.assertFalse(ok, "截断文件必须拦下")
        self.assertTrue(reason, "拦下必须带原因")

    def test_openable_but_zero_page_blocked(self):
        """真实事故形态：PyMuPDF 走修复模式**能打开但返 0 页**（不抛异常）。

        2026-10-16 实测那份 31.8MB 半成品就是这一形态——它能 fitz.open
        成功，只在 page_count 上返 0，所以只测「抛异常」那条分支会漏掉它。
        """
        p = self._p("zeropage.pdf")
        _make_pdf(p, 1)

        class _FakeDoc:
            page_count = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("fitz.open", return_value=_FakeDoc()):
            ok, reason = precheck_pdf(p)
        self.assertFalse(ok, "0 页必须拦下（能打开也拦）")
        self.assertIn("0 页", reason)

    def test_missing_eof_marker_blocked(self):
        """有页数但尾部缺 %%EOF：增量保存/传输截断，页数正常也跑不完整。"""
        p = self._p("noeof.pdf")
        _make_pdf(p, 3)
        with open(p, "rb") as f:
            data = f.read()
        with open(p, "wb") as f:
            f.write(data.replace(b"%%EOF", b"%%EOX"))
        ok, reason = precheck_pdf(p)
        self.assertFalse(ok, "缺 %%EOF 必须拦下")
        self.assertTrue(reason, "拦下必须带原因")
        self.assertIn("尾部", reason)

    def test_unopenable_pdf_blocked_with_reason(self):
        p = self._p("garbage.pdf")
        with open(p, "wb") as f:
            f.write(b"this is definitely not a pdf" * 100)
        ok, reason = precheck_pdf(p)
        self.assertFalse(ok)
        self.assertTrue(reason, "拦下必须带原因，不能是空串")

    def test_non_pdf_extension_passes_through(self):
        """图片不归它管：没有扩展名判据之外的行为。"""
        p = self._p("page.png")
        with open(p, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        ok, _ = precheck_pdf(p)
        self.assertTrue(ok)

    def test_check_raises_is_released_not_blocked(self):
        """误判防线：体检自身抛错必须放行，不能变成新的拦截面。"""
        p = self._p("boom.pdf")
        _make_pdf(p, 1)
        with mock.patch("core.pdf_utils.os.path.getsize",
                        side_effect=OSError("磁盘抽风")):
            ok, reason = precheck_pdf(p)
        self.assertTrue(ok, "体检内部异常必须放行")
        self.assertEqual(reason, "")

    def test_missing_file_released_not_blocked(self):
        """文件已被移动/删除：不由导入期拦，交给运行期报「文件不存在」。"""
        ok, _ = precheck_pdf(self._p("ghost.pdf"))
        self.assertTrue(ok)

    def test_speed_is_sub_second(self):
        """预检必须便宜到可以放在拖入那一刻（回归：别写成全量解析）。"""
        import time
        p = self._p("speed.pdf")
        _make_pdf(p, 200)
        t0 = time.perf_counter()
        precheck_pdf(p)
        self.assertLess(time.perf_counter() - t0, 1.0)


if __name__ == "__main__":
    unittest.main()
