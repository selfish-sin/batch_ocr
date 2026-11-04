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


if __name__ == "__main__":
    unittest.main()
