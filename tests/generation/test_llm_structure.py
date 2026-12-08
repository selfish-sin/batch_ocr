"""T2 单测：提示词含书名材料 / 无章节合法不重试(C3) / 矛盾强制重试 / 命中率反馈重问 / 不造占位章。"""

import unittest

from core.generation.evidence import collect_evidence
from core.generation.llm_structure import (
    anchor_spread_ok,
    extract_glm_headings,
    locate_title_in_pages,
    match_title_in_pages,
    quality_gate,
    recover_structure,
)


def pages():
    return [
        {"page_num": 1, "content": "目录\n第一章 绪论 ...... 1\n第二章 方法 ...... 20",
         "engine": "pdf_text", "is_error": False},
        {"page_num": 2, "content": "第一章 绪论\n绪论正文。", "engine": "glm", "is_error": False},
        {"page_num": 3, "content": "第二章 方法\n方法正文。", "engine": "glm", "is_error": False},
    ]


def body_only():
    return [
        {"page_num": 1, "content": "书信集正文，没有章节。", "engine": "glm", "is_error": False},
        {"page_num": 2, "content": "更多信件内容。", "engine": "glm", "is_error": False},
    ]


class FakeCascade:
    """按序返回预设结果；记录每次 chat_json 的 user 消息与起始层。"""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []
        self.usage = [{"layer": "L1", "model": "m", "attempt": 1, "ok": True,
                       "error_type": None}]

    def chat_json(self, system, user, *, max_retries=1, retry_feedback=None,
                  prefer_layer=0):
        self.calls.append({"system": system, "user": user, "feedback": retry_feedback,
                           "prefer_layer": prefer_layer})
        return self.results.pop(0)

    def take_usage(self):
        return list(self.usage)


GOOD_OUTLINE = {
    "book_title": "测试书", "toc_pages": [1], "front_matter_end_hint": 1,
    "back_matter_start_hint": None,
    "outline": [
        {"title": "第一章 绪论", "level": 2, "page_hint": 2},
        {"title": "第二章 方法", "level": 2, "page_hint": 3},
    ],
}


class TestMatchTitleInPages(unittest.TestCase):
    def test_exact_and_contains(self):
        pgs = [
            {"page_num": 5, "content": "正文页 第一章 绪论（上）\n其他内容"},
            {"page_num": 6, "content": "第一章 绪论\n开始正文"},
        ]
        # 首个命中页（排除目录页）：p5 行含「第一章 绪论」且短者≥4 → 命中
        self.assertEqual(match_title_in_pages("第一章 绪论", pgs), 5)

    def test_skip_pages(self):
        pgs = [
            {"page_num": 1, "content": "第一章 绪论 ...... 1"},
            {"page_num": 2, "content": "第一章 绪论\n正文"},
        ]
        self.assertEqual(match_title_in_pages("第一章 绪论", pgs), 1)
        self.assertEqual(match_title_in_pages("第一章 绪论", pgs, skip_pages={1}), 2)

    def test_short_title_requires_exact(self):
        pgs = [{"page_num": 1, "content": "之乎者也"}, {"page_num": 2, "content": "之\n正文"}]
        # 「之」长 1 字：containment 不收，只在完全相等时命中
        self.assertEqual(match_title_in_pages("之", pgs), 2)

    def test_norm_spaces(self):
        pgs = [{"page_num": 1, "content": "第一章  绪论\n正文"}]
        self.assertEqual(match_title_in_pages("第一章 绪论", pgs), 1)


