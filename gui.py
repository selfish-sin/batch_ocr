"""
批量OCR处理系统 GUI v4.1

═══════════════════════════════════════════════════════════════
  操作步骤
═══════════════════════════════════════════════════════════════
1. 选择工作模式：标准流程(推荐) 或 自定义
2. 导入文件（文件夹 = 批量处理）
3. 勾选"文献翻译"（外文文献才需要）
4. 点"开始处理"

═══════════════════════════════════════════════════════════════
  标准流程：识别 → 文字校订 → 文档生成
  开启翻译：识别 → 文献翻译 → 文字校订 → 文档生成

  文字校订：仅优化格式/标点/段落，不改字不改内容
  文献翻译：外文→中文，翻译后再校订优化
═══════════════════════════════════════════════════════════════
"""

import os, sys, json, subprocess, threading, time, re
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

# tkinterdnd2: 可靠的 Tkinter 原生拖拽支持
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False

HISTORY_FILE = os.path.join(os.path.dirname(__file__), ".gui_history.json")
GLOSSARY_FILE = os.path.join(os.path.dirname(__file__), "glossary", "default.yaml")


class BatchOCRGUI:

    def __init__(self, root):
        self.root = root
        self.root.title("批量OCR处理系统 v4.1")
        self.root.geometry("900x700")
        self.root.minsize(760, 560)

        # 变量
        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar(value=os.path.abspath("output"))
        self.mode_var = tk.StringVar(value="full")
        self.translate_var = tk.BooleanVar(value=False)
        self.proofread_var = tk.BooleanVar(value=True)
        self.recognize_var = tk.BooleanVar(value=True)
        self.output_var_stage = tk.BooleanVar(value=True)
        self.clean_pdf_var = tk.BooleanVar(value=False)
        self.force_var = tk.BooleanVar(value=False)
        self.workers_var = tk.IntVar(value=2)
        self.out_txt_var = tk.BooleanVar(value=True)
        self.out_pdf_var = tk.BooleanVar(value=True)
        self.out_docx_var = tk.BooleanVar(value=False)
        self.out_report_var = tk.BooleanVar(value=True)

        self.running = False
        self.process = None
        self.start_time = None
        self.history = self._load_history()

        self._build_ui()
        self._setup_dnd()
        self._update_status("就绪")

    # ═══════════════════════════════════════════════════════
    #  UI
    # ═══════════════════════════════════════════════════════

    def _build_ui(self):
        header = tk.Frame(self.root, bg="#1677ff", height=40)
        header.pack(fill="x"); header.pack_propagate(False)
        tk.Label(header, text="  批量OCR处理系统", font=("Microsoft YaHei", 13, "bold"),
                 bg="#1677ff", fg="white").pack(side="left", padx=10, pady=6)
        tk.Label(header, text="v4.1", font=("Microsoft YaHei", 9),
                 bg="#1677ff", fg="#cce0ff").pack(side="left")

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=4)

        self.tab_main = tk.Frame(self.notebook, padx=10, pady=8)
        self.notebook.add(self.tab_main, text=" 处理 ")
        self._build_main_tab()

        self.tab_glossary = tk.Frame(self.notebook, padx=10, pady=8)
        self.notebook.add(self.tab_glossary, text=" 术语表 ")
        self._build_glossary_tab()

        self.tab_history = tk.Frame(self.notebook, padx=10, pady=8)
        self.notebook.add(self.tab_history, text=" 历史 ")
        self._build_history_tab()

    def _build_main_tab(self):
        m = self.tab_main

        # 工作模式
        mf = tk.LabelFrame(m, text="工作模式", padx=10, pady=6)
        mf.pack(fill="x", pady=4)
        tk.Radiobutton(mf, text="标准流程（推荐）— 全自动：识别 → 校订 → 输出",
                       variable=self.mode_var, value="full",
                       command=self._on_mode_change).pack(anchor="w")
        tk.Radiobutton(mf, text="自定义 — 自选环节和参数",
                       variable=self.mode_var, value="custom",
                       command=self._on_mode_change).pack(anchor="w", pady=(2, 0))

        # 导入
        r1 = tk.Frame(m); r1.pack(fill="x", pady=4)
        tk.Label(r1, text="导入：", width=7, anchor="e").pack(side="left")
        tk.Entry(r1, textvariable=self.input_var, width=50).pack(side="left", padx=4)
        tk.Button(r1, text="选文件", command=self.choose_file, width=7).pack(side="left", padx=2)
        tk.Button(r1, text="多选文件", command=self.choose_files, width=7).pack(side="left", padx=2)
        tk.Button(r1, text="选文件夹", command=self.choose_folder, width=7).pack(side="left", padx=2)

        r2 = tk.Frame(m); r2.pack(fill="x", pady=4)
        tk.Label(r2, text="输出：", width=7, anchor="e").pack(side="left")
        tk.Entry(r2, textvariable=self.output_var, width=50).pack(side="left", padx=4)
        tk.Button(r2, text="选择", command=self.choose_output, width=7).pack(side="left", padx=2)
        tk.Button(r2, text="打开", command=self.open_output, width=7).pack(side="left", padx=2)

        # 拖拽区域（可视提示）
        self.drop_zone = tk.LabelFrame(
            m, text="   📂 拖拽文件到此处（支持 PDF / 图片）  ",
            padx=10, pady=14, fg="#1677ff",
            font=("Microsoft YaHei", 9)
        )
        self.drop_zone.pack(fill="x", pady=(6, 2))
        self.drop_zone.configure(relief="groove", bd=2)

        self.drop_hint = tk.Label(
            self.drop_zone,
            text="将 PDF 或图片文件/文件夹拖入此区域自动导入",
            fg="#999", font=("Microsoft YaHei", 9),
            cursor="hand2"
        )
        self.drop_hint.pack()

        # 标准流程说明（替代翻译开关）
        tf = tk.LabelFrame(m, text="处理流程", padx=10, pady=6)
        tf.pack(fill="x", pady=4)
        self.lbl_flow = tk.Label(tf, text="", fg="#555", font=("Microsoft YaHei", 9),
                                  justify="left")
        self.lbl_flow.pack(anchor="w")

        # 自定义环节（仅自定义模式显示）
        self.custom_stage_frame = tk.Frame(tf)
        self.cb_recognize = tk.Checkbutton(self.custom_stage_frame, text="文本识别",
                                           variable=self.recognize_var)
        self.cb_translate_custom = tk.Checkbutton(self.custom_stage_frame, text="文献翻译",
                                                   variable=self.translate_var)
        self.cb_proofread = tk.Checkbutton(self.custom_stage_frame, text="文字校订",
                                           variable=self.proofread_var)
        self.cb_output = tk.Checkbutton(self.custom_stage_frame, text="文档生成",
                                        variable=self.output_var_stage)

        # 输出格式
        of = tk.LabelFrame(m, text="输出格式", padx=10, pady=6)
        of.pack(fill="x", pady=4)
        tk.Checkbutton(of, text="txt", variable=self.out_txt_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="可搜索PDF（嵌入文字层）", variable=self.out_pdf_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="docx", variable=self.out_docx_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="HTML报告", variable=self.out_report_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="排版PDF", variable=self.clean_pdf_var).pack(side="left", padx=8)
        tk.Label(of, text="并发：").pack(side="left", padx=(12, 0))
        tk.Spinbox(of, from_=1, to=8, width=3, textvariable=self.workers_var).pack(side="left")
        tk.Checkbutton(of, text="忽略缓存", variable=self.force_var).pack(side="left", padx=8)

        # 按钮
        br = tk.Frame(m); br.pack(fill="x", pady=6)
        self.btn_start = tk.Button(br, text="▶ 开始处理", command=self.start,
                                   bg="#1677ff", fg="white",
                                   font=("Microsoft YaHei", 10, "bold"), width=14)
        self.btn_start.pack(side="left", padx=4)
        self.btn_stop = tk.Button(br, text="■ 停止", command=self.stop, state="disabled", width=8)
        self.btn_stop.pack(side="left", padx=4)

        # 环节进度
        sf = tk.LabelFrame(m, text="环节进度", padx=10, pady=6)
        sf.pack(fill="x", pady=4)
        self.stage_labels = {}
        for key, name in [("recognize", "文本识别"), ("translate", "文献翻译"),
                           ("proofread", "文字校订"), ("output", "文档生成")]:
            row = tk.Frame(sf); row.pack(fill="x")
            var = tk.StringVar(value="· 等待中")
            tk.Label(row, text=f"{name}：", width=10, anchor="e", fg="#555").pack(side="left")
            tk.Label(row, textvariable=var, anchor="w", fg="#888",
                     font=("Microsoft YaHei", 9)).pack(side="left")
            self.stage_labels[key] = var

        self.progress = ttk.Progressbar(sf, mode="determinate", length=600)
        self.progress.pack(fill="x", pady=(6, 2))
        self.progress_label = tk.Label(sf, text="", anchor="e", font=("Consolas", 9))
        self.progress_label.pack()

        sr = tk.Frame(m); sr.pack(fill="x", pady=(2, 0))
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(sr, textvariable=self.status_var, anchor="w", fg="#555").pack(side="left")
        self.auto_scroll = tk.BooleanVar(value=True)
        tk.Checkbutton(sr, text="自动滚动", variable=self.auto_scroll,
                       font=("Microsoft YaHei", 8), fg="#888",
                       selectcolor=sr.cget("bg") if hasattr(sr, "cget") else "#2d2d2d").pack(side="left", padx=8)
        self.time_label = tk.Label(sr, text="", anchor="e", fg="#888")
        self.time_label.pack(side="right")

        self.log = scrolledtext.ScrolledText(m, width=90, height=10,
                                             font=("Consolas", 9), wrap="word")
        self.log.pack(fill="both", expand=True, pady=(6, 0))
        self.log.tag_configure("error", foreground="#d32f2f")
        self.log.tag_configure("success", foreground="#2e7d32")
        self.log.tag_configure("info", foreground="#1565c0")
        self.log.tag_configure("dim", foreground="#999")

        self._on_mode_change()

    def _on_mode_change(self):
        if self.mode_var.get() == "full":
            self.custom_stage_frame.pack_forget()
            self.lbl_flow.config(
                text="标准流程：识别 → AI自动判断语言\n"
                     "  · 中文文献：识别 → 文字校订 → 文档生成\n"
                     "  · 外文文献：识别 → 翻译(含清洗) → 文字校订 → 文档生成")
        else:
            self.custom_stage_frame.pack(fill="x", pady=(4, 0))
            self.cb_recognize.pack(side="left", padx=6)
            self.cb_translate_custom.pack(side="left", padx=6)
            self.cb_proofread.pack(side="left", padx=6)
            self.cb_output.pack(side="left", padx=6)
            self.lbl_flow.config(text="自定义：勾选要执行的环节")

    # ═══════════════════════════════════════════════════════
    #  操作
    # ═══════════════════════════════════════════════════════

    def _setup_dnd(self):
        """拖拽支持：使用 tkinterdnd2"""
        if not HAS_DND:
            # 没安装tkinterdnd2，禁用拖拽提示
            self.drop_hint.config(text="拖拽功能需要安装：pip install tkinterdnd2", fg="#999")
            return

        # 绑定拖拽事件到drop_zone和drop_hint
        self.drop_zone.drop_target_register(DND_FILES)
        self.drop_zone.dnd_bind('<<Drop>>', self._on_dnd_drop)

        self.drop_hint.drop_target_register(DND_FILES)
        self.drop_hint.dnd_bind('<<Drop>>', self._on_dnd_drop)

        # 视觉反馈
        def _on_enter(e):
            self.drop_zone.configure(fg="#ff4d4f", relief="solid")
            self.drop_hint.configure(fg="#ff4d4f", text="松开鼠标导入文件")
        def _on_leave(e):
            self.drop_zone.configure(fg="#1677ff", relief="groove")
            self.drop_hint.configure(fg="#999", text="将 PDF 或图片文件/文件夹拖入此区域自动导入")

        self.drop_zone.bind("<Enter>", _on_enter)
        self.drop_zone.bind("<Leave>", _on_leave)
        self.drop_hint.bind("<Enter>", _on_enter)
        self.drop_hint.bind("<Leave>", _on_leave)
        self.drop_zone.bind("<Button-1>", lambda e: self.choose_files())
        self.drop_hint.bind("<Button-1>", lambda e: self.choose_files())

    def _on_dnd_drop(self, event):
        """tkinterdnd2 拖拽事件处理"""
        import shlex
        try:
            # Windows下event.data格式: "{C:/path/file.pdf}" 或 "{C:/1.pdf} {C:/2.pdf}"
            raw_files = shlex.split(event.data)
        except ValueError:
            raw_files = event.data.split()

        # 清理路径：去除花括号，转为绝对路径
        files = []
        for f in raw_files:
            f = f.strip().strip("{}")
            if f:
                # 转为绝对路径并规范化
                abs_path = os.path.abspath(f)
                files.append(abs_path)

        if files:
            self._on_drop(files)

    def _on_drop(self, files):
        """处理拖入的文件：累加到已有列表，自动去重"""
        if not files:
            return
        VALID_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}

        # 解析已有路径
        existing = set()
        current = self.input_var.get().strip()
        if current:
            for p in current.split(";"):
                p = p.strip()
                if p:
                    existing.add(os.path.normpath(p))

        added = []
        skipped = 0
        for f in files:
            p = str(f).strip()
            # 过滤：只接受支持的图片/PDF格式或文件夹
            ext = os.path.splitext(p)[1].lower()
            if ext not in VALID_EXT and not os.path.isdir(p):
                skipped += 1
                continue
            # 去重
            norm = os.path.normpath(p)
            if norm in existing:
                continue
            existing.add(norm)
            added.append(p)

        if added:
            # 合并已有 + 新增
            all_paths = list(existing)
            self.input_var.set(";".join(all_paths))
            msg = f"已导入 {len(all_paths)} 个文件（新增 {len(added)}）"
            if skipped:
                msg += f"，跳过 {skipped} 个不支持类型"
            self._update_status(msg)
            # 更新拖拽区域提示
            self.drop_hint.configure(
                text=f"已导入 {len(all_paths)} 个文件 · 可继续拖入添加")
        elif skipped:
            self._update_status(f"跳过 {skipped} 个不支持的文件类型")

    def choose_file(self):
        p = filedialog.askopenfilename(
            filetypes=[("PDF/图片", "*.pdf *.jpg *.jpeg *.png *.tif *.tiff *.bmp *.webp")])
        if p: self.input_var.set(p)

    def choose_files(self):
        """多选文件"""
        paths = filedialog.askopenfilenames(
            title="选择多个文件",
            filetypes=[("PDF/图片", "*.pdf *.jpg *.jpeg *.png *.tif *.tiff *.bmp *.webp")])
        if paths:
            self.input_var.set(";".join(paths))
            self._update_status(f"已选 {len(paths)} 个文件")

    def choose_folder(self):
        p = filedialog.askdirectory()
        if p: self.input_var.set(p)

    def choose_output(self):
        p = filedialog.askdirectory()
        if p: self.output_var.set(p)

    def open_output(self):
        out = self.output_var.get()
        if os.path.isdir(out): os.startfile(out)
        else: messagebox.showinfo("提示", f"目录不存在：{out}")

    # ═══════════════════════════════════════════════════════
    #  控制
    # ═══════════════════════════════════════════════════════

    def start(self):
        if not self.input_var.get():
            messagebox.showerror("错误", "请先导入文件"); return
        if self.running: return

        self.running = True; self.start_time = time.time()
        self.btn_start.config(state="disabled"); self.btn_stop.config(state="normal")
        self.progress["value"] = 0; self.progress["mode"] = "indeterminate"
        self.progress.start(15); self.progress_label.config(text="准备中...")
        self.log.delete("1.0", tk.END)
        for v in self.stage_labels.values(): v.set("· 等待中")
        self._update_status("处理中..."); self._tick_timer()
        threading.Thread(target=self._run_process, daemon=True).start()

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self._append_log("\n⚠️ 用户终止了处理\n", "error")
        self._finish("已停止")

    def _finish(self, msg="完成"):
        self.running = False; self.process = None
        self.btn_start.config(state="normal"); self.btn_stop.config(state="disabled")
        self.progress.stop(); self.progress["mode"] = "determinate"
        self._update_status(msg)

    def _update_status(self, msg): self.status_var.set(msg)

    def _tick_timer(self):
        if not self.running: return
        elapsed = int(time.time() - self.start_time)
        m, s = divmod(elapsed, 60)
        self.time_label.config(text=f"耗时 {m:02d}:{s:02d}")
        self.root.after(1000, self._tick_timer)

    def _run_process(self):
        main_py = os.path.join(os.path.dirname(__file__), "main.py")

        # 标准流程：全自动判断，不需要传 --translate
        # 自定义：按勾选传参
        if self.mode_var.get() == "full":
            stages = ["recognize", "proofread", "output"]
        else:
            stages = []
            if self.recognize_var.get(): stages.append("recognize")
            if self.translate_var.get(): stages.append("translate")
            if self.proofread_var.get(): stages.append("proofread")
            if self.output_var_stage.get(): stages.append("output")
        if not stages:
            self.root.after(0, lambda: messagebox.showerror("错误", "请至少选择一个环节"))
            self.root.after(0, lambda: self._finish(""))
            return

        formats = []
        if self.out_txt_var.get(): formats.append("txt")
        if self.out_pdf_var.get(): formats.append("pdf")
        if self.out_docx_var.get(): formats.append("docx")
        if self.out_report_var.get(): formats.append("report")

        cmd = [
            sys.executable, main_py,
            "--input", self.input_var.get(),
            "--output", self.output_var.get(),
            "--workers", str(self.workers_var.get()),
            "--stages", ",".join(stages),
            "--formats", ",".join(formats),
        ]
        if self.translate_var.get(): cmd.append("--translate")
        if not self.proofread_var.get(): cmd.append("--noclean")
        if self.clean_pdf_var.get(): cmd.append("--clean-pdf")
        if self.force_var.get(): cmd.append("--force")

        self._append_log(f"环节：{' → '.join(stages)}\n", "info")
        self._append_log(f"命令：{' '.join(cmd)}\n\n", "info")

        env = os.environ.copy(); env["PYTHONIOENCODING"] = "utf-8"
        try:
            self.process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env=env)
            for line in self.process.stdout:
                self._parse_status(line)
                # [STATUS] 行是 JSON 进度数据，不加颜色标记（不含错误语义）
                if "[STATUS]" in line:
                    self._append_log(line)
                elif "失败:" in line or "失败。" in line or "❌" in line or "ERROR" in line or "FATAL" in line:
                    self._append_log(line, "error")
                elif "✅" in line or "完成" in line:
                    self._append_log(line, "success")
                else:
                    self._append_log(line)

            code = self.process.wait()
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

    def _parse_status(self, line):
        m = re.match(r'\[STATUS\]\s+(\{.+\})', line)
        if not m: return
        try: data = json.loads(m.group(1))
        except json.JSONDecodeError: return

        stage = data.get("stage", "")
        mapping = {"文本识别": "recognize", "文献翻译": "translate",
                   "文字校订": "proofread", "文档生成": "output"}
        key = mapping.get(stage)
        if key and key in self.stage_labels:
            pages = data.get("pages", "")
            self.root.after(0, lambda k=key, p=pages:
                self.stage_labels[k].set(f"◉ {p}" if p else "◉ 进行中"))

        pv = data.get("pages", "")
        if isinstance(pv, str) and "/" in pv:
            m = re.match(r'^(\d+)/(\d+)$', pv)
            if m:
                try:
                    d, t = int(m.group(1)), int(m.group(2))
                    self.root.after(0, lambda: self._set_progress(d, t))
                except ValueError:
                    pass

    def _set_progress(self, done, total):
        if total > 0:
            self.progress.stop(); self.progress["mode"] = "determinate"
            self.progress["maximum"] = total; self.progress["value"] = done
            self.progress_label.config(text=f"{done}/{total} 页")

    def _ask_open_output(self):
        out = self.output_var.get()
        if os.path.isdir(out):
            if messagebox.askyesno("完成", "处理完成！是否打开输出目录？"):
                os.startfile(out)

    def _append_log(self, text, tag=None):
        def do():
            if tag: self.log.insert(tk.END, text, tag)
            else: self.log.insert(tk.END, text)
            if self.auto_scroll.get():
                self.log.see(tk.END)
        self.root.after(0, do)

    # ═══════════════════════════════════════════════════════
    #  历史
    # ═══════════════════════════════════════════════════════

    def _load_history(self):
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, "r", encoding="utf-8") as f: return json.load(f)
            except Exception: pass
        return []

    def _save_history(self):
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(self.history[-20:], f, ensure_ascii=False, indent=2)
        except Exception: pass

    def _add_history(self, status):
        self.history.append({
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "input": self.input_var.get(), "output": self.output_var.get(),
            "mode": self.mode_var.get(), "pages": 0, "status": status})
        self._save_history()
        self.root.after(0, self._history_refresh)

    def _history_refresh(self):
        if not hasattr(self, "history_tree"): return
        self.history_tree.delete(*self.history_tree.get_children())
        for e in reversed(self.history[-20:]):
            self.history_tree.insert("", "end", values=(
                e.get("time", ""), os.path.basename(e.get("input", "")),
                e.get("mode", ""), e.get("pages", ""), e.get("status", "")))

    def _history_rerun(self):
        sel = self.history_tree.selection()
        if not sel: return messagebox.showinfo("提示", "请先选择一条历史记录")
        e = list(reversed(self.history[-20:]))[self.history_tree.index(sel[0])]
        self.input_var.set(e.get("input", "")); self.output_var.set(e.get("output", ""))
        self.mode_var.set(e.get("mode", "full")); self._on_mode_change()
        self.notebook.select(0)

    def _history_clear(self):
        if messagebox.askyesno("确认", "确定清空所有历史记录？"):
            self.history = []; self._save_history(); self._history_refresh()

    # ═══════════════════════════════════════════════════════
    #  术语表（沿用 v3）
    # ═══════════════════════════════════════════════════════

    def _build_glossary_tab(self):
        tab = self.tab_glossary
        tk.Label(tab, text="术语对照表（翻译时保持术语一致）",
                 font=("Microsoft YaHei", 10)).pack(anchor="w", pady=(0, 8))
        tb = tk.Frame(tab); tb.pack(fill="x", pady=4)
        tk.Button(tb, text="+ 添加", command=self._g_add, width=8).pack(side="left", padx=2)
        tk.Button(tb, text="删除", command=self._g_del, width=8).pack(side="left", padx=2)
        tk.Button(tb, text="保存", command=self._g_save, width=8).pack(side="left", padx=2)
        tk.Button(tb, text="重新加载", command=self._g_load, width=8).pack(side="left", padx=2)
        cols = ("en", "zh", "note")
        self.gt = ttk.Treeview(tab, columns=cols, show="headings", height=16)
        self.gt.heading("en", text="原文/英文"); self.gt.column("en", width=220)
        self.gt.heading("zh", text="译文/中文"); self.gt.column("zh", width=220)
        self.gt.heading("note", text="备注"); self.gt.column("note", width=160)
        sb = ttk.Scrollbar(tab, orient="vertical", command=self.gt.yview)
        self.gt.configure(yscrollcommand=sb.set)
        self.gt.pack(side="left", fill="both", expand=True); sb.pack(side="right", fill="y")
        self.gt.bind("<Double-1>", self._g_edit)
        self._g_load()

    def _g_load(self):
        self.gt.delete(*self.gt.get_children())
        if not os.path.exists(GLOSSARY_FILE): return
        try:
            import yaml
            with open(GLOSSARY_FILE, "r", encoding="utf-8") as f:
                for t in (yaml.safe_load(f) or {}).get("terms", []):
                    self.gt.insert("", "end", values=(t.get("en", ""), t.get("zh", ""), t.get("note", "")))
        except Exception as e: messagebox.showerror("错误", f"加载术语表失败：{e}")

    def _g_save(self):
        try:
            import yaml
            terms = []
            for i in self.gt.get_children():
                v = self.gt.item(i, "values"); e = {"en": v[0], "zh": v[1]}
                if v[2]: e["note"] = v[2]
                terms.append(e)
            os.makedirs(os.path.dirname(GLOSSARY_FILE), exist_ok=True)
            with open(GLOSSARY_FILE, "w", encoding="utf-8") as f:
                yaml.dump({"terms": terms}, f, allow_unicode=True, default_flow_style=False)
            messagebox.showinfo("成功", f"已保存 {len(terms)} 条术语")
        except Exception as e: messagebox.showerror("错误", f"保存失败：{e}")

    def _g_add(self):
        w = tk.Toplevel(self.root); w.title("添加术语"); w.geometry("360x180"); w.transient(self.root)
        tk.Label(w, text="原文/英文：").grid(row=0, column=0, padx=8, pady=6, sticky="e")
        ev = tk.StringVar(); tk.Entry(w, textvariable=ev, width=28).grid(row=0, column=1, padx=8, pady=6)
        tk.Label(w, text="译文/中文：").grid(row=1, column=0, padx=8, pady=6, sticky="e")
        zv = tk.StringVar(); tk.Entry(w, textvariable=zv, width=28).grid(row=1, column=1, padx=8, pady=6)
        tk.Label(w, text="备注：").grid(row=2, column=0, padx=8, pady=6, sticky="e")
        nv = tk.StringVar(); tk.Entry(w, textvariable=nv, width=28).grid(row=2, column=1, padx=8, pady=6)
        def ok():
            if ev.get() and zv.get(): self.gt.insert("", "end", values=(ev.get(), zv.get(), nv.get())); w.destroy()
        tk.Button(w, text="确定", command=ok, width=10).grid(row=3, column=1, pady=10)

    def _g_del(self):
        for i in self.gt.selection(): self.gt.delete(i)

    def _g_edit(self, event):
        s = self.gt.selection()
        if not s: return
        v = self.gt.item(s[0], "values")
        w = tk.Toplevel(self.root); w.title("编辑术语"); w.geometry("360x180"); w.transient(self.root)
        tk.Label(w, text="原文/英文：").grid(row=0, column=0, padx=8, pady=6, sticky="e")
        ev = tk.StringVar(value=v[0]); tk.Entry(w, textvariable=ev, width=28).grid(row=0, column=1, padx=8, pady=6)
        tk.Label(w, text="译文/中文：").grid(row=1, column=0, padx=8, pady=6, sticky="e")
        zv = tk.StringVar(value=v[1]); tk.Entry(w, textvariable=zv, width=28).grid(row=1, column=1, padx=8, pady=6)
        tk.Label(w, text="备注：").grid(row=2, column=0, padx=8, pady=6, sticky="e")
        nv = tk.StringVar(value=v[2]); tk.Entry(w, textvariable=nv, width=28).grid(row=2, column=1, padx=8, pady=6)
        def ok(): self.gt.item(s[0], values=(ev.get(), zv.get(), nv.get())); w.destroy()
        tk.Button(w, text="确定", command=ok, width=10).grid(row=3, column=1, pady=10)

    def _build_history_tab(self):
        tab = self.tab_history
        tk.Label(tab, text="处理历史（最近20条）", font=("Microsoft YaHei", 10)).pack(anchor="w", pady=(0, 8))
        tb = tk.Frame(tab); tb.pack(fill="x", pady=4)
        tk.Button(tb, text="重新处理", command=self._history_rerun, width=10).pack(side="left", padx=2)
        tk.Button(tb, text="清空", command=self._history_clear, width=10).pack(side="left", padx=2)
        cols = ("time", "input", "mode", "pages", "status")
        self.history_tree = ttk.Treeview(tab, columns=cols, show="headings", height=18)
        self.history_tree.heading("time", text="时间"); self.history_tree.column("time", width=140)
        self.history_tree.heading("input", text="输入"); self.history_tree.column("input", width=260)
        self.history_tree.heading("mode", text="模式"); self.history_tree.column("mode", width=80)
        self.history_tree.heading("pages", text="页数"); self.history_tree.column("pages", width=60)
        self.history_tree.heading("status", text="状态"); self.history_tree.column("status", width=70)
        sb = ttk.Scrollbar(tab, orient="vertical", command=self.history_tree.yview)
        self.history_tree.configure(yscrollcommand=sb.set)
        self.history_tree.pack(side="left", fill="both", expand=True); sb.pack(side="right", fill="y")
        self._history_refresh()


if __name__ == "__main__":
    # 使用TkinterDnD支持拖拽
    if HAS_DND:
        root = TkinterDnD.Tk()
    else:
        root = tk.Tk()
    BatchOCRGUI(root)
    root.mainloop()
