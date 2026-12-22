"""单实例锁：命名互斥体判重 + 命名事件唤起（win32；非 win32 恒放行）。

测试用唯一名称，避免与真实运行的 GUI（默认名互斥体）互相干扰。
"""
import sys

import pytest

import core.single_instance as si

pytestmark = pytest.mark.skipif(sys.platform != "win32",
                                reason="Windows 命名内核对象专用")


def _unique(prefix):
    return rf"Local\BatchOCR_Test_{prefix}_{id(object())}"


class TestMutex:
    def test_first_instance_wins(self):
        name = _unique("M")
        assert si.is_first_instance(name=name) is True

    def test_second_instance_detected(self):
        name = _unique("M")
        assert si.is_first_instance(name=name) is True
        # 同一进程二次获取同名互斥体 = 已有实例在运行（GetLastError 183）
        assert si.is_first_instance(name=name) is False

    def test_non_win32_always_first(self):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(si.sys, "platform", "linux")
            assert si.is_first_instance(name=_unique("M")) is True


class TestBatchMutex:
    """批次互斥（2026-11-25）：同一输出目录只允许一个 main.py；不同目录互不影响。"""

    def test_same_output_dir_blocks_second(self):
        name = si.batch_mutex_name(r"D:\tmp\out_a")
        assert si.batch_mutex_name(r"d:\TMP\out_a\\") == name   # 规范化后同名
        assert si.is_first_instance(name=name) is True
        assert si.is_busy(name=name) is True

    def test_is_busy_free_name(self):
        assert si.is_busy(name=_unique("B")) is False

    def test_different_output_dirs_are_independent(self):
        assert si.batch_mutex_name(r"D:\out_a") != si.batch_mutex_name(r"D:\out_b")


class TestLaunchGuard:
    """GUI 起子进程前的短闸（2026-11-26：两个窗口同时点开始 → 起两个批次）。"""

    def test_guard_is_exclusive_and_releasable(self):
        name = _unique("G")
        h = si.try_lock(name)
        assert h is not None
        assert si.try_lock(name) is None, "闸被持有时第二个窗口必须抢不到"
        si.unlock(h)
        h2 = si.try_lock(name)
        assert h2 is not None, "释放后必须能再抢"
        si.unlock(h2)

    def test_unlock_none_is_noop(self):
        si.unlock(None)  # 不抛异常即可

    def test_guard_name_per_output_dir(self):
        assert (si.launch_guard_name(r"D:\out_a")
                == si.launch_guard_name(r"d:\OUT_A\\"))
        assert (si.launch_guard_name(r"D:\out_a")
                != si.launch_guard_name(r"D:\out_b"))


class TestShowEvent:
    def test_signal_then_wait(self):
        name = _unique("E")
        ev = si.create_show_event(name=name)
        assert ev
        try:
            assert si.wait_show_event(ev) is False   # 未置位
            si.signal_show_window(name=name)
            assert si.wait_show_event(ev) is True    # 置位（自动复位）
            assert si.wait_show_event(ev) is False   # 消费后已复位
        finally:
            si._k32().CloseHandle(ev)

    def test_wait_without_handle(self):
        assert si.wait_show_event(None) is False


class TestFailClosed:
    def test_mutex_creation_failure_is_fail_closed(self, monkeypatch):
        """CreateMutexW 返回 0 时：is_first_instance 显式报错，探测/抢锁不放行。"""
        k32 = si._k32()
        monkeypatch.setattr(k32, "CreateMutexW", lambda *args: 0)
        with pytest.raises(OSError):
            si.is_first_instance(name=_unique("F"))
        assert si.try_lock(_unique("F")) is None
        assert si.is_busy(name=_unique("F")) is True
