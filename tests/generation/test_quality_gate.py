"""质检门单测：no_chapters 合法/矛盾 / 命中率 / 单调性 / Sanity / 重试≤2 用尽降级。"""

import unittest

from core.generation.evidence import collect_evidence
from core.generation.llm_structure import quality_gate


def toc_pages():
    return [
        {"page_num": 1, "content": "目录\n第一章 绪论 ...... 1\n第二章 方法 ...... 20\n第三章 结论 ...... 40",
         "engine": "pdf_text", "is_error": False},
        {"page_num": 2, "content": "第一章 绪论\n绪论正文。", "engine": "glm", "is_error": False},
        {"page_num": 3, "content": "第二章 方法\n方法正文。", "engine": "glm", "is_error": False},
        {"page_num": 4, "content": "第三章 结论\n结论正文。", "engine": "glm", "is_error": False},
    ]


def body_only_pages():
    return [
        {"page_num": 1, "content": "这是一篇书信集的正文，没有章节结构，只有零散的内容。",
         "engine": "glm", "is_error": False},
        {"page_num": 2, "content": "继续正文内容，依然是散文段落。", "engine": "glm", "is_error": False},
    ]


def struct_words_no_toc_pages():
    return [
        {"page_num": 1, "content": "第一条 第一章 绪论 相关说明\n第二条 第二章 方法 相关说明\n第三条 第三章 结论 相关说明",
         "engine": "glm", "is_error": False},
    ]


class TestQualityGate(unittest.TestCase):
    def setUp(self):
        self.pages = toc_pages()
        self.ev = collect_evidence(self.pages)

    def test_ok_path(self):
        outline = [
            {"title": "第一章 绪论", "level": 2, "page_hint": 2},
            {"title": "第二章 方法", "level": 2, "page_hint": 3},
            {"title": "第三章 结论", "level": 2, "page_hint": 4},
        ]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["mode"], "llm")
        self.assertEqual([e["anchor_page"] for e in gate["outline"]], [2, 3, 4])
        self.assertEqual(gate["dropped"], [])

    def test_no_chapters_legal(self):
        pages = body_only_pages()
        ev = collect_evidence(pages)
        gate = quality_gate([], ev, pages)
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["mode"], "no_chapters")

    def test_no_chapters_contradiction_forces_retry(self):
        """有目录页证据却判无章节 → 不合格（堵漏洞）。"""
        gate = quality_gate([], self.ev, self.pages)
        self.assertFalse(gate["ok"])
        self.assertIn("重新分析", gate["feedback"])

    def test_struct_words_contradiction(self):
        pages = struct_words_no_toc_pages()
        ev = collect_evidence(pages)
        gate = quality_gate([], ev, pages)
        self.assertFalse(gate["ok"])

    def test_hit_rate_below_threshold(self):
        outline = [
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
            {"title": "第二章 方法", "level": 2, "page_hint": None},
            {"title": "不存在的章节甲", "level": 2, "page_hint": None},
            {"title": "不存在的章节乙", "level": 2, "page_hint": None},
        ]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertFalse(gate["ok"])  # 命中率 50% < 60%
        self.assertTrue(any("不存在的章节甲" in d for d in gate["dropped"]))

    def test_title_only_on_toc_page_dropped(self):
        """标题只出现在目录页（正文没有）→ 不算命中（目录页被排除）。"""
        outline = [{"title": "附录 A", "level": 2, "page_hint": None}]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertFalse(gate["ok"])

    def test_monotonic_page_hint_dropped(self):
        outline = [
            {"title": "第一章 绪论", "level": 2, "page_hint": 5},
            {"title": "第二章 方法", "level": 2, "page_hint": 2},  # 回退 → 丢弃
            {"title": "第三章 结论", "level": 2, "page_hint": 6},
        ]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertTrue(gate["ok"])
        self.assertNotIn("第二章 方法", [e["title"] for e in gate["outline"]])
        self.assertIn("第二章 方法", gate["dropped"])

    def test_sanity_too_many_entries(self):
        outline = [{"title": f"第{i}章 章{i}", "level": 2, "page_hint": None} for i in range(301)]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertFalse(gate["ok"])
        self.assertIn("300", gate["feedback"])

    def test_sanity_too_many_chapters(self):
        outline = [{"title": f"第{i}章 章{i}", "level": 2, "page_hint": None} for i in range(121)]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertFalse(gate["ok"])

    def test_no_chapter_level_entries_fail(self):
        outline = [{"title": "第一节 小标题", "level": 3, "page_hint": None}]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertFalse(gate["ok"])
        self.assertIn("level≤2", gate["feedback"])

    def test_invalid_level_dropped(self):
        """LLM 乱标 level 4/5 → 丢弃，不猜测（代码裁决）。"""
        outline = [
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
            {"title": "（一）德国人本主义", "level": 5, "page_hint": None},
            {"title": "第二章 方法", "level": 2, "page_hint": None},
            {"title": "一、文艺复兴时期的癫狂", "level": 4, "page_hint": None},
        ]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertTrue(gate["ok"])
        titles = [e["title"] for e in gate["outline"]]
        self.assertNotIn("（一）德国人本主义", titles)
        self.assertNotIn("一、文艺复兴时期的癫狂", titles)
        self.assertIn("第一章 绪论", titles)

    def test_level_none_defaults_to_2(self):
        outline = [{"title": "第一章 绪论", "level": None, "page_hint": None}]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["outline"][0]["level"], 2)

    def test_kept_sorted_by_anchor(self):
        outline = [
            {"title": "第三章 结论", "level": 2, "page_hint": None},
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
        ]
        gate = quality_gate(outline, self.ev, self.pages)
        self.assertEqual([e["title"] for e in gate["outline"]],
                         ["第一章 绪论", "第三章 结论"])


if __name__ == "__main__":
    unittest.main()
