"""书名归一回归：脏文件名 → 能印上封面/书库的书名。

锁住四件事：
1. 规则清洗只吃「下载站/格式/编号/副本序号」噪音，**不误伤**版本卷次（第9版/卷（2））；
2. LLM 顺带产出的书名可用（零额外调用），但坏标题、丢版本信息的标题一律不采信；
3. 归一后的书名进 EPUB dc:title / 封面，**输出文件名仍按源文件名**（归属稳定）；
4. LLM 书名随 outline 缓存持久化，重输出命中缓存时书名不丢。
"""

import os
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from core.generation.pipeline import GenerateOptions, generate
from core.generation.title import (
    clean_book_title,
    is_sane_title,
    resolve_book_title,
    strip_noise,
)


class CleanTitleTests(unittest.TestCase):
    CASES = [
        # 下载站尾巴
        ("生理学（第9版）人卫十四五 王庭槐(z-lib.org)",
         "生理学（第9版）人卫十四五 王庭槐"),
        ("Z-Library 霍布斯鲍姆四部曲", "霍布斯鲍姆四部曲"),
        ("www.xxx.com_围城_免费下载", "围城"),
        # 标题前部的格式/清晰度标签
        ("【高清扫描版】百年孤独 (1)", "百年孤独"),
        ("（高清版）", ""),                       # 全是噪音 → 空，由 resolve 兜底
        # ISBN + 下划线 + 格式词
        ("9787117312345_内科学_第9版_扫描版", "内科学 第9版"),
        ("xx书 docx 版本", "xx书 版本"),
        # 编号 / 书名号 / 空白
        ("0001-霍乱时期的爱情", "霍乱时期的爱情"),
        ("《活着》", "活着"),
        ("《活着》_余华_文字版", "活着 余华"),
        ("  冗余  空格  ", "冗余 空格"),
        # 反例：版本/卷次必须保留
        ("卷（2）_明史_勘误", "卷（2） 明史 勘误"),
        ("伤寒论 第2版 (2)", "伤寒论 第2版"),
        # 噪音词嵌在词里不算（有分隔符才算）
        ("电子书简史", "电子书简史"),
        ("电子书_三体", "三体"),
    ]

    def test_cases(self):
        for raw, want in self.CASES:
            with self.subTest(raw=raw):
                self.assertEqual(clean_book_title(raw), want)

    def test_strip_noise_keeps_edition_brackets(self):
        # 括号里的版本信息不是噪音；纯数字副本号才是
        self.assertIn("（第9版）", strip_noise("书（第9版）"))
        self.assertEqual(strip_noise("书（第9版） (3)"), "书（第9版）")


class SanityTests(unittest.TestCase):
    def test_rejects_placeholder_and_junk(self):
        for bad in ("", "x", "null", "未命名", "未知书名", "{book_title}", "123456"):
            with self.subTest(bad=bad):
                self.assertFalse(is_sane_title(bad))
        for ok in ("内科学", "内科学（第9版）", "The Little Prince", "伤寒论 第2版"):
            with self.subTest(ok=ok):
                self.assertTrue(is_sane_title(ok))


class ResolveTests(unittest.TestCase):
    def test_filename_cleaning_splits_author(self):
        info = resolve_book_title("生理学（第9版）_扫描版,王庭槐")
        self.assertEqual(info["title"], "生理学（第9版）")
        self.assertEqual(info["author"], "王庭槐")
        self.assertEqual(info["source"], "filename")

    def test_llm_title_preferred_when_cleaner_or_more_accurate(self):
        info = resolve_book_title("9787117312345_内科学_第9版_扫描版", "内科学（第9版）")
        self.assertEqual(info["title"], "内科学（第9版）")
        self.assertEqual(info["source"], "llm")

    def test_llm_title_not_allowed_to_drop_edition(self):
        """LLM 把「第9版」丢了 → 保留清洗后的文件名（信息更全）。"""
        info = resolve_book_title("内科学 第9版", "内科学")
        self.assertEqual(info["title"], "内科学 第9版")
        self.assertEqual(info["source"], "filename")

    def test_llm_author_carried_over(self):
        info = resolve_book_title("围城_免费下载", "围城,钱钟书")
        self.assertEqual(info["title"], "围城")
        self.assertEqual(info["author"], "钱钟书")
        self.assertEqual(info["source"], "llm")

    def test_junk_llm_title_ignored(self):
        for junk in ("null", "", "{}", "未命名", "12345"):
            with self.subTest(junk=junk):
                info = resolve_book_title("奇怪的下载文件名", junk)
                self.assertEqual(info["title"], "奇怪的下载文件名")
                self.assertEqual(info["source"], "filename")

    def test_never_empty(self):
        self.assertEqual(resolve_book_title("z-lib.org")["title"], "z-lib.org")


