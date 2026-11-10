"""存量成品体检脚本的离线回归（只读，不碰生产 output 目录）。

覆盖：坑点 51 的连续块重复、坑点 44 的整行复读、坑点 37/42/46 的清洗残留、
自有图片引用与死链的区分、识别未完成标记、空壳、读失败不静默吞掉。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("audit_books", ROOT / "scripts" / "audit_books.py")
ab = importlib.util.module_from_spec(_spec)
# dataclass 在解析字段类型时会查 sys.modules[cls.__module__]，动态加载必须注册
sys.modules[_spec.name] = ab
assert _spec.loader is not None
_spec.loader.exec_module(ab)


def _lines(n: int, prefix: str = "正文") -> str:
    return "\n".join(f"{prefix}第 {i} 行有各自不同的内容，不会重复。" for i in range(1, n + 1))


class RepeatedContentTests(unittest.TestCase):
    def test_non_overlapping_block_repeat_is_detected(self):
        """坑点 51：云端一页吞后几页 → 同一 6 行块在成品里出现两次。"""
        block = "\n".join(f"段落 {i} 的具体内容" for i in range(6))
        text = block + "\n" + block
        result = ab.scan_markdown(text)
        self.assertEqual(result["repeated_blocks"], 1)
        self.assertEqual(result["repeated_blocks_at"], [7])

    def test_normal_prose_has_no_false_positive(self):
        result = ab.scan_markdown(_lines(30))
        self.assertEqual(result["repeated_blocks"], 0)
        self.assertEqual(result["repeated_lines"], 0)
        self.assertFalse(result["empty_shell"])

    def test_repetition_loop_line_is_detected(self):
        """坑点 44：整页车轱辘话残留到成品。"""
        one = "这一句话足够长，用来模拟模型自回归复读机反复输出同样内容的情形。"
        text = "\n".join([one] * 20 + ["收尾一句不同的话"])
        self.assertEqual(ab.scan_markdown(text)["repeated_lines"], 1)

    def test_table_header_and_toc_repeats_are_ignored(self):
        """实跑 376 本发现的误报：试卷表头、书签篇名都是合法重复。"""
        text = "\n".join(
            ["| 得分 | 评卷人 |"] * 30
            + ["第七篇  内分泌和代谢性疾病"] * 25
            + [f"第 {i} 题的题干内容各不相同。" for i in range(20)]
        )
        self.assertEqual(ab.scan_markdown(text)["repeated_lines"], 0)


class TemplateLineRepeatTests(unittest.TestCase):
    """教材模板行（【…】小标题、「一、」序号标题）每节固定出现，6 行整块
    相同几乎全是模板而非内容重复——中西医结合内科学 98 个「重复块」全是这种，
    不排除会把教材书批量刷成需复核（坑点 54 同款教训）。"""

    def test_template_block_not_counted_as_repeat(self):
        block = "\n".join(["【实验室及其他检查】", "一、诊断", "二、鉴别诊断",
                           "【治疗】", "1. 诊断", "三、并发症"])
        text = block + "\n" + block + "\n" + _lines(20)
        self.assertEqual(ab.scan_markdown(text)["repeated_blocks"], 0)

    def test_real_prose_repeat_still_detected(self):
        block = "\n".join(
            f"Paragraph {i} with substantive prose long enough to avoid template heuristics."
            for i in range(6)
        )
        text = block + "\n" + block + "\n" + _lines(20)
        self.assertEqual(ab.scan_markdown(text)["repeated_blocks"], 1)

    def test_real_repeat_with_few_template_lines_still_detected(self):
        """真实重复块夹一两行小标题时不能被模板判据吃掉。"""
        block = "\n".join(["【临床表现】", "患者反复咳嗽咳痰十年，加重伴气促两周。",
                           "查体双肺可闻及散在湿啰音，心率齐。", "【辅助检查】",
                           "血常规示白细胞升高，中性粒细胞比例增高。",
                           "胸部影像学提示双下肺纹理增粗紊乱。"])
        text = block + "\n" + block + "\n" + _lines(20)
        self.assertEqual(ab.scan_markdown(text)["repeated_blocks"], 1)

    def test_chapter_heading_is_not_template_line(self):
        """「第一章 绪论」是章标题，不能被序号模板判据吃掉。"""
        self.assertFalse(ab.is_template_line("第一章 绪论"))
        self.assertTrue(ab.is_template_line("一、诊断"))
        self.assertTrue(ab.is_template_line("【治疗】"))


class SymbolNoiseTests(unittest.TestCase):
    """纯符号行与 1~2 字碎片不算内容——谢林著作集 56 处「重复块」全是
    6 个 `•`，中药学旧副本 19 处全是表格列拆出来的短碎片（11-10 实跑）。"""

    def test_bullet_only_block_not_counted(self):
        block = "\n".join(["•"] * 6)
        text = block + "\n" + block + "\n" + block + "\n" + _lines(20)
        self.assertEqual(ab.scan_markdown(text)["repeated_blocks"], 0)

    def test_short_fragment_block_not_counted(self):
        block = "\n".join(["现值", "未来现", "金流量", "现值", "未来现", "金流量"])
        text = block + "\n" + block + "\n" + _lines(20)
        self.assertEqual(ab.scan_markdown(text)["repeated_blocks"], 0)

    def test_real_content_mixed_with_symbols_still_detected(self):
        """真实重复块里夹两行项目符号时仍要检出（只有过半无内容才跳过）。"""
        block = "\n".join(["•", "患者反复咳嗽咳痰十年，加重伴气促两周。", "•",
                           "查体双肺可闻及散在湿啰音，心率齐。",
                           "血常规示白细胞升高，中性粒细胞比例增高。",
                           "胸部影像学提示双下肺纹理增粗紊乱。"])
        text = block + "\n" + block + "\n" + block + "\n" + _lines(20)
        self.assertEqual(ab.scan_markdown(text)["repeated_blocks"], 2)


class ResidueTests(unittest.TestCase):
    def test_four_residue_kinds_are_reported(self):
        text = ("<table><tr><td>证型</td></tr></table>\n"
                "complex_table simple_table\n"
                "&lt;fcel&gt;黄芪&lt;lcel&gt;\n"
                "images/deadbeef.jpg 是裸路径\n" + _lines(20))
        residues = ab.scan_markdown(text)["residues"]
        for key in ("html_table", "table_marks", "xiaomi_dialect", "bare_image_path"):
            self.assertGreater(residues.get(key, 0), 0, key)

    def test_own_image_reference_is_not_a_bare_path(self):
        text = "![](images/0123456789abcdef.jpg)\n" + _lines(20)
        result = ab.scan_markdown(text)
        self.assertNotIn("bare_image_path", result["residues"])
        self.assertEqual(result["dead_image_refs"], 1)  # images_dir 未提供 → 视作死链


class DeliveryMarkTests(unittest.TestCase):
    def test_incomplete_marks_are_counted(self):
        text = ("⚠️ 识别失败（页 12）\n"
                "--- 第 13 页 [识别失败] ---\n"
                "--- 第 14 页 [未处理] ---\n" + _lines(20))
        self.assertEqual(ab.scan_markdown(text)["incomplete_marks"], 3)

    def test_empty_shell_is_flagged(self):
        result = ab.scan_markdown("# 书名\n\n正文一句话")
        self.assertTrue(result["empty_shell"])

    def test_scan_file_reports_unreadable_instead_of_silently_skipping(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "books" / "markdown"
            bad.mkdir(parents=True)
            finding = ab.scan_file(bad)  # 目录当文件读 → OSError
        self.assertEqual(finding.severity, "unreadable")
        self.assertTrue(finding.details)


class ScanBooksTests(unittest.TestCase):
    def _make_book(self, root: Path, name: str, text: str) -> None:
        md = root / "books" / "markdown"
        md.mkdir(parents=True, exist_ok=True)
        (md / f"{name}.md").write_text(text, encoding="utf-8")

    def test_end_to_end_report_and_json(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_book(root, "clean", _lines(30))
            block = "\n".join(f"重复段落 {i}" for i in range(6))
            # 6 块相同 → 5 处重复，越过 review 阈值
            self._make_book(root, "dirty", "\n".join([block] * 6) + "\n" + _lines(20))

            findings = ab.scan_books(root)
            self.assertEqual(len(findings), 2)
            review = [f for f in findings if f.severity == "review"]
            self.assertEqual([f.name for f in review], ["dirty"])

            self.assertEqual(ab.main(["--output-dir", str(root), "--no-write"]), 0)
            self.assertEqual(ab.main(["--output-dir", str(root), "--top", "1"]), 0)
            txt = (root / "quality_audit" / "books_audit.txt").read_text(encoding="utf-8")
            data = json.loads((root / "quality_audit" / "books_audit.json").read_text(encoding="utf-8"))
        self.assertIn("[REVIEW] dirty", txt)
        self.assertIn("[OK] clean", txt)
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["review"], 1)
        self.assertEqual(data["warn"], 0)
        self.assertEqual(data["findings"][1]["repeated_blocks"], 5)
        self.assertEqual(data["unfinished"], [])  # 无 DB → 空清单，不是缺键

    def test_single_repeat_block_is_warn_not_review(self):
        """1~2 处重复常是合法重复，不能把一半的书刷成需复核。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            block = "\n".join(f"段落内容 {i}" for i in range(6))
            self._make_book(root, "suspect", block + "\n" + block + "\n" + _lines(20))
            (finding,) = ab.scan_books(root)
        self.assertEqual(finding.repeated_blocks, 1)
        self.assertEqual(finding.severity, "warn")
        self.assertTrue(any("提示" in d for d in finding.details))


