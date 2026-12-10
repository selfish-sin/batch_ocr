"""T5 单测：锚点切章（排除目录页）/ 两行拼接 / 未命中归前章 / 前言附录 / 守恒 / GLM标题兜底 / 整本一章 / 硬交付线。"""

import unittest

from core.generation.assemble import assemble_blocks, delivery_verdict


def book_a():
    """标准书：目录页 + 三章 + 参考文献（附录）。"""
    return [
        {"page_num": 1, "content": "目录\n第一章 绪论 ...... 1\n第二章 方法 ...... 20\n第三章 结论 ...... 40",
         "engine": "pdf_text", "is_error": False},
        {"page_num": 2, "content": "第一章 绪论\n绪论正文第一段。\n绪论正文第二段。",
         "engine": "glm", "is_error": False},
        {"page_num": 3, "content": "第二章 方法\n方法正文内容。", "engine": "glm", "is_error": False},
        {"page_num": 4, "content": "第三章 结论\n结论正文内容。", "engine": "glm", "is_error": False},
        {"page_num": 5, "content": "参考文献\n[1] 某书。\n[2] 某文。", "engine": "glm", "is_error": False},
    ]


def structure_llm(toc_pages=(1,), outline=None, back_hint=None):
    return {
        "outline": outline or [
            {"title": "第一章 绪论", "level": 2, "page_hint": 2},
            {"title": "第二章 方法", "level": 2, "page_hint": 3},
            {"title": "第三章 结论", "level": 2, "page_hint": 4},
        ],
        "mode": "llm", "toc_pages": list(toc_pages), "loose_toc_pages": list(toc_pages),
        "back_matter_start_hint": back_hint, "front_matter_end_hint": None,
    }


