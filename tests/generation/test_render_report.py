"""T6 单测：MD TOC / report schema / quality 字段 / clean 幂等 / pipeline 兜底与缓存。"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from core.generation.pipeline import GenerateOptions, generate
from core.generation.render import pack_epub, render_markdown, render_txt
from core.text_utils import clean_publish_markdown, strip_markdown


def book_pages():
    """db 风格页记录：目录页 + 三章（GLM 引擎）。"""
    return [
        {"page_num": 1, "ocr_status": "done", "ocr_engine": "pdf_text",
         "ocr_md_text": "目录\n第一章 绪论 ...... 1\n第二章 方法 ...... 20\n第三章 结论 ...... 40",
         "ocr_text": "", "error_msg": None, "ocr_words_json": None},
        {"page_num": 2, "ocr_status": "done", "ocr_engine": "glm",
         "ocr_md_text": "第一章 绪论\n绪论正文第一段。", "ocr_text": "",
         "error_msg": None, "ocr_words_json": None},
        {"page_num": 3, "ocr_status": "done", "ocr_engine": "glm",
         "ocr_md_text": "第二章 方法\n方法正文内容。", "ocr_text": "",
         "error_msg": None, "ocr_words_json": None},
        {"page_num": 4, "ocr_status": "done", "ocr_engine": "glm",
         "ocr_md_text": "第三章 结论\n结论正文内容。", "ocr_text": "",
         "error_msg": None, "ocr_words_json": None},
        {"page_num": 5, "ocr_status": "pending", "ocr_engine": None,
         "ocr_md_text": "", "ocr_text": "", "error_msg": "中断",
         "ocr_words_json": None},
    ]


def chapters_fixture():
    return [
        {"title": "第一章 绪论", "md": "绪论正文第一段。\n第二段。", "level": 2,
         "front_matter": False},
        {"title": "第二章 方法", "md": "方法正文。", "level": 2, "front_matter": False},
    ]


class FakeCascade:
    """假结构层：按序返回预设结果，计数调用。"""

    def __init__(self, results):
        self.results = list(results)
        self.calls = 0
        self.layers = [1]

    def chat_json(self, system, user, *, max_retries=1, retry_feedback=None,
                  prefer_layer=0):
        self.calls += 1
        return self.results.pop(0)

    def take_usage(self):
        return [{"layer": "fake", "model": "m", "attempt": 1, "ok": True,
                 "error_type": None}]


GOOD = {
    "book_title": "测试书", "toc_pages": [1], "front_matter_end_hint": 1,
    "back_matter_start_hint": None,
    "outline": [
        {"title": "第一章 绪论", "level": 2, "page_hint": 2},
        {"title": "第二章 方法", "level": 2, "page_hint": 3},
        {"title": "第三章 结论", "level": 2, "page_hint": 4},
    ],
}


class TestRenderMarkdown(unittest.TestCase):
    def test_chapters_to_md_with_toc(self):
        md = render_markdown(chapters_fixture(), "测试书")
        self.assertIn("## 书签", md)
        self.assertIn("## 第一章 绪论", md)
        self.assertIn("## 第二章 方法", md)
        self.assertIn("绪论正文第一段", md)

    def test_clean_idempotent(self):
        src = "## 标题\n正文段落。\n【接上页】内容\n第 3 页\n"
        once = clean_publish_markdown(src)
        twice = clean_publish_markdown(once)
        self.assertEqual(once, twice)


class TestStripMarkdown(unittest.TestCase):
    def test_heading_link_emphasis(self):
        src = ("## 第一章 绪论\n\n正文含 **加粗**、*斜体*、`代码` 与"
               "链接[正文](http://x)文字。\n")
        out = strip_markdown(src)
        self.assertEqual(out.splitlines()[0], "第一章 绪论")
        self.assertNotIn("##", out)
        self.assertNotIn("**", out)
        self.assertNotIn("http://x", out)
        self.assertNotIn("`", out)
        self.assertIn("加粗", out)
        self.assertIn("斜体", out)
        self.assertIn("链接正文文字", out.replace("\n", ""))

    def test_image_alt_kept_link_prefix_not_orphaned(self):
        out = strip_markdown("![封面图](img.png)\n正文。")
        self.assertIn("封面图", out)
        self.assertNotIn("![", out)
        self.assertNotIn("img.png", out)

    def test_blockquote_unwrapped_and_rule_removed(self):
        out = strip_markdown("> ⚠️ 识别失败（页 5）：中断\n\n正文\n\n---\n\n结尾")
        self.assertIn("⚠️ 识别失败（页 5）：中断", out)
        self.assertIn("正文", out)
        self.assertIn("结尾", out)
        self.assertNotIn(">", out)
        self.assertNotIn("---", out)

    def test_code_fence_removed_content_kept(self):
        out = strip_markdown("```\n内容A\n```\n\n正文")
        self.assertIn("内容A", out)
        self.assertNotIn("```", out)

    def test_idempotent(self):
        src = "## 标题\n**粗** [链接](http://x) `c` > 引用\n"
        once = strip_markdown(src)
        self.assertEqual(once, strip_markdown(once))

    def test_empty(self):
        self.assertEqual(strip_markdown(""), "")
        self.assertEqual(strip_markdown("   \n  "), "")


class TestRenderTxt(unittest.TestCase):
    def test_txt_no_toc_no_md_syntax(self):
        txt = render_txt(chapters_fixture(), "测试书")
        self.assertNotIn("书签", txt)   # 不带文首书签 TOC
        self.assertNotIn("##", txt)     # 标题还原纯文本
        self.assertNotIn("<a ", txt)    # 无锚点
        self.assertIn("第一章 绪论", txt)
        self.assertIn("绪论正文第一段。", txt)
        self.assertIn("第二章 方法", txt)
        self.assertIn("方法正文。", txt)

    def test_txt_empty_book_uses_title(self):
        txt = render_txt([], "孤本")
        self.assertEqual(txt.strip(), "孤本")

    def test_txt_error_page_kept(self):
        ch = [{"title": "正文章", "md": "> ⚠️ 识别失败（页 7）：中断\n\n正文。",
               "level": 2, "front_matter": False}]
        txt = render_txt(ch, "测试书")
        self.assertIn("⚠️ 识别失败（页 7）", txt)


class TestPackEpub(unittest.TestCase):
    def test_pack_creates_valid_zip(self):
        with tempfile.TemporaryDirectory() as td:
            path, result = pack_epub(chapters_fixture(), "测试书", td)
            self.assertTrue(os.path.exists(path))
            self.assertIn("pass", result)
            import zipfile
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                self.assertIn("mimetype", names)
                self.assertIn("OEBPS/content.opf", names)
                self.assertIn("OEBPS/nav.xhtml", names)
                self.assertTrue(any(n.startswith("OEBPS/Text/chapter-") for n in names))
                self.assertEqual(z.read("mimetype"), b"application/epub+zip")

    def test_mathml_property_only_when_xhtml_has_math(self):
        """公式降级成 math-raw 时不得声明 properties="mathml"（epubcheck OPF-015）。

        回归：MinerU 把参考文献包成 `$reference_listtext...$`，latex2mathml 缺失
        时降级为纯文本，但 OPF 仍按 md 的 $ 声明 mathml → 整本判「需人工复核」。
        """
        import zipfile
        chapters = [{"title": "附录", "md": "参考文献 $reference_listtext30, 154-161$。",
                     "level": 2, "front_matter": False}]
        with tempfile.TemporaryDirectory() as td, \
                patch("core.epub_generator._math_to_mathml",
                      return_value='<span class="math-raw">x</span>'):
            path, _ = pack_epub(chapters, "公式降级测试", td)
            with zipfile.ZipFile(path) as z:
                opf = z.read("OEBPS/content.opf").decode("utf-8")
                chapter = z.read("OEBPS/Text/chapter-0.xhtml").decode("utf-8")
        self.assertIn("math-raw", chapter)
        self.assertNotIn('properties="mathml"', opf)

    def test_mathml_property_kept_when_math_rendered(self):
        import zipfile
        chapters = [{"title": "第一章", "md": "公式 $x^2$ 结束。",
                     "level": 2, "front_matter": False}]
        with tempfile.TemporaryDirectory() as td:
            path, _ = pack_epub(chapters, "公式正常测试", td)
            with zipfile.ZipFile(path) as z:
                opf = z.read("OEBPS/content.opf").decode("utf-8")
                chapter = z.read("OEBPS/Text/chapter-0.xhtml").decode("utf-8")
        self.assertIn("<math", chapter)
        self.assertIn('properties="mathml"', opf)


class TestPipeline(unittest.TestCase):
    def setUp(self):
        # 隔离真实结构层：.env 配了 STRUCT_LLM_* 后，不隔离的话单测会打真实 LLM
        #（结果不确定还烧 token）——K6 回归期间实测踩过
        from unittest.mock import patch
        self._lp = patch("core.generation.pipeline.load_struct_layers", return_value=[])
        self._lp.start()
        self.addCleanup(self._lp.stop)

    def _opts(self, td, **kw):
        base = {"file_path": "books/测试书.pdf", "cache_dir": os.path.join(td, "cache")}
        base.update(kw)
        return GenerateOptions(**base)

    def test_pipeline_degraded_no_layers(self):
        """无结构层：自动降级（GLM 标题/整本一章），仍出书。"""
        with tempfile.TemporaryDirectory() as td:
            opts = self._opts(td)
            events = []
            result = generate(td, "测试书", book_pages(), opts, events.append)
            self.assertIsNotNone(result["md"])
            self.assertIsNotNone(result["epub"])
            self.assertIsNotNone(result["txt"])
            self.assertIn("绪论正文第一段", result["txt"])
            self.assertNotIn("书签", result["txt"])
            r = result["report"]
            self.assertIn(r["structure_mode"], ("glm_headings", "single_chapter"))
            self.assertEqual(r["pipeline"], "v2")
            self.assertEqual(r["recognition"]["pending_pages"], 1)
            self.assertIn("review_reasons", r)
            done = [e for e in events if e.get("event") == "book_done"]
            self.assertEqual(len(done), 1)
            inc = [e for e in events if e.get("event") == "recognition_incomplete"]
            self.assertEqual(len(inc), 1)

    def test_pipeline_llm_mode_and_cache(self):
        """有结构层：llm 模式 + 缓存命中第二次零调用。"""
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            opts = self._opts(td)
            fake = FakeCascade([GOOD])
            with patch("core.generation.pipeline.load_struct_layers",
                       return_value=["L"]), \
                 patch("core.generation.pipeline.LLMCascade", return_value=fake):
                r1 = generate(td, "测试书", book_pages(), opts)
                self.assertEqual(r1["report"]["structure_mode"], "llm")
                self.assertFalse(r1["report"]["cache_hit"])
                self.assertEqual(fake.calls, 1)
                # 第二次：同配置 + 同内容 → 缓存命中，零 LLM 调用。
                # 必须在 patch 内：缓存 key 现含结构层指纹，出 patch 会用真实
                # model_cards.json 配置，签名变化即按设计失效。
                r2 = generate(td, "测试书", book_pages(), opts)
            self.assertTrue(r2["report"]["cache_hit"])
            self.assertEqual(fake.calls, 1)  # 没有新增调用
            # 章结构逐字节一致（缓存确定性 C2）
            self.assertEqual(r1["report"]["outline_final"], r2["report"]["outline_final"])

    def test_cache_invalidated_on_content_change(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            opts = self._opts(td)
            fake = FakeCascade([GOOD, GOOD])
            with patch("core.generation.pipeline.load_struct_layers",
                       return_value=["L"]), \
                 patch("core.generation.pipeline.LLMCascade", return_value=fake):
                generate(td, "测试书", book_pages(), opts)
                pages2 = list(book_pages())
                pages2[2]["ocr_md_text"] = "第二章 方法\n方法正文（重 OCR 后有改动）。"
                generate(td, "测试书", pages2, opts)
            self.assertEqual(fake.calls, 2)  # 内容变了 → 重新调用

    def test_structure_none_skips_llm(self):
        with tempfile.TemporaryDirectory() as td:
            opts = self._opts(td, structure="none")
            result = generate(td, "测试书", book_pages(), opts)
            # 跳 ④ → 降级切章（无 ## 标题的 fixture 落到整本一章）
            self.assertIn(result["report"]["structure_mode"],
                          ("glm_headings", "single_chapter"))
            self.assertFalse(result["report"]["cache_hit"])

    def test_report_schema(self):
        with tempfile.TemporaryDirectory() as td:
            opts = self._opts(td)
            result = generate(td, "测试书", book_pages(), opts)
            r = result["report"]
            for key in ("file", "generated_at", "pipeline", "structure_mode",
                        "quality", "stages", "llm_calls", "outline_final",
                        "chapters", "conservation", "recognition", "epubcheck"):
                self.assertIn(key, r)
            self.assertIn("overall", r["quality"])
            self.assertIn("gates", r["quality"])
            self.assertIn("conservation", r["quality"]["gates"])
            # 三绿口径：epubcheck 已从交付门移除（2026-12-10）
            self.assertNotIn("epubcheck", r["quality"]["gates"])
            # 章节不带整段 md（报告只记元信息）
            self.assertTrue(all("md" not in c for c in r["chapters"]))

    def test_save_report_file(self):
        with tempfile.TemporaryDirectory() as td:
            rp = os.path.join(td, "reports", "测试书.json")
            opts = self._opts(td, save_report_path=rp)
            generate(td, "测试书", book_pages(), opts)
            data = json.load(open(rp, encoding="utf-8"))
            self.assertEqual(data["pipeline"], "v2")


if __name__ == "__main__":
    unittest.main()