def _mini_db(db_path: Path, rows: list[dict], pages: dict[int, list[str]] | None = None):
    """建最小 schema 的 DB（audit 只读这几列，不需要完整 core.database）。"""
    import sqlite3
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, filename TEXT,"
                " status TEXT, total_pages INTEGER, processed_pages INTEGER,"
                " error_msg TEXT)")
    for i, r in enumerate(rows, 1):
        con.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?)",
                    (i, r.get("path"), r["filename"], r["status"],
                     r.get("total_pages", 0), r.get("processed_pages", 0),
                     r.get("error_msg")))
    con.execute("CREATE TABLE pages (id INTEGER PRIMARY KEY, file_id INTEGER,"
                " page_num INTEGER, ocr_status TEXT)")
    for fid, statuses in (pages or {}).items():
        for pn, st in enumerate(statuses, 1):
            con.execute("INSERT INTO pages (file_id, page_num, ocr_status)"
                        " VALUES (?,?,?)", (fid, pn, st))
    con.commit()
    con.close()


class SourceMissingAnnotationTests(unittest.TestCase):
    """需复核的书要标「源文件缺失」：识别未完成/重复类问题没源就修不了，
    报告里明说而不是混在 review 里（2026-11-10：18 本 ⚠️ 书只有 1 本源在盘）。"""

    def _finding(self, name: str, severity: str = "review") -> ab.BookFinding:
        return ab.BookFinding(name=name, path=f"/x/{name}.md", severity=severity)

    def test_missing_and_present_sources(self):
        f_miss, f_ok, f_unknown = (self._finding("a"), self._finding("b"),
                                   self._finding("c"))
        ab.annotate_source_missing(
            [f_miss, f_ok, f_unknown],
            [{"filename": "a.pdf", "path": "/gone/a.pdf", "status": "done"},
             {"filename": "b.pdf", "path": __file__, "status": "done"}])
        self.assertIs(f_miss.source_missing, True)
        self.assertIs(f_ok.source_missing, False)
        self.assertIsNone(f_unknown.source_missing)  # DB 里查无此书 → 未知，不猜

    def test_hash_suffix_is_stripped_for_matching(self):
        """归属体系重命名的成品（name_<hash12>）按剥后缀的 stem 找源文件。"""
        f = self._finding("书名_0fdc2175795a")
        ab.annotate_source_missing(
            [f], [{"filename": "书名.pdf", "path": "/gone/书名.pdf", "status": "done"}])
        self.assertIs(f.source_missing, True)

    def test_no_db_is_silent_noop(self):
        f = self._finding("a")
        ab.annotate_source_missing([f], None)
        self.assertIsNone(f.source_missing)

    def test_only_review_books_annotated(self):
        f_ok = self._finding("a", severity="ok")
        ab.annotate_source_missing(
            [f_ok], [{"filename": "a.pdf", "path": "/gone/a.pdf", "status": "done"}])
        self.assertIsNone(f_ok.source_missing)


