# -*- coding: utf-8 -*-
"""拖入/选择文件 → 用户清单 同步回归（2026-12-26 用户反馈「拖入文件后进不了用户清单」）。

旧版 _append_files 只在 self.running 时才往用户清单加行；刚跑完一批（空闲态）
拖入文件只进顶部导入列表，底部用户清单仍显示上一批的旧行，看起来就是
「拖入文件后进不了用户清单」。同时覆盖：导入列表保序、体检拦下的文件不再
回写进导入列表、空闲重拖已完成的书复位为待处理、清空/移除同步清单、
行级拖放目标注册与 _on_dnd_drop 返回值/失败提示。
"""
import os
import types

import gui


class _Dummy:
    def __init__(self):
        self.opts = {}

    def config(self, **kw):
        self.opts.update(kw)

    configure = config

    def destroy(self):
        pass


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def _norm(p):
    return os.path.normpath(p)


def make_app(*, input_paths=(), items=(), running=False):
    """最小化 BatchOCRGUI：只挂与导入/清单同步相关的真实方法，控件用桩。"""
    app = object.__new__(gui.BatchOCRGUI)
    app.input_var = _Var("|".join(input_paths))
    app.status_var = _Var()
    app.running = running
    app._task_items = {
        n: {"status": s, "path": p, "row": _Dummy(), "name": _Dummy(),
            "rm_btn": _Dummy()}
        for n, s, p in items
    }
    app._task_order = [n for n, _, _ in items]
    app._batch_paths = set()
    app._card_by_path = {}
    app._file_reasons = {}
    app._recounts = 0
    app._refresh_file_list = lambda: None
    app._precheck_import = lambda ps: (list(ps), [])
    app.drop_hint = _Dummy()
    app._update_status = lambda msg: app.status_var.set(msg)
    app._recount_task_header = lambda: setattr(
        app, "_recounts", app._recounts + 1)
    app._set_task_icon = lambda item, status, angle=0: None
    app._refresh_row_action = lambda item: None

    def add_row(name, path):
        if name in app._task_items:
            return False
        app._task_items[name] = {
            "status": "pending", "path": path,
            "row": _Dummy(), "name": _Dummy(), "rm_btn": _Dummy(),
        }
        app._task_order.append(name)
        return True

    app._add_task_row = add_row
    for meth in ("_append_files", "_clear_files", "_sync_task_rows_with_files",
                 "_reset_task_row_to_pending", "_prune_pending_rows"):
        setattr(app, meth, types.MethodType(getattr(gui.BatchOCRGUI, meth), app))
    return app


def test_idle_drop_adds_pending_row_to_user_list():
    """空闲态（刚跑完一批）拖入文件：必须立即出现在用户清单（pending 行）。"""
    app = make_app(items=[("旧书.pdf", "done", r"D:\in\旧书.pdf")])
    app._append_files([r"D:\in\a.pdf"])
    a = _norm(r"D:\in\a.pdf")
    assert app.input_var.get() == a
    item = app._task_items["a.pdf"]
    assert item["status"] == "pending"
    assert item["path"] == a
    assert app._task_order == ["旧书.pdf", "a.pdf"]
    assert app._recounts >= 1
    assert "已导入 1 个文件" in app.status_var.get()


def test_append_files_preserves_existing_order():
    """多次追加必须按原有顺序接在末尾（旧版 list(set) 回写会打乱顺序）。"""
    pa, pb, pc = _norm(r"D:\in\b.pdf"), _norm(r"D:\in\a.pdf"), _norm(r"D:\in\c.pdf")
    app = make_app(input_paths=[pa, pb],
                   items=[("b.pdf", "pending", pa), ("a.pdf", "pending", pb)])
    app._append_files([r"D:\in\c.pdf"])
    assert app.input_var.get().split("|") == [pa, pb, pc]
    assert app._task_order == ["b.pdf", "a.pdf", "c.pdf"]


def test_redrop_finished_book_resets_row_to_pending():
    """清空导入后重新拖入上一批已完成的书：旧行复位为待处理，而不是没反应。"""
    p = _norm(r"D:\in\a.pdf")
    app = make_app(items=[("a.pdf", "done", p)])
    app._append_files([r"D:\in\a.pdf"])
    assert app.input_var.get() == p
    assert app._task_items["a.pdf"]["status"] == "pending"
    assert app._recounts >= 1


def test_duplicate_drop_gives_feedback_without_duplicating():
    p = _norm(r"D:\in\a.pdf")
    app = make_app(input_paths=[p], items=[("a.pdf", "pending", p)])
    app._append_files([r"D:\in\a.pdf"])
    assert app.input_var.get().split("|") == [p]
    assert app._task_order == ["a.pdf"]
    assert "已在导入列表" in app.status_var.get()


def test_precheck_rejected_file_not_written_into_input_list(monkeypatch):
    """体检拦下且用户选「否」的文件：不得留在导入列表，也不得进用户清单。"""
    a, c = _norm(r"D:\in\a.pdf"), _norm(r"D:\in\c.pdf")
    app = make_app()
    app._precheck_import = lambda ps: (
        [p for p in ps if p != c], [(c, "下载没下完")])
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: False)
    app._append_files([r"D:\in\a.pdf", r"D:\in\c.pdf"])
    assert app.input_var.get().split("|") == [a]
    assert app._task_order == ["a.pdf"]
    assert "拦下 1 个疑似未下载完" in app.status_var.get()


def test_clear_files_prunes_pending_rows_but_keeps_result_rows():
    app = make_app(
        input_paths=[r"D:\in\a.pdf", r"D:\in\b.pdf"],
        items=[("a.pdf", "pending", _norm(r"D:\in\a.pdf")),
               ("b.pdf", "done", _norm(r"D:\in\b.pdf"))],
    )
    app._clear_files()
    assert app.input_var.get() == ""
    assert app._task_order == ["b.pdf"]
    assert "a.pdf" not in app._task_items


def test_prune_pending_rows_respects_allowed_and_running_batch():
    pa, pc = _norm(r"D:\in\a.pdf"), _norm(r"D:\in\c.pdf")
    app = make_app(
        input_paths=[pa, pc],
        items=[("a.pdf", "pending", pa), ("c.pdf", "pending", pc),
               ("b.pdf", "done", _norm(r"D:\in\b.pdf"))],
    )
    assert app._prune_pending_rows([pa]) == 1
    assert app._task_order == ["a.pdf", "b.pdf"]
    # 运行中：批次内已提交的 pending 行不得被清掉
    app.running = True
    app._batch_paths = {pa}
    assert app._prune_pending_rows([]) == 0
    assert "a.pdf" in app._task_items


def test_drop_while_running_still_adds_row():
    app = make_app(running=True)
    app._append_files([r"D:\in\a.pdf"])
    assert app._task_items["a.pdf"]["status"] == "pending"


def test_on_dnd_drop_returns_copy_and_reports_missing(tmp_path):
    app = object.__new__(gui.BatchOCRGUI)
    app.status_var = _Var()
    app._update_status = lambda msg: app.status_var.set(msg)
    got = []
    app._on_drop = lambda files: got.append(list(files))

    class _Ev:
        data = "{C:/no/such/file.pdf}"

    assert app._on_dnd_drop(_Ev()) == "copy"
    assert got == []
    assert "找不到文件" in app.status_var.get()

    real = tmp_path / "书.pdf"
    real.write_bytes(b"%PDF-1.4\n%%EOF\n")

    class _Ev2:
        data = "{" + str(real) + "} {C:/no/such/file.pdf}"

    assert app._on_dnd_drop(_Ev2()) == "copy"
    assert got and got[0] == [str(real)]
