"""多批次并行的防灾难闸：同引擎并发 / 同目录清单重叠（纯逻辑，不建窗口）。

背景：2026-11-25 三个批次同输出目录并发，互相标中断 + 重复上传。
现在 GUI 允许并行的前提是「每批一个云引擎、清单不重叠」，这里把两条闸锁死。
"""
from __future__ import annotations

import os
import unittest

import gui


def make_app(tasks, running=False):
    """不跑 Tk，只要守卫用到的几个属性。"""
    app = object.__new__(gui.BatchOCRGUI)
    app.tasks = tasks
    app.running = running
    app._main_batch_id = None
    return app


def task(bid, engine, inp, out, status="运行中", is_main=False):
    return {"batch_id": bid, "primary": engine, "input": inp, "output": out,
            "status": status, "queued": False, "is_main": is_main}


class PathOverlapTests(unittest.TestCase):
    def test_dir_and_child_file_overlap(self):
        app = make_app({})
        a = app._norm_path(r"D:\books\A")
        b = app._norm_path(r"D:\books\A\b.pdf")
        self.assertTrue(app._paths_overlap(a, b))
        self.assertTrue(app._paths_overlap(b, a))

    def test_sibling_dirs_do_not_overlap(self):
        app = make_app({})
        self.assertFalse(app._paths_overlap(
            app._norm_path(r"D:\books"), app._norm_path(r"D:\books2")))


class EngineConflictTests(unittest.TestCase):
    def test_same_cloud_engine_is_blocked(self):
        app = make_app({"a": task("a", "xf-ocr", r"D:\x", r"D:\out")})
        probe = task("b", "xf-ocr", r"D:\y", r"D:\out")
        self.assertEqual(app._batch_engine_conflict(probe), "a")

    def test_local_engine_can_be_shared(self):
        app = make_app({"a": task("a", "rapid-ocr", r"D:\x", r"D:\out")})
        probe = task("b", "rapid-ocr", r"D:\y", r"D:\out")
        self.assertIsNone(app._batch_engine_conflict(probe))

    def test_finished_batch_does_not_hold_engine(self):
        app = make_app({"a": task("a", "xf-ocr", r"D:\x", r"D:\out", status="完成")})
        probe = task("b", "xf-ocr", r"D:\y", r"D:\out")
        self.assertIsNone(app._batch_engine_conflict(probe))

    def test_self_is_excluded(self):
        app = make_app({"a": task("a", "xf-ocr", r"D:\x", r"D:\out")})
        self.assertIsNone(app._batch_engine_conflict(app.tasks["a"]))

    def test_local_ids_follow_config(self):
        local = gui._local_ocr_ids()
        self.assertIn("rapid-ocr", local)
        self.assertNotIn("xf-ocr", local)


class InputOverlapTests(unittest.TestCase):
    def test_same_output_nested_input_is_blocked(self):
        app = make_app({"a": task("a", "rapid-ocr", r"D:\books\A", r"D:\out")})
        probe = task("b", "mineru-ocr", r"D:\books\A\x.pdf", r"D:\out")
        self.assertEqual(app._batch_input_overlap(probe), "a")

    def test_different_output_is_allowed(self):
        app = make_app({"a": task("a", "rapid-ocr", r"D:\books\A", r"D:\out")})
        probe = task("b", "mineru-ocr", r"D:\books\A", r"D:\out2")
        self.assertIsNone(app._batch_input_overlap(probe))

    def test_disjoint_inputs_are_allowed(self):
        app = make_app({"a": task("a", "rapid-ocr", r"D:\books\A", r"D:\out")})
        probe = task("b", "mineru-ocr", r"D:\books\B", r"D:\out")
        self.assertIsNone(app._batch_input_overlap(probe))


class AllowConcurrentTests(unittest.TestCase):
    def test_same_output_running_true(self):
        app = make_app({"a": task("a", "rapid-ocr", r"D:\x", r"D:\out")})
        app.output_var = type("V", (), {"get": lambda self: r"D:\out"})()
        self.assertTrue(app._has_same_output_running(r"D:\out"))

    def test_exclude_self_false(self):
        app = make_app({"a": task("a", "rapid-ocr", r"D:\x", r"D:\out")})
        app.output_var = type("V", (), {"get": lambda self: r"D:\other"})()
        self.assertFalse(app._has_same_output_running(r"D:\out", exclude={"batch_id": "a"}))

    def test_other_output_false(self):
        app = make_app({"a": task("a", "rapid-ocr", r"D:\x", r"D:\out")})
        app.output_var = type("V", (), {"get": lambda self: r"D:\other"})()
        self.assertFalse(app._has_same_output_running(r"D:\out2"))


class ReadOnlySummaryTests(unittest.TestCase):
    def test_missing_db_returns_none_and_creates_nothing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(gui.BatchOCRGUI._read_batch_summary(None, tmp, "x"))
            self.assertFalse(os.path.exists(os.path.join(tmp, "batch_ocr.db")))


if __name__ == "__main__":
    unittest.main()
