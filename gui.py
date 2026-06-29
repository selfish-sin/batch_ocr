"""
批量OCR处理系统 - GUI界面（完整版）
功能：拖拽文件、实时进度、历史记录、术语表编辑、输出格式选择。
"""

import os
import sys
import json
import subprocess
import threading
import time
import re
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

# Windows拖拽支持（可选依赖，没有也能用）
try:
    import windnd
    HAS_DND = True
except ImportError:
    HAS_DND = False

# Tkinter原生拖拽备选方案
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    HAS_TK_DND = True
except ImportError:
    HAS_TK_DND = False

HISTORY_FILE = os.path.join(os.path.dirname(__file__), ".gui_history.json")
GLOSSARY_FILE = os.path.join(os.path.dirname(__file__), "glossary", "default.yaml")


class BatchOCRGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("批量OCR处理系统 v2.0")
        self.root.geometry("880x700")
        self.root.minsize(780, 600)

        # 变量
        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar(value=os.path.abspath("output"))
        self.ai_var = tk.StringVar(value="none")
        self.clean_pdf_var = tk.BooleanVar(value=False)
        self.force_var = tk.BooleanVar(value=False)
        self.workers_var = tk.IntVar(value=1)
        # 输出格式选择
        self.out_txt_var = tk.BooleanVar(value=True)
        self.out_pdf_var = tk.BooleanVar(value=True)
        self.out_docx_var = tk.BooleanVar(value=False)
        self.out_report_var = tk.BooleanVar(value=True)

        # 状态
        self.running = False
        self.process = None
        self.start_time = None
        self.total_pages = 0
        self.done_pages = 0

        # 历史记录
        self.history = self._load_history()

        self._build_ui()
        self._setup_dnd()
        self._update_status("就绪 - 拖拽文件到窗口或点击选择")

    # ─── UI 构建 ───────────────────────────────────────────────

    def _build_ui(self):
        # 顶部标题栏
        header = tk.Frame(self.root, bg="#1677ff", height=42)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(header, text="  批量OCR处理系统", font=("Microsoft YaHei", 13, "bold"),
                 bg="#1677ff", fg="white").pack(side="left", padx=10, pady=8)
        tk.Label(header, text="v2.0", font=("Microsoft YaHei", 9),
                 bg="#1677ff", fg="#cce0ff").pack(side="left")

        # 用Notebook做标签页
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=4)

        # ─ 标签1：主处理页 ─
        self.tab_main = tk.Frame(self.notebook, padx=10, pady=8)
        self.notebook.add(self.tab_main, text=" 处理 ")
        self._build_main_tab()

        # ─ 标签2：术语表 ─
        self.tab_glossary = tk.Frame(self.notebook, padx=10, pady=8)
        self.notebook.add(self.tab_glossary, text=" 术语表 ")
        self._build_glossary_tab()

        # ─ 标签3：历史记录 ─
        self.tab_history = tk.Frame(self.notebook, padx=10, pady=8)
        self.notebook.add(self.tab_history, text=" 历史 ")
        self._build_history_tab()

    def _build_main_tab(self):
        main = self.tab_main

        # ── 输入选择 ──
        row0 = tk.Frame(main)
        row0.pack(fill="x", pady=4)
        tk.Label(row0, text="输入：", width=7, anchor="e").pack(side="left")
        self.input_entry = tk.Entry(row0, textvariable=self.input_var, width=52)
        self.input_entry.pack(side="left", padx=4)
        tk.Button(row0, text="选文件", command=self.choose_file, width=7).pack(side="left", padx=2)
        tk.Button(row0, text="选文件夹", command=self.choose_folder, width=7).pack(side="left", padx=2)

        # ── 输出目录 ──
        row1 = tk.Frame(main)
        row1.pack(fill="x", pady=4)
        tk.Label(row1, text="输出：", width=7, anchor="e").pack(side="left")
        tk.Entry(row1, textvariable=self.output_var, width=52).pack(side="left", padx=4)
        tk.Button(row1, text="选择", command=self.choose_output, width=7).pack(side="left", padx=2)
        tk.Button(row1, text="打开", command=self.open_output, width=7).pack(side="left", padx=2)

        # ── 参数行1 ──
        row2 = tk.Frame(main)
        row2.pack(fill="x", pady=5)
        tk.Label(row2, text="AI模式：", width=7, anchor="e").pack(side="left")
        ai_menu = ttk.Combobox(row2, textvariable=self.ai_var, width=11, state="readonly",
                               values=["none", "auto", "proofread", "translate", "polish"])
        ai_menu.pack(side="left", padx=4)
        tk.Label(row2, text="并发：").pack(side="left", padx=(14, 0))
        tk.Spinbox(row2, from_=1, to=8, width=3, textvariable=self.workers_var).pack(side="left", padx=4)
        tk.Checkbutton(row2, text="重排版PDF", variable=self.clean_pdf_var).pack(side="left", padx=12)
        tk.Checkbutton(row2, text="强制重跑", variable=self.force_var).pack(side="left", padx=4)

        # ── 输出格式选择 ──
        row_fmt = tk.LabelFrame(main, text="输出格式", padx=8, pady=4)
        row_fmt.pack(fill="x", pady=4)
        tk.Checkbutton(row_fmt, text="文本(.txt)", variable=self.out_txt_var).pack(side="left", padx=8)
        tk.Checkbutton(row_fmt, text="可搜索PDF", variable=self.out_pdf_var).pack(side="left", padx=8)
        tk.Checkbutton(row_fmt, text="Word(.docx)", variable=self.out_docx_var).pack(side="left", padx=8)
        tk.Checkbutton(row_fmt, text="HTML报告", variable=self.out_report_var).pack(side="left", padx=8)

        # ── 按钮行 ──
        row3 = tk.Frame(main)
        row3.pack(fill="x", pady=6)
        self.btn_start = tk.Button(row3, text="▶ 开始处理", command=self.start,
                                   bg="#1677ff", fg="white", font=("Microsoft YaHei", 10, "bold"),
                                   width=14)
        self.btn_start.pack(side="left", padx=4)
        self.btn_stop = tk.Button(row3, text="■ 停止", command=self.stop,
                                  state="disabled", width=8)
        self.btn_stop.pack(side="left", padx=4)

        # ── 进度区域 ──
        prog_frame = tk.Frame(main)
        prog_frame.pack(fill="x", pady=4)
        self.progress = ttk.Progressbar(prog_frame, mode="determinate", length=500)
        self.progress.pack(side="left", fill="x", expand=True)
        self.progress_label = tk.Label(prog_frame, text="0/0 页", width=12, anchor="e")
        self.progress_label.pack(side="right", padx=6)

        # ── 状态栏 ──
        status_frame = tk.Frame(main)
        status_frame.pack(fill="x")
        self.status_var = tk.StringVar()
        tk.Label(status_frame, textvariable=self.status_var, anchor="w", fg="#555").pack(side="left")
        self.time_label = tk.Label(status_frame, text="", anchor="e", fg="#888")
        self.time_label.pack(side="right")

        # ── 日志 ──
        self.log = scrolledtext.ScrolledText(main, width=100, height=14,
                                             font=("Consolas", 9), wrap="word")
        self.log.pack(fill="both", expand=True, pady=(6, 0))
        self.log.tag_configure("error", foreground="#d32f2f")
        self.log.tag_configure("success", foreground="#2e7d32")
        self.log.tag_configure("info", foreground="#1565c0")
        self.log.tag_configure("dim", foreground="#999")

    def _build_glossary_tab(self):
        """术语表编辑标签页"""
        tab = self.tab_glossary

        tk.Label(tab, text="术语对照表（用于AI翻译时保持术语一致）",
                 font=("Microsoft YaHei", 10)).pack(anchor="w", pady=(0, 8))

        # 工具栏
        toolbar = tk.Frame(tab)
        toolbar.pack(fill="x", pady=4)
        tk.Button(toolbar, text="+ 添加", command=self._glossary_add, width=8).pack(side="left", padx=2)
        tk.Button(toolbar, text="删除选中", command=self._glossary_delete, width=8).pack(side="left", padx=2)
        tk.Button(toolbar, text="保存", command=self._glossary_save, width=8).pack(side="left", padx=2)
        tk.Button(toolbar, text="重新加载", command=self._glossary_load, width=8).pack(side="left", padx=2)

        # 术语表格
        columns = ("en", "zh", "note")
        self.glossary_tree = ttk.Treeview(tab, columns=columns, show="headings", height=16)
        self.glossary_tree.heading("en", text="原文/英文")
        self.glossary_tree.heading("zh", text="译文/中文")
        self.glossary_tree.heading("note", text="备注")
        self.glossary_tree.column("en", width=220)
        self.glossary_tree.column("zh", width=220)
        self.glossary_tree.column("note", width=160)

        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=self.glossary_tree.yview)
        self.glossary_tree.configure(yscrollcommand=scrollbar.set)
        self.glossary_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # 双击编辑
        self.glossary_tree.bind("<Double-1>", self._glossary_edit)

        # 加载现有术语
        self._glossary_load()

    def _glossary_load(self):
        """从YAML加载术语表"""
        self.glossary_tree.delete(*self.glossary_tree.get_children())
        if not os.path.exists(GLOSSARY_FILE):
            return
        try:
            import yaml
            with open(GLOSSARY_FILE, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            terms = data.get("terms", [])
            for t in terms:
                self.glossary_tree.insert("", "end", values=(
                    t.get("en", ""), t.get("zh", ""), t.get("note", "")
                ))
        except Exception as e:
            messagebox.showerror("错误", f"加载术语表失败：{e}")

    def _glossary_save(self):
        """保存术语表到YAML"""
        try:
            import yaml
            terms = []
            for item in self.glossary_tree.get_children():
                vals = self.glossary_tree.item(item, "values")
                entry = {"en": vals[0], "zh": vals[1]}
                if vals[2]:
                    entry["note"] = vals[2]
                terms.append(entry)

            os.makedirs(os.path.dirname(GLOSSARY_FILE), exist_ok=True)
            with open(GLOSSARY_FILE, "w", encoding="utf-8") as f:
                yaml.dump({"terms": terms}, f, allow_unicode=True, default_flow_style=False)
            messagebox.showinfo("成功", f"已保存 {len(terms)} 条术语")
        except Exception as e:
            messagebox.showerror("错误", f"保存失败：{e}")

    def _glossary_add(self):
        """添加新术语"""
        win = tk.Toplevel(self.root)
        win.title("添加术语")
        win.geometry("360x180")
        win.transient(self.root)

        tk.Label(win, text="原文/英文：").grid(row=0, column=0, padx=8, pady=6, sticky="e")
        en_var = tk.StringVar()
        tk.Entry(win, textvariable=en_var, width=28).grid(row=0, column=1, padx=8, pady=6)

        tk.Label(win, text="译文/中文：").grid(row=1, column=0, padx=8, pady=6, sticky="e")
        zh_var = tk.StringVar()
        tk.Entry(win, textvariable=zh_var, width=28).grid(row=1, column=1, padx=8, pady=6)

        tk.Label(win, text="备注：").grid(row=2, column=0, padx=8, pady=6, sticky="e")
        note_var = tk.StringVar()
        tk.Entry(win, textvariable=note_var, width=28).grid(row=2, column=1, padx=8, pady=6)

        def confirm():
            if en_var.get() and zh_var.get():
                self.glossary_tree.insert("", "end", values=(en_var.get(), zh_var.get(), note_var.get()))
                win.destroy()
        tk.Button(win, text="确定", command=confirm, width=10).grid(row=3, column=1, pady=10)

    def _glossary_delete(self):
        """删除选中术语"""
        selected = self.glossary_tree.selection()
        if not selected:
            return
        for item in selected:
            self.glossary_tree.delete(item)

    def _glossary_edit(self, event):
        """双击编辑术语"""
        item = self.glossary_tree.selection()
        if not item:
            return
        item = item[0]
        vals = self.glossary_tree.item(item, "values")

        win = tk.Toplevel(self.root)
        win.title("编辑术语")
        win.geometry("360x180")
        win.transient(self.root)

        tk.Label(win, text="原文/英文：").grid(row=0, column=0, padx=8, pady=6, sticky="e")
        en_var = tk.StringVar(value=vals[0])
        tk.Entry(win, textvariable=en_var, width=28).grid(row=0, column=1, padx=8, pady=6)

        tk.Label(win, text="译文/中文：").grid(row=1, column=0, padx=8, pady=6, sticky="e")
        zh_var = tk.StringVar(value=vals[1])
        tk.Entry(win, textvariable=zh_var, width=28).grid(row=1, column=1, padx=8, pady=6)

        tk.Label(win, text="备注：").grid(row=2, column=0, padx=8, pady=6, sticky="e")
        note_var = tk.StringVar(value=vals[2])
        tk.Entry(win, textvariable=note_var, width=28).grid(row=2, column=1, padx=8, pady=6)

        def confirm():
            self.glossary_tree.item(item, values=(en_var.get(), zh_var.get(), note_var.get()))
            win.destroy()
        tk.Button(win, text="确定", command=confirm, width=10).grid(row=3, column=1, pady=10)

    def _build_history_tab(self):
        """历史记录标签页"""
        tab = self.tab_history

        tk.Label(tab, text="处理历史（最近20条）",
                 font=("Microsoft YaHei", 10)).pack(anchor="w", pady=(0, 8))

        # 工具栏
        toolbar = tk.Frame(tab)
        toolbar.pack(fill="x", pady=4)
        tk.Button(toolbar, text="重新处理", command=self._history_rerun, width=10).pack(side="left", padx=2)
        tk.Button(toolbar, text="清空历史", command=self._history_clear, width=10).pack(side="left", padx=2)

        # 历史列表
        columns = ("time", "input", "ai", "pages", "status")
        self.history_tree = ttk.Treeview(tab, columns=columns, show="headings", height=18)
        self.history_tree.heading("time", text="时间")
        self.history_tree.heading("input", text="输入")
        self.history_tree.heading("ai", text="AI模式")
        self.history_tree.heading("pages", text="页数")
        self.history_tree.heading("status", text="状态")
        self.history_tree.column("time", width=140)
        self.history_tree.column("input", width=280)
        self.history_tree.column("ai", width=80)
        self.history_tree.column("pages", width=60)
        self.history_tree.column("status", width=70)

        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=self.history_tree.yview)
        self.history_tree.configure(yscrollcommand=scrollbar.set)
        self.history_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self._history_refresh()

    # ─── 拖拽支持 ───────────────────────────────────────────────

    def _setup_dnd(self):
        """设置拖拽文件支持（多种方案自动选择）"""
        if HAS_DND:
            # 方案1: windnd（最简单）
            windnd.hook_dropfiles(self.root, func=self._on_drop)
        elif HAS_TK_DND:
            # 方案2: tkinterdnd2
            self.root.drop_target_register(DND_FILES)
            self.root.dnd_bind('<<Drop>>', self._on_drop_tkdnd)
        # 都没有时，输入框支持Ctrl+V粘贴路径即可

    def _on_drop(self, files):
        """windnd拖拽回调"""
        if not files:
            return
        path = files[0].decode("gbk") if isinstance(files[0], bytes) else files[0]
        self.input_var.set(path)
        self.notebook.select(0)
        self._update_status(f"已拖入：{os.path.basename(path)}")

    def _on_drop_tkdnd(self, event):
        """tkinterdnd2拖拽回调"""
        path = event.data.strip("{}")
        self.input_var.set(path)
        self.notebook.select(0)
        self._update_status(f"已拖入：{os.path.basename(path)}")

    # ─── 文件选择 ───────────────────────────────────────────────

    def choose_file(self):
        path = filedialog.askopenfilename(
            filetypes=[("PDF/图片", "*.pdf *.jpg *.jpeg *.png *.tif *.tiff *.bmp *.webp"),
                       ("所有文件", "*.*")])
        if path:
            self.input_var.set(path)

    def choose_folder(self):
        path = filedialog.askdirectory()
        if path:
            self.input_var.set(path)

    def choose_output(self):
        path = filedialog.askdirectory()
        if path:
            self.output_var.set(path)

    def open_output(self):
        out = self.output_var.get()
        if os.path.isdir(out):
            os.startfile(out)
        else:
            messagebox.showinfo("提示", f"目录不存在：{out}")

    # ─── 控制逻辑 ───────────────────────────────────────────────

    def start(self):
        if not self.input_var.get():
            messagebox.showerror("错误", "请选择输入文件或文件夹")
            return
        if self.running:
            return

        self.running = True
        self.start_time = time.time()
        self.total_pages = 0
        self.done_pages = 0
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.progress["value"] = 0
        self.progress["mode"] = "indeterminate"
        self.progress.start(15)
        self.progress_label.config(text="统计中...")
        self.log.delete("1.0", tk.END)
        self._update_status("处理中...")
        self._tick_timer()

        thread = threading.Thread(target=self._run_process, daemon=True)
        thread.start()

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self._append_log("\n⚠️ 用户终止了处理\n", "error")
        self._finish("已停止")

    def _finish(self, msg="完成"):
        self.running = False
        self.process = None
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.progress.stop()
        self.progress["mode"] = "determinate"
        self._update_status(msg)

    def _update_status(self, msg):
        self.status_var.set(msg)

    def _tick_timer(self):
        if not self.running:
            return
        elapsed = int(time.time() - self.start_time)
        m, s = divmod(elapsed, 60)
        self.time_label.config(text=f"耗时 {m:02d}:{s:02d}")
        self.root.after(1000, self._tick_timer)

    def _update_progress(self, done, total):
        """更新进度条为确定模式"""
        def do_update():
            if total > 0:
                self.progress.stop()
                self.progress["mode"] = "determinate"
                self.progress["maximum"] = total
                self.progress["value"] = done
                self.progress_label.config(text=f"{done}/{total} 页")
        self.root.after(0, do_update)

    # ─── 子进程执行 ───────────────────────────────────────────────

    def _run_process(self):
        main_py = os.path.join(os.path.dirname(__file__), "main.py")
        cmd = [
            sys.executable, main_py,
            "--input", self.input_var.get(),
            "--output", self.output_var.get(),
            "--ai", self.ai_var.get(),
            "--workers", str(self.workers_var.get()),
        ]
        if self.clean_pdf_var.get():
            cmd.append("--clean-pdf")
        if self.force_var.get():
            cmd.append("--force")

        # 输出格式参数
        formats = []
        if self.out_txt_var.get():
            formats.append("txt")
        if self.out_pdf_var.get():
            formats.append("pdf")
        if self.out_docx_var.get():
            formats.append("docx")
        if self.out_report_var.get():
            formats.append("report")
        if formats:
            cmd.extend(["--formats", ",".join(formats)])

        self._append_log(f"命令：{' '.join(cmd)}\n\n", "info")

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"

        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env
            )

            for line in self.process.stdout:
                self._parse_progress(line)
                if "❌" in line or "ERROR" in line or "失败" in line:
                    self._append_log(line, "error")
                elif "✅" in line or "完成" in line:
                    self._append_log(line, "success")
                elif "进度" in line or "%" in line:
                    self._append_log(line, "dim")
                else:
                    self._append_log(line)

            code = self.process.wait()

            # 记录历史
            self._add_history("完成" if code == 0 else f"错误({code})")

            if code == 0:
                self._append_log("\n✅ 处理完成！\n", "success")
                self.root.after(0, lambda: self._finish("处理完成"))
                self.root.after(100, self._ask_open_output)
            else:
                self._append_log(f"\n❌ 进程退出码：{code}\n", "error")
                self.root.after(0, lambda: self._finish(f"异常退出(code={code})"))

        except Exception as e:
            self._append_log(f"\n❌ 启动失败：{e}\n", "error")
            self.root.after(0, lambda: self._finish("启动失败"))

    def _parse_progress(self, line):
        """从输出解析进度信息"""
        # 匹配 "共 N 页待处理"
        m = re.search(r"共\s*(\d+)\s*页", line)
        if m:
            self.total_pages = int(m.group(1))
            self._update_progress(0, self.total_pages)
            return

        # 匹配tqdm进度 "50%|████| 1/2"
        m = re.search(r"(\d+)/(\d+)\s*\[", line)
        if m:
            done = int(m.group(1))
            total = int(m.group(2))
            self._update_progress(done, total)
            return

        # 匹配 "页面: 3/10 页"
        m = re.search(r"页面[：:]\s*(\d+)/(\d+)", line)
        if m:
            self._update_progress(int(m.group(1)), int(m.group(2)))

    def _ask_open_output(self):
        out = self.output_var.get()
        if os.path.isdir(out):
            if messagebox.askyesno("完成", "处理完成！是否打开输出目录？"):
                os.startfile(out)

    def _append_log(self, text, tag=None):
        def do_append():
            if tag:
                self.log.insert(tk.END, text, tag)
            else:
                self.log.insert(tk.END, text)
            self.log.see(tk.END)
        self.root.after(0, do_append)

    # ─── 历史记录 ───────────────────────────────────────────────

    def _load_history(self):
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return []

    def _save_history(self):
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(self.history[-20:], f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _add_history(self, status):
        entry = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "input": self.input_var.get(),
            "output": self.output_var.get(),
            "ai": self.ai_var.get(),
            "pages": self.total_pages,
            "status": status,
        }
        self.history.append(entry)
        self._save_history()
        self.root.after(0, self._history_refresh)

    def _history_refresh(self):
        if not hasattr(self, "history_tree"):
            return
        self.history_tree.delete(*self.history_tree.get_children())
        for entry in reversed(self.history[-20:]):
            self.history_tree.insert("", "end", values=(
                entry.get("time", ""),
                os.path.basename(entry.get("input", "")),
                entry.get("ai", ""),
                entry.get("pages", ""),
                entry.get("status", ""),
            ))

    def _history_rerun(self):
        selected = self.history_tree.selection()
        if not selected:
            messagebox.showinfo("提示", "请先选择一条历史记录")
            return
        idx_from_end = self.history_tree.index(selected[0])
        entry = list(reversed(self.history[-20:]))[idx_from_end]
        self.input_var.set(entry.get("input", ""))
        self.output_var.set(entry.get("output", ""))
        self.ai_var.set(entry.get("ai", "none"))
        self.notebook.select(0)
        self._update_status(f"已加载历史任务：{os.path.basename(entry.get('input', ''))}")

    def _history_clear(self):
        if messagebox.askyesno("确认", "确定清空所有历史记录？"):
            self.history = []
            self._save_history()
            self._history_refresh()


if __name__ == "__main__":
    root = tk.Tk()
    app = BatchOCRGUI(root)
    root.mainloop()