class UnfinishedBooksTests(unittest.TestCase):
    def test_lists_non_done_or_incomplete(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "batch_ocr.db"
            _mini_db(db, [
                {"filename": "done.pdf", "path": "/a/done.pdf", "status": "done",
                 "error_msg": None},
                {"filename": "partial.pdf", "path": __file__, "status": "error",
                 "error_msg": "recognize failed pages: [242, 340]"},
                {"filename": "stuck.pdf", "path": None, "status": "pending",
                 "error_msg": None},
            ], pages={1: ["done", "done"], 2: ["done", "error"], 3: ["done", "pending"]})
            rows = ab.read_db_files(db)
            unfinished = ab.unfinished_books(rows, db)

        self.assertEqual([u["filename"] for u in unfinished],
                         ["stuck.pdf", "partial.pdf"])  # 源缺失的排前面
        self.assertFalse(unfinished[0]["source_exists"])
        self.assertTrue(unfinished[1]["source_exists"])
        self.assertEqual(unfinished[1]["error_pages"], 1)
        self.assertIn("242", unfinished[1]["error_msg"])

    def test_missing_or_broken_db_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(ab.read_db_files(Path(td) / "none.db"), None)
            self.assertEqual(ab.unfinished_books(None, Path(td) / "none.db"), [])
            broken = Path(td) / "broken.db"
            broken.write_text("not a sqlite file", encoding="utf-8")
            self.assertEqual(ab.read_db_files(broken), None)

    def test_report_contains_unfinished_section(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            md = root / "books" / "markdown"
            md.mkdir(parents=True)
            (md / "clean.md").write_text(_lines(30), encoding="utf-8")
            _mini_db(root / "batch_ocr.db",
                     [{"filename": "partial.pdf", "path": "/a/partial.pdf",
                       "status": "error", "error_msg": "recognize failed pages: [5]"}],
                     pages={1: ["done", "error"]})
            self.assertEqual(ab.main(["--output-dir", str(root)]), 0)
            txt = (root / "quality_audit" / "books_audit.txt").read_text(encoding="utf-8")
            data = json.loads((root / "quality_audit" / "books_audit.json")
                              .read_text(encoding="utf-8"))
        self.assertIn("未完成书清单", txt)
        self.assertIn("partial.pdf", txt)
        self.assertEqual(len(data["unfinished"]), 1)
        self.assertEqual(data["unfinished"][0]["error_pages"], 1)


if __name__ == "__main__":
    unittest.main()