class TestNormLineCache(unittest.TestCase):
    """定位器的行归一化懒缓存：质检门逐条目 + 切章逐锚点都扫整本——同一批
    页块对象只归一化每行一次，二次起直接复用 _norm_lines。"""

    def test_lazy_cache_populated_and_reused(self):
        from unittest.mock import patch

        from core.generation import llm_structure as ls

        pgs = [
            {"page_num": 2, "content": "第一章 绪论\n绪论正文。",
             "engine": "glm", "is_error": False},
            {"page_num": 3, "content": "第二章 方法\n方法正文。",
             "engine": "glm", "is_error": False},
        ]
        real_norm = ls._normalize_title
        calls = {"n": 0}

        def counting(s):
            calls["n"] += 1
            return real_norm(s)

        with patch.object(ls, "_normalize_title", side_effect=counting):
            self.assertEqual(ls.locate_title_in_pages("第一章 绪论", pgs), (0, 0))
            self.assertGreater(calls["n"], 1)        # 标题 1 次 + 命中页逐行
            self.assertIn("_norm_lines", pgs[0])     # 只建访问过的页
            self.assertNotIn("_norm_lines", pgs[1])
            # 缓存值必须等于真归一化（防缓存内容与重算不一致）
            self.assertEqual(pgs[0]["_norm_lines"],
                             [real_norm(l.strip())
                              for l in pgs[0]["content"].splitlines()])

            # 第二个标题：已建缓存的页零重复归一化，只有标题 + 未访问页的行
            before = calls["n"]
            self.assertEqual(ls.locate_title_in_pages("第二章 方法", pgs), (1, 0))
            self.assertIn("_norm_lines", pgs[1])
            self.assertEqual(calls["n"] - before, 3)  # 1 标题 + pgs[1] 两行

            # 同标题再查：整池行全命中缓存，只剩标题本身 1 次
            before = calls["n"]
            self.assertEqual(ls.locate_title_in_pages("第二章 方法", pgs), (1, 0))
            self.assertEqual(calls["n"] - before, 1)

    def test_two_line_join_uses_cached_norms(self):
        """两行拼接（「第一章」+「绪论」）在缓存页上行为不变。"""
        pgs = [
            {"page_num": 1, "content": "第一章\n绪论\n绪论正文。",
             "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "第二章 方法\n方法正文。",
             "engine": "glm", "is_error": False},
        ]
        self.assertEqual(locate_title_in_pages("第一章 绪论", pgs), (0, 0))
        # 缓存已就位后再定位，仍走同一命中逻辑
        self.assertEqual(locate_title_in_pages("第一章 绪论", pgs), (0, 0))


class TestAnchorSpread(unittest.TestCase):
    """锚点分散度：全锚同一页的坏大纲必须被拒（2026-12-08《胡塞尔》回归）。"""

    def test_all_same_anchor_rejected(self):
        outline = [{"title": f"第{i}卷 某书", "level": 1, "anchor_page": 1}
                   for i in range(1, 9)]
        ok, msg = anchor_spread_ok(outline)
        self.assertFalse(ok)
        self.assertIn("全部锚定", msg)

    def test_half_duplicated_anchor_rejected(self):
        anchors = [1, 1, 1, 2, 2, 2]
        outline = [{"title": f"章{i}", "level": 2, "anchor_page": a}
                   for i, a in enumerate(anchors)]
        ok, msg = anchor_spread_ok(outline)
        self.assertFalse(ok)
        self.assertIn("过度集中", msg)

    def test_well_spread_accepted(self):
        outline = [{"title": f"章{i}", "level": 2, "anchor_page": i}
                   for i in range(1, 6)]
        self.assertEqual(anchor_spread_ok(outline), (True, ""))

    def test_short_book_not_judged(self):
        """少于 5 章不判：短文/组诗多章同页可能合法。"""
        outline = [{"title": f"章{i}", "level": 2, "anchor_page": 1}
                   for i in range(1, 5)]
        self.assertEqual(anchor_spread_ok(outline), (True, ""))

    def test_quality_gate_rejects_series_catalog(self):
        """丛书总目被当本书目录：6 条全锚第 1 页，命中率 100% 也必须拒绝。"""
        # 第 1 页是「丛书总目」，6 个分卷名都在这一页；正文页 2..7 才是各卷正文
        series = "胡塞尔著作集\n" + "\n".join(
            f"第{i}卷 某某研究" for i in range(1, 7))
        pgs = [{"page_num": 1, "content": series, "engine": "pdf_text", "is_error": False}]
        for i in range(1, 7):
            pgs.append({"page_num": i + 1, "content": f"第{i}卷 某某研究\n正文内容。",
                        "engine": "glm", "is_error": False})
        outline = [{"title": f"第{i}卷 某某研究", "level": 1, "page_hint": None}
                   for i in range(1, 7)]
        gate = quality_gate(outline, {"meta": {}, "toc_pages": []}, pgs)
        self.assertFalse(gate["ok"])
        self.assertIn("全部锚定", gate["feedback"])

    def test_quality_gate_accepts_normal_outline(self):
        pgs = [{"page_num": i, "content": f"第{i}章 标题\n正文内容。",
                "engine": "glm", "is_error": False} for i in range(1, 7)]
        outline = [{"title": f"第{i}章 标题", "level": 2, "page_hint": None}
                   for i in range(1, 7)]
        gate = quality_gate(outline, {"meta": {}, "toc_pages": []}, pgs)
        self.assertTrue(gate["ok"], gate["feedback"])
        self.assertEqual([e["anchor_page"] for e in gate["outline"]], [1, 2, 3, 4, 5, 6])


