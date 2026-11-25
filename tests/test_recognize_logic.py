"""Core recognize-path logic tests (no real OCR engines)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.database import Database
from core.output_manager import save_markdown_output
from main import _classify_pdf_pages, _is_blank_page, repair_blank_error_pages, run_output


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
    def test_short_hidden_title_is_available_as_text_fallback(self):
        """真实文本提取器把短标题归为 OCR 页，但不能丢掉它的兜底文本。"""
        import fitz

        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "title.pdf"
            with fitz.open() as doc:
                page = doc.new_page()
                page.insert_text((72, 72), "Chapter One", render_mode=3)
                doc.save(pdf)

            text, ocr, _, _, fallback = _classify_pdf_pages(str(pdf), 1)
            self.assertEqual(text, {})
            self.assertEqual(ocr, {1})
            self.assertEqual(fallback, {1: "Chapter One"})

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

class ThinTextLayerTests(unittest.TestCase):
    """稀薄文本层（2026-11-25）：空心文本层必须整本转 OCR。 """

    def _make_pdf(self, tmp, chars_per_page, pages=25):
        import fitz
        pdf = Path(tmp) / "thin.pdf"
        # 用 insert_textbox 铺满整页：insert_text 单行超页宽会被裁掉（800 字符只剩 96 个），
        # 造不出「正常密度文本层」，测试就失去对照意义。
        body = ("abcde " * 600)[:chars_per_page]
        with fitz.open() as doc:
            for _ in range(pages):
                pg = doc.new_page()
                pg.insert_textbox(fitz.Rect(50, 50, 545, 790), body, fontsize=10)
            doc.save(str(pdf))
        return pdf

    def test_thin_text_layer_goes_full_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = self._make_pdf(tmp, 30)
            tb, ocr_pages, reason, ratio, fb = _classify_pdf_pages(str(pdf), 25)
            self.assertEqual(len(tb), 0)
            self.assertEqual(len(ocr_pages), 25)
            self.assertIn("thin_text_layer", reason)

    def test_normal_text_layer_still_uses_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = self._make_pdf(tmp, 800)
            tb, ocr_pages, reason, ratio, fb = _classify_pdf_pages(str(pdf), 25)
            self.assertEqual(len(tb), 25)
            self.assertEqual(len(ocr_pages), 0)
            self.assertNotIn("thin_text_layer", reason)

    def test_short_pdf_is_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = self._make_pdf(tmp, 30, pages=5)
            tb, ocr_pages, reason, ratio, fb = _classify_pdf_pages(str(pdf), 5)
            self.assertEqual(len(tb), 5)
            self.assertNotIn("thin_text_layer", reason)


class RepairBlankPagesTests(unittest.TestCase):
    def _repair_pdf(self, tmp, *, hidden_title=False, first_status="done"):
        import fitz

        pdf = Path(tmp) / "repair.pdf"
        with fitz.open() as doc:
            page = doc.new_page()
            page.draw_rect(page.rect, color=(0, 0, 0), fill=(0, 0, 0))
            page = doc.new_page()
            if hidden_title:
                page.insert_text((72, 72), "Chapter One", render_mode=3)
            doc.save(pdf)
        db = Database(str(Path(tmp) / "t.db"))
        self.addCleanup(db.close)
        fid = db.add_file(str(pdf), total_pages=2)["id"]
        db.add_page(fid, 1)
        db.add_page(fid, 2)
        db.update_page_ocr(fid, 1, first_status, text="body" if first_status == "done" else "")
        db.update_page_ocr(fid, 2, "error", error_msg="empty_ocr_text")
        db.update_file_status(fid, "error")
        db.mark_stage(fid, "recognize", "error")
        db.mark_stage(fid, "output", "done")
        return db, fid, repair_blank_error_pages(db, dpi=72)

    def test_repairs_target_page_using_renderer_page_number(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        db, fid, fixed = self._repair_pdf(tmp)
        self.assertEqual(fixed, [(fid, 2)])
        page = db.get_page(fid, 2)
        self.assertEqual(page["ocr_status"], "done")
        self.assertEqual(page["ocr_engine"], "blank_inferred")
        self.assertIsNone(page["error_msg"])
        self.assertEqual(db.get_page(fid, 1)["ocr_text"], "body")
        self.assertTrue(db.is_stage_done(fid, "recognize"))
        self.assertFalse(db.is_stage_done(fid, "output"))

    def test_repairs_hidden_title_with_text_instead_of_blank(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        db, fid, fixed = self._repair_pdf(tmp, hidden_title=True)
        self.assertEqual(fixed, [(fid, 2)])
        page = db.get_page(fid, 2)
        self.assertEqual(page["ocr_engine"], "pdf_text_fallback")
        self.assertEqual(page["ocr_text"], "Chapter One")

    def test_pending_page_prevents_marking_whole_file_done(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        db, fid, fixed = self._repair_pdf(tmp, first_status="pending")
        self.assertEqual(fixed, [(fid, 2)])
        self.assertFalse(db.is_stage_done(fid, "recognize"))
        self.assertEqual(db.get_file_by_id(fid)["status"], "error")


class OutputAndCacheTests(unittest.TestCase):
    def setUp(self):
        # 输出用例只测本地渲染，不能读取用户的真实结构层配置或历史缓存。
        for target, value in (("load_struct_layers", []), ("load_outline_cache", None)):
            mock = patch(f"core.generation.pipeline.{target}", return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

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
            _, initial = run_output(db, fake, tmp, output_name="a")
            existing = Path(initial["md"])
            original = existing.read_text(encoding="utf-8")

            _, res = run_output(db, fake, tmp, force=False, output_name="a")
            self.assertEqual(res.get("status"), "skipped")
            self.assertEqual(existing.read_text(encoding="utf-8"), original)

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

    def test_rerecognize_invalidates_existing_output(self):
        """强制 OCR 或失败页续跑后，输出必须使用新识别文本。"""
        import fitz
        import main

        for force_ocr in (True, False):
            with self.subTest(force_ocr=force_ocr), tempfile.TemporaryDirectory() as tmp:
                pdf = Path(tmp) / "refresh.pdf"
                with fitz.open() as doc:
                    page = doc.new_page(width=100, height=100)
                    page.draw_rect(page.rect, color=(0, 0, 0), fill=(0, 0, 0))
                    doc.save(pdf)
                db = Database(str(Path(tmp) / "t.db"))
                try:
                    fid = db.add_file(str(pdf), total_pages=1)["id"]
                    db.add_page(fid, 1)
                    db.update_page_ocr(fid, 1, "done", text="old cached body", engine="pdf_text")
                    db.mark_stage(fid, "recognize", "done")
                    run_output(db, str(pdf), tmp)
                    if not force_ocr:
                        db.update_page_ocr(fid, 1, "error", error_msg="timeout")
                        db.mark_stage(fid, "recognize", "error")
                    with patch("main.is_low_quality_image", return_value=False):
                        results = main.run_workflow(
                            db, BlankRescueTests._FakePrimary(), [str(pdf)], tmp,
                            force_ocr=force_ocr, max_retries=0,
                        )
                    self.assertEqual(db.get_page(fid, 1)["ocr_text"], "fake-ocr")
                    self.assertNotEqual(results[0]["output"].get("status"), "skipped")
                    content = Path(results[0]["output"]["md"]).read_text(encoding="utf-8")
                    self.assertIn("fake-ocr", content)
                    self.assertNotIn("old cached body", content)
                finally:
                    db.close()


class BlankRescueTests(unittest.TestCase):
    """坑点 26：渲染全白但 PDF 文本层有字的页（不可见文字层标题页）
    不再按空白吞掉——用文本层兜底落库，保住章节锚点。真空白页照旧跳过。"""

    class _FakePrimary:
        available = True
        document_level = False
        engine_id = "glm"
        requires_single_worker = False

        def __init__(self):
            self._usage = []

        def ocr_image(self, img):
            return {"text": "fake-ocr", "md_raw": "", "confidence": 0.9,
                    "words": [], "engine": "glm"}

        def set_usage_context(self, *a, **k):
            pass

        def take_usage(self):
            r = self._usage
            self._usage = []
            return r

    def _run_recognize(self):
        import main
        from core.ocr_router import OCREngineRouter
        import numpy as np

        tmp = tempfile.mkdtemp()
        db = Database(os.path.join(tmp, "t.db"))
        white = np.ones((80, 60, 3), dtype=np.uint8) * 255
        router = OCREngineRouter(rapid_engine=None, primary_engine=self._FakePrimary(),
                                 primary_engine_id="glm", fallback_engines=[])
        pdf = os.path.join(tmp, "book.pdf")
        with patch("main.get_file_type", return_value="pdf"), \
             patch("main.get_pdf_page_count", return_value=2), \
             patch("main._classify_pdf_pages",
                   return_value=({}, {1, 2}, "scanned_or_image_pdf", 0.0,
                                 {2: "爱的建构"})), \
             patch("main.pdf_to_images",
                   return_value=iter([(1, white), (2, white)])), \
             patch("main._is_blank_page", return_value=True), \
             patch("main.is_low_quality_image", return_value=False):
            main.run_recognize(db, router, pdf, tmp, max_retries=0)
        return db, tmp

    def test_blank_render_with_text_layer_rescued(self):
        db, tmp = self._run_recognize()
        try:
            f = db.get_file_by_path(os.path.join(tmp, "book.pdf"))
            p2 = db.get_page(f["id"], 2)
            self.assertEqual(p2["ocr_status"], "done")
            self.assertEqual(p2["ocr_engine"], "pdf_text_fallback")
            self.assertIn("爱的建构", p2["ocr_text"] or "")
        finally:
            db.close()

    def test_true_blank_still_skipped(self):
        """文本层无内容的真白页行为不变（坑点 13 blank 判定不被破坏）。"""
        db, tmp = self._run_recognize()
        try:
            f = db.get_file_by_path(os.path.join(tmp, "book.pdf"))
            p1 = db.get_page(f["id"], 1)
            self.assertEqual(p1["ocr_status"], "done")
            self.assertEqual(p1["ocr_engine"], "blank_skip")
            self.assertEqual((p1["ocr_text"] or "").strip(), "")
        finally:
            db.close()


class EmptyShellOutputGuardTests(unittest.TestCase):
    """假成品防线：全空白书 v2 无章可交时 render 兜底只剩书名标题行，
    run_output 必须拒写空壳并标 error，不得静默标 done。"""

    def test_run_output_rejects_empty_chapters(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "t.db"))
            fake = os.path.join(tmp, "a.pdf")
            Path(fake).write_bytes(b"%PDF-1.4")
            fid = db.add_file(fake, total_pages=1)["id"]
            db.add_page(fid, 1)
            db.update_page_ocr(fid, 1, "done", text="", engine="blank_skip")
            empty_v2 = {"md": "## a\n\n", "txt": "", "epub": None,
                        "report": {"structure_mode": "single_chapter",
                                   "chapters": [], "quality": {"overall": "review"}}}
            with patch("core.generation.pipeline.generate", return_value=empty_v2):
                _, res = run_output(db, fake, tmp, force=True, output_name="a")
            self.assertIn("error", res)
            self.assertIn("无有效内容", res["error"])
            self.assertFalse((Path(tmp) / "books" / "markdown" / "a.md").exists())
            self.assertFalse(db.is_stage_done(fid, "output"))
            db.close()


if __name__ == "__main__":
    unittest.main()