def _pages():
    return [{"page_num": 1, "ocr_status": "done",
             "ocr_md_text": "第一章 起\n\n正文内容。", "ocr_text": ""}]


class _FakeCascade:
    def __init__(self, results):
        self.results = list(results)
        self.calls = 0
        self.layers = ["L"]

    def chat_json(self, *a, **kw):
        self.calls += 1
        return self.results.pop(0)

    def take_usage(self):
        return [{"layer": "fake", "model": "m", "attempt": 1, "ok": True,
                 "error_type": None}]


GOOD = {
    "book_title": "内科学（第9版）", "toc_pages": [], "front_matter_end_hint": None,
    "back_matter_start_hint": None,
    "outline": [{"title": "第一章 起", "level": 2, "page_hint": 1}],
}


class PipelineTitleTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name
        self.addCleanup(self.td.cleanup)
        self._lp = patch("core.generation.pipeline.load_struct_layers", return_value=[])
        self._lp.start()
        self.addCleanup(self._lp.stop)

    def _opts(self, **kw):
        base = {"file_path": os.path.join(self.tmp, "books", "脏名.pdf"),
                "cache_dir": os.path.join(self.tmp, "cache")}
        base.update(kw)
        return GenerateOptions(**base)

    def _dc_title(self, epub_path):
        with zipfile.ZipFile(epub_path) as z:
            opf = z.read("OEBPS/content.opf").decode("utf-8")
        start = opf.index("<dc:title>") + len("<dc:title>")
        return opf[start:opf.index("</dc:title>", start)]

    def test_epub_metadata_uses_clean_title(self):
        name = "围城(z-lib.org)"
        result = generate(self.tmp, name, _pages(),
                          self._opts(structure="none"))
        self.assertEqual(result["report"]["book_title"]["title"], "围城")
        self.assertEqual(self._dc_title(result["epub"]), "围城")
        # 输出文件名仍按源文件名（归属稳定，不因改名被当新书）
        self.assertTrue(os.path.basename(result["epub"]).startswith(name))

    def test_cover_uses_clean_title(self):
        from core.generation.cover import generate_cover
        if generate_cover("探针", os.path.join(self.tmp, "probe")) is None:
            self.skipTest("本机无中文字体")
        result = generate(self.tmp, "围城(z-lib.org)", _pages(),
                          self._opts(structure="none"))
        self.assertEqual(result["report"]["cover"]["mode"], "generated")
        covers = os.path.join(self.tmp, "assets", "covers")
        # 封面缓存摘要含章数/字数（底行文字），复现期望路径要带同一组参数
        expected = generate_cover("围城", covers,
                                  chapters=len(result["report"]["chapters"]),
                                  words_wan=round(len(result["txt"]) / 10000) or None)
        self.assertEqual(os.path.normcase(result["report"]["cover"]["path"]),
                         os.path.normcase(expected))

    def test_llm_title_preferred_and_survives_cache(self):
        fake = _FakeCascade([GOOD])
        with patch("core.generation.pipeline.LLMCascade", return_value=fake):
            r1 = generate(self.tmp, "9787117312345_内科学_第9版_扫描版", _pages(),
                          self._opts())
        self.assertEqual(r1["report"]["book_title"]["source"], "llm")
        self.assertEqual(self._dc_title(r1["epub"]), "内科学（第9版）")
        self.assertEqual(fake.calls, 1)

        # 第二次命中 outline 缓存：零 LLM 调用，LLM 书名不丢
        r2 = generate(self.tmp, "9787117312345_内科学_第9版_扫描版", _pages(),
                      self._opts())
        self.assertTrue(r2["report"]["cache_hit"])
        self.assertEqual(fake.calls, 1)
        self.assertEqual(r2["report"]["book_title"]["source"], "llm")
        self.assertEqual(self._dc_title(r2["epub"]), "内科学（第9版）")

    def test_bad_llm_title_falls_back_to_filename(self):
        bad = {**GOOD, "book_title": "null"}
        fake = _FakeCascade([bad])
        with patch("core.generation.pipeline.LLMCascade", return_value=fake):
            r = generate(self.tmp, "伤寒论 第2版_扫描版", _pages(), self._opts())
        self.assertEqual(r["report"]["book_title"]["source"], "filename")
        self.assertEqual(self._dc_title(r["epub"]), "伤寒论 第2版")


if __name__ == "__main__":
    unittest.main()
