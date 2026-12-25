"""build_epub.py（MD → EPUB3，Pandoc 路线）的离线回归。

锁定：
- 预处理纯函数：去生成目录、锚点→标题属性、页码锚点去重→pagebreak、元数据映射、旧体例拒绝；
- page-list 后处理：nav.xhtml 注入 + 幂等 + mimetype 仍是首条且 ZIP_STORED；
- 集成：本机有 Pandoc 时用最小 MD 真跑一遍，查 nav/page-list/table/math/OPF 非空元数据。
"""
from __future__ import annotations

import base64
import html
import importlib.util
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "build_epub", ROOT / "scripts" / "build_epub.py")
be = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = be
assert _spec.loader is not None
_spec.loader.exec_module(be)


SAMPLE_MD = """---
title: "测试书"
author: "某作者"
contributor: ""
publisher: ""
year: "2021"
isbn: ""
language: "zh-CN"
pages: 3
chapters: 2
generator: "batch_ocr"
rules_version: 9
---

## 目录

<!-- toc:begin -->
1. [第一篇 总论](#ch-001)
    1. [第一章 绪论](#ch-001-001)
2. [第二章 其他](#ch-002)
<!-- toc:end -->

---

<a id="ch-001"></a>

# 第一篇 总论

<!-- page:1 -->

<a id="ch-001-001"></a>

## 第一章 绪论

<!-- page:2 -->

正文，含 **粗体** 与 $E=mc^2$。

| 列A | 列B |
| --- | --- |
| 1 | 2 |

<!-- page:2 -->

<a id="ch-002"></a>

## 第二章 其他

<!-- page:3 -->

> 引用文字
"""


def _has_pandoc() -> bool:
    try:
        be.find_pandoc()
        return True
    except be.EpubBuildError:
        return False


