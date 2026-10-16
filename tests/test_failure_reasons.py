"""失败原因归因：把「为什么坏」从日志区搬到任务行和结算页（坑点 51）。

起因（2026-10-16 用户原话）：「尽量把所有的失败原因都标注上，之前往往就是
日志前面出现的错误」——末梢那句「文本识别异常」是症状，病根在更早的行里。
所以归因按时间序全量留存，**第一条即根因**，不做「只留最后一条」的覆盖。

这些用例守三件事：根因排在最前、不因归因层数多而丢、没归到也必须显式
写「原因未捕获」而不是静默省略。
"""

import unittest

import gui
from gui import (fail_advice, format_failed_lines, record_file_reason,
                 settlement_snapshot)
from main import _fail_reason, _page_hint


class RecordFileReasonTests(unittest.TestCase):
    def test_earliest_reason_stays_first(self):
        """核心不变量：最早的（根因）必须在最前。"""
        store = {}
        record_file_reason(store, "a.pdf", "块失败：上传超时")
        record_file_reason(store, "a.pdf", "文本识别异常: PDF 页数为 0")
        self.assertEqual(store["a.pdf"][0], "块失败：上传超时")

    def test_dedup_and_cap(self):
        store = {}
        for i in range(12):
            record_file_reason(store, "a.pdf", f"原因{i}")
        record_file_reason(store, "a.pdf", "原因0")   # 重复不再加
        self.assertEqual(len(store["a.pdf"]), 8)
        self.assertEqual(store["a.pdf"][0], "原因0")

    def test_blank_and_missing_are_ignored(self):
        store = {}
        self.assertEqual(record_file_reason(store, "", "x"), [])
        self.assertEqual(record_file_reason(store, "a.pdf", "   "), [])
        self.assertEqual(store, {})

    def test_whitespace_collapsed(self):
        store = {}
        record_file_reason(store, "a.pdf", "多  行\n文本")
        self.assertEqual(store["a.pdf"], ["多 行 文本"])


class FailAdviceTests(unittest.TestCase):
    def test_known_causes_get_actionable_advice(self):
        cases = {
            "PDF 读出 0 页——多半是下载还没下完": "重新导入",
            "今日额度已用完": "额度",
            "MinerU 块失败 [1-190]: 上传超时": "重跑",
            "401 Unauthorized": "Key",
        }
        for reason, want in cases.items():
            self.assertTrue(fail_advice(reason), f"未给建议：{reason}")
            self.assertIn(want, fail_advice(reason))

    def test_unknown_reason_gets_no_advice(self):
        """不硬凑建议：猜错建议比没建议更糟。"""
        self.assertEqual(fail_advice("量子纠缠态退相干"), "")


class FormatFailedLinesTests(unittest.TestCase):
    def test_shows_all_reasons_with_advice(self):
        failed = [("a.pdf", "error")]
        reasons = {"a.pdf": ["MinerU 额度用尽", "块失败：上传超时"]}
        lines = format_failed_lines(failed, reasons)
        joined = "\n".join(lines)
        self.assertIn("a.pdf", joined)
        self.assertIn("额度", joined)
        self.assertIn("块失败", joined)
        self.assertIn("→", joined)

    def test_missing_reason_is_explicit_not_silent(self):
        """没归到原因也要写出来——静默不写就回到「用户不知道怎么了」。"""
        lines = format_failed_lines([("b.pdf", "error")], {})
        self.assertTrue(any("原因未捕获" in ln for ln in lines), lines)

    def test_reason_count_surfaced_and_truncated(self):
        reasons = {"a.pdf": [f"原因{i}" for i in range(6)]}
        lines = format_failed_lines([("a.pdf", "error")], reasons)
        joined = "\n".join(lines)
        self.assertIn("6 条原因", joined)
        self.assertIn("另有 3 条", joined)

    def test_book_overflow_noted(self):
        failed = [(f"b{i}.pdf", "error") for i in range(8)]
        self.assertTrue(any("未列出" in ln for ln in format_failed_lines(failed, {})))

    def test_empty_failed_is_safe(self):
        self.assertEqual(format_failed_lines([], {}), [])


