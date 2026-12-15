"""GUI 批次收口不得无限自动续跑（2026-12-15 弹窗循环回归）。

现象：启动前被挡下的尝试（同目录已有批次 / 配置错 / 识别未完整点取消）走
_finish("已取消"/"")；旧逻辑只看 _task_items 里有 pending 行就自动重入
start()，而清单初始行全是 pending、_batch_paths 也是空 —— 于是 start()
→ 弹窗 → _finish → 0.5s 后又 start() 无限复弹，点了「是/否」都没用。
"""
from __future__ import annotations

import gui


class _Dummy:
    def __init__(self, log=None):
        self._log = log

    def config(self, **kw):
        if self._log is not None:
            self._log.append(("config", kw))

    configure = config

    def set(self, *a, **kw):
        pass

    def get(self, *a, **kw):
        return ""

    def stop(self):
        pass


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Root:
    def __init__(self, immediate=False):
        self.calls = []
        self.immediate = immediate

    def after(self, ms, fn=None, *args):
        self.calls.append((ms, fn))
        if self.immediate and fn is not None:
            fn(*args)

    def state(self):
        return "normal"


class _Progress(dict):
    def stop(self):
        pass


def make_app(*, started, batch_paths=(), items=(), tasks=None):
    app = object.__new__(gui.BatchOCRGUI)
    app.running = False
    app.process = None
    app._clear_task_btns = []
    app._stop_spinner = lambda: None
    app._task_items = {
        name: {"status": status, "path": path}
        for name, status, path in items
    }
    app._batch_paths = set(batch_paths)
    app._batch_started = started
    app._paused = False
    app.btn_stop = _Dummy()
    app.btn_pause = _Dummy()
    app.btn_skip = _Dummy()
    app.btn_start = _Dummy()
    app._batch_card_combo = _Dummy()
    app.btn_row_default = _Dummy()
    app.progress = _Progress()
    app._sync_task_items_with_db = lambda: None
    app.input_var = _Var("|".join(p for _, _, p in items))
    app.status_var = _Var()
    app.root = _Root()
    app.tasks = tasks if tasks is not None else {}
    app._main_batch_id = None
    app._set_batch_status = lambda task, status: task.__setitem__(
        "batch_status", status)
    app._autoclear_import_list = lambda: None
    app._show_completion_summary = lambda: None
    app._refresh_quota_line = lambda: None
    app._refresh_result_panel = lambda: None
    return app


def _continue_calls(app):
    return [c for c in app.root.calls if c[0] == 500 and c[1] == app.start]


def test_aborted_before_launch_does_not_auto_continue():
    """启动前就被挡下（_batch_started=False）：不得自动重入 start()。"""
    app = make_app(
        started=False,
        items=[("a.pdf", "pending", r"D:\in\a.pdf")],
        tasks={"main": {"batch_id": "main"}},
    )
    app._main_batch_id = "main"

    app._finish("已取消")

    assert not _continue_calls(app)
    assert not getattr(app, "_auto_continue", False)
    assert app.input_var.get() == r"D:\in\a.pdf"
    assert app.tasks["main"]["batch_status"] == "已取消"


def test_cancelled_dialog_does_not_loop():
    """「识别未完整」点取消 / 模型配置错 / 启动失败都不得进入自动续跑。"""
    for msg in ("已取消", "", "启动失败"):
        app = make_app(
            started=False,
            items=[("a.pdf", "pending", r"D:\in\a.pdf")],
        )
        app._finish(msg)
        assert not _continue_calls(app), msg
        assert not getattr(app, "_auto_continue", False), msg


def test_launched_batch_still_continues_queued_files():
    """真的跑完一轮后，运行中追加进队列的文件（不在 _batch_paths）仍自动续跑。"""
    app = make_app(
        started=True,
        batch_paths=[r"D:\in\a.pdf"],
        items=[
            ("a.pdf", "pending", r"D:\in\a.pdf"),
            ("b.pdf", "pending", r"D:\in\b.pdf"),
        ],
    )

    app._finish("处理完成")

    calls = _continue_calls(app)
    assert len(calls) == 1
    assert app._auto_continue is True
    assert app.input_var.get() == r"D:\in\b.pdf"


def test_launched_batch_without_queued_files_does_not_continue():
    """已提交的批次内文件即使状态还是 pending 也不能被当成队列文件续跑。"""
    app = make_app(
        started=True,
        batch_paths=[r"D:\in\a.pdf"],
        items=[("a.pdf", "pending", r"D:\in\a.pdf")],
    )

    app._finish("处理完成")

    assert not _continue_calls(app)
    assert not getattr(app, "_auto_continue", False)


def test_startup_failure_after_launch_does_not_continue():
    """Popen 之后监控自身的异常（启动失败）不算跑完一轮。"""
    app = make_app(
        started=True,
        batch_paths=[r"D:\in\a.pdf"],
        items=[
            ("a.pdf", "pending", r"D:\in\a.pdf"),
            ("b.pdf", "pending", r"D:\in\b.pdf"),
        ],
    )

    app._finish("启动失败")

    assert not _continue_calls(app)


def test_abnormal_exit_still_continues_queued_files():
    app = make_app(
        started=True,
        batch_paths=[r"D:\in\a.pdf"],
        items=[
            ("a.pdf", "pending", r"D:\in\a.pdf"),
            ("b.pdf", "pending", r"D:\in\b.pdf"),
        ],
    )

    app._finish("异常退出(code=1)")

    assert len(_continue_calls(app)) == 1


def test_notice_dialog_is_single_ok_not_yes_no(monkeypatch):
    """告知类弹窗只有一个「确定」，不再弹成 是/否/取消。"""
    calls = []

    class _Box:
        @staticmethod
        def showwarning(title, message):
            calls.append(("warning", title, message))

        @staticmethod
        def askyesnocancel(title, message):
            calls.append(("yesnocancel", title, message))
            return True

    monkeypatch.setattr(gui, "messagebox", _Box)
    app = make_app(started=False)
    # root.after 不立即执行：主线程调用若还走 after + Event.wait 会直接卡住
    app.root = _Root(immediate=False)

    assert app._ask_main_thread("已有批次在运行", "msg", kind="warning") is None
    assert calls == [("warning", "已有批次在运行", "msg")]
    assert app.root.calls == []

    calls.clear()
    assert app._ask_main_thread("识别未完整", "msg") is True
    assert calls == [("yesnocancel", "识别未完整", "msg")]
    assert app.root.calls == []
