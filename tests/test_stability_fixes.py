"""稳定性修复回归（2026-12-04 审查）。

覆盖：
- mark_stage 读-改-写跨锁导致环节状态丢更新；
- 暂停态不响应停止信号（先暂停再停止会永久卡住）。
"""

import os
import tempfile
import threading
import unittest

from core.database import Database
from core.engine_lanes import PauseController


class TestMarkStageAtomic(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.db = Database(os.path.join(self._td.name, "t.db"))
        self.addCleanup(self.db.close)
        self.fid = self.db.add_file(
            os.path.join(self._td.name, "book.pdf"))["id"]

    def test_two_stages_both_persisted(self):
        """并发标 recognize / output 不能互相覆盖。"""
        barrier = threading.Barrier(2)
        errors = []

        def worker(stage):
            try:
                barrier.wait(timeout=5)
                for _ in range(30):
                    self.db.mark_stage(self.fid, stage, "done")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(s,))
                   for s in ("recognize", "output")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertFalse(errors, errors)
        stage = self.db.get_stage(self.fid)
        self.assertEqual(stage.get("recognize"), "done")
        self.assertEqual(stage.get("output"), "done")

    def test_status_value_wins(self):
        self.db.mark_stage(self.fid, "output", "skipped")
        self.assertEqual(self.db.get_stage(self.fid)["output"], "skipped")
        self.db.mark_stage(self.fid, "recognize", "error")
        self.assertEqual(self.db.get_stage(self.fid)["recognize"], "error")


class TestPauseRespondsToStop(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.signal = os.path.join(self._td.name, ".pause_signal")

    def test_stop_probe_breaks_pause_loop(self):
        pause = PauseController(self.signal)
        pause.request()
        self.assertTrue(pause.requested())
        result = pause.wait_if_paused(stop_probe=lambda: True)
        # 一进循环就被停止探针打断：没来得及 announce
        self.assertFalse(result)

    def test_no_pause_returns_immediately(self):
        pause = PauseController(self.signal)
        self.assertFalse(pause.wait_if_paused(stop_probe=lambda: True))

    def test_resume_releases_loop(self):
        pause = PauseController(self.signal, poll_interval=0.01)
        pause.request()

        def releaser():
            pause.resume()

        timer = threading.Timer(0.05, releaser)
        timer.start()
        self.addCleanup(timer.cancel)
        # 没有停止探针，靠信号删除退出
        self.assertTrue(pause.wait_if_paused())


if __name__ == "__main__":
    unittest.main()
