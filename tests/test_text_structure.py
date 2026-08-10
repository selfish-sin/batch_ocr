"""标题/书签结构 + 数据库字段级更新（防脏链）测试。"""

import os
import tempfile
import unittest
from pathlib import Path

from core.database import Database
from core.output_manager import save_markdown_output
from core.text_utils import (
    classify_heading,
    inject_heading_anchors_and_toc,
    parse_toc_entries,
    sanitize_markdown_headings,
    structure_document_markdown,
    words_to_markdown,
)


class ClassifyHeadingTests(unittest.TestCase):
    def test_chapter_ok(self):
        ok, level = classify_heading("第一章 新时代的思想大师")
        self.assertTrue(ok)
        self.assertEqual(level, 2)

    def test_section_cn_ok(self):
        ok, level = classify_heading("一、关于福柯哲学的思想背景")
        self.assertTrue(ok)
        self.assertEqual(level, 3)

    def test_body_number_not_heading(self):
        # 旧方案会把「96想。…」标成标题
        ok, _ = classify_heading("96想。一句话，西方数世纪以来处心积虑煽动起来的这一了不起的“分")
        self.assertFalse(ok)

    def test_page_noise_not_heading(self):
        self.assertFalse(classify_heading("第 17 页")[0])
        self.assertFalse(classify_heading("第17页")[0])
        self.assertFalse(classify_heading("48")[0])

    def test_preface_ok(self):
        self.assertTrue(classify_heading("序")[0])
        self.assertTrue(classify_heading("前言")[0])
        self.assertTrue(classify_heading("目录")[0])


class SanitizeAndTocTests(unittest.TestCase):
    def test_sanitize_demotes_false_headings(self):
        md = "## 96想。一句话，正文被误标\n\n## 第四章\n\n正文"
        out = sanitize_markdown_headings(md)
        self.assertIn("96想。一句话，正文被误标", out)
        self.assertNotIn("## 96想", out)
        self.assertIn("## 第四章", out)

    def test_parse_toc_entries(self):
        text = """
目录

第一章 背景 .......... 1
第二章 批判 .......... 20
一、方法 .......... 25
"""
        entries = parse_toc_entries(text)
        titles = [e["title"] for e in entries]
        self.assertTrue(any("第一章" in t for t in titles))
        self.assertTrue(any("第二章" in t for t in titles))

    def test_structure_builds_bookmark_not_page_labels(self):
        pages = [
            {"page_num": 1, "content": "目录\n\n第一章 背景 .......... 1\n第二章 展开 .......... 10\n"},
            {"page_num": 2, "content": "第一章 背景\n\n这是正文第一段。\n"},
            {"page_num": 3, "content": "## 96想。假标题很长被切开了的句子\n\n第二章 展开\n\n更多正文。\n"},
        ]
        md, outline = structure_document_markdown(pages)
        self.assertIn("## 书签", md)
        self.assertNotIn("第 2 页", md)
        self.assertNotIn("第 3 页", md)
        # 假标题不应进书签
        bookmark_block = md.split("---")[0]
        self.assertNotIn("96想", bookmark_block)
        titles = " ".join(e["title"] for e in outline)
        self.assertIn("第一章", titles)
        self.assertIn("第二章", titles)

    def test_inject_toc_anchors(self):
        text = "## 第一章 测试\n\n正文\n\n## 第二节 方法\n"
        out, outline = inject_heading_anchors_and_toc(text)
        self.assertIn("## 书签", out)
        self.assertIn("[第一章 测试](#", out)
        self.assertTrue(any(e["title"].startswith("第一章") for e in outline))


class WordsToMarkdownHeadingTests(unittest.TestCase):
    def test_does_not_mark_numbered_body(self):
        words = [
            {"text": "96想。一句话，西方数世纪", "bbox": [10, 10, 200, 30]},
            {"text": "以来处心积虑", "bbox": [10, 40, 200, 60]},
        ]
        md = words_to_markdown(words)
        self.assertNotIn("## 96", md)

    def test_marks_chapter(self):
        words = [
            {"text": "第一章 主体", "bbox": [10, 10, 200, 40]},
            {"text": "这是正文内容继续往下。", "bbox": [10, 60, 300, 80]},
        ]
        md = words_to_markdown(words)
        self.assertIn("## 第一章", md)


class DatabaseFieldUpdateTests(unittest.TestCase):
    def test_error_does_not_wipe_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "t.db"))
            fr = db.add_file(os.path.join(tmp, "a.pdf"), total_pages=1)
            fid = fr["id"]
            db.add_page(fid, 1)
            db.update_page_ocr(
                fid, 1, "done", text="hello", md_text="## 第一章", engine="glm", words=[],
            )
            db.update_page_ocr(fid, 1, "error", error_msg="timeout")
            row = db.get_page(fid, 1)
            self.assertEqual(row["ocr_status"], "error")
            self.assertEqual(row["ocr_text"], "hello")
            self.assertEqual(row["ocr_md_text"], "## 第一章")
            self.assertEqual(row["error_msg"], "timeout")
            db.close()

    def test_text_without_md_clears_stale_md(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "t.db"))
            fr = db.add_file(os.path.join(tmp, "b.pdf"), total_pages=1)
            fid = fr["id"]
            db.add_page(fid, 1)
            db.update_page_ocr(
                fid, 1, "done", text="old", md_text="## 乱标题 96想", engine="glm",
            )
            # 文本层重写：未带 md → 必须清掉旧 md，避免输出优先读脏标题
            db.update_page_ocr(
                fid, 1, "done", text="new plain text", engine="pdf_text", words=[],
            )
            row = db.get_page(fid, 1)
            self.assertEqual(row["ocr_text"], "new plain text")
            self.assertIn(row["ocr_md_text"], (None, ""))
            db.close()

    def test_explicit_md_written_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "t.db"))
            fr = db.add_file(os.path.join(tmp, "c.pdf"), total_pages=1)
            fid = fr["id"]
            db.add_page(fid, 1)
            db.update_page_ocr(
                fid, 1, "done", text="t", md_text="## 第二章", engine="paddleocr", words=[],
            )
            row = db.get_page(fid, 1)
            self.assertEqual(row["ocr_md_text"], "## 第二章")
            db.close()


class OutputMarkdownTests(unittest.TestCase):
    def test_blank_page_skipped_no_page_bookmark(self):
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done", "ocr_text": "第一章 开篇\n\n正文", "ocr_md_text": ""},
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
            self.assertIn("书签", content)
            self.assertIn("第一章", content)
            self.assertNotIn("第 2 页", content)

    def test_prefers_md_but_structure_cleans(self):
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {
                    "page_num": 1,
                    "ocr_status": "done",
                    "ocr_text": "raw",
                    "ocr_md_text": "## 第 17 页\n\n## 第四章 性经验的机制\n\n正文段落。",
                },
            ]
            path = save_markdown_output(tmp, "t2", pages)
            content = Path(path).read_text(encoding="utf-8")
            self.assertNotIn("第 17 页", content.split("书签")[0] if "书签" in content else content)
            # 书签区不应有页码标题
            if "## 书签" in content:
                toc = content.split("---")[0]
                self.assertNotIn("第 17 页", toc)
            self.assertIn("第四章", content)


if __name__ == "__main__":
    unittest.main()
