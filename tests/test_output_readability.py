"""MinerU 作主引擎后的**输出可读性**与日志表达回归（2026-10-10）。

背景：MinerU 换主引擎后首次整批实跑（27学霸笔记·中内科学，162 页全成功），
但成品有两个用户可见的问题：

1. **方剂对照表被拍扁成一行几千字**——MinerU 返回的是规整 HTML 表格，
   而出版清洗的 R4 规则只去标签、不留结构，`<table><tr><td>` 被剥掉后
   所有单元格首尾相接。内容一个字没丢，但完全不可读。
2. **正文混入乱码标记**——MinerU 的图片是**裸路径** `images/<hash>.jpg`
   （不是 markdown 的 `![](x)` 语法，死链规则清不掉），表格占位标记
   `complex_table` 常与 `</table>` 粘连。

另：GUI 进度静默时的心跳原本每 10s 刷一行「等待响应 Ns」，零信息量。
"""

import os
import tempfile
import unittest

from core.mineru_api import _strip_mineru_marks
from core.text_utils import clean_publish_markdown, html_table_to_markdown

# 取自真实产出（27学霸笔记—中医内科学 第 3 页）的结构形态
REAL_TABLE_HTML = (
    "第五部分 中医内科学 笔记\n\n"
    "images/c06a7d8ee56bcd4e3d7512ddd06a9af4a910725adcf3d713011da85fcab309dc.jpg"
    "<table><tr><td>病名</td><td>分类</td><td>证型</td><td>治法</td></tr>"
    "<tr><td rowspan=\"8\">感冒</td><td>风寒束表</td>"
    "<td>辛温解表,宣肺散寒</td><td>荆防败毒散</td></tr>"
    "<tr><td>风热犯表</td><td>辛凉解表,疏风清热</td><td>银翘散</td></tr>"
    "</table>complex_table"
)


class HtmlTableToMarkdownTests(unittest.TestCase):
    def test_table_becomes_row_per_line(self):
        out = html_table_to_markdown(REAL_TABLE_HTML)
        table_lines = [l for l in out.splitlines() if l.startswith("|")]
        # 表头 + 分隔行 + 2 行数据 = 4 行，且每行独立成行
        self.assertGreaterEqual(len(table_lines), 4)
        self.assertRegex(table_lines[1], r"^\|( --- \|)+$")
        for line in table_lines[2:]:
            self.assertGreater(line.count("|"), 2, "每行必须保持列分隔，不能糊成一行")

    def test_cells_are_separated_not_concatenated(self):
        """核心诉求：相邻单元格的文字不能首尾相接。"""
        out = html_table_to_markdown(
            "<table><tr><td>感冒</td><td>风寒束表</td></tr></table>")
        self.assertIn("| 感冒 | 风寒束表 |", out)

    def test_cell_pipe_is_escaped(self):
        out = html_table_to_markdown("<table><tr><td>a|b</td><td>c</td></tr></table>")
        self.assertIn("a\\|b", out)

    def test_non_table_text_untouched(self):
        src = "普通正文段落。\n\n第二段。"
        self.assertEqual(html_table_to_markdown(src), src)

    def test_degenerate_table_left_alone(self):
        """只有一列的结构怪表格不硬转，交给后续去标签流程。"""
        src = "<table><tr><td>只有一个格子</td></tr></table>"
        self.assertEqual(html_table_to_markdown(src), src)


# 真实结构（27学霸笔记—中医内科学 第 3 页，截前三行）：表头「代表方」colspan=2，
# 首行「病名/分类」rowspan=8。按 <td> 出现顺序直接拼接，第 2 行起的「证型」
# 会顶到「病名」列上，整表列左移——读出来的病证对应关系是错的。
REAL_SPAN_TABLE = (
    "<table>"
    "<tr><td>病名</td><td>分类</td><td>证型</td><td>治法</td>"
    "<td colspan=\"2\">代表方</td></tr>"
    "<tr><td rowspan=\"8\">肺胀</td><td rowspan=\"8\"></td><td>外寒内饮</td>"
    "<td>温肺散寒</td><td colspan=\"2\">小青龙汤</td></tr>"
    "<tr><td>痰浊壅肺</td><td>化痰降气</td><td colspan=\"2\">三子养亲汤</td></tr>"
    "</table>"
)


