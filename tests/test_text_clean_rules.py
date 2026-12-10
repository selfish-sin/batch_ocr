"""正文清洗与分栏/跨页规则测试（原 tests/test_epub_generator.py 中与 EPUB 无关的部分）。

EPUB 生成已于 2026-12-10 下线；这些用例只依赖 core.text_utils，继续守护清洗规则。
"""

import unittest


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
        """R6+R14：$\\textcircled{1}$ 无定义时回退成印刷体圈码 ①。"""
        from core.text_utils import clean_publish_markdown
        md = "I. $\\textcircled{1}$供注释。"
        out = clean_publish_markdown(md)
        self.assertIn("①供注释", out)
        self.assertNotIn("textcircled", out)
        self.assertNotIn("[^", out)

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
        self.assertIn("②", out)            # R6→R14：无定义的圈号回退成印刷体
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

