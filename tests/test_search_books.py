"""成品全文检索的离线回归（临时目录，不碰生产 output）。"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "search_books", ROOT / "scripts" / "search_books.py")
sb = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = sb
assert _spec.loader is not None
_spec.loader.exec_module(sb)

_BOOK = """\
# 中医内科学

这是前言部分，讲学习方法。

## 第一章 总论

阴阳五行是中医理论的基础，讲整体观念与辨证论治。

## 第二章 各论

阳明病的辨证要点是胃家实，治法是清下。
少阴病则以脉微细、但欲寐为提纲。
"""


def _make_output(td: str) -> Path:
    out = Path(td) / "output"
    md = out / "books" / "markdown"
    md.mkdir(parents=True)
    (md / "中医内科学.md").write_text(_BOOK, encoding="utf-8")
    (md / "另一本.md").write_text(
        "## 唯一章\n\n这本书只提到一次针灸甲乙经的内容。", encoding="utf-8")
    return out


class SplitTests(unittest.TestCase):
    def test_sections_split_by_heading(self):
        sections = sb.split_sections(_BOOK)
        titles = [t for t, _ in sections]
        self.assertIn("（前言）", titles)
        self.assertIn("第一章 总论", titles)
        self.assertIn("第二章 各论", titles)

    def test_text_without_heading_is_one_section(self):
        sections = sb.split_sections("没有标题的正文若干。")
        self.assertEqual(len(sections), 1)


class SearchTests(unittest.TestCase):
    def test_reindex_and_long_keyword(self):
        with tempfile.TemporaryDirectory() as td:
            out = _make_output(td)
            books, segs = sb.reindex(out)
            self.assertEqual(books, 2)
            self.assertGreaterEqual(segs, 4)
            hits = sb.search(out, "阳明病的辨证")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["book"], "中医内科学")
        self.assertIn("第二章 各论", hits[0]["chapter"])
        self.assertIn("阳明病", hits[0]["snippet"])

    def test_short_keyword_falls_back_to_like(self):
        """2 字词 trigram 建不出窗口，必须回退 LIKE，否则「中医」永远搜不到。"""
        with tempfile.TemporaryDirectory() as td:
            out = _make_output(td)
            sb.reindex(out)
            hits = sb.search(out, "中医")
        self.assertTrue(hits)
        self.assertIn("中医", hits[0]["snippet"])

    def test_missing_keyword_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            out = _make_output(td)
            sb.reindex(out)
            self.assertEqual(sb.search(out, "完全不存在的词条"), [])

    def test_auto_reindex_when_index_missing(self):
        with tempfile.TemporaryDirectory() as td:
            out = _make_output(td)
            hits = sb.search(out, "针灸甲乙经")   # 未显式 reindex
        self.assertTrue(hits)
        self.assertEqual(hits[0]["book"], "另一本")

    def test_stats(self):
        with tempfile.TemporaryDirectory() as td:
            out = _make_output(td)
            self.assertFalse(sb.stats(out)["indexed"])
            sb.reindex(out)
            info = sb.stats(out)
        self.assertTrue(info["indexed"])
        self.assertEqual(info["books"], 2)


if __name__ == "__main__":
    unittest.main()
