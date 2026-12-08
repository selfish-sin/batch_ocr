"""EPUB 生成测试：合法性、目录、空白页、错误页、畸形内容降级、EPUB3、双栏、清洗、脚注。

用 zipfile 读回 epub 断言，不引入新依赖。
这些用例对应 epub_generator 的质量对策，是「一定能成」的回归保障。
"""

import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from core.epub_generator import save_epub_output
from core.epub_validator import find_epubcheck_jar


def _read_epub(path):
    """读回 epub 为 {name: bytes}，并关闭 zip 句柄（避免 Windows 清理冲突）。"""
    out = {}
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            out[name] = z.read(name)
    return out


class _NoStructLayers(unittest.TestCase):
    """隔离真实结构层与 outline 缓存（.env 配了 STRUCT_LLM_* 后，不隔离单测
    会打真实 LLM 并把结果写进 output/structure_cache 污染后续运行）。"""

    def setUp(self):
        from unittest.mock import patch
        self._lp = patch("core.generation.pipeline.load_struct_layers", return_value=[])
        self._lp.start()
        self.addCleanup(self._lp.stop)
        self._lc = patch("core.generation.pipeline.load_outline_cache", return_value=None)
        self._lc.start()
        self.addCleanup(self._lc.stop)


class EpubStructureTests(_NoStructLayers):
    def test_epub_valid_structure(self):
        """含 mimetype(首位/STORE/无换行)、container.xml、content.opf、nav.xhtml（纯 EPUB3，无 ncx）。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [{"page_num": 1, "ocr_status": "done",
                      "ocr_md_text": "第一章 测试\n\n正文。", "ocr_text": ""}]
            p = save_epub_output(tmp, "书名", pages)
            files = _read_epub(p)
            names = list(files.keys())
            # mimetype 必须首位
            self.assertEqual(names[0], "mimetype")
            # 内容精确，无换行
            self.assertEqual(files["mimetype"], b"application/epub+zip")
            # mimetype 条目 STORE 不压缩
            with zipfile.ZipFile(p) as z:
                self.assertEqual(z.getinfo("mimetype").compress_type, zipfile.ZIP_STORED)
            # 必备结构文件（纯 EPUB3：nav 取代 ncx）
            self.assertIn("META-INF/container.xml", files)
            self.assertIn("OEBPS/content.opf", files)
            self.assertIn("OEBPS/nav.xhtml", files)
            self.assertNotIn("OEBPS/toc.ncx", files)  # 已去 ncx
            self.assertIn("OEBPS/Styles/main.css", files)
            # 至少一个章节
            self.assertTrue(any(n.startswith("OEBPS/Text/chapter-") for n in names))

    def test_epub_toc_from_chapters(self):
        """GLM ## 标题 → 切章 → nav 有对应条目，spine 数一致。

        v2 语义：无 LLM 层时按 GLM 引擎 ## 标题兜底切章（C4 基线）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done", "ocr_engine": "glm",
                 "ocr_md_text": "## 第一章 开端\n\n内容一。", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done", "ocr_engine": "glm",
                 "ocr_md_text": "## 第二章 发展\n\n内容二。", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "双章书", pages)
            files = _read_epub(p)
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            opf = files["OEBPS/content.opf"].decode("utf-8")
            self.assertIn("第一章 开端", nav)
            self.assertIn("第二章 发展", nav)
            # toc nav 的 <li> 数 = spine itemref 数（只数 toc nav，不含 landmarks）
            toc_part = nav[nav.find('epub:type="toc"'):nav.find('epub:type="landmarks"')]
            self.assertEqual(toc_part.count("<li>"), opf.count("<itemref"))

    def test_epub_blank_page_skipped(self):
        """空白页不占章。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "第一章 测试\n\n正文。", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done",
                 "ocr_md_text": "", "ocr_text": ""},  # 空白页
            ]
            p = save_epub_output(tmp, "空白页书", pages)
            files = _read_epub(p)
            # 空白页不应单独成章（只有 1 个标题 → 最多 1 章 + 可能的前言）
            chap_files = [n for n in files if n.startswith("OEBPS/Text/chapter-")]
            self.assertLessEqual(len(chap_files), 2)

    def test_epub_error_page_as_quote(self):
        """ocr_status != done 的页转引用块。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "第一章 测试\n\n正文。", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "error", "error_msg": "超时"},
            ]
            p = save_epub_output(tmp, "错误页书", pages)
            files = _read_epub(p)
            # 错误页转引用块：blockquote 里含错误信息
            joined = b"\n".join(files[n] for n in files if n.endswith(".xhtml")).decode("utf-8")
            self.assertIn("超时", joined)
            self.assertIn("blockquote", joined)

    def test_epub_xhtml_wellformed(self):
        """每个 chapter-N.xhtml 能被 ET.fromstring 解析（合法 XML）。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "前言\n\n开篇。", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done",
                 "ocr_md_text": "第一章 测试\n\n正文。\n\n- 列表\n\n> 引用", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "合法书", pages)
            files = _read_epub(p)
            for name, data in files.items():
                if name.endswith(".xhtml"):
                    ET.fromstring(data)  # 解析失败即抛错，测试失败
            # opf / nav 也应可解析
            ET.fromstring(files["OEBPS/content.opf"])
            ET.fromstring(files["OEBPS/nav.xhtml"])

    def test_epub_malicious_content_degraded(self):
        """含 <unclosed 等畸形内容的页不毁全书，降级为转义文本。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "第一章 测试\n\n含 <畸形> & 特殊字符的<unclosed 行。", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "畸形书", pages)
            files = _read_epub(p)
            # 全书 xhtml 仍可解析（降级兜底成功）
            for name, data in files.items():
                if name.endswith(".xhtml"):
                    ET.fromstring(data)
            # 畸形内容被转义后仍可见
            joined = b"\n".join(files[n] for n in files if n.endswith(".xhtml")).decode("utf-8")
            self.assertIn("畸形", joined)


