# -*- coding: utf-8 -*-
"""GUI 冒烟：完成记录入口 + 结算快照 + 批次完成结果面板 + MinerU 剩余额度行。

真实入口实例化 BatchOCRGUI（不走 mainloop），模拟一批完成 → 断言快照定格、
结算页/完成记录重开、面板实时内容、额度行文案；结束销毁托盘与窗口。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tkinter as tk  # noqa: E402

import gui  # noqa: E402
from core.database import Database  # noqa: E402

root = tk.Tk()
root.withdraw()
app = gui.BatchOCRGUI(root)
try:
    # 1) 面板控件与入口按钮初始态
    for attr in ("result_status_var", "result_counts_var", "result_delivery_var",
                 "result_quota_var", "result_review_var", "result_failed_var",
                 "btn_record", "btn_start"):
        assert hasattr(app, attr), f"missing {attr}"
    assert str(app.btn_record["state"]) == "disabled", "完成记录按钮应初始禁用"
    assert app.result_status_var.get() in ("尚未开始", "✅ 上批完成 " + app.result_status_var.get().replace("✅ 上批完成 ", ""))
    assert app.result_status_var.get() in ("尚未开始",) or app._last_settlement

    # 2) 模拟一批完成（2 成功 1 失败 1 跳过 1 复核）
    app._task_order = ["a.pdf", "b.pdf", "c.pdf", "d.pdf"]
    app._task_items = {
        "a.pdf": {"status": "done", "path": "D:/x/a.pdf"},
        "b.pdf": {"status": "error", "path": "D:/x/b.pdf"},
        "c.pdf": {"status": "skipped", "path": "D:/x/c.pdf"},
        "d.pdf": {"status": "done", "path": "D:/x/d.pdf"},
    }
    app._v2_stats = {"books": 4, "pass": 3, "review": 1,
                     "degraded": 0, "calls": 5, "cache_hits": 1}
    app._review_books = [{"file": "b.pdf", "mode": "single_chapter", "ratio": "92%",
                          "chapters": 1, "reasons": ["LLM 结构恢复失败"]}]
    app._refresh_result_panel()  # 真实流程由 _update_task_status→_recount 触发，此处直刷
    app._show_completion_summary()

    snap = app._last_settlement
    assert snap["failed"] == [("b.pdf", "error"), ("c.pdf", "skipped")], snap["failed"]
    assert snap["paths"]["b.pdf"] == "D:/x/b.pdf"
    assert str(app.btn_record["state"]) == "normal", "完成后完成记录按钮应可用"

    wins = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
    assert len(wins) == 1, f"结算页应弹 1 个，实际 {len(wins)}"
    assert "剩余" in app.result_quota_var.get() or app._quota_line is None or \
        "读取失败" in app.result_quota_var.get()

    # 结果面板实时内容
    assert app.result_counts_var.get() == "已完成 2 · 失败 1 · 跳过 1 · 剩余 0", \
        app.result_counts_var.get()
    # 图标体系改造后（09-16）状态图标由 _inline_icon 渲染，文字里不再带 emoji
    assert "可交付 3 本" in app.result_delivery_var.get()
    assert "需复核 1 本" in app.result_delivery_var.get()
    assert "LLM 结构恢复失败" in app.result_review_var.get()
    assert "人工核对章标题" in app.result_review_var.get()  # 处理建议箭头
    assert "未成功 2 本" in app.result_failed_var.get()
    assert "上批完成" in app.result_status_var.get()

    for w in wins:
        w.destroy()

    # 3) 模拟下一批开始重建任务清单 → 完成记录仍可重开且内容不变
    app._task_items = {}
    app._task_order = []
    app._v2_stats = {"books": 0, "pass": 0, "review": 0,
                     "degraded": 0, "calls": 0, "cache_hits": 0}
    app._review_books = []
    app._refresh_result_panel()
    assert app.result_counts_var.get() == "已完成 0 · 失败 0 · 跳过 0 · 剩余 0"
    assert app.result_review_var.get() == "", "新批次开始后复核明细应清空"
    app._reopen_last_settlement()
    wins = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
    assert len(wins) == 1, f"完成记录应重开结算页，实际 {len(wins)}"
    for w in wins:
        w.destroy()

    # 4) MinerU 剩余额度行（临时 db 注入一条 mineru 用量）
    #    口径早已改为「每日 5,000 份文件」；老格式 usage 行按 1 份回落，
    #    故这里只锁「剩余 + 分母 5,000 份」，不再写死具体已用数。
    tmp = tempfile.mkdtemp()
    app.output_var.set(tmp)
    db = Database(os.path.join(tmp, "batch_ocr.db"))
    db._exec(
        "INSERT INTO usage_calls (run_id, file_id, page_num, engine, model, stage,"
        " prompt_tokens, completion_tokens, total_tokens, elapsed_sec, status,"
        " error_type, extra, created_at)"
        " VALUES ('r1', NULL, NULL, 'mineru', 'm', 'recognize', NULL, NULL, NULL,"
        " 1.0, 'ok', NULL, '{\"batch_pages\": 300}', datetime('now','localtime'))")
    app._refresh_quota_line()
    assert app._quota_line is not None, "额度行应可读"
    assert "剩余" in app._quota_line[0] and "5,000 份" in app._quota_line[0], app._quota_line
    app._refresh_result_panel()
    assert "剩余" in app.result_quota_var.get(), app.result_quota_var.get()
    db.close()

    # 5) 结算页滚动：内容挂在 Canvas 里、scrollregion 完整、滚轮可用、
    #    按钮行留在外层（不随明细滚走）。把视口故意压矮验证 yview 真能滚。
    def _find_canvas(widget):
        for child in widget.winfo_children():
            if isinstance(child, tk.Canvas):
                return child
            found = _find_canvas(child)
            if found is not None:
                return found
        return None

    long_snap = {
        "time": "2026-11-14 13:36:53",
        "stats": {"books": 12, "pass": 0, "review": 0, "degraded": 0,
                  "calls": 21, "cache_hits": 0},
        "review_books": [],
        "failed": [(f"book{i}.pdf", "error") for i in range(12)],
        "paths": {f"book{i}.pdf": f"D:/x/book{i}.pdf" for i in range(12)},
        "reasons": {f"book{i}.pdf": [f"原因{j}" for j in range(3)]
                    for i in range(12)},
    }
    app._open_settlement_window(long_snap)
    wins = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
    assert len(wins) == 1, f"长结算页应只有 1 个窗口，实际 {len(wins)}"
    win = wins[0]
    root.update_idletasks()
    cv = _find_canvas(win)
    assert cv is not None, "结算页应有可滚动画布"
    cv.configure(height=100)
    root.update_idletasks()
    bbox = cv.bbox("all")
    assert bbox and bbox[3] > 100, f"scrollregion 应包含全部明细: {bbox}"
    cv.yview_moveto(0.5)
    assert cv.yview()[0] > 0, "内容应可向下滚动"
    assert win.bind("<MouseWheel>"), "滚轮应绑定到结算窗口"
    win.destroy()

    # 6) 用户清单一键清空：含已完成/失败行与导入栏残留一起收掉
    assert hasattr(app, "btn_clear_tasks"), "用户清单应有快速清空按钮"
    app.input_var.set("D:/x/a.pdf|D:/x/b.pdf")
    app._add_task_row("a.pdf", "D:/x/a.pdf")
    app._add_task_row("b.pdf", "D:/x/b.pdf")
    app._clear_task_list()
    assert app._task_items == {} and app._task_order == []
    assert app.input_var.get() == "", app.input_var.get()

    # 7) 清空入口只剩用户清单标题行一处：统一启停列表只有 1 个
    assert hasattr(app, "btn_clear_tasks")
    assert not hasattr(app, "btn_clear_tasks_flow")
    assert len(app._clear_task_btns) == 1
    app.input_var.set("D:/x/c.pdf")
    app._add_task_row("c.pdf", "D:/x/c.pdf")
    assert app._task_items, "前置条件：清单里应有一行"
    app.btn_clear_tasks.invoke()
    assert app._task_items == {} and app.input_var.get() == ""

    # 8) 跳过库里已完成的书：默认开，控件在导入/选书区
    assert app.skip_done_var.get() is True
    assert hasattr(app, "cb_skip_done")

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
