#!/usr/env python
"""语义标注与章节生成验证脚本"""
import sys, os
sys.path.insert(0, os.path.dirname(__file__))

from core.epub_generator import (
    _annotate_semantic_blocks,
    _postprocess_semantic_xhtml,
    _chapter_to_xhtml,
    _split_chapters,
    _is_back_matter,
    _is_front_matter,
    _BACK_MATTER_RE,
    _CSS,
)
import markdown

def test_field_block():
    """字段块【证候】等 → p.fld+.fld-k"""
    md = "【证候】发热，微恶风寒，咳嗽"
    annotated = _annotate_semantic_blocks(md)
    html = markdown.markdown(annotated, output_format="xhtml5", extensions=["extra", "sane_lists"])
    result = _postprocess_semantic_xhtml(html)
    assert 'class="fld"' in result, f"Expected fld class, got: {result}"
    assert 'class="fld-k"' in result, f"Expected fld-k class, got: {result}"
    print("PASS: test_field_block")

def test_table_caption():
    """表标题 → caption"""
    md = "**表4-3 温病分类**\n\n| 类别 | 病因 |\n|---|---|\n| 风温 | 风热 |\n"
    annotated = _annotate_semantic_blocks(md)
    html = markdown.markdown(annotated, output_format="xhtml5", extensions=["extra", "sane_lists"])
    result = _postprocess_semantic_xhtml(html)
    assert "<caption>" in result, f"Expected caption, got: {result}"
    assert "<thead>" in result, f"Expected thead, got: {result}"
    print("PASS: test_table_caption")

def test_h6_heading():
    """（一）级标题 → h6"""
    md = "（一）温病的概念"
    annotated = _annotate_semantic_blocks(md)
    html = markdown.markdown(annotated, output_format="xhtml5", extensions=["extra", "sane_lists"])
    assert "<h6>" in html, f"Expected h6, got: {html}"
    print("PASS: test_h6_heading")

def test_chapter_xhtml():
    """完整章节 XHTML 生成"""
    md = "温病是感受温邪引起的以发热为主症的急性外感热病。"
    xhtml = _chapter_to_xhtml("第一章 温病的概念", md, level=1)
    assert "main.css" in xhtml, "Missing CSS link"
    assert "<h1>" in xhtml, "Missing h1 heading"
    assert "温病的概念" in xhtml, "Missing title text"
    print("PASS: test_chapter_xhtml")

def test_empty_chapter_merge():
    """空内容章合并"""
    pages = [
        {"page_num": 1, "content": "# 第一章", "is_error": False},
        {"page_num": 2, "content": "温病是感受温邪引起的疾病。", "is_error": False},
    ]
    chapters = _split_chapters(pages)
    # Should have 1 chapter with title "第一章" and content
    assert len(chapters) == 1, f"Expected 1 chapter, got {len(chapters)}: {chapters}"
    assert chapters[0]["title"] == "第一章", f"Expected title '第一章', got: {chapters[0]['title']}"
    assert "温病" in chapters[0]["md"], f"Expected content, got: {chapters[0]['md']}"
    print("PASS: test_empty_chapter_merge")

def test_back_matter_detection():
    """后置内容检测"""
    assert _is_back_matter("方剂索引\nA\n安宫牛黄丸"), "Should detect 方剂索引"
    assert _is_back_matter("参考文献\n1. 张三. 某论文"), "Should detect 参考文献"
    assert not _is_back_matter("第一章 温病概论"), "Should NOT detect as back matter"
    print("PASS: test_back_matter_detection")

def test_css_size():
    """CSS 常量检查"""
    assert len(_CSS) > 3000, f"CSS too small: {len(_CSS)} bytes"
    assert "prefers-color-scheme" in _CSS, "Missing dark mode"
    assert ".fld" in _CSS, "Missing field block style"
    assert ".formula" in _CSS, "Missing formula style"
    assert "blockquote.yw" in _CSS, "Missing yw style"
    print(f"PASS: test_css_size ({len(_CSS)} bytes)")

if __name__ == "__main__":
    test_field_block()
    test_table_caption()
    test_h6_heading()
    test_chapter_xhtml()
    test_empty_chapter_merge()
    test_back_matter_detection()
    test_css_size()
    print("\n=== ALL TESTS PASSED ===")