class MergedCellExpansionTests(unittest.TestCase):
    def test_columns_stay_aligned(self):
        out = html_table_to_markdown(REAL_SPAN_TABLE)
        divider = [l for l in out.splitlines() if l.startswith("|")]
        self.assertEqual(len({l.count("|") for l in divider}), 1,
                         "每行竖线数必须一致，否则列错位")

    def test_rowspan_label_repeats_downward(self):
        """跨行标签要向下重复：TXT 这类纯文本里只留首行等于内容缺失。"""
        out = html_table_to_markdown(REAL_SPAN_TABLE)
        data = [l for l in out.splitlines() if l.startswith("|") and "---" not in l]
        self.assertEqual(len(data), 3, "表头 + 2 数据行")
        for line in data[1:]:
            self.assertIn("肺胀", line, "每行都要带上级分类，不能只留首行")
        self.assertIn("痰浊壅肺", data[2])
        self.assertIn("外寒内饮", data[1])

    def test_cleaned_output_keeps_alignment(self):
        """走完整出版清洗后列仍要对齐（R4 去标签不能再把表格拍扁）。"""
        out = clean_publish_markdown(REAL_SPAN_TABLE)
        table_lines = [l for l in out.splitlines() if l.startswith("|")]
        self.assertGreaterEqual(len(table_lines), 4)
        self.assertEqual(len({l.count("|") for l in table_lines}), 1)


class CleanPublishKeepsTablesReadableTests(unittest.TestCase):
    def test_table_not_flattened_into_one_line(self):
        out = clean_publish_markdown(REAL_TABLE_HTML)
        table_lines = [l for l in out.splitlines() if l.startswith("|")]
        self.assertGreaterEqual(len(table_lines), 4)
        # 绝不能出现「病名分类证型治法」这种单元格粘连的形态
        self.assertNotIn("病名分类证型治法", out)

    def test_cloud_image_path_removed(self):
        out = clean_publish_markdown(REAL_TABLE_HTML)
        self.assertNotIn("images/", out)
        self.assertNotRegex(out, r"[0-9a-f]{32,}")

    def test_table_marker_removed(self):
        out = clean_publish_markdown(REAL_TABLE_HTML)
        self.assertNotIn("complex_table", out)
        self.assertNotIn("simple_table", out)

    def test_idempotent(self):
        once = clean_publish_markdown(REAL_TABLE_HTML)
        self.assertEqual(clean_publish_markdown(once), once)


class MineruSourceMarksTests(unittest.TestCase):
    """入库前就清掉（源头治理）：存量靠清洗层兜，新数据不再进库。"""

    def test_strips_bare_image_path_and_markers(self):
        cleaned = _strip_mineru_marks(REAL_TABLE_HTML)
        self.assertNotIn("images/", cleaned)
        self.assertNotIn("complex_table", cleaned)

    def test_keeps_table_markup(self):
        """只清标记，不能把 HTML 表格本身也清掉（表格由下游转 markdown）。"""
        cleaned = _strip_mineru_marks(REAL_TABLE_HTML)
        self.assertIn("<table>", cleaned)

    def test_idempotent(self):
        once = _strip_mineru_marks(REAL_TABLE_HTML)
        self.assertEqual(_strip_mineru_marks(once), once)


