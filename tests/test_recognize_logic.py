"""Core recognize-path logic tests (no real OCR engines)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.database import Database
from core.output_manager import save_markdown_output
from main import _classify_pdf_pages, _is_blank_page, run_output


class BlankPageTests(unittest.TestCase):
    def test_near_white_is_blank(self):
        import numpy as np
        img = np.ones((400, 300, 3), dtype=np.uint8) * 255
        self.assertTrue(_is_blank_page(img))

    def test_dark_is_not_blank(self):
        import numpy as np
        img = np.zeros((400, 300, 3), dtype=np.uint8)
        self.assertFalse(_is_blank_page(img))


class ClassifyPdfPagesTests(unittest.TestCase):
    @patch("main.extract_pdf_text_pages")
    def test_force_ocr_all_pages(self, mock_extract):
        mock_extract.return_value = [
            {"page_num": 1, "text": "some text here ok", "has_text": True},
            {"page_num": 2, "text": "", "has_text": False},
            {"page_num": 3, "text": "page three text", "has_text": True},
            {"page_num": 4, "text": "", "has_text": False},
            {"page_num": 5, "text": "", "has_text": False},
        ]
        text, ocr, reason, ratio, fallback = _classify_pdf_pages("x.pdf", 5, force_ocr=True)
        self.assertEqual(text, {})
        self.assertEqual(ocr, {1, 2, 3, 4, 5})
        self.assertEqual(reason, "force_ocr")
        # 文本层兜底仍然可用
        self.assertIn(1, fallback)
        self.assertIn(3, fallback)
        self.assertNotIn(2, fallback)

    @patch("main.extract_pdf_text_pages")
    def test_pure_text(self, mock_extract):
        mock_extract.return_value = [
            {"page_num": 1, "text": "hello world enough", "has_text": True},
            {"page_num": 2, "text": "more text content here", "has_text": True},
        ]
        text, ocr, reason, ratio, fallback = _classify_pdf_pages("x.pdf", 2, force_ocr=False)
        self.assertEqual(set(text), {1, 2})
        self.assertEqual(ocr, set())
        self.assertEqual(reason, "text_pdf")
        self.assertEqual(ratio, 1.0)

    @patch("main.extract_pdf_text_pages")
    def test_mixed_pages(self, mock_extract):
        mock_extract.return_value = [
            {"page_num": 1, "text": "hello world enough", "has_text": True},
            {"page_num": 2, "text": "", "has_text": False},
            {"page_num": 3, "text": "another text page ok", "has_text": True},
        ]
        text, ocr, reason, ratio, fallback = _classify_pdf_pages("x.pdf", 3, force_ocr=False)
        self.assertEqual(set(text), {1, 3})
        self.assertEqual(ocr, {2})
        self.assertEqual(reason, "mixed_text_image_pdf")

    @patch("main.extract_pdf_text_pages")
    def test_scanned_all_ocr(self, mock_extract):
        mock_extract.return_value = [
            {"page_num": 1, "text": "", "has_text": False},
            {"page_num": 2, "text": "", "has_text": False},
        ]
        text, ocr, reason, ratio, fallback = _classify_pdf_pages("x.pdf", 2, force_ocr=False)
        self.assertEqual(text, {})
        self.assertEqual(ocr, {1, 2})
        self.assertEqual(reason, "scanned_or_image_pdf")
        self.assertEqual(fallback, {})


class OutputAndCacheTests(unittest.TestCase):
    def test_blank_page_skipped_no_page_label(self):
        """空白页不占位；书签不用「第 N 页」。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done", "ocr_text": "第一章 测试\n\nhi", "ocr_md_text": ""},
                {
                    "page_num": 2,
                    "ocr_status": "done",
                    "ocr_text": "",
                    "ocr_md_text": "",
                    "ocr_engine": "blank_skip",
                },
            ]
            path = save_markdown_output(tmp, "t", pages)
            content = Path(path).read_text(encoding="utf-8")
            self.assertIn("hi", content)
            self.assertNotIn("第 2 页", content)

    def test_run_output_respects_cache_without_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "t.db"))
            fake = os.path.join(tmp, "a.pdf")
            Path(fake).write_bytes(b"%PDF-1.4")
            fr = db.add_file(fake, total_pages=1)
            fid = fr["id"]
            db.add_page(fid, 1)
            db.update_page_ocr(fid, 1, "done", text="cached-text", engine="pdf_text")
            db.mark_stage(fid, "output", "done")
            md_dir = Path(tmp) / "markdown"
            md_dir.mkdir()
            existing = md_dir / "a.md"
            existing.write_text("OLD", encoding="utf-8")

            _, res = run_output(db, fake, tmp, force=False, output_name="a")
            self.assertEqual(res.get("status"), "skipped")
            self.assertEqual(existing.read_text(encoding="utf-8"), "OLD")

            _, res2 = run_output(db, fake, tmp, force=True, output_name="a")
            self.assertNotEqual(res2.get("status"), "skipped")
            self.assertIn("cached-text", existing.read_text(encoding="utf-8"))
            db.close()

    def test_set_processed_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "t.db"))
            fr = db.add_file(os.path.join(tmp, "b.pdf"), total_pages=10)
            db.set_processed_pages(fr["id"], 7)
            row = db.get_file_by_id(fr["id"])
            self.assertEqual(row["processed_pages"], 7)
            db.close()


if __name__ == "__main__":
    unittest.main()
