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
