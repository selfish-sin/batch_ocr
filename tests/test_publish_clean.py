"""出版清洗规则回归（2026-12-04 审查修复）。

覆盖三类「静默吃正文」缺陷：
- R4 把 `设 a<b 且 c>d` 当 `<b 且 c>` 标签删掉；
- R1 把含 metadata 的中文正文标题整行删掉；
- R10 把 Windows 路径与代码转义里的反斜杠当 LaTeX 命令删掉。
"""

from core.text_utils import clean_publish_markdown


class TestHtmlTagNotEatComparisons:
    def test_bare_comparison_survives(self):
        assert "a<b" in clean_publish_markdown("设 a<b 且 c>d 时成立")

    def test_comparison_keeps_both_sides(self):
        out = clean_publish_markdown("设 a<b 且 c>d 时成立")
        assert "设 a" in out and "d 时成立" in out

    def test_real_tags_still_stripped(self):
        out = clean_publish_markdown('<div class="x">段落</div>')
        assert "段落" in out and "<div" not in out

    def test_anchor_and_img_still_stripped(self):
        out = clean_publish_markdown('<a href="p1">链接</a> <img width="10">')
        assert "链接" in out and "<a" not in out and "<img" not in out

    def test_unclosed_sub_still_stripped(self):
        # OCR 常见的未闭合 <sub> 必须继续清掉（否则整章降级纯文本）
        out = clean_publish_markdown("K<sub>n</sub> 与 X<sup>2</sup>")
        assert "<sub>" not in out and "<sup>" not in out


class TestSourceMetaLines:
    def test_english_meta_line_dropped(self):
        out = clean_publish_markdown(
            "attachments. Some stats (number of pages: 12)\n正文第一段")
        assert out.strip() == "正文第一段"

    def test_chinese_heading_with_metadata_word_kept(self):
        out = clean_publish_markdown("## Metadata 管理\n正文内容")
        assert "Metadata 管理" in out and "正文内容" in out

    def test_body_sentence_mentioning_metadata_kept(self):
        out = clean_publish_markdown("文件的 metadata 字段需要单独说明。")
        assert "metadata" in out


class TestLatexResidueBoundaries:
    def test_windows_path_survives(self):
        out = clean_publish_markdown(r"路径 C:\Users\name 下")
        assert "Users" in out and "name" in out

    def test_config_path_survives(self):
        out = clean_publish_markdown(r"配置在 D:\projects\batch_ocr\config.yaml")
        assert "batch_ocr" in out and "config.yaml" in out

    def test_bare_latex_word_kept(self):
        assert "latex" in clean_publish_markdown("这种 latex 材质很好")

    def test_real_latex_command_not_left_bare(self):
        # 要么清掉，要么被定界成 $..$ 交给 MathML——绝不能留裸 \alpha 进正文
        out = clean_publish_markdown(r"前文 \alpha 后文")
        assert "\\alpha" not in out or "$\\alpha$" in out


class TestIdempotent:
    def test_second_pass_stable(self):
        src = "设 a<b 且 c>d。\n\n## Metadata 管理\n路径 C:\\Users\\name"
        once = clean_publish_markdown(src)
        assert clean_publish_markdown(once) == once
