"""EPUB 生成测试：合法性、目录、空白页、错误页、畸形内容降级、EPUB3、虚拟锚、双栏、清洗、脚注。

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


class EpubStructureTests(unittest.TestCase):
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
        """含「第一章」「第二章」→ nav 有对应条目，spine 数一致。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "第一章 开端\n\n内容一。", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done",
                 "ocr_md_text": "第二章 发展\n\n内容二。", "ocr_text": ""},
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


class Epub3Tests(unittest.TestCase):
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

    def test_virtual_anchor_for_missing_outline(self):
        """outline 有但正文匹配不到的条目 → epub 含虚拟章（nav 可见，标 virtual 灰显）。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                # 目录页列三章
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "目录\n\n第一章 起源 …… 1\n第二章 发展 …… 5\n第三章 结局 …… 9", "ocr_text": ""},
                # 正文只有第一章和第三章（第二章 OCR 丢字）
                {"page_num": 2, "ocr_status": "done",
                 "ocr_md_text": "第一章 起源\n\n起源正文。", "ocr_text": ""},
                {"page_num": 3, "ocr_status": "done",
                 "ocr_md_text": "第三章 结局\n\n结局正文。", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "虚拟锚书", pages)
            files = _read_epub(p)
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            opf = files["OEBPS/content.opf"].decode("utf-8")
            # 虚拟章在 nav 可见
            self.assertIn("第二章", nav)
            # 虚拟章标 virtual class（灰显）
            self.assertIn('class="virtual"', nav)
            # EPUB3 合规：nav 引用的章必须都在 spine（RSC-011）
            import re
            manifest_chaps = set(re.findall(r'<item id="(chap-\d+)"', opf))
            spine_refs = set(re.findall(r'<itemref idref="(chap-\d+)"', opf))
            self.assertEqual(manifest_chaps, spine_refs, "manifest 与 spine 应一致（虚拟锚也进 spine）")

    def test_virtual_anchor_in_spine_and_marked(self):
        """虚拟锚章进 spine（EPUB3 要求 nav href 必须是 spine item）+ nav 标 virtual 灰显。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "目录\n\n第一章 起 …… 1\n第二章 承 …… 5\n第三章 合 …… 9", "ocr_text": ""},
                {"page_num": 2, "ocr_status": "done",
                 "ocr_md_text": "第一章 起\n\n正文。", "ocr_text": ""},
                {"page_num": 3, "ocr_status": "done",
                 "ocr_md_text": "第三章 合\n\n正文三。", "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "虚拟锚spine书", pages)
            files = _read_epub(p)
            opf = files["OEBPS/content.opf"].decode("utf-8")
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            import re
            manifest_chaps = set(re.findall(r'<item id="(chap-\d+)"', opf))
            spine_refs = set(re.findall(r'<itemref idref="(chap-\d+)"', opf))
            # EPUB3 合规：manifest 章与 spine 完全一致（虚拟锚也进 spine）
            self.assertEqual(manifest_chaps, spine_refs, "虚拟锚应进 spine（RSC-011 合规）")
            # 第二章 是虚拟锚，nav 里标 virtual class
            self.assertIn("第二章", nav)
            self.assertIn('class="virtual"', nav)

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

    def test_h3_nav_nested(self):
        """###（第X节，level 3）在 nav 嵌套到父章 <ol> 内。"""
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page_num": 1, "ocr_status": "done",
                 "ocr_md_text": "第一章 起\n\n第一节 探寻\n\n正文。\n\n第二节 野兽\n\n正文二。",
                 "ocr_text": ""},
            ]
            p = save_epub_output(tmp, "嵌套书", pages)
            files = _read_epub(p)
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            # 嵌套 <ol> 必须包在父 <li> 内：<li>...第一章 起...<ol>...<li>第一节...
            import re
            # 找「第一章 起」所在 li 后是否紧跟 <ol>（同一 li 内）
            m = re.search(r"<li>[^<]*<a[^>]*>第一章 起</a><ol>", nav)
            self.assertIsNotNone(m, "第一节 应嵌套在 第一章 的 <li><ol> 内")
            self.assertIn("第一节 探寻", nav)
            self.assertIn("第二节 野兽", nav)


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


class CircledNoteTests(unittest.TestCase):
    def test_circled_note_to_epub3_footnote(self):
        """圈号→noteref+footnote，xhtml 含 xmlns:epub。"""
        with tempfile.TemporaryDirectory() as tmp:
            # 真实 LaTeX 圈号（反斜杠+t）
            md = "第一章 起\n\nI. $\\textcircled{1}$供注释内容。后文。"
            pages = [{"page_num": 1, "ocr_status": "done",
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


class GenericInputTests(unittest.TestCase):
    """通用化：任何中文材料（纯文本/可复制件/现成文字）都能转 EPUB，不依赖 OCR 库。"""

    def test_save_epub_from_text_basic(self):
        """纯文本块 → EPUB 结构合法，且通用材料默认不误标教材语义块。"""
        from core.epub_generator import save_epub_from_text, EpubOptions
        with tempfile.TemporaryDirectory() as tmp:
            texts = [
                "第一章 开篇\n\n这是正文内容，包含【证候】这样的词不应被标成字段块。",
                "第二章 续篇\n\n更多正文。",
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
        """软标题开启：无「第X章」字眼但明显的居中短标题应被切章。"""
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
            nav = files["OEBPS/nav.xhtml"].decode("utf-8")
            self.assertIn("春日的庭院", nav)
            self.assertIn("秋夜的思绪", nav)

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


if __name__ == "__main__":
    unittest.main()
