"""T3 单测：证据收集（候选截断 / 宽松目录判定 / ≤24k）。"""

import unittest

from core.generation.evidence import (
    build_evidence_prompt,
    collect_body_starts,
    collect_candidate_lines,
    collect_evidence,
    collect_toc_pages,
    expand_toc_page_range,
    is_toc_page_loose,
)


def make_pages():
    return [
        {"page_num": 1, "content": "目 录\n第一章 绪论 ...... 1\n第二章 方法 ...... 20",
         "engine": "pdf_text", "is_error": False},
        {"page_num": 2, "content": "第一章 绪论\n这是一段很长的正文，讲的是开头部分的内容，"
         "远超三十个字符因为要测试长行不被收进候选。", "engine": "glm", "is_error": False},
        {"page_num": 3, "content": "第二章 方法\n方法正文开始。", "engine": "glm", "is_error": False},
        {"page_num": 4, "content": "第三章 结论\n结论正文。", "engine": "glm", "is_error": False},
        {"page_num": 5, "content": "一些杂项正文，没有结构。", "engine": "glm", "is_error": False},
    ]


class TestIsTocPageLoose(unittest.TestCase):
    def test_header_page(self):
        self.assertTrue(is_toc_page_loose("目 录\n第一章 绪论 ...... 1"))
        self.assertTrue(is_toc_page_loose("## 目录\n1. 引言\n2. 正文"))
        self.assertTrue(is_toc_page_loose("CONTENTS\nPreface ....... 1"))

    def test_dot_lines_two(self):
        self.assertTrue(is_toc_page_loose("绪论 ...... 1\n方法 ...... 20"))

    def test_plain_body_not_toc(self):
        # 旧判据的弱特征（整页短行、无点引线无目录头）不再算目录页
        body = "\n".join(f"短行条目{i}号" for i in range(15))
        self.assertFalse(is_toc_page_loose(body))
        self.assertFalse(is_toc_page_loose("第一章 绪论\n正文段落……"))

    def test_one_dot_line_not_enough(self):
        self.assertFalse(is_toc_page_loose("绪论 ...... 1\n普通正文段落普通正文段落"))


class TestExpandTocRange(unittest.TestCase):
    def test_fills_small_gaps(self):
        """目录连续块：已确认页之间 ≤2 页空隙补齐（K3 温病 p10/p13 场景）。"""
        self.assertEqual(expand_toc_page_range([9, 11, 12, 14, 15, 16]),
                         [9, 10, 11, 12, 13, 14, 15, 16])

    def test_no_expand_on_large_gap(self):
        self.assertEqual(expand_toc_page_range([5, 20]), [5, 20])

    def test_single_page_unchanged(self):
        self.assertEqual(expand_toc_page_range([7]), [7])
        self.assertEqual(expand_toc_page_range([]), [])

    def test_limited_to_front_pages(self):
        # 超过前 40 页的目录页直接过滤，不参与扩张
        self.assertEqual(expand_toc_page_range([39, 41]), [39])
        self.assertEqual(expand_toc_page_range([10, 11, 12]), [10, 11, 12])


class TestCollect(unittest.TestCase):
    def test_candidates_include_short_and_struct_lines(self):
        pages = make_pages()
        cands, struct_hits = collect_candidate_lines(pages)
        joined = "\n".join(cands)
        self.assertIn("2 | 第一章 绪论", joined)      # 短行
        self.assertIn("1 | 第一章 绪论 ...... 1", joined)  # 结构词行
        self.assertEqual(struct_hits, 5)              # p1 两行 + p2/p3/p4 各一行
        # 长正文行（>30 字且无结构词）不收
        self.assertNotIn("这是一段很长的正文", joined)

    def test_candidates_capped(self):
        pages = [{"page_num": i, "content": f"第{i}章 标题{i}内容", "is_error": False}
                 for i in range(1, 60)]
        cands, _ = collect_candidate_lines(pages)
        self.assertLessEqual(len(cands), 400)
        self.assertEqual(len(cands), 40)  # 只扫前 40 页（计划口径）

    def test_toc_pages_and_text(self):
        pages = make_pages()
        toc_pages, toc_text = collect_toc_pages(pages)
        self.assertEqual(toc_pages, [1])
        self.assertIn("【目录页 第1页】", toc_text)
        self.assertIn("第一章 绪论", toc_text)

    def test_body_starts_skip_toc_and_error(self):
        pages = make_pages()
        starts = collect_body_starts(pages)
        self.assertNotIn("目 录", starts)
        self.assertIn("第一章 绪论", starts)
        self.assertIn("【正文 第2页首段】", starts)
        self.assertEqual(starts.count("【正文"), 3)

    def test_evidence_meta(self):
        ev = collect_evidence(make_pages())
        self.assertTrue(ev["meta"]["has_toc_evidence"])
        self.assertEqual(ev["toc_pages"], [1])
        self.assertGreaterEqual(ev["meta"]["struct_word_count"], 3)

    def test_prompt_total_under_24k(self):
        big = [{"page_num": i, "content": f"第{i}章 候选行{'字' * 20}", "is_error": False}
               for i in range(1, 200)]
        ev = collect_evidence(big)
        prompt = build_evidence_prompt("测试书", ev)
        self.assertLessEqual(len(prompt), 24000)
        self.assertIn("《测试书》", prompt)
        self.assertIn('"outline"', prompt)


if __name__ == "__main__":
    unittest.main()
