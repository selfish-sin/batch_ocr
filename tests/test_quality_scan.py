"""成品内容质量判据的离线回归（交付线与离线体检共用一份实现）。

锁三件事：
- 档位映射（良好/一般/建议复核）与 severity 严格对应；
- images_dir 不传时所有自有图片引用会被算死链（交付侧必须传真实目录）；
- audit_books 的 severity 与 quality_scan 的分级完全一致（同一本书不能两套判法）。
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import quality_scan as qs  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "audit_books", ROOT / "scripts" / "audit_books.py")
ab = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ab
assert _spec.loader is not None
_spec.loader.exec_module(ab)


def _prose(n: int = 40) -> str:
    return "\n".join(
        f"第 {i} 段讲的是完全不同的内容，用来构成正常正文。" for i in range(1, n + 1))


def _block(tag: str) -> str:
    return "\n".join(f"{tag} 的第 {i} 行内容各自独立且足够长，不是模板行。" for i in range(6))


class TierTests(unittest.TestCase):
    def test_clean_text_is_good(self):
        result = qs.scan_markdown(_prose())
        self.assertEqual(qs.classify(result)[0], "ok")
        self.assertEqual(qs.quality_tier(result), qs.TIER_GOOD)

    def test_cleaning_residue_is_review(self):
        text = _prose() + "\n&lt;fcel&gt;残留\n"
        result = qs.scan_markdown(text)
        self.assertEqual(qs.quality_tier(result), qs.TIER_REVIEW)

    def test_incomplete_marker_is_review(self):
        text = _prose() + "\n> ⚠️ 识别失败（页 12）\n"
        result = qs.scan_markdown(text)
        self.assertEqual(qs.quality_tier(result), qs.TIER_REVIEW)

    def test_few_repeat_blocks_are_fair_not_review(self):
        """1~4 处重复常是合法引文，列「一般」不淹没真问题（坑点 58 的分级口径）。

        正文行数取 6 的倍数：非重叠分块从第 0 行起每 6 行一块，不对齐会让
        重复块跨边界、一处都凑不出来——这是判据本身的设计（见 repeated_blocks）。
        """
        text = _prose(42) + "\n" + "\n".join([_block("重复段")] * 4)
        result = qs.scan_markdown(text)
        self.assertEqual(result["repeated_blocks"], 3)
        self.assertEqual(qs.classify(result)[0], "warn")
        self.assertEqual(qs.quality_tier(result), qs.TIER_FAIR)

    def test_enough_repeat_blocks_are_review(self):
        text = _prose(42) + "\n" + "\n".join([_block("重复段")] * 6)
        result = qs.scan_markdown(text)
        self.assertGreaterEqual(result["repeated_blocks"], 5)
        self.assertEqual(qs.quality_tier(result), qs.TIER_REVIEW)

    def test_template_lines_are_not_repeats(self):
        block = "\n".join(["【实验室及其他检查】", "一、诊断", "1. 诊断",
                           "2. 鉴别诊断", "三、并发症", "四、预后"])
        text = _prose() + "\n" + "\n".join([block] * 8)
        self.assertEqual(qs.scan_markdown(text)["repeated_blocks"], 0)


class ImageRefTests(unittest.TestCase):
    def test_missing_images_dir_counts_every_ref_as_dead(self):
        """交付侧忘了传 images_dir 会把好图全算死链——这条用例就是防这个。"""
        name = "a" * 32 + ".jpg"
        text = f"{_prose()}\n![](images/{name})\n"
        result = qs.scan_markdown(text, images_dir=None)
        self.assertEqual(result["dead_image_refs"], 1)

    def test_existing_image_file_is_not_dead(self):
        name = "b" * 32 + ".png"
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / name).write_bytes(b"x")
            result = qs.scan_markdown(f"{_prose()}\n![](images/{name})\n",
                                      images_dir=Path(td))
        self.assertEqual(result["dead_image_refs"], 0)


class SingleSourceTests(unittest.TestCase):
    def test_audit_severity_matches_core_classifier(self):
        text = _prose() + "\n&lt;fcel&gt;残留\n"
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "book.md"
            p.write_text(text, encoding="utf-8")
            finding = ab.scan_file(p)
        self.assertEqual(finding.severity, qs.classify(qs.scan_markdown(text))[0])
        self.assertEqual(finding.severity, "review")

    def test_audit_reuses_core_functions(self):
        self.assertIs(ab.scan_markdown, qs.scan_markdown)
        self.assertIs(ab.is_template_line, qs.is_template_line)


class TestReadiness(unittest.TestCase):
    """交付就绪度：只出数字与提示，不参与交付判定。"""

    def test_clean_book_has_no_warnings(self):
        md = ("## 书签\n\n- [第一章](#第一章)\n\n---\n\n"
              "<a id=\"第一章\"></a>\n## 第一章\n\n正文。\n")
        ready = qs.scan_readiness(md)
        self.assertEqual(ready["toc_links"], 1)
        self.assertEqual(ready["toc_dead_links"], 0)
        self.assertEqual(qs.readiness_warnings(ready), [])

    def test_dead_toc_link_flagged(self):
        md = "## 书签\n\n- [不存在](#不存在)\n\n---\n\n## 第一章\n\n正文。\n"
        ready = qs.scan_readiness(md)
        self.assertEqual(ready["toc_dead_links"], 1)
        self.assertIn("不存在的锚点", qs.readiness_warnings(ready)[0])

    def test_long_line_flagged(self):
        ready = qs.scan_readiness("正文。" + "字" * 2100)
        self.assertEqual(ready["long_lines"], 1)
        self.assertTrue(any("超长" in w for w in qs.readiness_warnings(ready)))

    def test_empty_sections_counted(self):
        md = "## 一\n\n## 二\n\n正文\n\n## 三\n\n"
        self.assertEqual(qs.scan_readiness(md)["empty_sections"], 2)

    def test_structured_toc_links_counted(self):
        """新体例（2026-12-10）：有序列表目录 + ch-NNN 锚点必须被识别。"""
        md = ("---\ntitle: \"x\"\n---\n\n## 目录\n\n<!-- toc:begin -->\n"
              "1. [前言](#ch-000)\n2. [第一章](#ch-001)\n"
              "    1. [小节](#ch-001-001)\n<!-- toc:end -->\n\n"
              "<a id=\"ch-000\"></a>\n## 前言\n\n<!-- page:1 -->\n\n正文。\n\n"
              "<a id=\"ch-001\"></a>\n# 第一章\n\n<!-- page:2 -->\n\n正文。\n\n"
              "<a id=\"ch-001-001\"></a>\n## 小节\n\n<!-- page:3 -->\n\n正文。\n")
        ready = qs.scan_readiness(md)
        self.assertEqual(ready["toc_links"], 3)
        self.assertEqual(ready["toc_dead_links"], 0)
        self.assertEqual(ready["empty_sections"], 0)
        self.assertEqual(qs.readiness_warnings(ready), [])

    def test_structured_dead_toc_link_flagged(self):
        md = ("## 目录\n\n<!-- toc:begin -->\n1. [不存在](#ch-999)\n"
              "<!-- toc:end -->\n\n## 第一章\n\n<!-- page:1 -->\n\n正文。\n")
        ready = qs.scan_readiness(md)
        self.assertEqual(ready["toc_dead_links"], 1)
        self.assertIn("不存在的锚点", qs.readiness_warnings(ready)[0])

    def test_empty_section_ignores_page_markers_and_anchors(self):
        """新体例：标题后紧跟页锚点/裸锚点行，不能算「有正文」。"""
        md = ("<a id=\"ch-001\"></a>\n# 一\n\n<!-- page:1 -->\n\n"
              "<a id=\"ch-002\"></a>\n# 二\n\n<!-- page:2 -->\n\n正文\n\n"
              "<a id=\"ch-003\"></a>\n## 三\n\n<!-- page:3 -->\n")
        self.assertEqual(qs.scan_readiness(md)["empty_sections"], 2)

    def test_duplicate_headings_counted_but_not_warned(self):
        # 教材「【词解】」按条重复是正常结构，只计数不提示
        md = "## 【词解】\n\n正文\n\n## 【词解】\n\n正文\n"
        ready = qs.scan_readiness(md)
        self.assertEqual(ready["duplicate_headings"], 1)
        self.assertEqual(qs.readiness_warnings(ready), [])

    def test_empty_text_safe(self):
        ready = qs.scan_readiness("")
        self.assertEqual(ready["headings"], 0)
        self.assertEqual(qs.readiness_warnings(ready), [])


if __name__ == "__main__":
    unittest.main()
