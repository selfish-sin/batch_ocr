"""T4 单测：outline 缓存（命中零调用 / 内容变更失效 / 损坏容错）。"""

import json
import os
import tempfile
import unittest

from core.generation.polish import (
    compute_cache_key,
    load_outline_cache,
    polish_page_blocks,
    save_outline_cache,
)


class TestCache(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def test_roundtrip(self):
        key = "abc"
        data = {"book": "测试书", "outline": [{"title": "第一章 绪论", "level": 2}],
                "structure_mode": "llm", "created_at": "2026-08-16T00:00:00"}
        save_outline_cache(self.td.name, key, data)
        got = load_outline_cache(self.td.name, key)
        self.assertEqual(got["book"], "测试书")
        self.assertEqual(got["outline"][0]["title"], "第一章 绪论")

    def test_missing_returns_none(self):
        self.assertIsNone(load_outline_cache(self.td.name, "nope"))

    def test_corrupted_returns_none(self):
        p = os.path.join(self.td.name, "bad.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{broken json")
        self.assertIsNone(load_outline_cache(self.td.name, "bad"))

    def test_wrong_type_returns_none(self):
        p = os.path.join(self.td.name, "list.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump([1, 2], f)
        self.assertIsNone(load_outline_cache(self.td.name, "list"))

    def test_key_stable_and_content_sensitive(self):
        blocks = [
            {"page_num": 1, "content": "第一章 绪论", "is_error": False},
            {"page_num": 2, "content": "正文……", "is_error": False},
        ]
        k1 = compute_cache_key("books/a.pdf", blocks)
        k2 = compute_cache_key("books/a.pdf", list(blocks))
        self.assertEqual(k1, k2)
        blocks[1]["content"] = "正文……（重 OCR 变化）"
        self.assertNotEqual(k1, compute_cache_key("books/a.pdf", blocks))
        # 路径也参与 key：同内容不同书不串
        self.assertNotEqual(k1, compute_cache_key("books/b.pdf",
                            [{"page_num": 1, "content": "第一章 绪论", "is_error": False},
                             {"page_num": 2, "content": "正文……", "is_error": False}]))

    def test_rules_version_participates_in_key(self):
        """改提示词/质检规则后旧 outline 必须失效（2026-12-04 审查修复）。

        旧 key 只含页内容 + 结构层连接指纹，改了 structure_system 提示词或
        质检阈值后页文本没变就命中旧大纲，规则改了不生效。
        """
        from core.generation import polish
        blocks = [{"page_num": 1, "content": "abc", "is_error": False}]
        before = compute_cache_key("/x.pdf", blocks, "sig")
        old = polish.OUTLINE_RULES_VERSION
        try:
            polish.OUTLINE_RULES_VERSION = old + 1
            after = compute_cache_key("/x.pdf", blocks, "sig")
        finally:
            polish.OUTLINE_RULES_VERSION = old
        self.assertNotEqual(before, after)

    def test_key_stable_across_calls(self):
        blocks = [{"page_num": 1, "content": "abc", "is_error": False}]
        self.assertEqual(compute_cache_key("/x.pdf", blocks, "sig"),
                         compute_cache_key("/x.pdf", blocks, "sig"))


class TestPolish(unittest.TestCase):
    def test_char_count_added(self):
        blocks = [
            {"page_num": 1, "content": "正文12345", "is_error": False},
            {"page_num": 2, "content": "更多内容", "is_error": True},
        ]
        out = polish_page_blocks(blocks)
        self.assertEqual(out[0]["char_count"], 7)   # 「正文12345」= 7 字符
        self.assertEqual(out[1]["char_count"], 4)
        # 原 blocks 不被就地修改
        self.assertNotIn("char_count", blocks[0])

    def test_words_fallback(self):
        blocks = [{"page_num": 1, "content": "", "is_error": False,
                   "words_json": [{"text": "重", "bbox": [0, 0, 10, 10]},
                                  {"text": "排", "bbox": [0, 0, 10, 10]}]}]
        out = polish_page_blocks(blocks)
        self.assertTrue(out[0]["content"])


if __name__ == "__main__":
    unittest.main()