class HeartbeatCadenceTests(unittest.TestCase):
    def test_heartbeat_is_sparse_and_lengthening(self):
        """心跳要稀疏且拉长间隔：原先每 10s 一行、连刷 6 次，是纯噪音。"""
        from gui import BatchOCRGUI
        ticks = sorted(BatchOCRGUI._HEARTBEAT_TICKS)
        self.assertTrue(ticks)
        self.assertGreaterEqual(ticks[0], 3, "至少 30s 才第一次提示")
        for prev, cur in zip(ticks, ticks[1:]):
            self.assertGreater(cur, prev, "间隔必须单调拉长，不能等频刷屏")

    def test_heartbeat_never_goes_silent_after_240s(self):
        """240s 后每 60s 续报：用户反馈「后边没秒数了，不知道还在不在等」。"""
        from gui import BatchOCRGUI
        self.assertTrue(BatchOCRGUI._heartbeat_due(24))
        self.assertTrue(BatchOCRGUI._heartbeat_due(30))
        self.assertTrue(BatchOCRGUI._heartbeat_due(36))
        self.assertFalse(BatchOCRGUI._heartbeat_due(31))
        self.assertFalse(BatchOCRGUI._heartbeat_due(35))

    def test_cloud_stage_recognized(self):
        """主引擎的云端解析阶段要被识别成独立状态，否则只能刷无信息的秒数。"""
        from gui import BatchOCRGUI
        src = __import__("inspect").getsource(BatchOCRGUI._parse_status)
        self.assertIn("云端解析", src)


class XiaomiTableDialectTests(unittest.TestCase):
    """本地引擎（Xiaomi-OCR-0）的扁平表格方言 → markdown 表格（R3.6）。

    实测 27学霸笔记—中医基础理论 / 方剂学：MinerU 没返回的页由本地兜底接手，
    整页是 `&lt;fcel&gt;基本概念&lt;fcel&gt;阴阳的特性&lt;fcel&gt;…&lt;lcel&gt;&lt;nl&gt;`
    这种实体码，MD 里原样印出来、TXT 里印成 `<fcel>`——用户看到的就是乱码。
    """

    # 字面形态（adapter 现场清洗时见到的）
    RAW = ("<fcel>基本概念<fcel>阴阳的特性<nl>"
           "<fcel>阴阳学说<fcel>对立制约<lcel><nl>")
    # 存量形态（R12 转义后落库，从缓存重输出只能见到这种）
    ESCAPED = ("&lt;fcel&gt;基本概念&lt;fcel&gt;阴阳的特性&lt;nl&gt;"
               "&lt;fcel&gt;阴阳学说&lt;fcel&gt;对立制约&lt;lcel&gt;&lt;nl&gt;")

    def _clean(self, text):
        return clean_publish_markdown(text)

    def test_literal_form_becomes_markdown_table(self):
        out = self._clean(self.RAW)
        self.assertNotIn("<fcel>", out)
        self.assertNotIn("<nl>", out)
        rows = [l for l in out.splitlines() if l.strip().startswith("|")]
        self.assertEqual(len(rows), 3, "表头 + 分隔行 + 1 行数据")
        self.assertIn("| 基本概念 | 阴阳的特性 |", rows[0])
        self.assertIn("| 阴阳学说 | 对立制约 |", rows[2])

    def test_escaped_legacy_form_also_converted(self):
        """存量页是 &lt;fcel&gt;：不清的话「从缓存重输出」还是乱码。"""
        out = self._clean(self.ESCAPED)
        self.assertNotIn("&lt;fcel&gt;", out)
        self.assertNotIn("fcel", out)
        self.assertIn("| 基本概念 | 阴阳的特性 |", out)

    def test_both_forms_give_same_table(self):
        self.assertEqual(self._clean(self.RAW), self._clean(self.ESCAPED))

    def test_empty_cell_keeps_column_position(self):
        """空单元格占位要保留：否则该行后面的列整体左移、内容对错栏。"""
        out = self._clean("<fcel>a<fcel>b<lcel><nl><fcel>c<fcel>d<fcel>e<nl>")
        rows = [l for l in out.splitlines() if l.strip().startswith("|")]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0].count("|"), rows[2].count("|"),
                         "各行竖线数必须一致（markdown 表格必须等宽）")

    def test_single_column_falls_back_to_text(self):
        """只有一列时不假装成表格（否则正文被塞进无意义的一列表）。"""
        out = self._clean("<fcel>第一段<nl><fcel>第二段<nl>")
        self.assertNotIn("| --- |", out)
        self.assertIn("第一段", out)
        self.assertIn("第二段", out)

    def test_plain_text_without_tokens_untouched(self):
        plain = "普通正文，没有任何标记。\n第二行。"
        self.assertEqual(self._clean(plain).rstrip("\n"), plain)

    def test_idempotent(self):
        once = self._clean(self.ESCAPED)
        self.assertEqual(self._clean(once), once)


