"""模态劫持自愈回归（坑点 21 家族，2026-08-27 用户实测补充）。

场景：批次结束弹结算页/询问框时用户恰好最小化主窗 —— transient 窗口随
主窗隐藏但 grab 仍持有，任务栏点不亮、托盘唤不醒，外观上就是闪退。
release_stuck_grab 是兜底看门狗的内核：只在「持有者已不可见或主窗隐藏」
时松开 grab，正常模态绝不误伤。
"""
import unittest

import tkinter as tk

from gui import release_stuck_grab


class ReleaseStuckGrabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
        except Exception:
            raise unittest.SkipTest("无可用 Tcl/Tk 环境")
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.root.update()
            cls.root.destroy()
        except Exception:
            pass

    def test_no_grab_is_noop(self):
        try:
            self.root.grab_release()
        except Exception:
            pass
        self.root.update()
        self.assertFalse(release_stuck_grab(self.root))

    def test_visible_holder_grab_kept(self):
        """持有者可见且主窗可见 ⇒ 正常模态，不许误释放。"""
        self.root.deiconify()
        self.root.update()
        w = tk.Toplevel(self.root)
        w.geometry("+0+0")
        w.grab_set()
        self.root.update()
        try:
            released = release_stuck_grab(self.root)
            cur = self.root.grab_current()
            self.assertFalse(released)
            self.assertEqual(str(cur), str(w))
        finally:
            try:
                w.grab_release(); w.destroy()
            except Exception:
                pass
        self.root.withdraw()

    def test_hidden_holder_grab_released(self):
        """主窗 withdraw 连坐隐藏持有者 ⇒ 劫持成立，必须立即释放。"""
        w = tk.Toplevel(self.root)
        w.grab_set()
        try:
            self.assertTrue(release_stuck_grab(self.root))
            self.root.update()
            self.assertFalse(bool(self.root.grab_current()))
        finally:
            try:
                w.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