class TestAssemble(unittest.TestCase):
    def test_chapters_exclude_toc_page(self):
        r = assemble_blocks(book_a(), structure_llm())
        chapters = r["chapters"]
        titles = [c["title"] for c in chapters]
        # 目录页不出现；参考文献页 → 附录章
        self.assertEqual(titles, ["第一章 绪论", "第二章 方法", "第三章 结论", "附录"])
        self.assertNotIn("目录", chapters[0]["md"])
        self.assertIn("参考文献", chapters[3]["md"])
        self.assertEqual([c["start_page"] for c in chapters], [2, 3, 4, 5])

    def test_mixed_type_toc_pages_from_llm(self):
        """LLM 把目录页码返回成字符串时不能崩：与质检门同口径，只认 int。"""
        st = structure_llm(toc_pages=("1",))
        st["loose_toc_pages"] = [1]
        r = assemble_blocks(book_a(), st)
        self.assertEqual(
            [c["title"] for c in r["chapters"]],
            ["第一章 绪论", "第二章 方法", "第三章 结论", "附录"])

    def test_outline_final(self):
        r = assemble_blocks(book_a(), structure_llm())
        self.assertEqual([e["anchor_page"] for e in r["outline_final"]], [2, 3, 4])
        self.assertEqual(r["mode"], "llm")

    def test_two_line_split_title(self):
        """「第一章」+「绪论」拆两行 → 拼接匹配，整行入章。"""
        pages = [
            {"page_num": 1, "content": "第一章\n绪论\n绪论正文。",
             "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "第二章 方法\n方法正文。",
             "engine": "glm", "is_error": False},
        ]
        r = assemble_blocks(pages, structure_llm(toc_pages=(), outline=[
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
            {"title": "第二章 方法", "level": 2, "page_hint": None},
        ]))
        self.assertEqual([c["title"] for c in r["chapters"]], ["第一章 绪论", "第二章 方法"])
        self.assertIn("第一章\n绪论", r["chapters"][0]["md"])

    def test_unmatched_entry_folds_into_previous(self):
        """未命中条目不造占位章，内容归前章。"""
        outline = [
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
            {"title": "目录里才有的章名", "level": 2, "page_hint": None},
            {"title": "第二章 方法", "level": 2, "page_hint": None},
        ]
        r = assemble_blocks(book_a(), structure_llm(outline=outline))
        # 未命中的「目录里才有的章名」不产生章节；第 4 页内容归入「第二章 方法」章
        self.assertEqual([c["title"] for c in r["chapters"]],
                         ["第一章 绪论", "第二章 方法", "附录"])

    def test_front_matter_chapter(self):
        """首锚点前有非目录内容 → 前言章。"""
        pages = [
            {"page_num": 1, "content": "封面\n出版社信息\n编者按。",
             "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "第一章 绪论\n正文。",
             "engine": "glm", "is_error": False},
        ]
        r = assemble_blocks(pages, structure_llm(toc_pages=()))
        self.assertEqual(r["chapters"][0]["title"], "前言")
        self.assertTrue(r["chapters"][0]["front_matter"])
        self.assertIn("封面", r["chapters"][0]["md"])

    def test_front_matter_merges_into_preamble_chapter(self):
        """首锚点本身就是「序/前言」→ 前置内容并入该章，不重复造「前言」章。"""
        pages = [
            {"page_num": 1, "content": "封面信息。", "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "序\n这是序的内容。", "engine": "glm", "is_error": False},
            {"page_num": 3, "content": "第一章 绪论\n正文。", "engine": "glm", "is_error": False},
        ]
        r = assemble_blocks(pages, structure_llm(toc_pages=(), outline=[
            {"title": "序", "level": 2, "page_hint": None},
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
        ]))
        titles = [c["title"] for c in r["chapters"]]
        self.assertNotIn("前言", titles)
        self.assertEqual(titles, ["序", "第一章 绪论"])
        self.assertIn("封面信息", r["chapters"][0]["md"])
        self.assertIn("这是序的内容", r["chapters"][0]["md"])

    def test_back_matter_hint(self):
        """LLM 显式 hint 优先切附录。"""
        r = assemble_blocks(book_a(), structure_llm(back_hint=5))
        self.assertEqual(r["chapters"][-1]["title"], "附录")
        self.assertEqual(r["chapters"][-1]["start_page"], 5)

    def test_front_position_hint_ignored(self):
        """回归（K3 温病学）：hint 在书前部（目录区）→ 忽略，不许全书并成附录。

        book_a 共 5 页，hint=1 占 20% < 60% 线 → hint 无效，按正常章切。
        """
        r = assemble_blocks(book_a(), structure_llm(back_hint=1))
        titles = [c["title"] for c in r["chapters"]]
        self.assertIn("第一章 绪论", titles)
        self.assertNotEqual(titles, ["附录"])
        # 附录仍由内容检测切出（参考文献页）
        self.assertEqual(titles[-1], "附录")

    def test_glm_heading_fallback(self):
        """无 outline → GLM 页 level≤2 标题切章。"""
        pages = [
            {"page_num": 1, "content": "## 第一章 绪论\n正文。",
             "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "### 第一节 小节\n小节内容。",
             "engine": "glm", "is_error": False},
            {"page_num": 3, "content": "## 第二章 方法\n方法正文。",
             "engine": "glm", "is_error": False},
        ]
        r = assemble_blocks(pages, {"outline": [], "mode": "glm_headings",
                                    "toc_pages": [], "loose_toc_pages": [],
                                    "back_matter_start_hint": None,
                                    "front_matter_end_hint": None})
        # level≤2 才切章；level 3 留在章内
        self.assertEqual([c["title"] for c in r["chapters"]], ["第一章 绪论", "第二章 方法"])
        self.assertIn("第一节 小节", r["chapters"][0]["md"])

    def test_single_chapter_when_no_structure(self):
        pages = [{"page_num": 1, "content": "正文第一页。", "engine": "glm", "is_error": False},
                 {"page_num": 2, "content": "正文第二页。", "engine": "glm", "is_error": False}]
        r = assemble_blocks(pages, {"outline": [], "mode": "no_chapters",
                                    "toc_pages": [], "loose_toc_pages": [],
                                    "back_matter_start_hint": None,
                                    "front_matter_end_hint": None})
        self.assertEqual(len(r["chapters"]), 1)
        self.assertEqual(r["chapters"][0]["title"], "")
        self.assertIn("正文第一页", r["chapters"][0]["md"])
        self.assertIn("正文第二页", r["chapters"][0]["md"])

    def test_conservation_excludes_toc(self):
        """守恒分母排除目录页（C1）；错误页/图表占位页也不进分母。"""
        pages = book_a()
        pages.append({"page_num": 6, "content": "[图]", "engine": "glm", "is_error": False})
        pages.append({"page_num": 7, "content": "识别失败页", "engine": "glm", "is_error": True})
        r = assemble_blocks(pages, structure_llm())
        c = r["conservation"]
        self.assertEqual(c["excluded"]["toc_pages"], 1)
        self.assertEqual(c["excluded"]["chart"], 1)
        self.assertEqual(c["excluded"]["error"], 1)
        self.assertGreaterEqual(c["ratio"], 0.95)
        self.assertTrue(c["ok"])

    def test_conservation_catches_content_loss(self):
        """分子明显少于分母（内容被吞）→ 守恒不达标。"""
        r = assemble_blocks(book_a(), structure_llm())
        r["conservation"]["numerator"] = int(r["conservation"]["denominator"] * 0.5)
        r["conservation"]["ratio"] = 0.5
        r["conservation"]["ok"] = False
        self.assertEqual(delivery_verdict(r), "review")

    def test_level3_entries_do_not_create_chapters(self):
        """节级（level 3）条目留在章内，不切碎片章。"""
        outline = [
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
            {"title": "第一节 卫气营血", "level": 3, "page_hint": None},
            {"title": "第二节 三焦辨证", "level": 3, "page_hint": None},
            {"title": "第二章 方法", "level": 2, "page_hint": None},
        ]
        pages = book_a()
        r = assemble_blocks(pages, structure_llm(outline=outline))
        titles = [c["title"] for c in r["chapters"]]
        self.assertNotIn("第一节 卫气营血", titles)
        self.assertNotIn("第二节 三焦辨证", titles)
        self.assertIn("第一章 绪论", titles)
        self.assertIn("第二章 方法", titles)

    def test_mid_page_anchor_preserves_preceding_content(self):
        """回归（K3 温病守恒 67% 根因）：下一章锚点在页中间时，
        该页锚点前的内容必须归入前一章，不能静默丢弃。"""
        pages = [
            {"page_num": 1, "content": "第一章 绪论\n前章内容开头。",
             "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "前章内容结尾。\n第二章 方法\n后章内容。",
             "engine": "glm", "is_error": False},
            {"page_num": 3, "content": "后章内容继续。", "engine": "glm", "is_error": False},
        ]
        r = assemble_blocks(pages, structure_llm(toc_pages=(), outline=[
            {"title": "第一章 绪论", "level": 2, "page_hint": None},
            {"title": "第二章 方法", "level": 2, "page_hint": None},
        ]))
        self.assertIn("前章内容结尾", r["chapters"][0]["md"])
        self.assertIn("后章内容", r["chapters"][1]["md"])
        self.assertGreaterEqual(r["conservation"]["ratio"], 0.99)

    def test_error_page_renders_warning_block(self):
        pages = [
            {"page_num": 1, "content": "第一章 绪论\n正文。", "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "OCR 超时", "engine": None, "is_error": True},
        ]
        r = assemble_blocks(pages, structure_llm(toc_pages=()))
        self.assertIn("⚠️ 识别失败（页 2）", r["chapters"][0]["md"])


class AppendixOverlapRegressionTests(unittest.TestCase):
    """末章未在附录起点收口 → 同一批页进两章（2026-11-10 实测定根因）。

    针灸治疗学：404 个重复 6 行块、守恒 1.4424，而旧交付线只查守恒
    下限，这种「附录内容原样出现两次」的书照样判 pass。book_a 的末章是
    「第三章 结论」（锚在页 4），附录起点是页 5（参考文献）。
    """

    def test_last_chapter_stops_at_appendix(self):
        r = assemble_blocks(book_a(), structure_llm(back_hint=5))
        chapters = r["chapters"]
        self.assertEqual([c["title"] for c in chapters],
                         ["第一章 绪论", "第二章 方法", "第三章 结论", "附录"])
        # 末章到附录起点收口：参考文献内容只归附录章，不被末章整段包走
        self.assertNotIn("参考文献", chapters[2]["md"])
        self.assertNotIn("[1] 某书", chapters[2]["md"])
        self.assertIn("参考文献", chapters[3]["md"])

    def test_appendix_content_appears_exactly_once(self):
        r = assemble_blocks(book_a(), structure_llm(back_hint=5))
        whole = "\n".join(c["md"] for c in r["chapters"])
        self.assertEqual(whole.count("[1] 某书"), 1)
        self.assertEqual(whole.count("参考文献"), 1)

    def test_conservation_ratio_drops_to_normal(self):
        """修复前 ratio 1.4424（附录双算）；修复后回到 ~1.0。"""
        r = assemble_blocks(book_a(), structure_llm(back_hint=5))
        self.assertLessEqual(r["conservation"]["ratio"], 1.10)
        self.assertTrue(r["conservation"]["ok"])

    def test_no_appendix_hint_last_chapter_to_end(self):
        """无附录起点时行为不变：末章一路到书尾。"""
        r = assemble_blocks(book_a(), structure_llm(back_hint=None))
        titles = [c["title"] for c in r["chapters"]]
        # 页 5 是「参考文献」开头，内容检测仍会认出附录（_is_back_matter）
        self.assertIn("第三章 结论", titles)
        self.assertTrue(r["conservation"]["ok"])


class ConservationUpperBoundTests(unittest.TestCase):
    """守恒上限门：重叠切章/内容重复会让分子翻倍，只查下限放它过线。"""

    def test_page_markers_not_counted_in_conservation(self):
        """页锚点只作坐标：带不带 `<!-- page:N -->` 的守恒字符数必须相同。"""
        from core.generation.assemble import _content_chars

        body = "正文第一段。\n\n正文第二段。"
        self.assertEqual(_content_chars(body),
                         _content_chars(f"<!-- page:7 -->\n\n{body}"))

    def test_over_max_flagged_not_ok(self):
        from core.generation.assemble import _conservation
        pages = [{"page_num": 1, "content": "正文字符" * 100,
                  "engine": "glm", "is_error": False}]
        chapters = [{"title": "第一章", "md": "正文字符" * 130, "chars": 520}]
        c = _conservation(pages, chapters, set())
        self.assertGreater(c["ratio"], 1.10)
        self.assertTrue(c["over"])
        self.assertFalse(c["ok"])

    def test_slight_above_one_still_ok(self):
        """章标题行/前置合并让 ratio 天然略高于 1，不能误伤。"""
        from core.generation.assemble import _conservation
        pages = [{"page_num": 1, "content": "正文字符" * 100,
                  "engine": "glm", "is_error": False}]
        # denominator=400；conserved_chars=405 → ratio 1.0125
        chapters = [{"title": "第一章", "md": "正文字符" * 101,
                     "chars": 405, "conserved_chars": 405}]
        c = _conservation(pages, chapters, set())
        self.assertFalse(c["over"])
        self.assertTrue(c["ok"])

class TestDeliveryVerdict(unittest.TestCase):
    def _report(self, **kw):
        base = {"structure_mode": "llm",
                "epubcheck": {"pass": True, "message": ""},
                "conservation": {"ok": True, "ratio": 0.97},
                "quality": {}}
        base.update(kw)
        return base

    def test_all_green_pass(self):
        self.assertEqual(delivery_verdict(self._report()), "pass")

    def test_single_chapter_review(self):
        """single_chapter 是 LLM 全败兜底 → review。"""
        self.assertEqual(delivery_verdict(self._report(structure_mode="single_chapter")),
                         "review")

    def test_epubcheck_no_longer_gates(self):
        """2026-12-10 起 EPUB 生成下线：epubcheck 失败不再判 review（四绿 → 三绿）。"""
        r = self._report(epubcheck={"pass": False, "message": "x"})
        self.assertEqual(delivery_verdict(r), "pass")
        self.assertNotIn("epubcheck", r["quality"]["gates"])

    def test_conservation_fail_review(self):
        self.assertEqual(delivery_verdict(
            self._report(conservation={"ok": False, "ratio": 0.90})), "review")

    def test_over_conservation_review(self):
        """守恒超上限（切章重叠/内容重复）同样不成品——旧口径只查下限，
        1.44 的重复书照样 pass（针灸治疗学实测）。"""
        r = self._report(conservation={"ok": False, "ratio": 1.44, "over": True})
        self.assertEqual(delivery_verdict(r), "review")
        self.assertFalse(r["quality"]["gates"]["conservation"])

    def test_glm_headings_pass(self):
        """glm_headings 降级但有标题 → 结构有依据，算 pass（其余绿时）。"""
        self.assertEqual(delivery_verdict(self._report(structure_mode="glm_headings")),
                         "pass")

    def test_no_chapters_pass(self):
        self.assertEqual(delivery_verdict(self._report(structure_mode="no_chapters")),
                         "pass")

    def test_no_chapters_large_review(self):
        """大书判空（no_chapters_large）结构可疑：整本塌成一章不能算绿。

        小册子判空仍是 pass——只有 >=30 页还判无章节才要求人工看目录
        （2026-12-04 审查：旧行为下这本书判 pass 且永久缓存）。
        """
        self.assertEqual(delivery_verdict(self._report(
            structure_mode="no_chapters", degradation="no_chapters_large")),
            "review")

    def test_recognition_pending_review(self):
        """识别有 pending 页 → 不成品，标 review（假成品防线④）。"""
        r = self._report(recognition={"pending_pages": 2, "error_pages": 0})
        self.assertEqual(delivery_verdict(r), "review")
        self.assertFalse(r["quality"]["gates"]["recognition"])

    def test_recognition_error_review(self):
        """识别有 error 页（正文以⚠块呈现）→ 不成品。"""
        r = self._report(recognition={"pending_pages": 0, "error_pages": 1})
        self.assertEqual(delivery_verdict(r), "review")
        self.assertFalse(r["quality"]["gates"]["recognition"])

    def test_recognition_complete_pass(self):
        """识别完整（pending=0 且 error=0）+ 其余三绿 → pass。"""
        self.assertEqual(
            delivery_verdict(self._report(recognition={"pending_pages": 0,
                                                       "error_pages": 0})),
            "pass")

    def test_recognition_key_absent_treated_complete(self):
        """裸报告无 recognition 键 → 当 0 处理不误伤（其余三绿仍 pass）。"""
        r = self._report()
        r.pop("recognition", None)
        self.assertEqual(delivery_verdict(r), "pass")
        self.assertTrue(r["quality"]["gates"]["recognition"])


if __name__ == "__main__":
    unittest.main()


class EmptyPageBlocksGuardTests(unittest.TestCase):
    """防线②（09-04 半截 PDF 事故）：0 页空列表进组装曾裸抛
    「list index out of range」，必须换成带语义的 ValueError。"""

    def test_assemble_blocks_empty_raises_valueerror(self):
        with self.assertRaises(ValueError):
            assemble_blocks([], {"mode": "single_chapter"})

    def test_slice_md_empty_raises_valueerror(self):
        from core.generation.assemble import _slice_md
        with self.assertRaises(ValueError):
            _slice_md([], 0, 0, 0, 0, set())

    def test_slice_md_start_out_of_range_raises_valueerror(self):
        from core.generation.assemble import _slice_md
        with self.assertRaises(ValueError):
            _slice_md(book_a(), 99, 0, 99, 0, set())


class SectionPromotionTests(unittest.TestCase):
    """小节规则提升：章内独立短行 -> ###，供 nav 二级目录。"""

    def _pages(self, extra_lines):
        def pad(line):
            return line * 2 if len(line) > 30 else line
        lines = [
            "开场正文第一段，需要足够长才能作为上下文，重复填充以保证超过五十个字符。" * 2,
            *[pad(x) for x in extra_lines],
            "结尾正文段，需要足够长才能作为上下文，重复填充以保证超过五十个字符。" * 2,
        ]
        return [{"page_num": 1, "content": "第一章 甲\n" + "\n".join(lines),
                 "engine": "glm", "is_error": False}]

    def _structure(self):
        return {"outline": [{"title": "第一章 甲", "level": 2, "page_hint": 1}],
                "mode": "llm", "toc_pages": [], "loose_toc_pages": [],
                "back_matter_start_hint": None, "front_matter_end_hint": None}

    def test_two_section_titles_promoted(self):
        pages = self._pages([
            "## 自创生系统",
            "小节正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
            "## 模因，无处不在的模因",
            "又一段正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
        ])
        r = assemble_blocks(pages, self._structure(), sections_enabled=True)
        md = r["chapters"][0]["md"]
        self.assertIn("### 自创生系统", md)
        self.assertIn("### 模因，无处不在的模因", md)

    def test_single_candidate_not_promoted(self):
        pages = self._pages([
            "“只出现一次”",
            "小节正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
        ])
        r = assemble_blocks(pages, self._structure(), sections_enabled=True)
        self.assertNotIn("###", r["chapters"][0]["md"])

    def test_switch_off_keeps_text(self):
        pages = self._pages([
            "## 自创生系统",
            "小节正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
            "## 模因，无处不在的模因",
            "又一段正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
        ])
        r = assemble_blocks(pages, self._structure(), sections_enabled=False)
        self.assertNotIn("###", r["chapters"][0]["md"])

    def test_single_marked_section_promoted(self):
        """标记可靠：章内只有一个 ## 小节也要提升（不再要求 ≥2 条）。"""
        pages = self._pages([
            "## 共产国际与殖民地世界",
            "正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
        ])
        r = assemble_blocks(pages, self._structure(), sections_enabled=True)
        self.assertIn("### 共产国际与殖民地世界", r["chapters"][0]["md"])

    def test_chapter_level_marker_not_promoted(self):
        """章级 ## 标记由切章消费，不当章内小节。"""
        pages = self._pages([
            "## 第三十四章",
            "正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
            "## 共产国际与殖民地世界",
            "又一段正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
        ])
        r = assemble_blocks(pages, self._structure(), sections_enabled=True)
        md = r["chapters"][0]["md"]
        self.assertNotIn("### 第三十四章", md)
        self.assertIn("### 共产国际与殖民地世界", md)

    def test_body_sentence_with_punctuation_not_promoted(self):
        pages = self._pages([
            "这是一句普通正文，虽然很短。",
            "小节正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
            "还有一句普通正文，也很短。",
            "又一段正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。",
        ])
        r = assemble_blocks(pages, self._structure(), sections_enabled=True)
        self.assertNotIn("###", r["chapters"][0]["md"])


class ShellChapterReportTests(unittest.TestCase):
    """空壳章护栏：只报告不阻断，供交付报告可见。"""

    def test_shell_chapter_reported_when_huge_chapter_exists(self):
        huge = "正文内容。" * 6000  # 30000 字
        pages = [
            {"page_num": 1, "content": "第一章 小\n短。", "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "第二章 大\n" + huge, "engine": "glm", "is_error": False},
        ]
        st = {"outline": [
            {"title": "第一章 小", "level": 2, "page_hint": 1},
            {"title": "第二章 大", "level": 2, "page_hint": 2},
        ], "mode": "llm", "toc_pages": [], "loose_toc_pages": [],
            "back_matter_start_hint": None, "front_matter_end_hint": None}
        r = assemble_blocks(pages, st, sections_enabled=False)
        self.assertEqual(len(r["shell_chapters"]), 1)
        self.assertEqual(r["shell_chapters"][0]["title"], "第一章 小")

    def test_no_shell_report_without_huge_chapter(self):
        pages = [
            {"page_num": 1, "content": "第一章 小\n短。", "engine": "glm", "is_error": False},
            {"page_num": 2, "content": "第二章 中\n" + "正文内容。" * 100,
             "engine": "glm", "is_error": False},
        ]
        st = {"outline": [
            {"title": "第一章 小", "level": 2, "page_hint": 1},
            {"title": "第二章 中", "level": 2, "page_hint": 2},
        ], "mode": "llm", "toc_pages": [], "loose_toc_pages": [],
            "back_matter_start_hint": None, "front_matter_end_hint": None}
        r = assemble_blocks(pages, st, sections_enabled=False)
        self.assertEqual(r["shell_chapters"], [])


class SectionHeaderExclusionTests(unittest.TestCase):
    """页眉/页码行不得被提升为小节（2026-12-08《胡塞尔》重出回归）。"""

    def _pages(self, extra_lines):
        lines = ["开场正文段，需要足够长才能作为上下文，重复填充以保证超过五十个字符。" * 2,
                 *extra_lines,
                 "结尾正文段，需要足够长才能作为上下文，重复填充以保证超过五十个字符。" * 2]
        return [{"page_num": 1, "content": "第一章 甲\n" + "\n".join(lines),
                 "engine": "glm", "is_error": False}]

    def test_header_lines_not_promoted(self):
        pages = self._pages([
            "2 / 现象学和科学基础",
            "小节正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。" * 2,
            "第一章 不同的实在区域 / 3",
            "又一段正文，需要足够长才能作为上下文，重复填充以保证超过五十个字符。" * 2,
        ])
        st = {"outline": [{"title": "第一章 甲", "level": 2, "page_hint": 1}],
              "mode": "llm", "toc_pages": [], "loose_toc_pages": [],
              "back_matter_start_hint": None, "front_matter_end_hint": None}
        md = assemble_blocks(pages, st, sections_enabled=True)["chapters"][0]["md"]
        assert "### 2 /" not in md
        assert "### 第一章" not in md


class TocPagesTypeSafetyTests(unittest.TestCase):
    """LLM 把 toc_pages 返回成 dict 时不得崩（2026-12-08 批量重出实测）。"""

    def test_dict_toc_pages_ignored(self):
        st = structure_llm()
        st["toc_pages"] = [1, {"page": 2}, "3"]
        st["loose_toc_pages"] = [{"x": 1}, None]
        r = assemble_blocks(book_a(), st)
        self.assertTrue(r["chapters"])