class TestRecoverStructure(unittest.TestCase):
    def test_ok_path(self):
        c = FakeCascade([GOOD_OUTLINE])
        r = recover_structure("测试书", collect_evidence(pages()), pages(), c)
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "llm")
        self.assertEqual([e["anchor_page"] for e in r["outline"]], [2, 3])
        self.assertEqual(len(r["llm_calls"]), 1)
        self.assertTrue(r["llm_calls"][0]["ok"])
        self.assertEqual(r["llm_calls"][0]["returned"], 2)
        self.assertEqual(r["llm_calls"][0]["matched"], 2)

    def test_no_chapters_legal_no_retry(self):
        """无章节合法路径不触发重试（C3）。"""
        c = FakeCascade([{"book_title": "书信集", "toc_pages": [], "outline": []}])
        r = recover_structure("书信集", collect_evidence(body_only()), body_only(), c)
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "no_chapters")
        self.assertEqual(len(c.calls), 1)

    def test_contradiction_retries_with_feedback(self):
        """有目录证据却判无章节 → 带反馈重出。"""
        c = FakeCascade([{"book_title": "测试书", "toc_pages": [], "outline": []}, GOOD_OUTLINE])
        r = recover_structure("测试书", collect_evidence(pages()), pages(), c)
        self.assertTrue(r["ok"])
        self.assertEqual(len(c.calls), 2)
        self.assertIn("重新分析", c.calls[1]["feedback"])
        self.assertIn("重新分析", c.calls[1]["user"])  # 反馈已拼进重问的 user

    def test_hit_rate_retry_with_feedback(self):
        """命中率不足 → 带反馈重问一次后成功。"""
        bad = {"book_title": "测试书", "toc_pages": [1], "outline": [
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
            {"title": "不存在的章", "level": 2, "page_hint": None},
        ]}
        c = FakeCascade([bad, GOOD_OUTLINE])
        r = recover_structure("测试书", collect_evidence(pages()), pages(), c)
        self.assertTrue(r["ok"])
        self.assertEqual(len(c.calls), 2)
        self.assertIn("找不到", c.calls[1]["feedback"])

    def test_gate_events_report_decisions(self):
        """质检门过/不过都实时上报：前端要看到「为什么重试/为什么通过」。"""
        bad = {"book_title": "测试书", "toc_pages": [1], "outline": [
            {"title": "不存在的章", "level": 2, "page_hint": None},
        ]}
        events = []
        c = FakeCascade([bad, GOOD_OUTLINE])
        r = recover_structure("测试书", collect_evidence(pages()), pages(), c,
                              on_event=events.append)
        self.assertTrue(r["ok"])
        self.assertEqual([e["ok"] for e in events], [False, True])
        self.assertIn("未在正文命中", events[0]["feedback"])
        self.assertEqual(events[0]["round"], 1)
        self.assertEqual(events[1]["mode"], "llm")

    def test_gate_exhausted(self):
        """质检门重试用尽 → 失败（不造占位章）。"""
        always_bad = {"book_title": "测试书", "toc_pages": [1], "outline": [
            {"title": "不存在的章甲", "level": 2, "page_hint": None},
        ]}
        c = FakeCascade([always_bad, always_bad, always_bad])
        r = recover_structure("测试书", collect_evidence(pages()), pages(), c)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "quality_gate_exhausted")
        self.assertEqual(len(c.calls), 3)  # 首次 + 最多 2 次重试

    def test_gate_retry_rotates_prefer_layer(self):
        """质检门失败重试轮换起始层：第 k 轮从第 k 层先上。

        弱模型（层 1）反复产出过不了门的 outline 时，强层在有限轮次内
        才有出场机会——2026-08-27 前每轮都从层 1 重来。
        """
        always_bad = {"book_title": "测试书", "toc_pages": [1], "outline": [
            {"title": "不存在的章乙", "level": 2, "page_hint": None},
        ]}
        c = FakeCascade([always_bad, always_bad, always_bad])
        r = recover_structure("测试书", collect_evidence(pages()), pages(), c)
        self.assertEqual([call["prefer_layer"] for call in c.calls], [0, 1, 2])

    def test_first_round_still_starts_layer_zero(self):
        """首轮必须从层 1 开始（对既有行为零改动）。"""
        c = FakeCascade([GOOD_OUTLINE])
        recover_structure("测试书", collect_evidence(pages()), pages(), c)
        self.assertEqual(c.calls[0]["prefer_layer"], 0)

    def test_gate_forced_allow(self):
        """LLM 坚持无章节（证据矛盾）→ 放行 no_chapters 不阻断（质检门误杀防护）。"""
        empty = {"book_title": "测试书", "toc_pages": [], "outline": []}
        c = FakeCascade([empty, empty, empty])
        r = recover_structure("测试书", collect_evidence(pages()), pages(), c)
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "no_chapters")
        self.assertTrue(r["gate_forced"])

    def test_cascade_layer_failure(self):
        c = FakeCascade([{"error_type": "rate_limited"}])
        r = recover_structure("测试书", collect_evidence(pages()), pages(), c)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "rate_limited")
        self.assertEqual(len(c.calls), 1)

    def test_malformed_outline(self):
        # 无目录证据的书：非法 outline 当作空大纲 → 合法 no_chapters
        c = FakeCascade([{"book_title": "书信集", "toc_pages": [], "outline": "不是列表"}])
        r = recover_structure("书信集", collect_evidence(body_only()), body_only(), c)
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "no_chapters")
        self.assertEqual(len(c.calls), 1)


class TestExtractGlmHeadings(unittest.TestCase):
    def test_extracts_only_glm_level12(self):
        pgs = [
            {"page_num": 1, "content": "## 第一章 绪论\n正文", "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "# 序言\n正文", "engine": "glm", "is_error": False},
            {"page_num": 3, "content": "### 第一节 小节\n正文", "engine": "glm", "is_error": False},
            {"page_num": 4, "content": "## 不参与\n正文", "engine": "pdf_text", "is_error": False},
            {"page_num": 5, "content": "## 错误页不算", "engine": "glm", "is_error": True},
        ]
        hs = extract_glm_headings(pgs)
        titles = [h["title"] for h in hs]
        self.assertEqual(titles, ["第一章 绪论", "序言"])
        self.assertEqual(hs[0]["page_num"], 1)


if __name__ == "__main__":
    unittest.main()
