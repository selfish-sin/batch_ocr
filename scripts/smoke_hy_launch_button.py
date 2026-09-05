# -*- coding: utf-8 -*-
"""GUI 冒烟：HunyuanOCR 卡片「拉起服务」按钮 + 卡片顺序（hy 高于 paddle）。

真实入口实例化 BatchOCRGUI（不走 mainloop），断言：
1) visual 卡片池顺序 hunyuan-ocr 在 paddleocr 之前（重要程度高于 paddle）；
2) hy 卡片存在「拉起服务」按钮，点击后经后台线程调 ensure_server，
   状态行刷新为「服务运行中 · 免 Key」（engine 打桩，不真拉 llama-server）；
3) 单飞防抖：拉起进行中重复触发不重复调 ensure_server，按钮保持禁用。
状态探测线程打桩关闭（真实 probe 另建 engine 去 health 8123，会与
拉起结果竞争回写状态行）；结束销毁托盘与窗口。
"""
import os
import sys
import threading
import tkinter as tk
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gui  # noqa: E402

gui.BatchOCRGUI._refresh_hy_status_async = lambda self, *a, **k: None

root = tk.Tk()
root.withdraw()
app = gui.BatchOCRGUI(root)
try:
    def _texts(widget):
        out = []
        for w in widget.winfo_children():
            if isinstance(w, tk.Label):
                out.append(str(w.cget("text")))
            out.extend(_texts(w))
        return out

    def _buttons(widget):
        out = []
        for w in widget.winfo_children():
            if isinstance(w, tk.Button):
                out.append(w)
            out.extend(_buttons(w))
        return out

    # 1) 卡片顺序：hy 在 paddle 之前
    frames = [w for w in app.visual_pool_frame.winfo_children()
              if isinstance(w, tk.Frame)]
    hy_idx = paddle_idx = None
    hy_frame = None
    for i, fr in enumerate(frames):
        joined = " ".join(_texts(fr))
        if "HunyuanOCR" in joined:
            hy_idx, hy_frame = i, fr
        elif "PaddleOCR" in joined:
            paddle_idx = i
    assert hy_idx is not None and paddle_idx is not None, "卡片池应含 hy 与 paddle 卡片"
    assert hy_idx < paddle_idx, f"hy 卡片应排在 paddle 之前（{hy_idx} vs {paddle_idx}）"

    # 2) 拉起按钮存在，点击走 ensure_server 后状态行刷新（engine 打桩）
    btns = [b for b in _buttons(hy_frame) if str(b.cget("text")) == "拉起服务"]
    assert len(btns) == 1, f"hy 卡片应有 1 个「拉起服务」按钮，实际 {len(btns)}"
    hy_btn = btns[0]

    name_row = hy_frame.winfo_children()[0]
    status_label = name_row.winfo_children()[0]

    class SlowEngine:
        def __init__(self):
            self.calls = 0
            self.ev = threading.Event()
            self.server_exe = Path("x.exe")
            self.model_path = Path("m.gguf")

        def ensure_server(self):
            self.calls += 1
            self.ev.wait(5)
            return True

    slow = SlowEngine()
    app._hy_engine_obj = slow
    hy_btn.invoke()
    assert str(hy_btn.cget("state")) == "disabled", "拉起期间按钮应禁用"

    # 3) 单飞：进行中再触发（与按钮 command 同路径）不重复调 ensure_server
    app._launch_hy_server(hy_btn, status_label)
    assert slow.calls == 1, f"单飞防抖失效：ensure_server 被调 {slow.calls} 次"

    slow.ev.set()
    # worker 线程经 root.after 回 UI——必须有活动 mainloop 才能投递
    # （真实 GUI 即此形态），故进主循环轮询等待恢复
    root.after(8000, root.quit)  # 兜底超时，防 _apply 丢失挂死

    def _poll():
        if str(hy_btn.cget("text")) == "拉起服务":
            root.quit()
        else:
            root.after(50, _poll)
    root.after(50, _poll)
    root.mainloop()

    assert str(hy_btn.cget("state")) == "normal", "拉起完成后按钮应恢复可用"
    assert slow.calls == 1, slow.calls
    assert status_label.cget("text") == "服务运行中 · 免 Key", status_label.cget("text")

    print("GUI SMOKE OK")
finally:
    tray = getattr(app, "_tray", None)
    if tray is not None:
        try:
            tray.stop()
        except Exception:
            pass
    for w in root.winfo_children():
        if isinstance(w, tk.Toplevel):
            w.destroy()
    root.destroy()