class OwnImageRefTests(unittest.TestCase):
    """图片交付的清洗口径：**自己人要交付的图保留，别人的残留死链照旧清掉**。

    R3/R3.5b 原本无条件删掉所有 markdown 图片语法与裸 `images/...` 路径——那是
    「清死链」；现在 md 里会出现**真的会交付**的引用 `![](images/<sha256>.<ext>)`，
    一刀切就会把图在成品里擦掉。判别靠形态：MinerU 的图片名就是内容哈希（64 位
    十六进制），符合的是自有引用，其余仍是死链。
    """

    SHA = "a" * 64
    OWN = f"images/{SHA}.jpg"

    def test_own_ref_survives_cleaning(self):
        md = f"前文\n\n![]({self.OWN})\n\n图 1-1 示意图\n\n后文"
        out = clean_publish_markdown(md)
        self.assertIn(f"![]({self.OWN})", out)
        self.assertIn("后文", out)

    def test_foreign_ref_dropped_without_empty_syntax(self):
        """非哈希名的图片引用仍是死链：整条删掉，不能留下 `![]()` 壳子。"""
        md = "前文\n\n![](images/not-a-hash.jpg)\n\n![](imgs/leftover.jpg)\n\n后文"
        out = clean_publish_markdown(md)
        self.assertNotIn("images/", out)
        self.assertNotIn("![", out)
        self.assertIn("前文", out)
        self.assertIn("后文", out)

    def test_bare_path_next_to_table_still_removed(self):
        """解析成功的表旁边那张裸路径裁剪图不是引用语法，照旧当残留清掉。"""
        out = clean_publish_markdown(REAL_TABLE_HTML)
        self.assertNotIn("images/", out)

    def test_cleaning_is_idempotent_with_own_ref(self):
        md = f"前文\n\n![]({self.OWN})\n\n后文"
        once = clean_publish_markdown(md)
        self.assertEqual(clean_publish_markdown(once), once)

    def test_strip_cloud_marks_keeps_own_ref(self):
        """入库前清理与清洗层共用一份实现，否则引用总有一处被擦掉。"""
        md = f"![]({self.OWN})\n\nimages/deadbeef.jpg\n\ncomplex_table"
        out = _strip_mineru_marks(md)
        self.assertIn(f"![]({self.OWN})", out)
        self.assertNotIn("deadbeef", out)
        self.assertNotIn("complex_table", out)

    def test_own_image_names_filters_non_hash(self):
        from core.text_utils import own_image_names
        md = (f"![]({self.OWN})\n![](images/other.png)\n"
              f"![]({self.OWN})")  # 重复只算一次
        self.assertEqual(own_image_names(md), [self.OWN])

    def test_rewrite_own_image_refs_drops_unresolved(self):
        from core.text_utils import rewrite_own_image_refs
        md = f"![图注]({self.OWN})\n\n![](images/{'b' * 64}.png)"
        out = rewrite_own_image_refs(
            md, lambda n: f"../Images/{n.split('/')[-1]}" if n == self.OWN else None)
        self.assertIn(f"![](../Images/{self.SHA}.jpg)", out)
        self.assertNotIn("b" * 64, out)
        self.assertEqual(out.count("!["), 1, "找不到文件的引用必须整条删掉，不留空壳")


if __name__ == "__main__":
    unittest.main()