"""结算页快照 / 复核明细格式化纯函数测试。

结算页弹窗与主界面「完成记录」入口、「批次完成结果」面板共用这三块逻辑：
settlement_snapshot 定格快照（防下一批任务清单重建冲掉失败清单/重试路径）、
format_review_lines 复核明细行（含处理建议箭头）。
两函数定义在 gui.py 模块级、不依赖 tkinter 实例，可离线单测
（与 tests/test_task_list_state.py 同口径）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui import format_review_lines, settlement_snapshot  # noqa: E402


def _sample_snapshot():
    statuses = [("a.pdf", "done"), ("b.pdf", "error"), ("c.pdf", "skipped"),
                ("d.pdf", "done"), ("e.pdf", "pending")]
    paths = {n: f"D:/books/{n}" for n, _ in statuses}
    stats = {"books": 4, "pass": 3, "review": 1,
             "degraded": 0, "calls": 5, "cache_hits": 1}
    review = [{"file": "b.pdf", "mode": "single_chapter", "ratio": "92%",
               "chapters": 1, "reasons": ["LLM 结构恢复失败"]}]
    return settlement_snapshot(statuses, paths, stats, review, when="2026-08-28 12:00:00")


def test_failed_extracts_error_and_skipped_in_order():
    snap = _sample_snapshot()
    assert snap["failed"] == [("b.pdf", "error"), ("c.pdf", "skipped")]


def test_all_paths_preserved_for_retry():
    snap = _sample_snapshot()
    assert snap["paths"]["b.pdf"] == "D:/books/b.pdf"
    assert list(snap["paths"].values()) == [
        "D:/books/a.pdf", "D:/books/b.pdf", "D:/books/c.pdf",
        "D:/books/d.pdf", "D:/books/e.pdf"]


def test_snapshot_frozen_against_later_mutation():
    """下一批重建任务清单 / 复核列表后，快照必须仍是完成时刻的样子。"""
    statuses = [("a.pdf", "error")]
    paths = {"a.pdf": "D:/x.pdf"}
    stats = {"books": 1, "pass": 0, "review": 1,
             "degraded": 0, "calls": 1, "cache_hits": 0}
    review = [{"file": "a.pdf", "mode": "llm", "ratio": "99%",
               "chapters": 10, "reasons": []}]
    snap = settlement_snapshot(statuses, paths, stats, review)
    # 模拟下一批：原对象被清空/覆盖
    statuses.clear()
    paths.clear()
    stats["books"] = 99
    review.clear()
    assert snap["failed"] == [("a.pdf", "error")]
    assert snap["paths"] == {"a.pdf": "D:/x.pdf"}
    assert snap["stats"]["books"] == 1
    assert len(snap["review_books"]) == 1


def test_time_overridable_and_defaults_present():
    assert _sample_snapshot()["time"] == "2026-08-28 12:00:00"
    snap = settlement_snapshot([], {}, None, [])
    assert snap["stats"] is None
    assert snap["time"]  # 默认取当前时间，非空


def test_format_review_lines_limit_and_overflow():
    books = [{"file": f"book{i}.pdf" + "长" * 40, "mode": "llm", "ratio": "98%",
              "chapters": 8, "reasons": ["字数守恒 93% 低于阈值"]} for i in range(7)]
    lines = format_review_lines(books)
    heads = [ln for ln in lines if not ln.startswith("    ")]
    assert len(heads) == 5  # 上限 5 本
    assert any("另有 2 本" in ln for ln in lines)
    # 建议箭头：字数守恒命中 _REVIEW_ADVICE
    assert any("→" in ln and "核对缺页" in ln for ln in lines)


def test_format_review_lines_empty_reasons_and_no_books():
    books = [{"file": "a.pdf", "mode": "glm_headings", "ratio": "-",
              "chapters": 12, "reasons": []}]
    lines = format_review_lines(books)
    assert len(lines) == 1 and lines[0].startswith("a.pdf")
    assert format_review_lines(None) == []
    assert format_review_lines([]) == []


def test_format_review_lines_file_truncated():
    long_name = "x" * 60 + ".pdf"
    lines = format_review_lines([{"file": long_name, "mode": "llm",
                                  "ratio": "99%", "chapters": 3, "reasons": []}])
    assert len(lines[0]) < len(long_name) + 40
