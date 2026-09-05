"""pdf_to_images only_pages 过滤测试：只渲染需要 OCR 的页，白页不过渲染器。

混合 PDF 的文本层页/缓存命中页不需要图——过滤在渲染之前才省得下
150 DPI 白渲染（2026-08-27 省时改动）。
"""

import os
import tempfile
import unittest

from core.pdf_utils import pdf_to_images


def _make_pdf(path, n_pages=5):
    import fitz
    doc = fitz.open()
    for _ in range(n_pages):
        doc.new_page()  # 空白页，渲染最快且足以验证页码流
    doc.save(path)
    doc.close()


class PdfToImagesOnlyPagesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.pdf = os.path.join(self.tmp, "book.pdf")
        _make_pdf(self.pdf, 5)

    def test_only_pages_renders_subset(self):
        got = [pn for pn, _img in pdf_to_images(self.pdf, dpi=50, only_pages={2, 4})]
        self.assertEqual(got, [2, 4])

    def test_default_renders_all_pages(self):
        got = [pn for pn, _img in pdf_to_images(self.pdf, dpi=50)]
        self.assertEqual(got, [1, 2, 3, 4, 5])

    def test_empty_only_pages_yields_nothing(self):
        got = [pn for pn, _img in pdf_to_images(self.pdf, dpi=50, only_pages=set())]
        self.assertEqual(got, [])


if __name__ == "__main__":
    unittest.main()


class GetPdfPageCountGuardTests(unittest.TestCase):
    """防线③（09-04 半截 PDF 事故）：残缺 PDF 让 PyMuPDF 走修复模式**静默返 0 页**，
    0 页下游意味着「识别零页→假 done→空页 IndexError」整条假成品链。
    0 页必须转 FileDataError 口径抛出。"""

    def test_zero_pages_raises_filedtaerror(self):
        import fitz
        from unittest.mock import MagicMock, patch
        from core.pdf_utils import get_pdf_page_count
        fake_doc = MagicMock()
        fake_doc.__enter__.return_value.page_count = 0
        with patch.object(fitz, "open", return_value=fake_doc):
            with self.assertRaises(fitz.FileDataError):
                get_pdf_page_count("half_downloaded.pdf")

    def test_normal_pdf_returns_page_count(self):
        import os
        import tempfile
        from core.pdf_utils import get_pdf_page_count
        tmp = tempfile.mkdtemp()
        pdf = os.path.join(tmp, "ok.pdf")
        _make_pdf(pdf, 3)
        self.assertEqual(get_pdf_page_count(pdf), 3)
