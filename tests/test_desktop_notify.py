"""桌面通知：气泡载荷（NIF_INFO 结构）与 Notifier 策略（限流/封顶/线程安全）。

不依赖真实托盘；Shell_NotifyIconW 用 mock 拦截，校验传给 Windows 的
NOTIFYICONDATAW 字段与调用码。
"""
import threading
from unittest import mock

import pytest

import core.desktop_notify as dn
from core.desktop_notify import NIF_INFO, Notifier


def _captured_balloon(hwnd, uid, title, message, **kw):
    """调用 show_balloon，拦截 _shell_notify 并返回 (ok, NOTIFYICONDATAW 实例)。"""
    captured = {}

    def fake_shell(data):
        captured["data"] = data
        return True

    with mock.patch.object(dn, "_shell_notify", side_effect=fake_shell) as m:
        ok = dn.show_balloon(hwnd, uid, title, message, **kw)
    assert m.called
    return ok, captured["data"]


class TestShowBalloon:
    def test_sends_nim_modify_with_info(self):
        ok, data = _captured_balloon(12345, 7, "标题", "内容")
        assert ok is True
        assert data.uFlags == NIF_INFO
        assert data.hWnd == 12345
        assert data.uID == 7
        assert data.szInfoTitle == "标题"
        assert data.szInfo == "内容"

    def test_uid_truncated_to_32bit(self):
        _, data = _captured_balloon(1, 0x1_0000_0000_0000_00AB, "t", "m")
        assert data.uID == 0xAB

    def test_long_text_truncated(self):
        _, data = _captured_balloon(1, 1, "x" * 300, "y" * 300)
        assert len(data.szInfoTitle) == 63
        assert len(data.szInfo) == 255

    def test_no_hwnd_is_noop(self):
        assert dn.show_balloon(None, 1, "t", "m") is False

    def test_failed_send_returns_false(self):
        with mock.patch.object(dn, "_shell_notify", return_value=False):
            assert dn.show_balloon(1, 1, "t", "m") is False

    def test_exception_in_shell_notify_swallowed(self):
        def boom(data):
            raise OSError("no tray")
        with mock.patch.object(dn, "_shell_notify", side_effect=boom):
            assert dn.show_balloon(1, 1, "t", "m") is False


class TestNotifier:
    def _make(self, **kw):
        sent = []
        n = Notifier(sender=lambda t, m: (sent.append((t, m)) or True), **kw)
        return n, sent

    def test_sends_when_enabled(self):
        n, sent = self._make()
        assert n.notify("a", "t", "m") is True
        assert sent == [("t", "m")]

    def test_throttles_same_kind(self):
        n, sent = self._make(min_interval=60)
        n.notify("a", "t1", "m1")
        assert n.notify("a", "t2", "m2") is False
        assert len(sent) == 1 and sent[0] == ("t1", "m1")

    def test_different_kinds_not_throttled(self):
        n, sent = self._make(min_interval=60)
        n.notify("a", "t1", "m1")
        assert n.notify("b", "t2", "m2") is True
        assert len(sent) == 2

    def test_disabled_noop(self):
        n, sent = self._make(enabled=False)
        assert n.notify("a", "t", "m") is False
        assert sent == []

    def test_batch_cap_and_reset(self):
        n, sent = self._make(min_interval=0, batch_cap=2)
        for i in range(5):
            n.notify("a", f"t{i}", "m")
        assert len(sent) == 2
        n.reset_batch()
        assert n.notify("a", "tX", "m") is True
        assert len(sent) == 3

    def test_sender_failure_swallowed(self):
        n = Notifier(sender=lambda t, m: (_ for _ in ()).throw(RuntimeError("boom")))
        assert n.notify("a", "t", "m") is False

    def test_thread_safety_no_crash(self):
        n, sent = self._make(min_interval=0.02, batch_cap=0)
        def worker():
            for i in range(60):
                n.notify("a", f"t{i}", "m")
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert 1 <= len(sent) <= 240