class Epub3Tests(_NoStructLayers):
    def test_epub3_has_nav_and_modified(self):
        """EPUB3：nav.xhtml 存在、opf 含 version=3.0 + dcterms:modified + nav properties。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [{"page_num": 1, "ocr_status": "done",
                      "ocr_md_text": "第一章 测试\n\n正文。", "ocr_text": ""}]
            p = save_epub_output(tmp, "书名", pages)
            files = _read_epub(p)
            self.assertIn("OEBPS/nav.xhtml", files)
            opf = files["OEBPS/content.opf"].decode("utf-8")
            self.assertIn('version="3.0"', opf)
            self.assertIn("dcterms:modified", opf)
            self.assertIn('properties="nav"', opf)
            # xhtml 含 lang/xml:lang + xmlns:epub（脚注/圈号需要）
            ch0 = files["OEBPS/Text/chapter-0.xhtml"].decode("utf-8")
            self.assertIn('lang="zh"', ch0)
            self.assertIn("xml:lang", ch0)
            self.assertIn("xmlns:epub", ch0)
            # nav.xhtml 可解析
            ET.fromstring(files["OEBPS/nav.xhtml"])

    def test_no_attr_list_illegal_attributes(self):
        """markdown 转换禁用 attr_list：OCR/希腊字母 LaTeX 残留花括号不得变成
        <em epołoa="epołoa"> 非法属性（epubcheck RSC-005，伽达默尔著作集实测）；
        LaTeX 拼出的伪链接也不得成死链（第1/4辑 RSC-007/020）。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [{"page_num": 1, "ocr_status": "done",
                      "ocr_md_text": ("观点若是由问题所唤醒($\\epsilon_{\\text{povotov}} "
                                      "\\epsilon_{\\text{epołoa}}$)的话。"
                                      "取得了。”[3]$(\\mathrm{p}1)$这种责任。"),
                      "ocr_text": ""}]
            p = save_epub_output(tmp, "花括号属性书", pages)
            files = _read_epub(p)
            ch0 = files["OEBPS/Text/chapter-0.xhtml"].decode("utf-8")
            self.assertNotIn("epołoa=", ch0)          # attr_list 已禁用
            self.assertNotIn('href="p1"', ch0)        # R9 兜住 R10 拼出的死链
            # 整章 xhtml 可被 XML 解析
            ET.fromstring(ch0.encode("utf-8"))

    def test_missing_outline_entry_not_in_nav(self):
        """正文只有第一/三章（第二章 OCR 丢字）→ 只切命中的章，不造占位章。

        v2 语义：GLM ## 标题兜底，缺失章天然不出现（不造占位章）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done", "ocr_engine": "glm",
                 "ocr_md_text": "## 第一章 起源\n\n起源正文。", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done", "ocr_engine": "glm",
                 "ocr_md_text": "## 第三章 结局\n\n结局正文。", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "缺失章书", pages)
            files = _read_epub(p)
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            opf = files["OEBPS/content.opf"].decode("utf-8")
            self.assertIn("第一章", nav)
            self.assertIn("第三章", nav)
            # 缺失的第二章不造占位章
            toc_part = nav[nav.find('epub:type="toc"'):nav.find('epub:type="landmarks"')]
            self.assertNotIn("第二章", toc_part)
            self.assertNotIn('class="virtual"', nav)
            # EPUB3 合规：nav 引用的章必须都在 spine（RSC-011）
            import re
            manifest_chaps = set(re.findall(r'<item id="(chap-\d+)"', opf))
            spine_refs = set(re.findall(r'<itemref idref="(chap-\d+)"', opf))
            self.assertEqual(manifest_chaps, spine_refs, "manifest 与 spine 应一致")

    def test_manifest_spine_consistency(self):
        """EPUB3 合规：manifest 章与 spine itemref 完全一致（nav href 必须指向 spine item）。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "目录\n\n第一章 起 …… 1\n第二章 承 …… 5\n第三章 合 …… 9", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done",
                 "ocr_md_text": "第一章 起\n\n正文。", "ocr_text": ""},
                {"page_num": 3, "ocr_status": "done",
                 "ocr_md_text": "第三章 合\n\n正文三。", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "spine一致性书", pages)
            files = _read_epub(p)
            opf = files["OEBPS/content.opf"].decode("utf-8")
            import re
            manifest_chaps = set(re.findall(r'<item id="(chap-\d+)"', opf))
            spine_refs = set(re.findall(r'<itemref idref="(chap-\d+)"', opf))
            self.assertEqual(manifest_chaps, spine_refs, "manifest 章与 spine 应完全一致（RSC-011 合规）")

    @unittest.skipUnless(find_epubcheck_jar() is not None, "epubcheck未安装")
    def test_epubcheck_passes(self):
        """epubcheck --failonwarnings 退出码 0（0错误0警告）。"""
        from core.epub_validator import validate_epub
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "前言\n\n开篇内容。", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done",
                 "ocr_md_text": "第一章 起源\n\n正文段落。", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "验收书", pages)
            ok, msg = validate_epub(p)
            self.assertTrue(ok, f"epubcheck未通过: {msg}")

    def test_h3_in_nested_nav(self):
        """###（第X节，level 3）渲染为 <h3 id>，进 nav 二级嵌套 <ol>。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done", "ocr_engine": "glm",
                 "ocr_md_text": "## 第一章 起\n\n### 第一节 探寻\n\n正文。\n\n### 第二节 野兽\n\n正文二。",
                 "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "嵌套书", pages)
            files = _read_epub(p)
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            ch0 = files["OEBPS/Text/chapter-0.xhtml"].decode("utf-8")
            # level 3 标题留在章内，渲染为 <h3>（带锚点 id）
            self.assertIn("第一节 探寻", ch0)
            self.assertIn("第二节 野兽", ch0)
            self.assertIn('<h3 id="', ch0)  # 锚点注入
            # nav 列章级标题 + 二级嵌套节标题
            toc_part = nav[nav.find('epub:type="toc"'):nav.find('epub:type="landmarks"')]
            self.assertIn("第一章 起", toc_part)
            self.assertIn("第一节 探寻", toc_part)  # 现在进 nav 二级
            self.assertIn("第二节 野兽", toc_part)
            # 二级条目链接到章内锚点
            self.assertIn("chapter-0.xhtml#第一节-探寻", toc_part)
            self.assertIn("chapter-0.xhtml#第二节-野兽", toc_part)
            # nav 合法 XML
            ET.fromstring(files["OEBPS/nav.xhtml"])

    def test_nav_nested_sections(self):
        """一章含多节 → nav 嵌套 <ol>，每节 href 指向章内锚点，manifest==spine 一致。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done", "ocr_engine": "glm",
                 "ocr_md_text": "## 第一章 起\n\n### 第一节 A\n\n正文一。\n\n### 第二节 B\n\n正文二。",
                 "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "多节书", pages)
            files = _read_epub(p)
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            opf = files["OEBPS/content.opf"].decode("utf-8")
            ch0 = files["OEBPS/Text/chapter-0.xhtml"].decode("utf-8")
            toc_part = nav[nav.find('epub:type="toc"'):nav.find('epub:type="landmarks"')]
            # 嵌套 <ol>：外层章 <li> 内套 <ol> 含两节 <li>
            self.assertIn("<ol><li><a href=\"Text/chapter-0.xhtml\">第一章 起</a><ol>",
                          toc_part)
            self.assertIn("第一节 A", toc_part)
            self.assertIn("第二节 B", toc_part)
            # xhtml 有对应 <h3 id>
            self.assertIn('<h3 id="第一节-A">', ch0)
            self.assertIn('<h3 id="第二节-B">', ch0)
            # manifest == spine（RSC-011）
            import re
            manifest_chaps = set(re.findall(r'<item id="(chap-\d+)"', opf))
            spine_refs = set(re.findall(r'<itemref idref="(chap-\d+)"', opf))
            self.assertEqual(manifest_chaps, spine_refs)

    def test_duplicate_chapter_dedup(self):
        """同名 ## 章标题重复出现 → 只切一次章，nav 只一条，两页内容合在一章。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done", "ocr_engine": "glm",
                 "ocr_md_text": "## 第一章 起\n\n起源正文。", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done", "ocr_engine": "glm",
                 "ocr_md_text": "## 第一章 起\n\n更多起源正文。", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "重复章书", pages)
            files = _read_epub(p)
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            opf = files["OEBPS/content.opf"].decode("utf-8")
            toc_part = nav[nav.find('epub:type="toc"'):nav.find('epub:type="landmarks"')]
            # nav 里「第一章 起」只出现一次
            self.assertEqual(toc_part.count("第一章 起"), 1)
            # 只 1 个 chapter 文件（不是 2 个）
            chap_files = [n for n in files if n.startswith("OEBPS/Text/chapter-")]
            self.assertEqual(len(chap_files), 1)
            # 两页内容都在 body 里
            ch0 = files["OEBPS/Text/chapter-0.xhtml"].decode("utf-8")
            self.assertIn("起源正文", ch0)
            self.assertIn("更多起源正文", ch0)
            # manifest == spine
            import re
            manifest_chaps = set(re.findall(r'<item id="(chap-\d+)"', opf))
            spine_refs = set(re.findall(r'<itemref idref="(chap-\d+)"', opf))
            self.assertEqual(manifest_chaps, spine_refs)

    # test_outline_driven_chaptering / test_outline_cut_dirty_tail：
    # 旧印刷目录规则栈（_filter_authoritative_outline/_split_chapters(outline=)）行为，
    # v2 已由 LLM 结构恢复 + 质检门替代，等价覆盖见
    # tests/generation/test_assemble.py（两行拼接/未命中归前章）与
    # tests/generation/test_quality_gate.py（命中率/单调性），随 T10 删除。


class CleanTests(unittest.TestCase):
    """清洗规则测试（对应 clean_publish_markdown R1-R8）。"""

    def test_clean_image_placeholder(self):
        """R3：![](page=N,bbox=...) 被清除。"""
        from core.text_utils import clean_publish_markdown
        md = "前文\n\n![](page=0,bbox=[488,107,668,818])\n\n后文"
        out = clean_publish_markdown(md)
        self.assertNotIn("page=0", out)
        self.assertNotIn("bbox=", out)
        self.assertIn("前文", out)
        self.assertIn("后文", out)

    def test_clean_unclosed_sub_tag(self):
        """R4 扩展：OCR 输出的未闭合 <sub> 被清除。

        实测来源：「K<sub>n}$elimination ...」——未闭合标签被 markdown 透传，
        ET 校验 mismatched tag → 整章降级为纯文本（中药药理学 09-18）。
        """
        from core.text_utils import clean_publish_markdown
        out = clean_publish_markdown("常数 K<sub>n}$elimination rate constant")
        self.assertNotIn("<sub>", out)
        self.assertIn("elimination rate constant", out)

    def test_clean_stray_angle_tags(self):
        """R12：白名单外的尖括号片段转义为文本（内容不丢、不再毁 XHTML）。

        实测来源：<d>/<sein>/<Nichtgruendenköennen>（无空格）与
        <patrick abercrombie>/<january 2003>（带空格）——后者原先漏处理，
        被 markdown 当标签透传 → ET 校验 invalid token → 整章降级。
        """
        from core.text_utils import clean_publish_markdown
        md = ("前文 <d>噪声</d> <sein>xx</sein> "
              "<patrick abercrombie> 保留正文")
        out = clean_publish_markdown(md)
        self.assertNotIn("<d>", out)                      # 不再是标签
        self.assertIn("&lt;d&gt;", out)                   # 而是转义文本
        self.assertIn("&lt;patrick abercrombie&gt;", out)  # 带空格的同样处理
        self.assertIn("噪声", out)
        self.assertIn("xx", out)
        self.assertIn("保留正文", out)

    def test_clean_keeps_real_tags(self):
        """R12：白名单内的真标签（带属性）不被转义，交给 R4 处理。"""
        from core.text_utils import clean_publish_markdown
        # <a id=".."> 带属性、是合法标签形态 → R12 不动它（R4 才负责删）
        out = clean_publish_markdown('正文 <a id="锚点">锚</a> 结尾')
        self.assertNotIn("&lt;a", out)

    def test_clean_keeps_blockquote_marker(self):
        """R12：行首 `>` 是 markdown 引用标记，转义掉整块引用会变成普通段落。"""
        from core.text_utils import clean_publish_markdown
        out = clean_publish_markdown("> ⚠️ 识别失败（页 2）：超时\n> 第二行")
        self.assertTrue(out.startswith("> ⚠️"), out)
        self.assertIn("\n> 第二行", out)
        self.assertNotIn("&gt; ⚠️", out)

    def test_clean_lone_brackets_idempotent(self):
        """R12：同一行多个落单 `<`/`>` 必须一遍转义到位，不能逐遍叠成 `&amp;lt;`。

        实测 fid 1080 p338：`a_{1} < a_{2} < a_{3} < …` 三遍清洗后成了
        `&amp;lt;`，成品里印出字面量 `&lt;`。
        """
        from core.text_utils import clean_publish_markdown
        md = "a_{1} <   a_{2} <   a_{3} <   , {或} a_{1} > a_{2} > a_{3} >  。"
        once = clean_publish_markdown(md)
        twice = clean_publish_markdown(once)
        self.assertEqual(once, twice)
        self.assertNotIn("&amp;lt;", once)
        self.assertNotIn("&amp;gt;", once)
        self.assertEqual(once.count("&lt;"), 3, once)
        self.assertEqual(once.count("&gt;"), 3, once)

    def test_clean_empty_heading_line_merges_split_sentence(self):
        """R13：孤立空标题行删除，被它劈开的句子重新连成一段。"""
        from core.text_utils import clean_publish_markdown
        md = "甘寒泻火，甘温之人\n\n#\n参、羊肉滋养中气。"
        out = clean_publish_markdown(md)
        self.assertNotRegex(out, r"(?m)^[ \t]*#{1,6}[ \t]*$")
        self.assertIn("甘温之人\n参、羊肉", out)

    def test_clean_empty_heading_block_keeps_paragraphs(self):
        """R13：两侧本就是独立段落（后侧有空行）时只删标题行、不强行合并。"""
        from core.text_utils import clean_publish_markdown
        out = clean_publish_markdown("第一段。\n\n##\n\n第二段。")
        self.assertNotRegex(out, r"(?m)^[ \t]*#{1,6}[ \t]*$")
        self.assertIn("第一段。\n\n第二段。", out)

    def test_clean_html_div(self):
        """R4：<div align> 去标签留内容。"""
        from core.text_utils import clean_publish_markdown
        md = '<div align="center">\n上架建议 哲学\n</div>\n后文'
        out = clean_publish_markdown(md)
        self.assertNotIn("<div", out)
        self.assertNotIn("</div>", out)
        self.assertIn("上架建议 哲学", out)

    def test_clean_toc_dots(self):
        """R5：章名 ··· 28 点引线清除（留标题，删页码）。"""
        from core.text_utils import clean_publish_markdown
        md = "中译名前言 ··· 001\n第一章 起源 …… 5\n··· 057"
        out = clean_publish_markdown(md)
        self.assertIn("中译名前言", out)
        self.assertNotIn("···", out)
        self.assertNotIn("001", out)

    def test_clean_latex_circle(self):
        """R6：$\\textcircled{1}$ 转 [^1]。"""
        from core.text_utils import clean_publish_markdown
        md = "I. $\\textcircled{1}$供注释。"
        out = clean_publish_markdown(md)
        self.assertIn("[^1]", out)
        self.assertNotIn("textcircled", out)

    def test_clean_source_metadata(self):
        """R1：JSON 元数据块清除。"""
        from core.text_utils import clean_publish_markdown
        md = '正文末尾。\n\n{"filename": "abc.zip", "md5": "44c0", "sha1": "2abc", "zip_password": ""}\n后文'
        out = clean_publish_markdown(md)
        self.assertNotIn("filename", out)
        self.assertNotIn("zip_password", out)
        self.assertNotIn("md5", out)
        self.assertIn("正文末尾", out)

    def test_clean_pseudo_links(self):
        """R9：OCR 引注伪链接去链接语法留文字；合法链接保留。"""
        from core.text_utils import clean_publish_markdown
        md = ("见 [注释](p.159) 与 [前言](p. XVII)，另见[附录说明](见附录)。"
              "真链接 [目录](#toc)、[官网](https://example.com)、[图](img/a.png) 保留。")
        out = clean_publish_markdown(md)
        self.assertIn("注释", out)
        self.assertNotIn("](p.159)", out)
        self.assertNotIn("](p. XVII)", out)
        self.assertNotIn("](见附录)", out)
        self.assertIn("[目录](#toc)", out)
        self.assertIn("[官网](https://example.com)", out)
        self.assertIn("[图](img/a.png)", out)

    def test_clean_md_images_and_html_img(self):
        """R3/R4 扩展：markdown 图片引用与 <img> 残片全清（EPUB 无图片资源）。"""
        from core.text_utils import clean_publish_markdown
        md = ('前文\n\n![](images/630c4795b33387bcdf.jpg)\n\n'
              '<div style="text-align: center;"><img src="imgs/img_in_image_box.jpg" '
              'alt="Image" width="19%" /></div>\n\n后文')
        out = clean_publish_markdown(md)
        self.assertNotIn("images/", out)
        self.assertNotIn("<img", out)
        self.assertNotIn("width=", out)
        self.assertIn("前文", out)
        self.assertIn("后文", out)

    def test_clean_latex_remnants(self):
        """R10：公式区间原样保留；美元金额不动；圈号(R6)不受影响。

        2026-11-29 契约变更：原先 R10 把 `\\mathrm{\\Delta}S` 删成 `S`（丢 Δ），
        42 本数学书因此被毁。现在 `$..$` 区间整段保护，只清区间外的残片。
        """
        from core.text_utils import clean_publish_markdown
        md = "熵变 $\\mathrm{\\Delta}S$ 与能级 $E_{n}$，价 100$ 不动，圈号 $\\textcircled{2}$ 保留。"
        out = clean_publish_markdown(md)
        self.assertIn("$\\mathrm{\\Delta}S$", out)   # 公式不做破坏性清洗
        self.assertIn("$E_{n}$", out)
        self.assertIn("[^2]", out)          # R6 先于 R10，圈号已转脚注
        self.assertIn("100$", out)          # 美元金额原样保留

    def test_latex_unwrap_creates_pseudo_link(self):
        """R9 须在 R10 之后：LaTeX 解包把「[6]$(p.139\\backslash 165)$」「[3]$(\\mathrm{p}1)$」
        拼成带空格 URL / 死链的伪链接，同遍清洗必须兜住（回归实测第1/4辑 RSC-007/020）。"""
        from core.text_utils import clean_publish_markdown
        md = ("前提，[6]$(p.139\\backslash 165)$也可从这种私人占有制中摆脱。"
              "支撑是断然不能取得的。”[3]$(\\mathrm{p}1)$这种民族的责任感。")
        out = clean_publish_markdown(md)
        self.assertNotIn("](p.139", out)
        self.assertNotIn("](p1)", out)
        self.assertIn("也可从这种私人占有制中摆脱", out)   # 链接文字保留、语义不断
        self.assertIn("这种民族的责任感", out)

    def test_clean_idempotent_nested_latex(self):
        """幂等：嵌套花括号的公式两遍清洗（adapter+输出层）结果必须一致。"""
        from core.text_utils import clean_publish_markdown
        md = "观点若是由问题所唤醒($\\epsilon_{\\text{povotov}} \\epsilon_{\\text{epołoa}}$)的话。"
        once = clean_publish_markdown(md)
        twice = clean_publish_markdown(once)
        self.assertEqual(once, twice)
        self.assertIn("\\epsilon", once)      # 公式不再被剥壳
        self.assertIn("{povotov}", once)      # 花括号原样留在数学区间内

    def test_bare_latex_gets_delimiters(self):
        """无定界符的裸 LaTeX：能截出完整公式的补 $..$，悬空上标/运算符不硬包。"""
        from core.text_utils import delimit_bare_latex
        # mineru 遗留的 latex 结束标记 → 右边界可靠
        md = "由 (3) 我们有\n\n\\begin{array}{r l} x & = y \\end{array}latex\n\n可得"
        out = delimit_bare_latex(md)
        self.assertIn("\\begin{array}{r l} x & = y \\end{array}", out)
        self.assertNotIn("latex", out)
        self.assertTrue(out.count("$") >= 2)
        # 悬空上标不许包成公式（会渲染失败、成品里出现 $e^$）
        self.assertNotIn("$e^$", delimit_bare_latex("即  e^代数数 及"))

    def test_math_span_protected_from_stray_bracket_escape(self):
        """公式里的 `<` 不能被 R12 当尖括号残片转义（MathML 会收到 &lt;）。"""
        from core.text_utils import clean_publish_markdown
        out = clean_publish_markdown("条件 $a<b$ 与 $c>d$ 同时成立。")
        self.assertIn("$a<b$", out)
        self.assertIn("$c>d$", out)


class MathMLTests(unittest.TestCase):
    """EPUB 公式渲染：$..$ → MathML，转不了降级原文（2026-11-29）。"""

    def test_inline_and_block_math_become_mathml(self):
        from core.epub_generator import _chapter_to_xhtml
        html = _chapter_to_xhtml(
            "章", "正文 $x^2$ 结束。\n\n$$\\frac{1}{2}$$\n\n尾部 $y_1$。")
        self.assertEqual(html.count("<math"), 3)
        self.assertIn('display="block"', html)
        self.assertIn("MathML", html)
        self.assertNotIn("$", html)              # 美元定界符不能漏到成品
        self.assertNotIn("\ue000", html)         # 占位符不能漏到成品

    def test_markdown_escape_does_not_break_latex(self):
        """`\\{` `\\_` 必须先隔离，否则 python-markdown 会把反斜杠吃掉。"""
        from core.epub_generator import _chapter_to_xhtml
        html = _chapter_to_xhtml("章", r"集合 $A=\{x\_1\}$ 结束。")
        self.assertIn("<math", html)
        self.assertNotIn("\\{", html)

    def test_unparsable_math_falls_back_to_text(self):
        from core.epub_generator import _chapter_to_xhtml
        html = _chapter_to_xhtml("章", r"残缺公式 $\frac{1}{$ 在此。")
        self.assertIn("math-raw", html)
        self.assertIn("frac", html)               # 原文保留，不丢内容

    def test_mathop_limits_emits_valid_mathml(self):
        """`\\mathop{…}\\limits` 不许产出空 munderover / mo 包 mrow。

        latex2mathml 3.81 会输出 `<mo><mrow>⟷</mrow></mo><munderover />`，两者都
        违反 MathML 内容模型 → epubcheck RSC-005（2026-12-01 控制工程数学基础
        p120 实测，整本因此被判「需人工复核」）。
        """
        from core.epub_generator import _chapter_to_xhtml
        html = _chapter_to_xhtml(
            "章",
            r"$$H(s)\,=\,\frac{\omega_{0}}{(s+a)^{2}+\omega_{0}^{2}}"
            r"\mathop{\longleftrightarrow}\limits h(t)\,=\,"
            r"\mathrm{e}^{-at}\sin\omega_{0}t\xi(t)\quad(a>0)$$")
        self.assertIn("<math", html)
        self.assertNotIn("<munderover />", html)
        self.assertNotIn("<mo><mrow", html)
        # 符号本身不能丢
        self.assertIn("&#x027F7;", html)

    def test_repair_mathml_children_fixes_underfilled_nodes(self):
        from core.epub_generator import _repair_mathml_children
        bad = ('<math xmlns="http://www.w3.org/1998/Math/MathML">'
               '<mo><mrow><mi>x</mi></mrow></mo><munderover />'
               '<msup><mi>a</mi></msup></math>')
        out = _repair_mathml_children(bad)
        self.assertNotIn("<munderover", out)
        self.assertNotIn("<mo><mrow", out)
        self.assertNotIn("<msup>", out)
        self.assertIn("<mi>x</mi>", out)


class CrossPageMergeTests(unittest.TestCase):
    def test_cross_page_merge(self):
        """跨页断句：上页末段「计划的」+ 下页首段「母体」合并。"""
        from core.text_utils import _merge_cross_page_paragraphs
        blocks = [
            {"page_num": 1, "content": "第一章 起\n\n计划的", "is_error": False},
            {"page_num": 2, "content": "母体\n\n第二章 结", "is_error": False},
        ]
        merged = _merge_cross_page_paragraphs(blocks)
        self.assertIn("计划的\n母体", merged[0]["content"])

    def test_cross_page_no_merge_on_sentence_end(self):
        """上页末段以句号结尾 → 不合并。"""
        from core.text_utils import _merge_cross_page_paragraphs
        blocks = [
            {"page_num": 1, "content": "第一章 起\n\n完整句子。", "is_error": False},
            {"page_num": 2, "content": "新段落。", "is_error": False},
        ]
        merged = _merge_cross_page_paragraphs(blocks)
        self.assertNotIn("\n新段落", merged[0]["content"])


class CircledNoteTests(_NoStructLayers):
    def test_circled_note_to_epub3_footnote(self):
        """圈号→noteref+footnote，xhtml 含 xmlns:epub。"""
        with tempfile.TemporaryDirectory() as tmp:
            # 真实 LaTeX 圈号（反斜杠+t）；GLM 引擎页（v2 兜底按 ## 切章）
            md = "## 第一章 起\n\nI. " + r"$\textcircled{1}$供注释内容。后文。"
            pages = [{"page_num": 1, "ocr_status": "done", "ocr_engine": "glm",
                      "ocr_md_text": md, "ocr_text": ""}]
            p = save_epub_output(tmp, "圈号书", pages)
            files = _read_epub(p)
            joined = b"\n".join(files[n] for n in files if n.endswith(".xhtml")).decode("utf-8")
            # 脚注引用或降级上标二选一（视 markdown 渲染而定）
            has_footnote = ("noteref" in joined and "footnote" in joined) or ("<sup>" in joined)
            self.assertTrue(has_footnote, "圈号应转成 noteref/footnote 或降级上标")
            self.assertIn("xmlns:epub", joined)


class TwoColumnTests(unittest.TestCase):
    def test_two_column_words_not_interleaved(self):
        """双栏：左栏词全在右栏词之前，不交错。"""
        from core.text_utils import words_to_markdown
        # 左栏 ABCD，右栏 EFGH，同 y 坐标交错排列
        words = [
            {"text": "左A", "bbox": [50, 100, 150, 130]},
            {"text": "右E", "bbox": [350, 100, 450, 130]},
            {"text": "左B", "bbox": [50, 150, 150, 180]},
            {"text": "右F", "bbox": [350, 150, 450, 180]},
            {"text": "左C", "bbox": [50, 200, 150, 230]},
            {"text": "右G", "bbox": [350, 200, 450, 230]},
            {"text": "左D", "bbox": [50, 250, 150, 280]},
            {"text": "右H", "bbox": [350, 250, 450, 280]},
            {"text": "左I", "bbox": [50, 300, 150, 330]},
            {"text": "右J", "bbox": [350, 300, 450, 330]},
            {"text": "左K", "bbox": [50, 350, 150, 380]},
            {"text": "右L", "bbox": [350, 350, 450, 380]},
        ]
        out = words_to_markdown(words)
        # 所有左栏词在所有右栏词之前
        last_left = max(out.find(f"左{c}") for c in "ABCDIJK")
        first_right = min(out.find(f"右{c}") for c in "EFGHJL")
        self.assertLess(last_left, first_right, "左右栏交错")

    def test_single_column_unchanged(self):
        """单栏：输出不受双栏检测影响。"""
        from core.text_utils import words_to_markdown
        words = [
            {"text": "第一章 测试", "bbox": [100, 100, 300, 140]},
            {"text": "正文段。", "bbox": [100, 160, 300, 190]},
        ] * 6  # 凑够 10 个词
        out = words_to_markdown(words)
        self.assertIn("第一章", out)
        self.assertIn("正文", out)


class GenericInputTests(_NoStructLayers):
    """通用化：任何中文材料（纯文本/可复制件/现成文字）都能转 EPUB，不依赖 OCR 库。"""

    def test_save_epub_from_text_basic(self):
        """纯文本块 → EPUB 结构合法；自带 ## 标题可切章；语义块默认不误标。

        v2 语义：通用材料页标 engine=glm，无 LLM 层时按 ## 标题兜底切章。
        """
        from core.epub_generator import save_epub_from_text, EpubOptions
        with tempfile.TemporaryDirectory() as tmp:
            texts = [
                "## 第一章 开篇\n\n这是正文内容，包含【证候】这样的词不应被标成字段块。",
                "## 第二章 续篇\n\n更多正文。",
            ]
            p = save_epub_from_text(tmp, "通用书", texts, options=EpubOptions(semantic_blocks=False))
            files = _read_epub(p)
            self.assertIn("META-INF/container.xml", files)
            self.assertIn("OEBPS/content.opf", files)
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            self.assertIn("第一章 开篇", nav)
            self.assertIn("第二章 续篇", nav)
            # 语义块关闭：不应出现 fld class
            chap = next(n for n in files if n.endswith("chapter-0.xhtml"))
            self.assertNotIn('class="fld"', files[chap].decode("utf-8"))

    def test_save_epub_from_text_soft_headings(self):
        """无结构纯文本（软标题规则已删，v2 无 LLM 层时整本一章）→ 内容完整保留。"""
        from core.epub_generator import save_epub_from_text, EpubOptions
        with tempfile.TemporaryDirectory() as tmp:
            # 标题行无 Markdown 符号、无标点、独占一行、偏短
            texts = [
                "春日的庭院\n\n一些描写文字，较长的一段正文内容在这里展开叙述。",
                "秋夜的思绪\n\n另一段较长正文，描述秋天的夜晚与思索。",
            ]
            p = save_epub_from_text(
                tmp, "散文集",
                texts,
                options=EpubOptions(semantic_blocks=False, soft_headings=True),
            )
            files = _read_epub(p)
            joined = b"\n".join(files[n] for n in files if n.endswith(".xhtml")).decode("utf-8")
            # v2：无 ## 标题且无 LLM 层 → 整本一章，但内容一字不丢
            self.assertIn("春日的庭院", joined)
            self.assertIn("秋夜的思绪", joined)
            self.assertIn("较长的一段正文", joined)
            chap_files = [n for n in files if n.startswith("OEBPS/Text/chapter-")]
            self.assertEqual(len(chap_files), 1)

    def test_save_epub_from_text_with_cover(self):
        """带封面图 → opf 含 cover meta 与 Images/cover 资源。"""
        from core.epub_generator import save_epub_from_text, EpubOptions
        with tempfile.TemporaryDirectory() as tmp:
            # 造一个最小封面 png
            cover = Path(tmp) / "cover.png"
            cover.write_bytes(
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            p = save_epub_from_text(
                tmp, "带封面书",
                ["第一章 起\n\n正文。"],
                options=EpubOptions(semantic_blocks=False),
                cover_path=str(cover),
            )
            files = _read_epub(p)
            opf = files["OEBPS/content.opf"].decode("utf-8")
            self.assertIn('properties="cover-image"', opf)
            self.assertTrue(any(n.endswith("Images/cover.png") for n in files))


class TableCaptionTests(unittest.TestCase):
    """表标题(caption)后处理回归：caption 必须在 <table> 开头、表头行不得丢失。

    温病学 2026-08-10 实测（epubcheck RSC-005，重试 4 次仍失败）：
    旧实现把 caption 包进 <tbody>（非法 XHTML），且把转好的 thead 用
    replace 删掉 → 表格第一行（表头）静默丢失。修复后两者都应正确。
    """

    def _postprocess(self, body):
        from core.epub_generator import _postprocess_semantic_xhtml
        return _postprocess_semantic_xhtml(body)

    def test_caption_not_wrapped_in_tbody_and_header_kept(self):
        body = ('<p><strong>表4.1 卫气营血辨证表</strong></p>\n'
                '<table><tr><td>卫</td><td>湿热初袭</td></tr>'
                '<tr><td>卫气</td><td>发热</td></tr>'
                '<tr><td>营</td><td>神昏</td></tr></table>')
        out = self._postprocess(body)
        self.assertIn(
            '<table><caption>表4.1 卫气营血辨证表</caption><thead><tr><th>卫</th><th>湿热初袭</th></tr></thead>',
            out,
        )
        self.assertNotIn('<tbody><caption>', out)
        # 表头行不得丢失：3 行输入 → 1 thead + 2 tbody
        self.assertEqual(out.count('<tr>'), 3)

    def test_caption_alone_without_header_conversion(self):
        """表标题 + 单行表格：不转 thead，caption 仍在 table 开头。"""
        body = ('<p><strong>表6-7 治法</strong></p>\n'
                '<table><tr><td>清心开窍</td><td>安宫牛黄丸</td></tr></table>')
        out = self._postprocess(body)
        self.assertTrue(out.startswith('<table><caption>表6-7 治法</caption>'))
        self.assertNotIn('<tbody><caption>', out)
        self.assertNotIn('<thead>', out)


class MarkdownTableStructureTests(unittest.TestCase):
    """markdown 库**自己**产出的 <thead>/<tbody> 不得被再包一层 tbody。

    2026-10-10 实测（27学霸笔记—中医内科学，epubcheck 288 errors）：MinerU
    换主引擎后正文首次出现大量 markdown 表格，后处理把
    `<table><thead>…</thead><tbody>…</tbody></table>` 又包了一个 tbody →
    `<table><tbody><thead>…` —— thead 落进 tbody，RSC-005 直接爆表。
    以前表格总被拍扁成纯文本，这条路径从没被走到过。
    """

    def _xhtml(self, md):
        import markdown
        from core.epub_generator import _postprocess_semantic_xhtml
        html = markdown.markdown(md, output_format="xhtml5",
                                 extensions=["tables"])
        return _postprocess_semantic_xhtml(html)

    MD_TABLE = ("| 证型 | 治法 |\n| --- | --- |\n"
                "| 外寒内饮 | 温肺散寒 |\n| 痰浊壅肺 | 化痰降气 |\n")

    def test_no_nested_tbody(self):
        out = self._xhtml(self.MD_TABLE)
        self.assertNotIn("<table><tbody>\n<thead>", out, "thead 不能在 tbody 里")
        self.assertEqual(out.count("<tbody>"), 1, "只应有一层 tbody")
        self.assertEqual(out.count("</tbody>"), 1)

    def test_header_row_survives(self):
        out = self._xhtml(self.MD_TABLE)
        self.assertIn("<thead>", out)
        self.assertIn("<th>证型</th>", out)
        self.assertEqual(out.count("<tr>"), 3, "表头 + 2 数据行")

    def test_all_rows_stay_in_one_table(self):
        out = self._xhtml(self.MD_TABLE)
        self.assertIn("<td>痰浊壅肺</td>", out)
        self.assertEqual(out.count("<table>"), 1)


class SalvageUnknownTagTests(unittest.TestCase):
    """OCR 数学乱码里的「<It」被当成标签：抢救时转义成文本，不能留 <it>。"""

    def test_unknown_tag_escaped_as_text(self):
        from core.epub_generator import _salvage_balanced
        bad = "< 11 -2GH)<It\n- r) = 1s-\nIs - B1 > n( +"
        fixed = _salvage_balanced(bad)
        self.assertIsNotNone(fixed, "应能抢救为合法 XML")
        self.assertNotIn("<it", fixed.lower(), "未知元素会让 epubcheck RSC-005")
        self.assertIn("&lt;It", fixed, "原文 <It 应以字面文本保留")
        ET.fromstring(
            f'<div xmlns="http://www.w3.org/1999/xhtml">{fixed}</div>')

    def test_known_tags_stay_elements(self):
        from core.epub_generator import _salvage_balanced
        fixed = _salvage_balanced("<p>正文<strong>粗</strong><em>斜</em></p>")
        self.assertEqual(fixed, "<p>正文<strong>粗</strong><em>斜</em></p>")


class DefinitionListStructureTests(unittest.TestCase):
    """def_list 在术语行是标题时会产出 <dl><dd>，EPUB3 要求 dl 以 dt 开头。"""

    def test_dl_without_dt_gets_empty_dt(self):
        from core.epub_generator import _chapter_to_xhtml
        xhtml = _chapter_to_xhtml("测试章", "#2-D21\n: /A-BHA\n+/\nD\n")
        self.assertNotIn("<dl><dd>", xhtml, "epubcheck 会报 RSC-005")
        self.assertIn("<dl><dt></dt><dd>", xhtml)


if __name__ == "__main__":
    unittest.main()


class TestOpfContributor:
    def test_dc_contributor_written(self):
        from core.epub_generator import _build_opf
        ch = [{"title": "第一章", "md": "正文", "level": 1,
               "front_matter": False, "sections": []}]
        opf = _build_opf("urn:x", "书名", ch, "2026-01-01T00:00:00Z",
                         creator="胡塞尔", contributor="李幼蒸")
        assert "<dc:creator>胡塞尔</dc:creator>" in opf
        assert "<dc:contributor>李幼蒸</dc:contributor>" in opf

    def test_empty_contributor_not_written(self):
        from core.epub_generator import _build_opf
        ch = [{"title": "第一章", "md": "正文", "level": 1,
               "front_matter": False, "sections": []}]
        opf = _build_opf("urn:x", "书名", ch, "2026-01-01T00:00:00Z",
                         creator="某人", contributor="")
        assert "<dc:contributor>" not in opf