class SettlementSnapshotReasonsTests(unittest.TestCase):
    def test_reasons_are_copied_not_aliased(self):
        """快照必须定格：后续再改 live dict 不能污染已弹出的结算页。"""
        live = {"a.pdf": ["原因1"]}
        snap = settlement_snapshot([("a.pdf", "error")], {"a.pdf": "p"}, None,
                                   [], reasons=live)
        live["a.pdf"].append("原因2")
        self.assertEqual(snap["reasons"]["a.pdf"], ["原因1"])

    def test_backward_compatible_without_reasons(self):
        snap = settlement_snapshot([("a.pdf", "error")], {"a.pdf": "p"}, None, [])
        self.assertEqual(snap["reasons"], {})


class LogPrefixTests(unittest.TestCase):
    """日志行前缀清洗——旧正则只匹配纯时间戳，带日期的日志行从未被清洗。"""

    def test_strips_date_time_level_logger(self):
        raw = ("10-16 12:45:35 [ERROR] __main__: 文本识别异常: "
               "PDF 页数为 0（文件残缺或损坏？）: C:/x.pdf")
        self.assertEqual(
            gui._strip_log_prefix(raw),
            "文本识别异常: PDF 页数为 0（文件残缺或损坏？）: C:/x.pdf")

    def test_strips_time_only_prefix(self):
        self.assertEqual(gui._strip_log_prefix(
            "12:45:35 [WARNING] core.mineru_api: 块失败"), "块失败")

    def test_non_log_line_untouched(self):
        self.assertEqual(gui._strip_log_prefix("普通一行"), "普通一行")

    def test_stripped_reason_still_matches_advice(self):
        """清洗后仍要能命中建议表（否则时间戳噪音会打断匹配）。"""
        raw = "10-16 12:45:35 [ERROR] __main__: PDF 页数为 0（文件残缺或损坏？）"
        self.assertIn("重新导入", gui.fail_advice(gui._strip_log_prefix(raw)))


class MainReasonHelperTests(unittest.TestCase):
    def test_strips_internal_prefix(self):
        self.assertEqual(_fail_reason("run_recognize: PDF 页数为 0"),
                         "PDF 页数为 0")

    def test_first_line_only_and_truncated(self):
        s = _fail_reason("第一行\nTraceback ...\n  File ...")
        self.assertEqual(s, "第一行")
        self.assertLessEqual(len(_fail_reason("x" * 500)), 200)

    def test_empty_inputs(self):
        self.assertEqual(_fail_reason(), "")
        self.assertEqual(_fail_reason(None, ""), "")

    def test_page_hint_ranges(self):
        self.assertEqual(_page_hint([1, 2, 3, 7]), "1-3、7")
        self.assertEqual(_page_hint([]), "")
        # 连续页码算「一段」，不按页数截断：800 页连成一段要显示 1-800
        self.assertEqual(_page_hint(list(range(1, 801))), "1-800")
        # 段数超上限才折叠（隔页分布才是碎段场景）
        self.assertIn("共", _page_hint(list(range(1, 40, 2))))


class GuiRenderedLineTests(unittest.TestCase):
    """结算页渲染路径的形状断言（不建 Tk 窗口）。"""

    def test_failed_block_includes_reasons(self):
        snap = settlement_snapshot(
            [("a.pdf", "error"), ("b.pdf", "skipped")],
            {"a.pdf": "p1", "b.pdf": "p2"}, None, [],
            reasons={"a.pdf": ["PDF 页数为 0（文件残缺或损坏？）"]})
        failed = [n for n, _ in snap["failed"]]
        self.assertEqual(failed, ["a.pdf", "b.pdf"])
        lines = format_failed_lines(snap["failed"], snap["reasons"])
        self.assertTrue(any("页数为 0" in ln for ln in lines))

    def test_module_exposes_helpers(self):
        for name in ("fail_advice", "format_failed_lines",
                     "record_file_reason", "settlement_snapshot"):
            self.assertTrue(callable(getattr(gui, name)), name)


if __name__ == "__main__":
    unittest.main()
