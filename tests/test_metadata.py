"""版权页元数据抽取的离线回归。

原则：宁可抽不到，不可抽错——错作者/错出版社写进 EPUB 后用户很难发现，
所以每条规则都要求上下文（标签、版权词、行长限制）。这里锁住边界。
"""
from __future__ import annotations

import unittest

from core.epub_generator import _build_opf
from core.generation.metadata import extract_metadata

_COPYRIGHT_PAGE = """\
中医内科学（第 3 版）

主 编：张伯礼
副主编：李明
人民卫生出版社

图书在版编目（CIP）数据

中医内科学 / 张伯礼主编. — 3 版. — 北京：人民卫生出版社，2020.6
ISBN 978-7-117-12345-6

2020 年 6 月第 3 版  2020 年 6 月第 1 次印刷
版权所有 侵权必究
"""


class ExtractMetadataTests(unittest.TestCase):
    def test_typical_copyright_page(self):
        meta = extract_metadata(_COPYRIGHT_PAGE)
        self.assertEqual(meta["publisher"], "人民卫生出版社")
        self.assertEqual(meta["year"], "2020")
        self.assertIn("978", meta["isbn"])
        # 「主 编：张伯礼」中间有空格，标签规则要认得
        self.assertIn("张伯礼", meta["author"])

    def test_author_suffix_form(self):
        meta = extract_metadata("伤寒论讲义\n\n刘渡舟 著\n\n上海科学技术出版社\n1999 年 8 月第 1 版")
        self.assertEqual(meta["author"], "刘渡舟")
        self.assertEqual(meta["publisher"], "上海科学技术出版社")
        self.assertEqual(meta["year"], "1999")

    def test_prose_is_not_a_copyright_page(self):
        """正文长句里出现出版社/年份不能抽——否则每本书都可能被塞错元数据。"""
        text = (
            "这一段讨论的是某学者在人民卫生出版社 2015 年出版的著作中所提出的观点，"
            "作者认为该说法值得商榷，并引用了另外三种文献进行对照分析。\n"
            "第二段继续展开论述，没有任何版权页特征。"
        )
        meta = extract_metadata(text)
        self.assertEqual(meta["author"], "")
        self.assertEqual(meta["publisher"], "")
        self.assertEqual(meta["year"], "")

    def test_empty_text_is_all_empty(self):
        meta = extract_metadata("")
        self.assertEqual(meta["author"], "")
        self.assertEqual(meta["publisher"], "")
        self.assertEqual(meta["year"], "")
        self.assertEqual(meta["isbn"], "")

    def test_author_label_is_not_mistaken_for_intro_heading(self):
        meta = extract_metadata("作者简介\n张三，某大学教授。")
        self.assertEqual(meta["author"], "")

    def test_out_of_range_year_is_ignored(self):
        meta = extract_metadata("出版说明\n本书数据截至 1899 年的时间范围。")
        self.assertEqual(meta["year"], "")


class OpfMetadataTests(unittest.TestCase):
    def _opf(self, **kwargs) -> str:
        return _build_opf("book-id", "测试书名", [], "2026-01-01T00:00:00Z", **kwargs)

    def test_publisher_and_date_are_written_when_given(self):
        opf = self._opf(publisher="人民卫生出版社", date="2020")
        self.assertIn("<dc:publisher>人民卫生出版社</dc:publisher>", opf)
        self.assertIn("<dc:date>2020</dc:date>", opf)

    def test_empty_publisher_and_date_are_omitted(self):
        """抽不到就不写，不用「未知」占位（阅读器书库里空比假值好）。"""
        opf = self._opf(publisher="", date=None)
        self.assertNotIn("<dc:publisher>", opf)
        self.assertNotIn("<dc:date>", opf)

    def test_creator_still_works(self):
        opf = self._opf(creator="张伯礼")
        self.assertIn("<dc:creator>张伯礼</dc:creator>", opf)


if __name__ == "__main__":
    unittest.main()


class TestCipAuthor:
    """CIP 著录行：作者与译者分开，译者不得冒充作者（2026-12-08《胡塞尔》回归）。"""

    def test_cip_author_and_translator(self):
        from core.generation.metadata import extract_metadata
        text = ("现象学和科学基础/（德）胡塞尔（Husserl，E.）著；李幼蒸译．—北京：中国\n"
                "人民大学出版社，2013.10\n"
                "ISBN 978-7-300-18254-4\n"
                "中国版本图书馆 CIP 数据核字（2013）第 246540 号")
        meta = extract_metadata(text)
        assert meta["author"] == "胡塞尔"
        assert meta["contributor"] == "李幼蒸"

    def test_plain_author_suffix_form(self):
        from core.generation.metadata import extract_metadata
        meta = extract_metadata("[斯洛文尼亚] 斯拉沃热·齐泽克 著\n吴静 译\n南京大学出版社 2019 年")
        assert meta["author"] == "斯拉沃热·齐泽克"
        assert meta["contributor"] == "吴静"