class TestPrepareMarkdown(unittest.TestCase):
    def test_toc_stripped_and_anchors_become_heading_attrs(self):
        p = be.prepare_markdown(SAMPLE_MD)
        md = p.markdown
        self.assertNotIn("## 目录", md)
        self.assertNotIn("toc:begin", md)
        self.assertTrue(md.lstrip().startswith("# 第一篇 总论 {#ch-001}"))
        self.assertIn("## 第一章 绪论 {#ch-001-001}", md)
        self.assertIn("# 第二章 其他 {#ch-002}", md)  # TOC depth 0 → 一级标题
        # 目录分隔用的 --- 与注释类锚点不再出现
        self.assertNotIn("<a id=", md)
        self.assertNotIn("<!--", md)

    def test_metadata_maps_and_omits_empty(self):
        p = be.prepare_markdown(SAMPLE_MD)
        self.assertEqual(
            p.metadata,
            {
                "title": "测试书",
                "author": "某作者",
                "date": "2021",
                "lang": "zh-CN",
                "toc-title": "目录",
            },
        )
        self.assertNotIn("publisher", p.metadata)
        self.assertNotIn("identifier", p.metadata)
        self.assertNotIn("contributor", p.metadata)

    def test_non_zh_language_omits_chinese_toc_title(self):
        text = SAMPLE_MD.replace('language: "zh-CN"', 'language: "en"')
        p = be.prepare_markdown(text)
        self.assertEqual(p.metadata["lang"], "en")
        self.assertNotIn("toc-title", p.metadata)

    def test_isbn_maps_to_identifier(self):
        text = SAMPLE_MD.replace('isbn: ""', 'isbn: "9787513267892"')
        p = be.prepare_markdown(text)
        self.assertEqual(p.metadata["identifier"], "9787513267892")

    def test_page_marks_dedupe_and_pagebreak(self):
        p = be.prepare_markdown(SAMPLE_MD)
        self.assertEqual(p.pages, [1, 2, 3])
        md = p.markdown
        self.assertEqual(md.count('id="page-2"'), 1)  # 同页第二次只删不加
        self.assertIn('<div class="pagebreak" id="page-2" epub:type="pagebreak"', md)
        self.assertNotIn("page:2", md)

    def test_heading_levels_follow_toc_depth(self):
        # 前言渲染成 ## 却排在 # 篇之前；按 MD 目录深度(depth0)应提到 #，
        # 否则 Pandoc 会把书名当隐式 H1 插进正文与目录
        text = (
            '---\ngenerator: "batch_ocr"\n---\n\n## 目录\n\n<!-- toc:begin -->\n'
            "1. [前言](#ch-000)\n2. [第一篇](#ch-001)\n    1. [第一章](#ch-002)\n"
            "<!-- toc:end -->\n\n---\n\n"
            '<a id="ch-000"></a>\n\n## 前言\n\n正文\n\n'
            '<a id="ch-001"></a>\n\n# 第一篇\n\n正文\n\n'
            '<a id="ch-002"></a>\n\n## 第一章\n\n正文\n'
        )
        md = be.prepare_markdown(text).markdown
        self.assertIn("# 前言 {#ch-000}", md)
        self.assertIn("# 第一篇 {#ch-001}", md)
        self.assertIn("## 第一章 {#ch-002}", md)

    def test_heading_after_text_without_blank_line(self):
        text = ('---\ngenerator: "batch_ocr"\n---\n\n## 目录\n\n<!-- toc:begin -->\n'
                "1. [第一章](#ch-000)\n<!-- toc:end -->\n\n---\n\n"
                '上一段文字\n<a id="ch-000"></a>\n\n## 第一章\n\n正文\n')
        md = be.prepare_markdown(text).markdown
        self.assertIn("上一段文字\n\n# 第一章 {#ch-000}", md)

    def test_non_anchor_atx_line_escaped(self):
        text = ('---\ngenerator: "batch_ocr"\n---\n\n'
                '<a id="ch-000"></a>\n\n## 正文标题\n\n'
                "# 字节地址值 := PEEK_BYTE(area := # 地址区)\n\n"
                "## 因此他把什么叫做精神，Geist?\n")
        md = be.prepare_markdown(text).markdown
        self.assertIn("# 正文标题 {#ch-000}", md)
        self.assertIn("\\# 字节地址值", md)
        self.assertIn("\\## 因此他把什么叫做精神", md)

    def test_code_fence_content_preserved(self):
        text = (
            '---\ngenerator: "batch_ocr"\n---\n\n'
            '<a id="ch-000"></a>\n\n## 代码示例\n\n'
            "```python\n"
            "# Python comment must not be escaped\n"
            "price = '$分离$'\n"
            "link = '[foo](bar)'\n"
            "html = '<table><tr><td>1</td></tr></table>'\n"
            "```\n\n"
            "## 正文里的伪标题\n"
        )
        md = be.prepare_markdown(text).markdown
        self.assertIn("# Python comment must not be escaped", md)
        self.assertNotIn("\\# Python comment", md)
        self.assertIn("price = '$分离$'", md)
        self.assertIn("link = '[foo](bar)'", md)
        self.assertIn("html = '<table><tr><td>1</td></tr></table>'", md)
        self.assertIn("\\## 正文里的伪标题", md)

    def test_normalize_math(self):
        tok = "$\\underset{\\cdot}$"
        self.assertEqual(be.normalize_math("神" + tok + "{化}"), "神化")
        self.assertEqual(be.normalize_math("A $ ^{①} $ B"), "A $^{①}$ B")
        self.assertEqual(be.normalize_math("$ \\frac{a}{b} $"), "$\\frac{a}{b}$")
        self.assertEqual(be.normalize_math("$\\mathrm{HCO}_3^$"), "$\\mathrm{HCO}_3$")
        self.assertEqual(be.normalize_math("$分离$"), "分离")
        self.assertEqual(be.normalize_math("$E=mc^2$"), "$E=mc^2$")
        self.assertEqual(be.normalize_math("$ PaCO_{2} $"), "$PaCO_{2}$")
        self.assertEqual(be.normalize_math("$ 100 $"), "$ 100 $")
        # 货币符号跨中文文本不误杀
        self.assertEqual(be.normalize_math("花了 $100 买了 $200 的书"), "花了 $100 买了 $200 的书")
        # 孤立 $\n$、行内 \tag、\textsuperscript 修复
        self.assertEqual(be.normalize_math("甲 $\\n$ 乙"), "甲  乙")
        self.assertEqual(
            be.normalize_math("$Q = \\Delta P \\times 1 / R\\tag{公式 1-1}$"),
            "$Q = \\Delta P \\times 1 / R$（公式 1-1）",
        )
        self.assertEqual(
            be.normalize_math("$sex\\textsuperscript{e}$"),
            "$sex^{\\text{e}}$",
        )
        # 行内 $$...$$ 降为行内 $...$，独占行块级公式保留
        self.assertEqual(
            be.normalize_math("温度可达 $$ 105^{\\circ}C $$，杀菌"),
            "温度可达 $105^{\\circ}C$，杀菌",
        )
        self.assertEqual(
            be.normalize_math("$$ E = mc^2 $$\n"),
            "$$ E = mc^2 $$\n",
        )
        # 同行残缺 $$ expr $ 修复
        self.assertEqual(
            be.normalize_math("克服掉 $$ \\kappa\\omega $ [共相]"),
            "克服掉 $\\kappa\\omega$ [共相]",
        )
        # OCR 路径/中文引号伪公式剥 $
        self.assertEqual(
            be.normalize_math("$“HKEY_LOCAL_MACHINE\\SYSTEM”$"),
            "“HKEY_LOCAL_MACHINE\\SYSTEM”",
        )
        self.assertEqual(be.normalize_math("$\\SIMATIC S7-1200\\CPU”$"), "\\SIMATIC S7-1200\\CPU”")
        self.assertEqual(be.normalize_math("$\\MODBUS$"), "\\MODBUS")
        self.assertEqual(be.normalize_math("$(-)\\n$"), "$(-)$")
        self.assertEqual(be.normalize_math("温度 $$ 39^  41^ $$ 度"), "温度 $39  41$ 度")

    def test_heading_superscript_footnote_converted_to_sup(self):
        text = (
            '---\ngenerator: "batch_ocr"\n---\n\n'
            '<a id="ch-001"></a>\n\n## 第一章 $^{①}$\n\n正文\n'
        )
        md = be.prepare_markdown(text).markdown
        self.assertIn("# 第一章 <sup>①</sup> {#ch-001}", md)

    def test_sanitize_images_strips_remote_and_missing_local(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            img_dir = base / "images"
            img_dir.mkdir()
            (img_dir / "ok.png").write_bytes(b"PNG")
            body = (
                "图1 ![](http://oss.example.com/expired.png?sig=1)\n"
                "图2 ![说明](https://oss.example.com/a.jpg)\n"
                "图3 ![](images/missing.png)\n"
                "图4 ![保留](images/ok.png)\n"
                "图5 ![](http://oss.example.com/a.jpg?\n\nExpires=123&Sig=abc)\n"
            )
            out = be.sanitize_images(body, base_dir=base)
            self.assertNotIn("expired.png", out)
            self.assertNotIn("a.jpg", out)
            self.assertNotIn("Expires=123", out)
            self.assertIn("图2 说明", out)
            self.assertNotIn("missing.png", out)
            self.assertIn("![保留](images/ok.png)", out)

    def test_duplicate_heading_paragraph_dropped(self):
        text = ('---\ngenerator: "batch_ocr"\n---\n\n'
                '<a id="ch-000"></a>\n\n## 1 萨特的光荣\n\n<!-- page:22 -->\n\n'
                "1 萨特的光荣\n\n正文开始。\n")
        md = be.prepare_markdown(text).markdown
        self.assertEqual(md.count("1 萨特的光荣"), 1)
        self.assertIn("正文开始。", md)
        self.assertIn('id="page-22"', md)

    def test_heading_with_existing_attr_is_kept(self):
        text = '---\ngenerator: "batch_ocr"\n---\n\n<a id="ch-001"></a>\n\n# 标题 {#custom}\n'
        p = be.prepare_markdown(text)
        self.assertIn("# 标题 {#custom}", p.markdown)
        self.assertNotIn("{#ch-001}", p.markdown)

    def test_legacy_markdown_rejected(self):
        legacy = "---\ntitle: 旧书\n---\n\n## 书签\n\n<a id=\"书签\"></a>\n\n## 第一章\n"
        with self.assertRaises(be.UnsupportedMarkdown):
            be.prepare_markdown(legacy)

    def test_missing_front_matter_rejected(self):
        with self.assertRaises(be.EpubBuildError):
            be.prepare_markdown("# 没有 front matter 的 MD\n")

    def test_pseudo_links_unwrapped(self):
        body = (
            "# 章 {#ch-001}\n\n"
            "见 [外链](https://example.com) 与 [回跳](#ch-001) 与 [坏锚点](#nope)。\n\n"
            "Sein und Zeit[《存在与时间》](1927)：某书；[……](因此,就其反对而言[……])。"
        )
        out = be.sanitize_links(body)
        self.assertIn("[外链](https://example.com)", out)
        self.assertIn("[回跳](#ch-001)", out)
        self.assertIn("《存在与时间》（1927）", out)
        self.assertNotIn("(1927)", out)
        self.assertIn("……（因此,就其反对而言[……]）", out)
        self.assertIn("坏锚点（#nope）", out)

    def test_raw_html_tables_sanitized(self):
        body = (
            "<table><tr><td>1.C</td><td>2.C</td></tr>"
            "<tr><td colspan=\"2\">(二) 题型</td></tr></table>\n\n"
            "<tr><td>6.E</td><td>7.C</td></tr>\n\n"
            "文字<br>换行"
        )
        out = be.sanitize_raw_html(body)
        self.assertNotIn("<tr", out)
        self.assertNotIn("<td", out)
        self.assertNotIn("<table", out)
        self.assertIn("| 1.C | 2.C |", out)
        self.assertIn("| 6.E | 7.C |", out)
        self.assertIn("<br />", out)


class TestPageListPostprocess(unittest.TestCase):
    def _make_epub(self, tmp: Path) -> Path:
        epub = tmp / "t.epub"
        with zipfile.ZipFile(epub, "w") as zf:
            zf.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                        compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", "<container/>", compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("EPUB/nav.xhtml",
                        '<html xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                        '<nav epub:type="toc"></nav></body></html>',
                        compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("EPUB/text/ch001.xhtml",
                        '<html><body><span id="page-1"></span><span id="page-2"></span></body></html>',
                        compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("EPUB/text/ch002.xhtml",
                        '<html><body><span id="page-3"></span></body></html>',
                        compress_type=zipfile.ZIP_DEFLATED)
        return epub

    def test_injects_page_list_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            epub = self._make_epub(Path(td))
            n = be.add_page_list(epub)
            self.assertEqual(n, 3)
            with zipfile.ZipFile(epub) as zf:
                infos = zf.infolist()
                self.assertEqual(infos[0].filename, "mimetype")
                self.assertEqual(infos[0].compress_type, zipfile.ZIP_STORED)
                nav = zf.read("EPUB/nav.xhtml").decode("utf-8")
            self.assertIn('epub:type="page-list"', nav)
            self.assertIn('href="text/ch001.xhtml#page-1"', nav)
            self.assertIn('href="text/ch002.xhtml#page-3"', nav)
            # 幂等：再调一次不重复插
            self.assertEqual(be.add_page_list(epub), 3)
            with zipfile.ZipFile(epub) as zf:
                nav2 = zf.read("EPUB/nav.xhtml").decode("utf-8")
            self.assertEqual(nav2.count('id="page-list"'), 1)

    def test_no_page_ids_returns_zero(self):
        with tempfile.TemporaryDirectory() as td:
            epub = Path(td) / "e.epub"
            with zipfile.ZipFile(epub, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("EPUB/nav.xhtml", "<html><body></body></html>")
            self.assertEqual(be.add_page_list(epub), 0)


    def test_page_list_follows_opf_spine_order(self):
        with tempfile.TemporaryDirectory() as td:
            epub = Path(td) / "spine.epub"
            opf = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                "<manifest>"
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                '<item id="c1" href="text/ch001.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="c2" href="text/ch002.xhtml" media-type="application/xhtml+xml"/>'
                "</manifest>"
                '<spine><itemref idref="c1"/><itemref idref="c2"/></spine>'
                "</package>"
            )
            with zipfile.ZipFile(epub, "w") as zf:
                zf.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                            compress_type=zipfile.ZIP_STORED)
                zf.writestr("EPUB/content.opf", opf)
                zf.writestr("EPUB/nav.xhtml", "<html><body></body></html>")
                # 故意把 ch002 写在 ch001 前面，验证仍按 spine 顺序生成
                zf.writestr("EPUB/text/ch002.xhtml", '<html><body><div id="page-2"></div></body></html>')
                zf.writestr("EPUB/text/ch001.xhtml", '<html><body><div id="page-1"></div></body></html>')
            self.assertEqual(be.add_page_list(epub), 2)
            with zipfile.ZipFile(epub) as zf:
                nav = zf.read("EPUB/nav.xhtml").decode("utf-8")
            self.assertLess(nav.index("ch001.xhtml#page-1"), nav.index("ch002.xhtml#page-2"))

    def test_run_epubcheck_missing_java_raises_build_error(self):
        with tempfile.TemporaryDirectory() as td:
            epub = Path(td) / "a.epub"
            epub.write_bytes(b"fake")
            with mock.patch.object(be.shutil, "which", return_value=None):
                with self.assertRaises(be.EpubBuildError):
                    be.run_epubcheck("fake.jar", epub)

    def test_titlepage_contributor_and_table_wrap_idempotent(self):
        data = {
            "EPUB/content.opf": (
                "<package><metadata><dc:contributor>朱刚</dc:contributor></metadata></package>"
            ).encode("utf-8"),
            "EPUB/text/title_page.xhtml": (
                '<html><body><section class="titlepage">'
                '<h1 class="title">论精神</h1>'
                '<p class="author">德里达</p>'
                "</section></body></html>"
            ).encode("utf-8"),
            "EPUB/text/ch001.xhtml": (
                b"<html><body><table><tr><td>1</td></tr></table></body></html>"
            ),
        }
        self.assertTrue(be._inject_titlepage_contributor(data))
        self.assertIn(
            '<p class="contributor">朱刚</p>'.encode("utf-8"),
            data["EPUB/text/title_page.xhtml"],
        )
        self.assertFalse(be._inject_titlepage_contributor(data))  # 幂等
        self.assertTrue(be._wrap_tables_responsive(data, "EPUB/nav.xhtml"))
        self.assertIn(b'<div class="table-wrap"><table>', data["EPUB/text/ch001.xhtml"])
        self.assertFalse(be._wrap_tables_responsive(data, "EPUB/nav.xhtml"))  # 幂等

    def test_nav_mathml_property_added(self):
        data = {
            "EPUB/nav.xhtml": b'<html><body><a><math><mi>x</mi></math></a></body></html>',
            "EPUB/content.opf": (
                b'<package><manifest><item id="nav" href="nav.xhtml" '
                b'media-type="application/xhtml+xml" properties="nav" /></manifest></package>'
            ),
        }
        self.assertTrue(be._ensure_nav_mathml(data))
        self.assertIn(b'properties="mathml nav"', data["EPUB/content.opf"])
        self.assertFalse(be._ensure_nav_mathml(data))  # 幂等


class TestResolveOutputs(unittest.TestCase):
    def test_single_md_to_epub_file(self):
        outs = be._resolve_outputs([Path("a.md")], "x/out.epub")
        self.assertEqual(outs, [Path("x/out.epub")])

    def test_multi_md_to_dir(self):
        outs = be._resolve_outputs([Path("a.md"), Path("b.md")], "x/out")
        self.assertEqual(outs, [Path("x/out/a.epub"), Path("x/out/b.epub")])

    def test_default_dir(self):
        outs = be._resolve_outputs([Path("a.md")], None)
        self.assertEqual(outs, [be.DEFAULT_OUT_DIR / "a.epub"])


@unittest.skipUnless(_has_pandoc(), "本机没有 Pandoc，跳过集成用例")
class TestBuildEpubIntegration(unittest.TestCase):
    def test_failed_build_keeps_existing_output(self):
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "sample.md"
            md.write_text(SAMPLE_MD, encoding="utf-8")
            out = Path(td) / "sample.epub"
            out.write_bytes(b"OLD-EPUB-MUST-SURVIVE")
            failed_proc = subprocess.CompletedProcess(["pandoc"], 1, "", "boom")
            with mock.patch.object(be.subprocess, "run", return_value=failed_proc):
                with self.assertRaises(be.EpubBuildError):
                    be.build_epub(md, out)
            self.assertEqual(out.read_bytes(), b"OLD-EPUB-MUST-SURVIVE")
            self.assertEqual(list(Path(td).glob(".epubbuild-*")), [])

    def test_epubcheck_failure_does_not_publish(self):
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "sample.md"
            md.write_text(SAMPLE_MD, encoding="utf-8")
            out = Path(td) / "sample.epub"
            out.write_bytes(b"OLD-EPUB-MUST-SURVIVE")
            bad = {"ok": False, "fatal": 0, "errors": 2, "warnings": 0,
                   "returncode": 1, "output": "ERROR(RSC-005): boom"}
            with mock.patch.object(be, "run_epubcheck", return_value=bad):
                with self.assertRaises(be.EpubBuildError):
                    be.build_epub(md, out, check_jar="fake.jar")
            self.assertEqual(out.read_bytes(), b"OLD-EPUB-MUST-SURVIVE")
            self.assertEqual(list(Path(td).glob(".epubbuild-*")), [])

    def test_build_sample_and_check_package(self):
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "sample.md"
            md.write_text(SAMPLE_MD, encoding="utf-8")
            out = Path(td) / "sample.epub"
            res = be.build_epub(md, out)
            self.assertTrue(out.is_file())
            self.assertEqual(res.page_list, 3)
            with zipfile.ZipFile(out) as zf:
                names = zf.namelist()
                self.assertIn("EPUB/nav.xhtml", names)
                self.assertIn("EPUB/content.opf", names)
                nav = zf.read("EPUB/nav.xhtml").decode("utf-8")
                opf = zf.read("EPUB/content.opf").decode("utf-8")
                texts = "".join(
                    zf.read(n).decode("utf-8") for n in names
                    if n.startswith("EPUB/text/") and n.endswith(".xhtml")
                )
            self.assertIn('id="page-list"', nav)
            self.assertIn('name="viewport"', nav)
            self.assertIn('name="viewport"', texts)
            toc_part = nav.split('<ol class="toc">', 1)[1].split("</nav>", 1)[0]
            self.assertNotIn(">测试书<", toc_part)  # 不出现隐式书名 H1 条目
            self.assertIn('href="text/ch001.xhtml#ch-001"', toc_part)
            self.assertIn("<table>", texts)
            self.assertIn("<math", texts)
            # 空 publisher/isbn 被省略，不会产出空标签（EPUBCheck RSC-005）
            self.assertNotIn("dc:publisher", opf)
            self.assertNotIn("<dc:publisher></dc:publisher>", opf)
            self.assertNotIn("<dc:publisher />", opf)
            self.assertIn("dc:identifier", opf)
            self.assertIn("2021", opf)

    def test_straight_apostrophe_and_no_phantom_headings(self):
        md_text = (
            '---\ntitle: "T"\ngenerator: "batch_ocr"\n---\n\n'
            "## 目录\n\n<!-- toc:begin -->\n1. [De L'esprit](#ch-000)\n<!-- toc:end -->\n\n---\n\n"
            '<a id="ch-000"></a>\n\n## De L\'esprit\n\n'
            "## 因此他把什么叫做精神，Geist?\n\n正文\n"
        )
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "s.md"
            md.write_text(md_text, encoding="utf-8")
            out = Path(td) / "s.epub"
            be.build_epub(md, out)
            with zipfile.ZipFile(out) as zf:
                nav = zf.read("EPUB/nav.xhtml").decode("utf-8")
                texts = "".join(
                    zf.read(n).decode("utf-8") for n in zf.namelist()
                    if n.startswith("EPUB/text/") and n.endswith(".xhtml")
                )
        toc_part = nav.split('<ol class="toc">', 1)[1].split("</ol></nav>", 1)[0]
        self.assertIn(">De L'esprit<", html.unescape(toc_part))
        self.assertNotIn("因此他把什么", toc_part)
        self.assertNotIn("<h2", texts)
        self.assertIn("<p>## 因此他把什么", texts)
    def test_epubcheck_warning_only_message_included(self):
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "sample.md"
            md.write_text(SAMPLE_MD, encoding="utf-8")
            out = Path(td) / "sample.epub"
            warn_only = {
                "ok": False, "fatal": 0, "errors": 0, "warnings": 1,
                "returncode": 0, "output": "WARNING(CSS-008): bad css",
            }
            with mock.patch.object(be, "run_epubcheck", return_value=warn_only):
                with self.assertRaises(be.EpubBuildError) as ctx:
                    be.build_epub(md, out, check_jar="fake.jar")
            self.assertIn("WARNING(CSS-008)", str(ctx.exception))

    def test_parse_pandoc_warnings_filters_benign_zh_notice(self):
        stderr = (
            "[WARNING] Could not load translations for zh-CN\n"
            "  translations/zh.yaml:\n"
            "[WARNING] The term Abstract has no translation defined.\n"
            "[WARNING] Could not fetch resource images/missing.png\n"
        )
        self.assertEqual(
            be._parse_pandoc_warnings(stderr),
            ["[WARNING] Could not fetch resource images/missing.png"],
        )

    def test_cli_parallel_jobs(self):
        with tempfile.TemporaryDirectory() as td:
            md1 = Path(td) / "a.md"
            md2 = Path(td) / "b.md"
            md1.write_text(SAMPLE_MD, encoding="utf-8")
            md2.write_text(SAMPLE_MD, encoding="utf-8")
            out_dir = Path(td) / "out"
            code = be.main([str(md1), str(md2), "-o", str(out_dir), "-j", "2"])
            self.assertEqual(code, 0)
            self.assertTrue((out_dir / "a.epub").is_file())
            self.assertTrue((out_dir / "b.epub").is_file())

    def test_is_new_paradigm_md(self):
        with tempfile.TemporaryDirectory() as td:
            new_md = Path(td) / "new.md"
            old_md = Path(td) / "old.md"
            no_fm = Path(td) / "nofm.md"
            new_md.write_text(SAMPLE_MD, encoding="utf-8")
            old_md.write_text("---\ntitle: 旧书\n---\n\n## 书签\n", encoding="utf-8")
            no_fm.write_text("# 标题\n", encoding="utf-8")
            self.assertTrue(be.is_new_paradigm_md(new_md))
            self.assertFalse(be.is_new_paradigm_md(old_md))
            self.assertFalse(be.is_new_paradigm_md(no_fm))
            self.assertFalse(be.is_new_paradigm_md(Path(td) / "missing.md"))

    def test_cli_sync_skips_legacy_and_uptodate_and_force_rebuilds(self):
        with tempfile.TemporaryDirectory() as td:
            md_dir = Path(td) / "mds"
            out_dir = Path(td) / "out"
            md_dir.mkdir()
            (md_dir / "new.md").write_text(SAMPLE_MD, encoding="utf-8")
            (md_dir / "old.md").write_text("## 书签\n\n正文\n", encoding="utf-8")
            # 首次 --sync：构建 1 本，跳过旧体例 1 本
            self.assertEqual(be.main([str(md_dir), "-o", str(out_dir), "--sync"]), 0)
            self.assertTrue((out_dir / "new.epub").is_file())
            self.assertFalse((out_dir / "old.epub").exists())
            # 二次 --sync：增量跳过，不重调 build_epub
            with mock.patch.object(be, "build_epub") as m_build:
                self.assertEqual(be.main([str(md_dir), "-o", str(out_dir), "--sync"]), 0)
                m_build.assert_not_called()
            # --force：强制重建
            self.assertEqual(be.main([str(md_dir), "-o", str(out_dir), "--sync", "--force"]), 0)

    def test_cover_missing_raises_and_valid_png_embeds(self):
        # 1x1 PNG
        png_1x1 = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "s.md"
            md.write_text(SAMPLE_MD, encoding="utf-8")
            out = Path(td) / "s.epub"
            with self.assertRaises(be.EpubBuildError):
                be.build_epub(md, out, cover=Path(td) / "nope.png")
            cover = Path(td) / "cover.png"
            cover.write_bytes(png_1x1)
            be.build_epub(md, out, cover=cover)
            with zipfile.ZipFile(out) as zf:
                media = [n for n in zf.namelist() if n.startswith("EPUB/media/")]
                opf = zf.read("EPUB/content.opf").decode("utf-8")
            self.assertTrue(media, f"未发现内嵌封面文件：{media}")
            self.assertIn("cover-image", opf)

    def test_cli_json_build(self):
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "s.md"
            md.write_text(SAMPLE_MD, encoding="utf-8")
            out = Path(td) / "s.epub"
            code = be.main([str(md), "-o", str(out), "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(out.is_file())

    def test_cli_rejects_legacy(self):
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "old.md"
            md.write_text("## 书签\n\n正文\n", encoding="utf-8")
            code = be.main([str(md), "-o", str(Path(td) / "old.epub")])
            self.assertEqual(code, 1)


class TestMainEpubHook(unittest.TestCase):
    def test_parse_formats_accepts_epub_and_rejects_unknown(self):
        import argparse
        import main as main_mod

        self.assertEqual(main_mod._parse_formats("md,txt,epub"), ["md", "txt", "epub"])
        self.assertEqual(main_mod._parse_formats("epub"), ["epub"])
        with self.assertRaises(argparse.ArgumentTypeError):
            main_mod._parse_formats("md,pdf")

    def test_build_epub_sidecar_success_skip_and_failure(self):
        import main as main_mod

        db = mock.Mock()
        with tempfile.TemporaryDirectory() as td:
            md = Path(td) / "book.md"
            md.write_text(SAMPLE_MD, encoding="utf-8")
            ep = Path(td) / "book.epub"

            with mock.patch.object(be, "_is_uptodate", return_value=False), \
                    mock.patch.object(be, "build_epub") as m_build:
                res = main_mod._build_epub_sidecar(md, ep, "book", db, 1)
                self.assertEqual(res, str(ep))
                m_build.assert_called_once_with(md, ep)

            with mock.patch.object(be, "_is_uptodate", return_value=True), \
                    mock.patch.object(be, "build_epub") as m_build:
                res = main_mod._build_epub_sidecar(md, ep, "book", db, 1)
                self.assertEqual(res, str(ep))
                m_build.assert_not_called()

            with mock.patch.object(be, "_is_uptodate", return_value=False), \
                    mock.patch.object(be, "build_epub", side_effect=be.EpubBuildError("boom")):
                res = main_mod._build_epub_sidecar(md, ep, "book", db, 1)
                self.assertIsNone(res)
                self.assertTrue(
                    any(c.args[1] == "WARNING" and "EPUB 派生失败" in c.args[2]
                        for c in db.add_log.call_args_list)
                )

    def test_run_output_target_epub_failure_does_not_block_md(self):
        import main as main_mod

        with tempfile.TemporaryDirectory() as td:
            md_path = Path(td) / "book.md"
            md_path.write_text(SAMPLE_MD, encoding="utf-8")
            epub_path = Path(td) / "book.epub"

            db = mock.Mock()
            db.add_file.return_value = {"id": 42, "total_pages": 1}
            db.get_all_pages.return_value = [{"page_num": 1, "ocr_status": "done", "ocr_text": "正文"}]
            db.is_stage_done.return_value = False

            target = mock.Mock()
            target.stem = "book"
            target.root = Path(td)
            target.path.side_effect = lambda fmt: {"md": md_path, "txt": Path(td) / "book.txt", "epub": epub_path}[fmt]
            target.cached.return_value = False
            target.generate.return_value = {
                "report": {"chapters": [{"title": "c"}], "structure_mode": "llm",
                           "conservation": {"ratio": 1.0}, "quality": {"overall": "pass"}},
                "failed_formats": {},
            }

            with mock.patch.object(main_mod, "_page_integrity", return_value={"ok": True, "issues": []}), \
                    mock.patch.object(main_mod, "_submit_page_review"), \
                    mock.patch.object(main_mod, "_build_epub_sidecar", return_value=None) as m_sidecar:
                fid, res = main_mod._run_output_target(db, str(md_path), False, ["md", "epub"], target)

            self.assertEqual(fid, 42)
            self.assertEqual(res["md"], str(md_path))
            self.assertIsNone(res["epub"])
            self.assertEqual(res["generated"], [str(md_path)])
            m_sidecar.assert_called_once()
            db.mark_stage.assert_called_once_with(42, "output", "done")


if __name__ == "__main__":
    unittest.main()
