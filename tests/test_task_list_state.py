"""任务清单状态纯函数测试（task_breakdown / should_autoclear_import）。

两个函数定义在 gui.py 模块级、不依赖 tkinter 实例，可离线单测。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui import should_autoclear_import, task_breakdown  # noqa: E402


def test_task_breakdown_mixed():
    statuses = ["pending", "running", "done", "done", "error", "skipped", "running"]
    assert task_breakdown(statuses) == (2, 1, 1, 3)


def test_task_breakdown_all_done():
    assert task_breakdown(["done", "done"]) == (2, 0, 0, 0)


def test_task_breakdown_empty():
    assert task_breakdown([]) == (0, 0, 0, 0)


def test_task_breakdown_running_and_pending_count_as_remain():
    assert task_breakdown(["running", "pending"]) == (0, 0, 0, 2)


def test_task_breakdown_unknown_status_counts_as_remain():
    assert task_breakdown(["weird"]) == (0, 0, 0, 1)


def test_should_autoclear_all_success():
    assert should_autoclear_import(0, 0) is True


def test_should_autoclear_with_error():
    assert should_autoclear_import(1, 0) is False


def test_should_autoclear_with_skipped():
    assert should_autoclear_import(0, 2) is False


def test_should_autoclear_with_both():
    assert should_autoclear_import(1, 1) is False
