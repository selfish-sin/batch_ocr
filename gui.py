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

# 输出能力（用于"从缓存重输出"功能）——只引入输出相关模块，不拉 OCR/openai
try:
    from core.database import Database
    from core.output_manager import (save_markdown_output, save_ai_markdown,
                                      save_ai_docx, generate_html_report)
    from core.pdf_embedder import create_searchable_pdf
    from core.pdf_generator import generate_text_pdf
    from core.text_utils import fix_ocr_spacing, fix_ocr_punctuation
    HAS_OUTPUT_LIBS = True
except Exception as _e:  # 缺依赖也不影响主流程
    HAS_OUTPUT_LIBS = False
    Database = None

# tkinterdnd2: 可靠的 Tkinter 原生拖拽支持
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False

HISTORY_FILE = os.path.join(os.path.dirname(__file__), ".gui_history.json")
GLOSSARY_FILE = os.path.join(os.path.dirname(__file__), "glossary", "default.yaml")

# 跳过当前文件的信号文件路径（main.py 监听这个文件存在就跳过当前文件）
SKIP_SIGNAL_FILE = os.path.join(os.path.dirname(__file__), ".skip_signal")


MODEL_CARDS_FILE = os.path.join(os.path.dirname(__file__), "model_cards.json")


class BatchOCRGUI:

    def __init__(self, root):
        self.root = root
        self.root.title("批量OCR处理系统 v4.1")

        # 默认窗口大小按屏幕比例自适应，避免小屏被默认 900x700 撑爆、大屏又显小
        try:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            win_w = max(900, min(int(sw * 0.78), 1500))
            win_h = max(680, min(int(sh * 0.82), 1100))
        except Exception:
            win_w, win_h = 980, 760
        self.root.geometry(f"{win_w}x{win_h}")
        # 最小尺寸：保证小窗下各控件不互相挤压
        self.root.minsize(820, 620)

        # 变量
        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar(value=os.path.abspath("output"))
        self.mode_var = tk.StringVar(value="full")
        self.translate_mode_var = tk.StringVar(value="off")  # 翻译模式: off/on/auto
        self.proofread_var = tk.BooleanVar(value=True)
        self.recognize_var = tk.BooleanVar(value=True)
        self.output_var_stage = tk.BooleanVar(value=True)
        self.clean_pdf_var = tk.BooleanVar(value=False)
        self.force_var = tk.BooleanVar(value=False)
        self.force_ocr_var = tk.BooleanVar(value=False)
        self.workers_var = tk.IntVar(value=2)
        self.batch_size_var = tk.IntVar(value=5)
        self.out_txt_var = tk.BooleanVar(value=True)
        self.out_md_var = tk.BooleanVar(value=False)
        self.out_pdf_var = tk.BooleanVar(value=True)
        self.out_docx_var = tk.BooleanVar(value=False)
        self.out_report_var = tk.BooleanVar(value=True)

        self.running = False
        self.process = None
        self.cmd_preview_var = tk.StringVar(value="")
        self.start_time = None
        self.history = self._load_history()
        self.cards = self._load_cards()
        # 清理可能残留的跳过信号文件
        try:
            if os.path.exists(SKIP_SIGNAL_FILE):
                os.remove(SKIP_SIGNAL_FILE)
        except Exception:
            pass

        self._build_ui()
        self._setup_dnd()
        self._setup_traces()
        self._update_status("就绪")

    # ═══════════════════════════════════════════════════════
    #  UI
    # ═══════════════════════════════════════════════════════

    def _build_ui(self):
        # Canvas + Scrollbar 实现整个窗口滚动
        self.canvas = tk.Canvas(self.root, highlightthickness=0)
        self.scrollbar = tk.Scrollbar(self.root, orient="vertical", command=self.canvas.yview)

        self.scroll_frame = tk.Frame(self.canvas)
        self.scroll_frame.bind("<Configure>", self._on_scroll_frame_configure)

        self.canvas_window = self.canvas.create_window((0, 0), window=self.scroll_frame, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        # 窗口尺寸变化（拖拽/最大化/还原）时，重新同步内部 window 的尺寸 ——
        # 让内容铺满 canvas 高度（关键：最大化后内容会跟着拉高，不留大片空白）
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        # 鼠标滚轮：bind_all 统一接管 root 级事件，
        # handler 中判断鼠标位置 —— 落在日志区则交给日志自处理（return "break"），
        # 否则把主滚动框架滚起来。这样主页面任何子控件都能响应滚轮。
        self.root.bind_all("<MouseWheel>", self._on_canvas_mousewheel)

        # 初始宽度同步 — 等窗口完全就绪后再设
        self.root.after(100, self._sync_canvas_width)

        # 原有内容放在 scroll_frame 里
        header = tk.Frame(self.scroll_frame, bg="#1677ff", height=40)
        header.pack(fill="x"); header.pack_propagate(False)
        tk.Label(header, text="  批量OCR处理系统", font=("Microsoft YaHei", 13, "bold"),
                 bg="#1677ff", fg="white").pack(side="left", padx=10, pady=6)
        tk.Label(header, text="v4.1", font=("Microsoft YaHei", 9),
                 bg="#1677ff", fg="#cce0ff").pack(side="left")

        # expand=True：最大化时 notebook 跟着 canvas 撑高，里面的 log/tree/池
        # 才会拉满；小窗时若内容比窗口高，scroll_frame 仍按内容算高度，可滚。
        self.notebook = ttk.Notebook(self.scroll_frame)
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

        self.tab_usage = tk.Frame(self.notebook, padx=10, pady=8)
        self.notebook.add(self.tab_usage, text=" 📊 用量 ")
        self._build_usage_tab()

        self.tab_model = tk.Frame(self.notebook, padx=10, pady=8)
        self.notebook.add(self.tab_model, text=" 模型配置 ")
        self._build_model_tab()

    def _on_scroll_frame_configure(self, event):
        """scroll_frame 内容变化时更新滚动区域 + 同步宽度"""
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        width = self.canvas.winfo_width()
        if width > 1:
            self.canvas.itemconfig(self.canvas_window, width=width)
        self._sync_inner_height()

    def _on_canvas_configure(self, event):
        """canvas 自身大小变化（窗口拖动/最大化/还原）时同步内部 window 的宽高。

        关键作用：最大化后 canvas 变高，但 scroll_frame 默认按内容算高度，
        会留下一大片空白。这里强制把内部 window 高度设为 max(内容高度, canvas 高度)，
        让 notebook 跟着撑高，里面的日志/表格/卡片池就能拉满。
        """
        # 宽度：跟着 canvas 走（保证内容始终铺满宽度方向）
        if event.width > 1:
            self.canvas.itemconfig(self.canvas_window, width=event.width)
        self._sync_inner_height()
        # width 变化后 scrollregion 也要刷新
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _sync_inner_height(self):
        """让 scroll_frame 在 canvas 比内容高时，强制撑到 canvas 高度。"""
        try:
            ch = self.canvas.winfo_height()
            # scroll_frame 当前需求高度（按内容算）
            sh = self.scroll_frame.winfo_reqheight()
            target = max(ch, sh)
            self.canvas.itemconfig(self.canvas_window, height=target)
        except Exception:
            pass

    def _on_canvas_mousewheel(self, event):
        """主页面滚轮：bind_all 接管所有 <MouseWheel> 事件后路由。

        规则：
        - 鼠标当前位置在日志区(ScrolledText)上方 → 不处理，让日志自己的
          bind("break") 接管，避免主页面跟着滚。
        - 否则只要 scroll_frame 比可视区高，就把 canvas 滚一格。
        """
        # 鼠标当前指向的 widget
        try:
            target = event.widget
        except Exception:
            target = None

        # 是否在日志区内（包括 ScrolledText 框架和它的 Text 子控件）
        in_log = False
        if target is not None and hasattr(self, "log"):
            w = target
            while w is not None:
                if w is self.log:
                    in_log = True
                    break
                try:
                    w = w.master
                except Exception:
                    break

        if in_log:
            return  # 交给日志区 handler

        if self.scroll_frame.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _bind_log_wheel(self):
        """给日志区的 ScrolledText 绑独立滚轮（鼠标悬停时滚日志不滚窗口）"""
        # ScrolledText 包含一个 Frame，里面是 Text + Scrollbar
        def _scroll_log(event):
            self.log.yview_scroll(int(-1 * (event.delta / 120)), "units")
            return "break"  # 阻止事件冒泡到 canvas

        self.log.bind("<MouseWheel>", _scroll_log)
        # 也绑到内部的 Text 组件上（scrolledtext 的子 widget）
        for child in self.log.winfo_children():
            if isinstance(child, tk.Text):
                child.bind("<MouseWheel>", _scroll_log)

    def _sync_canvas_width(self):
        """延迟同步 canvas 内部窗口宽度（等 Tk 完成初始布局）"""
        if self.root.winfo_exists():
            w = self.canvas.winfo_width()
            if w > 1:
                self.canvas.itemconfig(self.canvas_window, width=w)
                self._sync_inner_height()
                self.canvas.configure(scrollregion=self.canvas.bbox("all"))
            else:
                self.root.after(50, self._sync_canvas_width)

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
        self.cb_force_ocr = tk.Checkbutton(self.custom_stage_frame,
                                           text="强制OCR（跳过可复制文本）",
                                           variable=self.force_ocr_var,
                                           command=self._update_cmd_preview)
        self.cb_recognize = tk.Checkbutton(self.custom_stage_frame, text="文本识别",
                                           variable=self.recognize_var)
        # 翻译控制：三选一（不用两个checkbox互相打架）
        self.translate_frame = tk.Frame(self.custom_stage_frame)
        tk.Label(self.translate_frame, text="翻译：").pack(side="left", padx=(0, 4))
        self.rb_trans_off = tk.Radiobutton(self.translate_frame, text="不翻译",
                                            variable=self.translate_mode_var, value="off",
                                            command=self._update_cmd_preview)
        self.rb_trans_on = tk.Radiobutton(self.translate_frame, text="始终翻译",
                                           variable=self.translate_mode_var, value="on",
                                           command=self._update_cmd_preview)
        self.rb_trans_auto = tk.Radiobutton(self.translate_frame, text="自动检测",
                                            variable=self.translate_mode_var, value="auto",
                                            command=self._update_cmd_preview)
        self.cb_proofread = tk.Checkbutton(self.custom_stage_frame, text="文字校订（自动校订中文）",
                                           variable=self.proofread_var,
                                           command=self._update_cmd_preview)
        self.cb_output = tk.Checkbutton(self.custom_stage_frame, text="文档生成",
                                        variable=self.output_var_stage,
                                        command=self._update_cmd_preview)

        # 输出格式
        of = tk.LabelFrame(m, text="输出格式", padx=10, pady=6)
        of.pack(fill="x", pady=4)
        tk.Checkbutton(of, text="txt", variable=self.out_txt_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="md（Markdown）", variable=self.out_md_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="可搜索PDF（嵌入文字层）", variable=self.out_pdf_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="docx", variable=self.out_docx_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="HTML报告", variable=self.out_report_var).pack(side="left", padx=4)
        tk.Checkbutton(of, text="排版PDF", variable=self.clean_pdf_var).pack(side="left", padx=8)
        tk.Label(of, text="并发：").pack(side="left", padx=(12, 0))
        tk.Spinbox(of, from_=1, to=8, width=3, textvariable=self.workers_var).pack(side="left")
        tk.Label(of, text="校对批页：").pack(side="left", padx=(8, 0))
        tk.Spinbox(of, from_=1, to=40, width=3, textvariable=self.batch_size_var).pack(side="left")
        tk.Checkbutton(of, text="忽略缓存", variable=self.force_var).pack(side="left", padx=8)

        # 按钮
        br = tk.Frame(m); br.pack(fill="x", pady=6)
        self.btn_start = tk.Button(br, text="▶ 开始处理", command=self.start,
                                   bg="#1677ff", fg="white",
                                   font=("Microsoft YaHei", 10, "bold"), width=14)
        self.btn_start.pack(side="left", padx=4)
        self.btn_stop = tk.Button(br, text="■ 停止(硬中断)", command=self.stop, state="disabled",
                                   bg="#d32f2f", fg="white", width=12)
        self.btn_stop.pack(side="left", padx=4)
        self.btn_skip = tk.Button(br, text="⏭ 跳过当前", command=self.skip_current,
                                   state="disabled", width=12)
        self.btn_skip.pack(side="left", padx=4)

        # 命令预览（实时显示将传给 main.py 的命令行）
        pf = tk.LabelFrame(m, text="📋 命令预览", padx=8, pady=4)
        pf.pack(fill="x", pady=(2, 0))
        self.cmd_preview_label = tk.Label(pf, textvariable=self.cmd_preview_var,
                                           anchor="w", fg="#555",
                                           font=("Consolas", 9), wraplength=700,
                                           justify="left")
        self.cmd_preview_label.pack(fill="x")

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

        # 引擎状态行：显示当前用的是什么引擎（PDF文字提取 / OCR GLM / OCR Rapid / 预检中）
        eng_row = tk.Frame(sf); eng_row.pack(fill="x", pady=(4, 0))
        tk.Label(eng_row, text="引擎：", width=10, anchor="e", fg="#555").pack(side="left")
        self.engine_var = tk.StringVar(value="—")
        self.engine_label = tk.Label(eng_row, textvariable=self.engine_var, anchor="w",
                                      fg="#1677ff", font=("Microsoft YaHei", 9, "bold"))
        self.engine_label.pack(side="left")
        # 预检/扫描信息行
        self.scan_var = tk.StringVar(value="")
        self.scan_label = tk.Label(eng_row, textvariable=self.scan_var, anchor="w",
                                    fg="#888", font=("Microsoft YaHei", 8))
        self.scan_label.pack(side="left", padx=(12, 0))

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

        # 日志区独立滚轮：鼠标悬停日志上时滚日志，不滚窗口
        self._bind_log_wheel()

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
            self.cb_force_ocr.pack(side="left", padx=6)
            self.cb_recognize.pack(side="left", padx=6)
            self.translate_frame.pack(side="left", padx=6)
            self.rb_trans_off.pack(side="left")
            self.rb_trans_on.pack(side="left", padx=(4, 0))
            self.rb_trans_auto.pack(side="left", padx=(4, 0))
            self.cb_proofread.pack(side="left", padx=6)
            self.cb_output.pack(side="left", padx=6)
            self.lbl_flow.config(text="自定义：勾选要执行的环节")
        self._update_cmd_preview()

    def _build_cmd(self):
        """返回将要传给 main.py 的命令行字符串（仅用于预览，不构造 subprocess）"""
        main_py = os.path.join(os.path.dirname(__file__), "main.py")
        mode_is_full = (self.mode_var.get() == "full")

        if mode_is_full:
            stages = ["recognize", "proofread", "output"]
            auto_translate = True
        else:
            stages = []
            if self.recognize_var.get(): stages.append("recognize")
            tm = self.translate_mode_var.get()
            if tm == "on": stages.append("translate")
            auto_translate = (tm == "auto")
            if self.proofread_var.get(): stages.append("proofread")
            if self.output_var_stage.get(): stages.append("output")

        if not stages:
            return "python main.py --input <输入> --output <输出> [请至少选择一个环节]"

        formats = []
        if self.out_txt_var.get(): formats.append("txt")
        if self.out_md_var.get(): formats.append("md")
        if self.out_pdf_var.get(): formats.append("pdf")
        if self.out_docx_var.get(): formats.append("docx")
        if self.out_report_var.get(): formats.append("report")

        # 没有 output 阶段但有输出格式 → 加警告标注
        out_warn = ""
        if not mode_is_full and formats and "output" not in stages:
            out_warn = '  ← 缺少[文档生成]环节，输出不会生成'
        if self.force_ocr_var.get() and not self.force_var.get():
            out_warn += '  ← 强制OCR但未勾忽略缓存，已缓存文件不会重扫'

        cmd_parts = [
            sys.executable, os.path.basename(main_py),
            "--input", f'"{self.input_var.get() or "<未选择>"}"',
            "--output", f'"{self.output_var.get()}"',
            "--workers", str(self.workers_var.get()),
            "--stages", ",".join(stages) if stages else "(无)",
            "--formats", ",".join(formats) if formats else "(无)",
        ]
        if auto_translate:
            cmd_parts.append("--auto-translate")
        if not self.proofread_var.get() and not mode_is_full:
            cmd_parts.append("--noclean")
        if self.clean_pdf_var.get():
            cmd_parts.append("--clean-pdf")
        if self.force_var.get():
            cmd_parts.append("--force")
        if self.force_ocr_var.get():
            cmd_parts.append("--force-ocr")
        cmd_parts += ["--batch-size", str(self.batch_size_var.get())]

        return " ".join(cmd_parts) + out_warn

    def _update_cmd_preview(self, *_args):
        """更新命令预览标签（由各控件的 command 回调触发）"""
        try:
            self.cmd_preview_var.set(self._build_cmd())
        except Exception:
            pass  # 初始化阶段 cmd_preview_label 可能还不存在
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
        # Windows下event.data格式: "{完整路径}" 或 "{路径1} {路径2}"
        # 手动解析花括号（避免shlex拆分文件名中的空格）

        data = event.data.strip()
        files = []

        # 按 } 分割，然后提取每个 { 后面的内容
        if '{' in data:
            parts = data.split('}')
            for part in parts:
                if '{' in part:
                    # 提取 { 之后的路径
                    path = part.split('{', 1)[1].strip()
                    if path:
                        # 转为绝对路径并规范化
                        abs_path = os.path.abspath(path)
                        if os.path.exists(abs_path):
                            files.append(abs_path)
        else:
            # 没有花括号，直接当作路径
            path = data.strip()
            if path and os.path.exists(path):
                files.append(os.path.abspath(path))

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

    def _setup_traces(self):
        """给所有影响命令行的变量加trace，自动更新命令预览"""
        # BooleanVar
        for var in [self.clean_pdf_var, self.force_var, self.force_ocr_var,
                     self.out_txt_var, self.out_md_var, self.out_pdf_var,
                     self.out_docx_var, self.out_report_var,
                     self.recognize_var, self.proofread_var, self.output_var_stage]:
            var.trace_add("write", self._update_cmd_preview)
        # StringVar
        self.mode_var.trace_add("write", self._update_cmd_preview)
        self.translate_mode_var.trace_add("write", self._update_cmd_preview)
        self.input_var.trace_add("write", self._update_cmd_preview)
        self.output_var.trace_add("write", self._update_cmd_preview)
        # IntVar
        self.workers_var.trace_add("write", self._update_cmd_preview)
        self.batch_size_var.trace_add("write", self._update_cmd_preview)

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
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.btn_skip.config(state="normal")
        self.progress["value"] = 0; self.progress["mode"] = "indeterminate"
        self.progress.start(15); self.progress_label.config(text="准备中...")
        self.log.delete("1.0", tk.END)
        for v in self.stage_labels.values(): v.set("· 等待中")
        # 引擎状态标签也重置
        if hasattr(self, "engine_var"):
            self.engine_var.set("—")
        if hasattr(self, "scan_var"):
            self.scan_var.set("")
        self._update_status("处理中..."); self._tick_timer()
        threading.Thread(target=self._run_process, daemon=True).start()

    def stop(self):
        """硬中断：强杀子进程，不等当前任务完成"""
        if not self.process:
            self._finish("已停止")
            return

        pid = self.process.pid
        self._append_log(f"\n⚠️ 硬中断：强杀子进程 PID={pid}\n", "error")

        # 第一步：尝试 process.kill()（SIGKILL，Windows 上等价于 TerminateProcess）
        try:
            self.process.kill()
        except Exception as e:
            self._append_log(f"kill 调用失败: {e}\n", "error")

        # 第二步：等 3 秒，还没退就 taskkill /F /T /PID 强杀整棵进程树
        try:
            self.process.wait(timeout=3)
        except Exception:
            self._append_log(f"3秒未退出，taskkill 强杀进程树\n", "error")
            try:
                import subprocess as _sp
                _sp.run(f'taskkill /F /T /PID {pid}', shell=True,
                        capture_output=True, timeout=5)
            except Exception as e:
                self._append_log(f"taskkill 失败: {e}\n", "error")

        # 清理跳过信号文件
        try:
            if os.path.exists(SKIP_SIGNAL_FILE):
                os.remove(SKIP_SIGNAL_FILE)
        except Exception:
            pass

        self._append_log("✓ 已停止\n", "success")
        self._finish("已停止")

    def skip_current(self):
        """跳过当前正在处理的文件，转到下一个文件"""
        if not self.running or not self.process:
            return
        # 写信号文件，main.py 检测到后跳过当前文件
        try:
            with open(SKIP_SIGNAL_FILE, "w", encoding="utf-8") as f:
                f.write(str(int(time.time())))
            self._append_log("⏭ 已请求跳过当前文件（下一个文件继续）\n", "info")
            # 按钮短暂禁用，避免连点
            self.btn_skip.config(state="disabled", text="跳过中...")
            self.root.after(2000, lambda: self.btn_skip.config(
                state="normal" if self.running else "disabled", text="⏭ 跳过当前"))
        except Exception as e:
            self._append_log(f"跳过信号写入失败: {e}\n", "error")

    def _finish(self, msg="完成"):
        self.running = False; self.process = None
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.btn_skip.config(state="disabled", text="⏭ 跳过当前")
        self.progress.stop(); self.progress["mode"] = "determinate"
        # 清理跳过信号文件
        try:
            if os.path.exists(SKIP_SIGNAL_FILE):
                os.remove(SKIP_SIGNAL_FILE)
        except Exception:
            pass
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
        # 始终以 Radiobutton 当前视觉选中状态为准（防止历史 restore 篡改 mode_var）
        # Radiobutton value="full" → mode_is_full=True；value="custom" → False
        mode_is_full = (self.mode_var.get() == "full")

        # 标准流程：全自动判断，不需要传 --translate
        # 自定义：按勾选传参
        if mode_is_full:
            stages = ["recognize", "proofread", "output"]
            # 标准流程：智能检测外文并翻译，由 --auto-translate 驱动
            auto_translate = True
            translate_on = False
        else:
            stages = []
            if self.recognize_var.get(): stages.append("recognize")
            tm = self.translate_mode_var.get()
            translate_on = (tm == "on")  # 始终翻译 → 加 translate 阶段
            auto_translate = (tm == "auto")  # 自动检测 → 翻译发生在 proofread 里
            if tm == "on" and "translate" not in stages:
                stages.append("translate")
            if self.proofread_var.get(): stages.append("proofread")
            if self.output_var_stage.get(): stages.append("output")
        if not stages:
            self.root.after(0, lambda: messagebox.showerror("错误", "请至少选择一个环节"))
            self.root.after(0, lambda: self._finish(""))
            return

        formats = []
        if self.out_txt_var.get(): formats.append("txt")
        if self.out_md_var.get(): formats.append("md")
        if self.out_pdf_var.get(): formats.append("pdf")
        if self.out_docx_var.get(): formats.append("docx")
        if self.out_report_var.get(): formats.append("report")

        # 自定义模式：如果用户勾了输出格式但没勾"文档生成"，弹警告
        if not mode_is_full and formats and "output" not in stages:
            self.root.after(0, lambda: messagebox.showwarning(
                "提示",
                "已勾选输出格式但未启用[文档生成]环节，输出文件将不会生成。\n\n"
                "如需生成文件，请在处理流程中勾选[文档生成]。"))
            self.root.after(0, lambda: self._finish(""))
            return

        # 强制OCR + 未勾忽略缓存 → 弹提示（已缓存的文件不会重新OCR）
        if self.force_ocr_var.get() and not self.force_var.get():
            self.root.after(0, lambda: messagebox.showwarning(
                "提示",
                "已勾选[强制OCR]，但未勾选[忽略缓存]。\n\n"
                "已缓存的文件会直接返回缓存结果，不会重新OCR。\n"
                "如需强制重扫，请同时勾选[忽略缓存]。"))
            # 不阻断，允许继续

        cmd = [
            sys.executable, main_py,
            "--input", self.input_var.get(),
            "--output", self.output_var.get(),
            "--workers", str(self.workers_var.get()),
            "--stages", ",".join(stages),
            "--formats", ",".join(formats),
        ]
        if auto_translate: cmd.append("--auto-translate")
        # 只有自定义模式才传 --noclean（标准流程始终校订）
        if not mode_is_full and not self.proofread_var.get(): cmd.append("--noclean")
        if self.clean_pdf_var.get(): cmd.append("--clean-pdf")
        if self.force_var.get(): cmd.append("--force")
        if self.force_ocr_var.get(): cmd.append("--force-ocr")
        cmd += ["--batch-size", str(self.batch_size_var.get())]

        self._append_log(f"环节：{' → '.join(stages)}\n", "info")
        self._append_log(f"命令：{' '.join(cmd)}\n\n", "info")

        env = os.environ.copy(); env["PYTHONIOENCODING"] = "utf-8"
        try:
            self.process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env=env)

            # 队列模式：避免 readline() 永久阻塞导致 GUI 假死
            # reader线程负责读stdout → 主循环带10秒超时消费
            import queue
            output_queue = queue.Queue()

            def _reader():
                try:
                    for line in self.process.stdout:
                        if not self.running:
                            break
                        output_queue.put(line)
                except Exception:
                    pass
                finally:
                    output_queue.put(None)  # 哨兵：管道关闭

            reader_t = threading.Thread(target=_reader, daemon=True)
            reader_t.start()

            stall_count = 0
            while self.running:
                try:
                    line = output_queue.get(timeout=10)
                except queue.Empty:
                    # 10秒无输出
                    stall_count += 1
                    if self.process.poll() is not None:
                        break  # 子进程已结束
                    if stall_count <= 3:
                        self._append_log(f"[*] 子进程 {stall_count*10}秒无输出，等待中...\n", "dim")
                    continue

                stall_count = 0
                if line is None:  # reader结束
                    break

                self._parse_status(line)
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

        # ── 引擎状态显示 ──
        # 把 main.py 输出的 engine/scan/text_ratio 字段翻译成人话
        engine = data.get("engine", "")
        scan = data.get("scan", "")
        text_ratio = data.get("text_ratio")
        stage_for_engine = stage

        # 预检阶段：显示扫描结果
        if stage == "预检" and scan:
            ratio_str = f"文本比例 {text_ratio:.0%}" if isinstance(text_ratio, (int, float)) else ""
            if scan == "text_pdf":
                scan_text = f"📰 文字型PDF {ratio_str}（将直接提取文字，跳过OCR）"
                color = "#2e7d32"  # 绿色
            elif scan == "scanned_or_image_pdf":
                scan_text = f"🔍 扫描型PDF {ratio_str}（将走OCR）"
                color = "#9a6700"  # 黄色
            elif scan == "empty_pdf":
                scan_text = "⚠️ 空PDF"
                color = "#d32f2f"
            else:
                scan_text = f"预检: {scan} {ratio_str}"
                color = "#888"
            self.root.after(0, lambda s=scan_text, c=color: (
                self.engine_var.set(s), self.engine_label.config(fg=c)))
            # 预检阶段也把"文本识别"行点亮，让用户看到预检在做
            self.root.after(0, lambda: self.stage_labels["recognize"].set("◉ 预检中..."))

        # 文本识别阶段：根据 engine 字段显示
        elif stage == "文本识别" and engine:
            if engine == "pdf_text":
                eng_text = "📰 文字提取（PDF文本层，无OCR）"
                color = "#2e7d32"
            elif engine in ("glm", "glm-ocr"):
                eng_text = f"🔍 OCR · GLM 视觉模型"
                color = "#1677ff"
            elif engine == "rapid":
                eng_text = "🔍 OCR · Rapid 本地引擎"
                color = "#9a6700"
            else:
                eng_text = f"🔍 引擎: {engine}"
                color = "#555"
            # 附带 ETA/平均耗时
            avg = data.get("avg")
            eta = data.get("eta")
            extra = []
            if avg: extra.append(f"{avg}")
            if eta: extra.append(f"ETA {eta}")
            if extra:
                eng_text += " · " + " · ".join(extra)
            self.root.after(0, lambda s=eng_text, c=color: (
                self.engine_var.set(s), self.engine_label.config(fg=c)))

        # 翻译/校订阶段
        elif stage in ("文献翻译", "文字校订", "初步校订", "二次校订") and engine:
            label_map = {"deepseek": "DeepSeek", "qwen-mt": "Qwen-MT", "qwen-mt-plus": "Qwen-MT"}
            label = label_map.get(engine, engine)
            avg = data.get("avg")
            eta = data.get("eta")
            batch = data.get("batch")
            extra = []
            if batch: extra.append(f"批{batch}")
            if avg: extra.append(avg)
            if eta: extra.append(f"ETA {eta}")
            eng_text = f"🤖 {label}" + (" · " + " · ".join(extra) if extra else "")
            self.root.after(0, lambda s=eng_text: (
                self.engine_var.set(s), self.engine_label.config(fg="#7b1fa2")))

        # 文档生成
        elif stage == "文档生成":
            step = data.get("step", "")
            if step:
                self.root.after(0, lambda s=f"📦 生成: {step}": (
                    self.engine_var.set(s), self.engine_label.config(fg="#555")))

        # 跳过
        elif stage == "跳过":
            self.root.after(0, lambda: (
                self.engine_var.set("⏭ 已跳过当前文件"),
                self.engine_label.config(fg="#9a6700")))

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

    # 历史记录保留 7 天。
    # 7 天以前的记录在启动时自动清理；前端始终保留至少最近 1 条（如果存在），
    # 用户能在历史 tab 看到上一次处理的入口。
    HISTORY_RETAIN_DAYS = 7
    HISTORY_MAX_KEEP = 20

    def _prune_old_history(self):
        """清理超过 7 天的历史记录，但保留至少 1 条最近记录。"""
        if not self.history: return
        try:
            cutoff = time.time() - self.HISTORY_RETAIN_DAYS * 86400
            kept = []
            for e in self.history:
                t = e.get("time", "")
                try:
                    ts = time.mktime(time.strptime(t, "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    # 时间格式无法解析 → 保留，避免误删
                    kept.append(e); continue
                if ts >= cutoff:
                    kept.append(e)
            # 至少留最近 1 条
            if not kept and self.history:
                kept = [self.history[-1]]
            if len(kept) != len(self.history):
                self.history = kept[-self.HISTORY_MAX_KEEP:]
                self._save_history()
        except Exception:
            pass

    def _save_history(self):
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(self.history[-self.HISTORY_MAX_KEEP:], f, ensure_ascii=False, indent=2)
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
        for e in reversed(self.history[-self.HISTORY_MAX_KEEP:]):
            self.history_tree.insert("", "end", values=(
                e.get("time", ""), os.path.basename(e.get("input", "")),
                e.get("mode", ""), e.get("pages", ""), e.get("status", "")))

    def _history_rerun(self):
        sel = self.history_tree.selection()
        if not sel: return messagebox.showinfo("提示", "请先选择一条历史记录")
        e = list(reversed(self.history[-self.HISTORY_MAX_KEEP:]))[self.history_tree.index(sel[0])]
        self.input_var.set(e.get("input", "")); self.output_var.set(e.get("output", ""))
        self.mode_var.set(e.get("mode", "full")); self._on_mode_change()
        self.notebook.select(0)

    def _history_clear(self):
        if messagebox.askyesno("确认", "确定清空所有历史记录？"):
            self.history = []; self._save_history(); self._history_refresh()

    # ── 从缓存重输出 ──
    def _open_cache_db(self):
        """打开当前 output 目录里的 batch_ocr.db。失败返回 None。"""
        if not HAS_OUTPUT_LIBS:
            messagebox.showerror("错误", "输出依赖未就绪，请检查 python-docx / PyMuPDF 是否安装")
            return None
        out = self.output_var.get() or os.path.abspath("output")
        db_path = os.path.join(out, "batch_ocr.db")
        if not os.path.exists(db_path):
            messagebox.showinfo("提示", f"未找到缓存数据库：\n{db_path}\n请先处理一次文件后再来重输出。")
            return None
        try:
            return Database(db_path)
        except Exception as e:
            messagebox.showerror("错误", f"打开缓存数据库失败：\n{e}")
            return None

    def _refresh_cache_tree(self):
        if not hasattr(self, "cache_tree"): return
        self.cache_tree.delete(*self.cache_tree.get_children())
        db = self._open_cache_db()
        if db is None:
            self.ro_status_var.set("无可用缓存")
            return
        try:
            try:
                files = db.list_done_files()
            except AttributeError:
                # 兼容旧版本 database.py
                files = db._exec("SELECT * FROM files WHERE status='done' ORDER BY id DESC").fetchall()
                files = [dict(r) for r in files]
            if not files:
                self.ro_status_var.set("缓存中无已完成文件")
                return
            for r in files:
                existing = []
                for k, label in [("output_text_path", "txt"),
                                 ("output_pdf_path", "pdf"),
                                 ("output_docx_path", "docx"),
                                 ("output_report_path", "report")]:
                    if r.get(k):
                        existing.append(label)
                # markdown/{name}.md 在 files 表里没单独记录，从磁盘判断
                # （v4.2 起 MD 输出从 translations/ 改到 markdown/）
                out_dir = self.output_var.get() or os.path.abspath("output")
                md_path = os.path.join(out_dir, "markdown", f"{r.get('filename', '')}.md")
                if os.path.exists(md_path):
                    existing.append("md")
                self.cache_tree.insert("", "end", iid=str(r["id"]), values=(
                    r.get("filename", "")[:60],
                    r.get("processed_pages", 0) or r.get("total_pages", 0),
                    r.get("updated_at", "")[:19] if r.get("updated_at") else "",
                    " ".join(existing) or "—"
                ))
            self.ro_status_var.set(f"共 {len(files)} 个文件")
        finally:
            try: db.close()
            except Exception: pass

    def _reoutput_from_cache(self):
        if not HAS_OUTPUT_LIBS:
            messagebox.showerror("错误", "输出依赖未就绪")
            return
        if self.running:
            messagebox.showwarning("提示", "正在处理中，无法同时重输出")
            return
        sel = self.cache_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在上方列表勾选要重输出的文件")
            return

        # 收集要生成的格式
        formats = set()
        if self.ro_txt_var.get(): formats.add("txt")
        if self.ro_md_var.get(): formats.add("md")
        if self.ro_docx_var.get(): formats.add("docx")
        if self.ro_pdf_var.get(): formats.add("pdf")
        if self.ro_report_var.get(): formats.add("report")
        clean_pdf = self.ro_cleanpdf_var.get()
        if clean_pdf: formats.add("clean_pdf")
        if not formats:
            messagebox.showinfo("提示", "请至少勾选一种输出格式")
            return

        fids = [int(s) for s in sel]
        out_dir = self.output_var.get() or os.path.abspath("output")

        # 置灰按钮，后台线程执行
        self.btn_reoutput.config(state="disabled")
        self.ro_status_var.set(f"正在重输出 {len(fids)} 个文件 ...")

        def _run():
            db = None
            try:
                db = Database(os.path.join(out_dir, "batch_ocr.db"))
                total_ok, total_fail, total_files = 0, 0, len(fids)
                for i, fid in enumerate(fids, 1):
                    f_row = db.get_file_by_id(fid) if hasattr(db, "get_file_by_id") else None
                    if f_row is None:
                        # 兜底：直接 SQL
                        f_row = dict(db._exec("SELECT * FROM files WHERE id=?", (fid,)).fetchone())
                    filename = f_row.get("filename", "") or f"file_{fid}"
                    filepath = f_row.get("path", "")
                    self.root.after(0, lambda fn=filename, ii=i: self.ro_status_var.set(
                        f"({ii}/{total_files}) 正在生成：{fn}"))

                    ok, msg = self._reoutput_one(db, fid, filepath, filename,
                                                  out_dir, formats, clean_pdf)
                    if ok: total_ok += 1
                    else:  total_fail += 1
                    self._append_log(f"[重输出] {filename}: {msg}\n",
                                     "success" if ok else "error")

                self.root.after(0, lambda: self.ro_status_var.set(
                    f"完成：成功 {total_ok}，失败 {total_fail}"))
                self.root.after(0, lambda: messagebox.showinfo(
                    "完成", f"从缓存重输出完成\n成功：{total_ok}\n失败：{total_fail}\n输出目录：{out_dir}"))
            except Exception as e:
                self.root.after(0, lambda err=e: (
                    self.ro_status_var.set(f"失败：{err}"),
                    messagebox.showerror("错误", f"重输出失败：\n{err}")))
            finally:
                if db:
                    try: db.close()
                    except Exception: pass
                self.root.after(0, lambda: self.btn_reoutput.config(state="normal"))
                # 刷新缓存列表里的"已有输出"列
                self.root.after(50, self._refresh_cache_tree)

        threading.Thread(target=_run, daemon=True).start()

    def _reoutput_one(self, db, fid, filepath, filename, out_dir, formats, clean_pdf):
        """对单个文件从缓存生成输出。返回 (ok: bool, msg: str)。"""
        from pathlib import Path
        from core.utils import ensure_dir

        dps = db.get_done_pages(fid)
        if not dps:
            return False, "缓存中无 OCR 完成的页面，无法生成输出"

        # 防止文件名为空导致输出路径异常
        stem = Path(filepath).stem if filepath else (filename or f"file_{fid}")
        generated = []

        try:
            # txt
            if "txt" in formats:
                od = ensure_dir(os.path.join(out_dir, "texts"))
                ot = os.path.join(od, f"{stem}.txt")
                pages = [f"--- 第{p['page_num']}页 ---\n{(p.get('ocr_text') or '')}" for p in dps]
                with open(ot, "w", encoding="utf-8") as f:
                    f.write(fix_ocr_punctuation(fix_ocr_spacing("\n\n".join(pages))))
                db.update_file_outputs(fid, text_path=ot)
                generated.append("txt")

            # md
            if "md" in formats:
                try:
                    save_markdown_output(out_dir, stem, dps)
                    generated.append("md")
                except Exception as e:
                    self._append_log(f"[重输出] {stem} md 失败: {e}\n", "error")

            # 可搜索 PDF —— 需要原 PDF 文件还在磁盘
            if "pdf" in formats:
                from core.scanner import get_file_type
                if filepath and os.path.exists(filepath) and get_file_type(filepath) == "pdf":
                    try:
                        od = ensure_dir(os.path.join(out_dir, "pdfs"))
                        sp = os.path.join(od, f"{stem}_searchable.pdf")
                        create_searchable_pdf(filepath, sp, dps)
                        db.update_file_outputs(fid, pdf_path=sp)
                        generated.append("pdf")
                    except Exception as e:
                        self._append_log(f"[重输出] {stem} pdf 失败: {e}\n", "error")
                else:
                    self._append_log(f"[重输出] {stem} 跳过 searchable PDF（原文件不可用）\n", "dim")

            # 排版 PDF
            if clean_pdf:
                try:
                    generate_text_pdf(out_dir, stem, dps, use_ai_text=True)
                    generated.append("clean_pdf")
                except Exception as e:
                    self._append_log(f"[重输出] {stem} 排版PDF 失败: {e}\n", "error")

            # docx —— 用 AI 校订/翻译文本，没有就用 OCR 文本
            if "docx" in formats:
                try:
                    ai_pages = []
                    for p in dps:
                        text = (p.get("proofread_text") or p.get("translated_text")
                                or p.get("ocr_text") or "")
                        ai_pages.append({
                            "page_num": p.get("page_num", 0),
                            "mode": "proofread" if p.get("proofread_text") else "ocr",
                            "text": text,
                            "quality": {"score": p.get("quality_score")}
                        })
                    p = save_ai_docx(out_dir, stem, ai_pages)
                    if p:
                        db.update_file_outputs(fid, docx_path=p)
                        generated.append("docx")
                except Exception as e:
                    self._append_log(f"[重输出] {stem} docx 失败: {e}\n", "error")

            # HTML 报告
            if "report" in formats:
                try:
                    fp = {"status": "done", "pages": len(dps),
                          "output": db.get_file_by_id(fid).get("output_text_path") if hasattr(db, "get_file_by_id") else None,
                          "searchable_pdf": None, "clean_pdf": None}
                    rp = generate_html_report(out_dir, stem, fp)
                    db.update_file_outputs(fid, report_path=rp)
                    generated.append("report")
                except Exception as e:
                    self._append_log(f"[重输出] {stem} report 失败: {e}\n", "error")

            # 标记 output 环节为 done
            db.mark_stage(fid, "output", "done")
            db.add_log(fid, "INFO", f"从缓存重输出: {', '.join(generated) if generated else '无'}")
            return (len(generated) > 0), f"生成 {', '.join(generated) if generated else '无'}"
        except Exception as e:
            return False, f"异常: {e}"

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
        tk.Label(tab, text="处理历史（保留最近 7 天）",
                 font=("Microsoft YaHei", 10)).pack(anchor="w", pady=(0, 8))
        tb = tk.Frame(tab); tb.pack(fill="x", pady=4)
        tk.Button(tb, text="重新处理", command=self._history_rerun, width=10).pack(side="left", padx=2)
        tk.Button(tb, text="刷新", command=self._history_refresh, width=8).pack(side="left", padx=2)
        tk.Button(tb, text="清空", command=self._history_clear, width=10).pack(side="left", padx=2)
        cols = ("time", "input", "mode", "pages", "status")
        self.history_tree = ttk.Treeview(tab, columns=cols, show="headings", height=10)
        self.history_tree.heading("time", text="时间"); self.history_tree.column("time", width=140)
        self.history_tree.heading("input", text="输入"); self.history_tree.column("input", width=260)
        self.history_tree.heading("mode", text="模式"); self.history_tree.column("mode", width=80)
        self.history_tree.heading("pages", text="页数"); self.history_tree.column("pages", width=60)
        self.history_tree.heading("status", text="状态"); self.history_tree.column("status", width=70)
        sb = ttk.Scrollbar(tab, orient="vertical", command=self.history_tree.yview)
        self.history_tree.configure(yscrollcommand=sb.set)
        self.history_tree.pack(side="left", fill="both", expand=True); sb.pack(side="right", fill="y")
        self._history_refresh()

        # ── 从缓存重输出 ──
        # 从 SQLite 缓存里读已完成文件，按勾选的格式直接生成输出，
        # 不走 OCR/AI，秒级完成 —— 适用于换格式的场景。
        ro_frame = tk.LabelFrame(tab, text="📦 从缓存重新输出（不走 OCR / AI，秒级完成）",
                                  padx=10, pady=8)
        ro_frame.pack(fill="x", pady=(12, 4))

        tip = tk.Label(ro_frame,
                       text="下方列出 output 目录缓存里 OCR 已完成的文件，勾选后选格式即可重新生成输出。",
                       font=("Microsoft YaHei", 8), fg="#888", anchor="w", justify="left")
        tip.pack(fill="x", pady=(0, 4))

        # 文件列表
        list_row = tk.Frame(ro_frame); list_row.pack(fill="x", pady=2)
        cache_cols = ("fname", "pages", "done_at", "existing")
        self.cache_tree = ttk.Treeview(list_row, columns=cache_cols, show="headings",
                                        height=8, selectmode="extended")
        self.cache_tree.heading("fname", text="文件名"); self.cache_tree.column("fname", width=320)
        self.cache_tree.heading("pages", text="页数"); self.cache_tree.column("pages", width=60)
        self.cache_tree.heading("done_at", text="完成时间"); self.cache_tree.column("done_at", width=140)
        self.cache_tree.heading("existing", text="已有输出"); self.cache_tree.column("existing", width=200)
        csb = ttk.Scrollbar(list_row, orient="vertical", command=self.cache_tree.yview)
        self.cache_tree.configure(yscrollcommand=csb.set)
        self.cache_tree.pack(side="left", fill="both", expand=True); csb.pack(side="right", fill="y")

        # 格式勾选
        fmt_row = tk.Frame(ro_frame); fmt_row.pack(fill="x", pady=(6, 2))
        tk.Label(fmt_row, text="输出格式：", font=("Microsoft YaHei", 9)).pack(side="left", padx=(0, 6))
        self.ro_txt_var   = tk.BooleanVar(value=False)
        self.ro_md_var    = tk.BooleanVar(value=True)
        self.ro_docx_var  = tk.BooleanVar(value=False)
        self.ro_pdf_var   = tk.BooleanVar(value=False)
        self.ro_report_var= tk.BooleanVar(value=False)
        self.ro_cleanpdf_var = tk.BooleanVar(value=False)
        for label, var in [("txt", self.ro_txt_var), ("md", self.ro_md_var),
                           ("docx", self.ro_docx_var), ("可搜索PDF", self.ro_pdf_var),
                           ("HTML报告", self.ro_report_var), ("排版PDF", self.ro_cleanpdf_var)]:
            tk.Checkbutton(fmt_row, text=label, variable=var,
                           font=("Microsoft YaHei", 9)).pack(side="left", padx=4)

        # 按钮行
        btn_row = tk.Frame(ro_frame); btn_row.pack(fill="x", pady=(6, 0))
        self.btn_reoutput = tk.Button(btn_row, text="🚀 开始重新输出", width=16,
                                      bg="#1677ff", fg="white",
                                      font=("Microsoft YaHei", 9, "bold"),
                                      command=self._reoutput_from_cache)
        self.btn_reoutput.pack(side="left", padx=4)
        tk.Button(btn_row, text="🔄 刷新缓存列表", width=14,
                  font=("Microsoft YaHei", 9),
                  command=self._refresh_cache_tree).pack(side="left", padx=4)
        self.ro_status_var = tk.StringVar(value="")
        tk.Label(btn_row, textvariable=self.ro_status_var, fg="#555",
                 font=("Microsoft YaHei", 9)).pack(side="left", padx=8)

        # 启动时清理过期历史，并刷新缓存列表
        self._prune_old_history()
        self._refresh_cache_tree()


    # ═══════════════════════════════════════════════════════
    #  资源用量 tab（v4.2.2）
    # ═══════════════════════════════════════════════════════
    def _build_usage_tab(self):
        """从 output/batch_ocr.db 读 usage_runs + usage_calls，按引擎聚合展示。"""
        tab = self.tab_usage

        tk.Label(tab, text="每次运行的资源消耗（token / 耗时 / 调用次数）",
                 font=("Microsoft YaHei", 9, "bold")).pack(anchor="w", pady=(0, 4))
        tk.Label(tab,
                 text="下方列出历次处理运行。点击某行 → 下方展开本次各引擎用量明细；"
                      "“打开报告”会调用系统默认程序打开 output/usage/{run_id}.md。",
                 font=("Microsoft YaHei", 8), fg="#888", anchor="w",
                 justify="left", wraplength=720).pack(anchor="w", pady=(0, 8))

        # 运行列表
        list_row = tk.Frame(tab); list_row.pack(fill="x", pady=(0, 4))
        run_cols = ("rid", "started", "elapsed", "files", "pages", "status", "engines")
        self.usage_tree = ttk.Treeview(list_row, columns=run_cols, show="headings",
                                        height=10, selectmode="browse")
        self.usage_tree.heading("rid", text="运行 ID"); self.usage_tree.column("rid", width=110)
        self.usage_tree.heading("started", text="开始时间"); self.usage_tree.column("started", width=145)
        self.usage_tree.heading("elapsed", text="耗时"); self.usage_tree.column("elapsed", width=80)
        self.usage_tree.heading("files", text="文件"); self.usage_tree.column("files", width=50)
        self.usage_tree.heading("pages", text="页数"); self.usage_tree.column("pages", width=60)
        self.usage_tree.heading("status", text="状态"); self.usage_tree.column("status", width=70)
        self.usage_tree.heading("engines", text="引擎用量摘要"); self.usage_tree.column("engines", width=380)
        rsb = ttk.Scrollbar(list_row, orient="vertical", command=self.usage_tree.yview)
        self.usage_tree.configure(yscrollcommand=rsb.set)
        self.usage_tree.pack(side="left", fill="both", expand=True); rsb.pack(side="right", fill="y")
        self.usage_tree.bind("<<TreeviewSelect>>", self._on_usage_run_select)

        # 按钮 + 刷新
        btn_row = tk.Frame(tab); btn_row.pack(fill="x", pady=(4, 8))
        tk.Button(btn_row, text="🔄 刷新", width=8,
                  font=("Microsoft YaHei", 9),
                  command=self._refresh_usage_tree).pack(side="left", padx=4)
        tk.Button(btn_row, text="📂 打开报告", width=12,
                  font=("Microsoft YaHei", 9),
                  command=self._open_usage_report).pack(side="left", padx=4)
        tk.Button(btn_row, text="🗑 删除本次记录", width=14,
                  font=("Microsoft YaHei", 9),
                  command=self._delete_usage_run).pack(side="left", padx=4)
        self.usage_status_var = tk.StringVar(value="")
        tk.Label(btn_row, textvariable=self.usage_status_var, fg="#555",
                 font=("Microsoft YaHei", 9)).pack(side="left", padx=8)

        # 明细区
        det_frame = tk.LabelFrame(tab, text="本次各引擎用量明细", padx=10, pady=8)
        det_frame.pack(fill="x", pady=(0, 4))
        det_cols = ("engine", "calls", "ok", "err", "elapsed", "prompt", "completion", "total", "token_src")
        self.usage_detail_tree = ttk.Treeview(det_frame, columns=det_cols, show="headings",
                                              height=6, selectmode="browse")
        self.usage_detail_tree.heading("engine", text="引擎"); self.usage_detail_tree.column("engine", width=90)
        self.usage_detail_tree.heading("calls", text="调用次数"); self.usage_detail_tree.column("calls", width=80)
        self.usage_detail_tree.heading("ok", text="成功"); self.usage_detail_tree.column("ok", width=60)
        self.usage_detail_tree.heading("err", text="失败"); self.usage_detail_tree.column("err", width=60)
        self.usage_detail_tree.heading("elapsed", text="耗时"); self.usage_detail_tree.column("elapsed", width=90)
        self.usage_detail_tree.heading("prompt", text="prompt"); self.usage_detail_tree.column("prompt", width=110)
        self.usage_detail_tree.heading("completion", text="completion"); self.usage_detail_tree.column("completion", width=110)
        self.usage_detail_tree.heading("total", text="total"); self.usage_detail_tree.column("total", width=110)
        self.usage_detail_tree.heading("token_src", text="token 来源"); self.usage_detail_tree.column("token_src", width=110)
        dsb = ttk.Scrollbar(det_frame, orient="vertical", command=self.usage_detail_tree.yview)
        self.usage_detail_tree.configure(yscrollcommand=dsb.set)
        self.usage_detail_tree.pack(side="left", fill="both", expand=True); dsb.pack(side="right", fill="y")

        # 失败/兜底明细
        err_frame = tk.LabelFrame(tab, text="失败 / 兜底调用（前 50 条）", padx=10, pady=8)
        err_frame.pack(fill="both", expand=True, pady=(0, 4))
        err_cols = ("time", "engine", "page", "elapsed", "error_type", "extra")
        self.usage_err_tree = ttk.Treeview(err_frame, columns=err_cols, show="headings",
                                           height=6, selectmode="browse")
        self.usage_err_tree.heading("time", text="时间"); self.usage_err_tree.column("time", width=145)
        self.usage_err_tree.heading("engine", text="引擎"); self.usage_err_tree.column("engine", width=80)
        self.usage_err_tree.heading("page", text="页号"); self.usage_err_tree.column("page", width=60)
        self.usage_err_tree.heading("elapsed", text="耗时"); self.usage_err_tree.column("elapsed", width=70)
        self.usage_err_tree.heading("error_type", text="错误类型"); self.usage_err_tree.column("error_type", width=140)
        self.usage_err_tree.heading("extra", text="备注"); self.usage_err_tree.column("extra", width=320)
        esb = ttk.Scrollbar(err_frame, orient="vertical", command=self.usage_err_tree.yview)
        self.usage_err_tree.configure(yscrollcommand=esb.set)
        self.usage_err_tree.pack(side="left", fill="both", expand=True); esb.pack(side="right", fill="y")

        # 启动时刷新一次
        self._refresh_usage_tree()

    @staticmethod
    def _fmt_seconds(sec):
        try: s = float(sec or 0)
        except Exception: return "0s"
        if s < 60: return f"{s:.1f}s"
        m = int(s // 60); sl = int(s % 60)
        if m < 60: return f"{m}m{sl:02d}s"
        h = int(m // 60); ml = int(m % 60)
        return f"{h}h{ml:02d}m"

    @staticmethod
    def _fmt_int(n):
        if n is None: return "-"
        try: return f"{int(n):,}"
        except Exception: return str(n)

    def _refresh_usage_tree(self):
        """刷新运行列表。"""
        if not hasattr(self, "usage_tree"): return
        self.usage_tree.delete(*self.usage_tree.get_children())
        self.usage_detail_tree.delete(*self.usage_detail_tree.get_children())
        self.usage_err_tree.delete(*self.usage_err_tree.get_children())
        db = self._open_cache_db()
        if db is None:
            self.usage_status_var.set("无可用缓存")
            return
        try:
            runs = db.list_runs(limit=200)
        except AttributeError:
            self.usage_status_var.set("数据库版本过旧，没有 usage_runs 表")
            db.close(); return
        except Exception as e:
            self.usage_status_var.set(f"读取失败: {e}")
            db.close(); return
        for r in runs:
            rid = r.get("run_id", "")
            started = (r.get("started_at") or "")[:19].replace("T", " ")
            elapsed = self._fmt_seconds(r.get("elapsed_sec"))
            files = r.get("file_count", 0)
            pages = r.get("total_pages", 0)
            status = r.get("status", "")
            try:
                summ = db.get_run_summary(rid) or {}
                by_engine = summ.get("by_engine", []) or []
                if by_engine:
                    parts = []
                    for e in by_engine:
                        tok = self._fmt_int(e.get("total"))
                        parts.append(f"{e['engine']}:{e['calls']}次/{tok}tok")
                    engines_str = "  ".join(parts)
                else:
                    engines_str = "(无调用记录)"
            except Exception:
                engines_str = "(无法读取明细)"
            self.usage_tree.insert("", "end", iid=rid, values=(
                rid, started, elapsed, files, pages, status, engines_str))
        self.usage_status_var.set(f"共 {len(runs)} 次运行")
        db.close()

    def _on_usage_run_select(self, event=None):
        """选中某行 → 加载明细 + 失败列表。"""
        sel = self.usage_tree.selection()
        if not sel: return
        rid = sel[0]
        db = self._open_cache_db()
        if db is None: return
        try:
            summ = db.get_run_summary(rid) or {}
            by_engine = summ.get("by_engine", []) or []
            calls = db.get_run_calls(rid) or []
        except Exception as e:
            self.usage_status_var.set(f"读取明细失败: {e}")
            db.close(); return

        self.usage_detail_tree.delete(*self.usage_detail_tree.get_children())
        err_count = {}
        for c in calls:
            if c.get("status") == "error":
                err_count[c.get("engine")] = err_count.get(c.get("engine"), 0) + 1
        for e in by_engine:
            eng = e.get("engine", "")
            calls_n = e.get("calls", 0)
            ok = calls_n - err_count.get(eng, 0)
            err = err_count.get(eng, 0)
            elapsed = self._fmt_seconds(e.get("total_elapsed"))
            token_src = "API 报告" if e.get("total") is not None else "API 未提供"
            self.usage_detail_tree.insert("", "end", values=(
                eng, calls_n, ok, err, elapsed,
                self._fmt_int(e.get("prompt")),
                self._fmt_int(e.get("completion")),
                self._fmt_int(e.get("total")),
                token_src))

        self.usage_err_tree.delete(*self.usage_err_tree.get_children())
        errs = [c for c in calls if c.get("status") == "error"][:50]
        for c in errs:
            self.usage_err_tree.insert("", "end", values=(
                (c.get("created_at") or "")[:19].replace("T", " "),
                c.get("engine", ""),
                c.get("page_num") if c.get("page_num") is not None else "-",
                self._fmt_seconds(c.get("elapsed_sec")),
                c.get("error_type", ""),
                (c.get("extra") or "")[:200]))
        db.close()

    def _open_usage_report(self):
        """打开 output/usage/{run_id}.md。"""
        sel = self.usage_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在上方选一次运行")
            return
        rid = sel[0]
        out = self.output_var.get() or os.path.abspath("output")
        path = os.path.join(out, "usage", f"{rid}.md")
        if not os.path.exists(path):
            messagebox.showinfo("提示", f"未找到报告文件：\n{path}\n\n该运行可能是旧版本生成的，没有报告。")
            return
        try:
            os.startfile(path)
        except Exception as e:
            messagebox.showerror("错误", f"打开失败：\n{e}")

    def _delete_usage_run(self):
        """删某次运行的全部记账（usage_runs + usage_calls）。"""
        sel = self.usage_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在上方选一次运行")
            return
        rid = sel[0]
        if not messagebox.askyesno("确认", f"删除运行 {rid} 的全部用量记录？\n（不影响已生成的输出文件）"):
            return
        db = self._open_cache_db()
        if db is None: return
        try:
            db._exec("DELETE FROM usage_calls WHERE run_id=?", (rid,))
            db._exec("DELETE FROM usage_runs WHERE run_id=?", (rid,))
            messagebox.showinfo("完成", f"已删除运行 {rid}")
        except Exception as e:
            messagebox.showerror("错误", f"删除失败：\n{e}")
        finally:
            db.close()
        self._refresh_usage_tree()


    # ═══════════════════════════════════════════════════════
    #  模型配置（卡片化）
    # ═══════════════════════════════════════════════════════

    def _load_cards(self):
        """加载 model_cards.json，不存在则用内置默认"""
        if os.path.exists(MODEL_CARDS_FILE):
            try:
                with open(MODEL_CARDS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return self._default_cards()

    def _default_cards(self):
        """内置默认卡片"""
        return {
            "slots": {"ocr": "glm-ocr", "proofread": "deepseek", "translate": "qwen-mt"},
            "visual_cards": [
                {"id": "glm-ocr", "name": "GLM-OCR", "provider": "智谱AI", "type": "visual",
                 "model_id": "glm-ocr", "base_url": "https://open.bigmodel.cn/api/paas/v4/layout_parsing",
                 "api_key": "", "builtin": True, "extra": {"qpm": 60, "max_concurrent": 2}},
                {"id": "rapid-ocr", "name": "RapidOCR", "provider": "本地引擎", "type": "visual",
                 "is_local": True, "builtin": True, "extra": {}}
            ],
            "text_cards": [
                {"id": "deepseek", "name": "DeepSeek", "provider": "DeepSeek", "type": "text",
                 "model_id": "deepseek-chat", "base_url": "https://api.deepseek.com",
                 "api_key": "", "builtin": True,
                 "extra": {"qpm": 60, "temperature": 0.1, "max_concurrent": 3}},
                {"id": "qwen-mt", "name": "Qwen-MT", "provider": "阿里云百炼", "type": "text",
                 "model_id": "qwen-mt-plus",
                 "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                 "api_key": "", "builtin": True,
                 "extra": {"qpm": 60, "temperature": 0.1, "max_concurrent": 3}}
            ]
        }

    def _save_cards(self):
        """保存卡片到文件，同时同步 .env 兼容格式"""
        self.cards["slots"] = {
            "ocr": self.slot_ocr_var.get(),
            "proofread": self.slot_proofread_var.get(),
            "translate": self.slot_translate_var.get()
        }
        try:
            with open(MODEL_CARDS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.cards, f, ensure_ascii=False, indent=2)
            self._sync_env_file()
            self._update_status("模型配置已保存")
        except Exception as e:
            messagebox.showerror("错误", f"保存失败：{e}")

    def _sync_env_file(self):
        """同步 .env 文件（兼容 CLI 直接调用 main.py 的场景）"""
        env_path = os.path.join(os.path.dirname(__file__), ".env")
        env_lines = []
        if os.path.exists(env_path):
            env_lines = open(env_path, "r", encoding="utf-8").read().splitlines()

        def _set_env(key, value):
            nonlocal env_lines
            prefix = f"{key}="
            found = False
            for i, line in enumerate(env_lines):
                if line.strip().startswith(prefix) or line.strip().startswith(f"# {prefix}"):
                    env_lines[i] = f"{key}={value}"
                    found = True
                    break
            if not found and value:
                env_lines.append(f"{key}={value}")

        # OCR slot → 视觉卡片
        ocr_id = self.cards["slots"].get("ocr", "")
        ocr_card = self._find_card(ocr_id, "visual")
        if ocr_card:
            _set_env("GLM_API_KEY", ocr_card.get("api_key", ""))
            if ocr_card.get("is_local"):
                _set_env("GLM_API_KEY", "")

        # proofread slot → 文本卡片
        prf_id = self.cards["slots"].get("proofread", "")
        prf_card = self._find_card(prf_id, "text")
        if prf_card:
            _set_env("DEEPSEEK_API_KEY", prf_card.get("api_key", ""))
            _set_env("DEEPSEEK_MODEL", prf_card.get("model_id", ""))
            if prf_card.get("base_url"):
                _set_env("DEEPSEEK_BASE_URL", prf_card.get("base_url", ""))

        # translate slot → 文本卡片
        tr_id = self.cards["slots"].get("translate", "")
        tr_card = self._find_card(tr_id, "text")
        if tr_card:
            _set_env("QWEN_MT_API_KEY", tr_card.get("api_key", ""))
            _set_env("QWEN_MT_MODEL", tr_card.get("model_id", ""))
            if tr_card.get("base_url"):
                _set_env("QWEN_MT_BASE_URL", tr_card.get("base_url", ""))

        with open(env_path, "w", encoding="utf-8") as f:
            f.write("\n".join(env_lines) + "\n")

    def _find_card(self, card_id, pool_type):
        """在卡片池中查找卡片"""
        key = "visual_cards" if pool_type == "visual" else "text_cards"
        for c in self.cards.get(key, []):
            if c.get("id") == card_id:
                return c
        return None

    def _all_visual_ids(self):
        return [c["id"] for c in self.cards.get("visual_cards", [])]

    def _all_text_ids(self):
        return [c["id"] for c in self.cards.get("text_cards", [])]

    def _usable_ids(self, pool_type):
        """返回池中所有可用卡片的 id 列表。
        本地引擎视同可用；非本地卡片必须有 api_key。
        用于槽位 Combobox 的下拉过滤 —— 无 Key 卡片不出现在下拉里。"""
        key = "visual_cards" if pool_type == "visual" else "text_cards"
        return [c["id"] for c in self.cards.get(key, [])
                if c.get("is_local") or c.get("api_key")]

    def _card_display_name(self, card):
        """卡片显示名称"""
        name = card.get("name", card.get("id", "?"))
        provider = card.get("provider", "")
        return f"{name} ({provider})" if provider else name

    def _build_model_tab(self):
        tab = self.tab_model
        desc = tk.Label(tab, text="选择每个环节使用的模型，卡片信息可随时编辑。校订和翻译共享文本模型池。",
                        font=("Microsoft YaHei", 9), fg="#555")
        desc.pack(anchor="w", pady=(0, 8))

        # ── 工作槽位 ──
        slot_frame = tk.LabelFrame(tab, text="工作槽位", padx=12, pady=10)
        slot_frame.pack(fill="x", pady=4)

        slots_data = [
            ("OCR引擎", "ocr", "visual", self._all_visual_ids),
            ("文字校订", "proofread", "text", self._all_text_ids),
            ("文献翻译", "translate", "text", self._all_text_ids),
        ]

        self.slot_vars = {}
        self.slot_combos = {}
        self.slot_hints = {}
        for label, slot_key, pool_type, id_func in slots_data:
            row = tk.Frame(slot_frame); row.pack(fill="x", pady=3)
            tk.Label(row, text=f"{label}：", width=10, anchor="e",
                     font=("Microsoft YaHei", 10)).pack(side="left")

            ids = id_func()
            var = tk.StringVar(value=self.cards["slots"].get(slot_key, ids[0] if ids else ""))
            cb = ttk.Combobox(row, textvariable=var, values=ids, state="readonly", width=24)
            cb.pack(side="left", padx=6)
            self.slot_vars[slot_key] = var
            self.slot_combos[slot_key] = cb

            # 无 Key 提示标签：渲染时按 _render_card_pools 的同步逻辑填文本
            hint = tk.Label(row, text="", font=("Microsoft YaHei", 8),
                            fg="#d97706", anchor="w")
            hint.pack(side="left", padx=4)
            self.slot_hints[slot_key] = hint

            tk.Button(row, text="⚙ 编辑此卡片", font=("Microsoft YaHei", 8),
                      command=lambda k=slot_key, p=pool_type: self._edit_slot_card(k, p),
                      width=12).pack(side="left", padx=4)

            tk.Button(row, text="🔍 测试",
                      font=("Microsoft YaHei", 8),
                      command=lambda k=slot_key, p=pool_type: self._test_slot(k, p),
                      width=7).pack(side="left", padx=2)

        # 保存引用
        setattr(self, "slot_ocr_var", self.slot_vars["ocr"])
        setattr(self, "slot_proofread_var", self.slot_vars["proofread"])
        setattr(self, "slot_translate_var", self.slot_vars["translate"])

        # ── 卡片池 ──
        pools_frame = tk.Frame(tab); pools_frame.pack(fill="both", expand=True, pady=6)

        # 视觉模型池
        self.visual_pool_frame = tk.LabelFrame(pools_frame, text="视觉模型池（OCR用）",
                                               padx=8, pady=6)
        self.visual_pool_frame.pack(side="left", fill="both", expand=True, padx=(0, 4))

        # 文本模型池
        self.text_pool_frame = tk.LabelFrame(pools_frame, text="文本模型池（校订/翻译共享）",
                                             padx=8, pady=6)
        self.text_pool_frame.pack(side="right", fill="both", expand=True, padx=(4, 0))

        self._render_card_pools()

        # ── 底部按钮 ──
        btn_frame = tk.Frame(tab); btn_frame.pack(fill="x", pady=8)
        tk.Button(btn_frame, text="💾 保存配置", command=self._save_cards,
                  bg="#1677ff", fg="white", font=("Microsoft YaHei", 10, "bold"),
                  width=14).pack(side="left", padx=4)
        tk.Button(btn_frame, text="🔍 测试全部连接", command=self._test_all_connections,
                  font=("Microsoft YaHei", 10), width=14).pack(side="left", padx=4)
        tk.Button(btn_frame, text="🔄 从.env重新加载", command=self._reload_from_env,
                  font=("Microsoft YaHei", 10), width=16).pack(side="left", padx=4)

    def _render_card_pools(self):
        """渲染两个卡片池 + 更新槽位下拉选项"""
        # 先更新 combobox：values 改为"可用卡片"id列表，无 Key 的卡片不在下拉里出现
        if hasattr(self, "slot_combos") and "ocr" in self.slot_combos:
            for slot_key, pool_type in [("ocr", "visual"), ("proofread", "text"), ("translate", "text")]:
                usable = self._usable_ids(pool_type)
                self.slot_combos[slot_key]["values"] = usable

                # 当前选中卡片无 Key（且非本地）→ 回退到第一个可用卡片
                current_id = self.slot_vars[slot_key].get()
                current_card = self._find_card(current_id, pool_type)
                if current_card and not current_card.get("is_local") and not current_card.get("api_key"):
                    fallback = usable[0] if usable else ""
                    if fallback and fallback != current_id:
                        self.slot_vars[slot_key].set(fallback)

                # 提示文本：选择器里没有任何可用卡片时给用户一个明确提示
                if hasattr(self, "slot_hints") and slot_key in self.slot_hints:
                    if not usable:
                        self.slot_hints[slot_key].config(
                            text="⚠ 无可用卡片（请到下方卡片池填 API Key）")
                    else:
                        self.slot_hints[slot_key].config(text="")

        for frame in [self.visual_pool_frame, self.text_pool_frame]:
            for w in frame.winfo_children():
                w.destroy()

        active_ocr = self.slot_vars["ocr"].get()
        active_prf = self.slot_vars["proofread"].get()
        active_tr  = self.slot_vars["translate"].get()

        # 视觉池
        self._render_pool(self.visual_pool_frame, "visual_cards",
                          active_ids={active_ocr}, is_visual=True)

        # 文本池（校订和翻译都可能选中）
        self._render_pool(self.text_pool_frame, "text_cards",
                          active_ids={active_prf, active_tr}, is_visual=False)

    def _render_pool(self, parent, pool_key, active_ids, is_visual):
        """渲染一个卡片池"""
        cards = self.cards.get(pool_key, [])
        for card in cards:
            card_id = card["id"]
            is_active = card_id in active_ids
            is_local = card.get("is_local", False)
            has_key = bool(card.get("api_key")) or is_local

            # 卡片背景色
            bg = "#e8f5e9" if is_active else ("#f5f5f5" if is_local else "#fff3e0")
            fg_active = "#2e7d32" if is_active else "#333"

            card_frame = tk.Frame(parent, bg=bg, bd=1, relief="solid",
                                  padx=8, pady=6, highlightthickness=0)
            card_frame.pack(fill="x", pady=3, padx=2)

            # 状态图标
            icon = "✅" if has_key else "⚠️"
            if is_local:
                icon = "🏠"

            # 名称行
            name_row = tk.Frame(card_frame, bg=bg)
            name_row.pack(fill="x")
            slot_tags = []
            if card_id == self.slot_vars["ocr"].get():
                slot_tags.append("[OCR]")
            if card_id == self.slot_vars["proofread"].get():
                slot_tags.append("[校订]")
            if card_id == self.slot_vars["translate"].get():
                slot_tags.append("[翻译]")
            tag_text = " " + " ".join(slot_tags) if slot_tags else ""

            name_text = f"{icon} {card['name']}{tag_text}"
            tk.Label(name_row, text=name_text, font=("Microsoft YaHei", 10, "bold"),
                     bg=bg, fg=fg_active, anchor="w").pack(side="left")

            # 副行：提供商 + 模型
            sub_row = tk.Frame(card_frame, bg=bg)
            sub_row.pack(fill="x")
            sub_text = card.get("model_id", "")
            if is_local:
                sub_text = "本地免配置"
            elif card.get("provider"):
                sub_text = f"{card['provider']} · {sub_text}"
            tk.Label(sub_row, text=sub_text, font=("Microsoft YaHei", 8),
                     bg=bg, fg="#888", anchor="w").pack(side="left")

            # 按钮行
            btn_row = tk.Frame(card_frame, bg=bg)
            btn_row.pack(fill="x", pady=(4, 0))
            tk.Button(btn_row, text="✏ 编辑", font=("Microsoft YaHei", 8),
                      command=lambda c=card: self._edit_card_dialog(c),
                      width=8).pack(side="left", padx=2)

            if not card.get("builtin"):
                tk.Button(btn_row, text="🗑 删除", font=("Microsoft YaHei", 8),
                          command=lambda c=card: self._delete_card(c),
                          width=8).pack(side="left", padx=2)

            if not is_local:
                tk.Button(btn_row, text="🔍 测试", font=("Microsoft YaHei", 8),
                          command=lambda c=card: self._test_card(c),
                          width=8).pack(side="left", padx=2)
                tk.Button(btn_row, text="📋 模型列表", font=("Microsoft YaHei", 8),
                          command=lambda c=card: self._list_models(c),
                          width=10).pack(side="left", padx=2)

        # 添加按钮
        add_btn = tk.Button(parent, text="➕ 添加模型",
                            font=("Microsoft YaHei", 9),
                            command=lambda v=is_visual: self._add_card(v))
        add_btn.pack(fill="x", pady=6, padx=2)

    def _edit_slot_card(self, slot_key, pool_type):
        """编辑槽位当前选中的卡片"""
        card_id = self.slot_vars[slot_key].get()
        card = self._find_card(card_id, pool_type)
        if card:
            self._edit_card_dialog(card)
        else:
            messagebox.showinfo("提示", "请先选择一个模型")

    def _test_slot(self, slot_key, pool_type):
        """测试槽位当前选中的卡片"""
        card_id = self.slot_vars[slot_key].get()
        card = self._find_card(card_id, pool_type)
        if card:
            self._test_card(card)
        else:
            messagebox.showinfo("提示", "请先选择一个模型")

    def _edit_card_dialog(self, card):
        """编辑卡片弹窗"""
        w = tk.Toplevel(self.root)
        w.title(f"编辑模型 - {card.get('name', card['id'])}")
        w.geometry("480x420")
        w.transient(self.root)
        w.grab_set()

        is_local = card.get("is_local", False)
        is_visual = card.get("type") == "visual"

        fields = {}
        row = 0

        def _add_field(label, key, default="", show=None, width=36):
            nonlocal row
            tk.Label(w, text=f"{label}：", font=("Microsoft YaHei", 9),
                     anchor="e").grid(row=row, column=0, padx=8, pady=5, sticky="e")
            var = tk.StringVar(value=card.get(key, default))
            entry = tk.Entry(w, textvariable=var, width=width, font=("Microsoft YaHei", 9))
            if show == "*":
                entry.config(show="*")
            entry.grid(row=row, column=1, padx=8, pady=5, columnspan=2, sticky="w")
            row += 1
            return var, entry

        _add_field("显示名称", "name")
        fields["name"], _ = _add_field("显示名称", "name")
        if not is_local:
            fields["provider"], _ = _add_field("提供商", "provider")
            fields["model_id"], model_id_entry = _add_field("模型ID", "model_id")
            fields["base_url"], _ = _add_field("Base URL", "base_url")
            key_var, key_entry = _add_field("API Key", "api_key", show="*")

            # 在 model_id 行右侧追加「📋 获取」按钮 —— 同供应商任意模型可一键切换
            tk.Button(w, text="📋 获取", font=("Microsoft YaHei", 8),
                      width=8,
                      command=lambda kv=key_var, c=card, d=w, mv=fields["model_id"]:
                          self._list_models_from_dialog(c, kv.get(), d, mv)
                      ).grid(row=2, column=3, padx=2, sticky="w")

            # 显示/隐藏 Key
            show_key_var = tk.BooleanVar(value=False)
            def _toggle_key():
                key_entry.config(show="" if show_key_var.get() else "*")
            tk.Checkbutton(w, text="显示", variable=show_key_var, command=_toggle_key,
                           font=("Microsoft YaHei", 8)).grid(row=row-1, column=3, padx=2)

        # 高级参数
        tk.Label(w, text="── 高级参数 ──", font=("Microsoft YaHei", 9, "bold"),
                 fg="#888").grid(row=row, column=0, columnspan=3, pady=(10, 4), sticky="w")
        row += 1

        extra = card.get("extra", {})
        if is_visual and not is_local:
            qpm_var = tk.StringVar(value=str(extra.get("qpm", 60)))
            tk.Label(w, text="QPM限速：", font=("Microsoft YaHei", 9)).grid(row=row, column=0, padx=8, pady=3, sticky="e")
            tk.Entry(w, textvariable=qpm_var, width=8).grid(row=row, column=1, padx=8, pady=3, sticky="w")
            conc_var = tk.StringVar(value=str(extra.get("max_concurrent", 2)))
            tk.Label(w, text="最大并发：", font=("Microsoft YaHei", 9)).grid(row=row, column=2, padx=8, pady=3, sticky="e")
            tk.Entry(w, textvariable=conc_var, width=8).grid(row=row, column=3, padx=8, pady=3, sticky="w")
            row += 1
        elif not is_visual:
            qpm_var = tk.StringVar(value=str(extra.get("qpm", 60)))
            tk.Label(w, text="QPM限速：", font=("Microsoft YaHei", 9)).grid(row=row, column=0, padx=8, pady=3, sticky="e")
            tk.Entry(w, textvariable=qpm_var, width=8).grid(row=row, column=1, padx=8, pady=3, sticky="w")
            temp_var = tk.StringVar(value=str(extra.get("temperature", 0.1)))
            tk.Label(w, text="Temperature：", font=("Microsoft YaHei", 9)).grid(row=row, column=2, padx=8, pady=3, sticky="e")
            tk.Entry(w, textvariable=temp_var, width=8).grid(row=row, column=3, padx=8, pady=3, sticky="w")
            row += 1
            conc_var = tk.StringVar(value=str(extra.get("max_concurrent", 3)))
            tk.Label(w, text="最大并发：", font=("Microsoft YaHei", 9)).grid(row=row, column=0, padx=8, pady=3, sticky="e")
            tk.Entry(w, textvariable=conc_var, width=8).grid(row=row, column=1, padx=8, pady=3, sticky="w")

        def _save():
            card["name"] = fields["name"].get()
            if not is_local:
                card["provider"] = fields.get("provider", tk.StringVar(value="")).get()
                card["model_id"] = fields.get("model_id", tk.StringVar(value="")).get()
                card["base_url"] = fields.get("base_url", tk.StringVar(value="")).get()
                card["api_key"] = key_var.get()
                new_extra = {}
                if is_visual:
                    try: new_extra["qpm"] = int(qpm_var.get())
                    except ValueError: pass
                    try: new_extra["max_concurrent"] = int(conc_var.get())
                    except ValueError: pass
                else:
                    try: new_extra["qpm"] = int(qpm_var.get())
                    except ValueError: pass
                    try: new_extra["temperature"] = float(temp_var.get())
                    except ValueError: pass
                    try: new_extra["max_concurrent"] = int(conc_var.get())
                    except ValueError: pass
                card["extra"] = new_extra
            self.cards["slots"] = {
                "ocr": self.slot_vars["ocr"].get(),
                "proofread": self.slot_vars["proofread"].get(),
                "translate": self.slot_vars["translate"].get()
            }
            with open(MODEL_CARDS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.cards, f, ensure_ascii=False, indent=2)
            self._render_card_pools()
            self._update_status(f"已保存 {card['name']}")
            w.destroy()

        btn_row = tk.Frame(w); btn_row.grid(row=row, column=0, columnspan=4, pady=14)
        if not is_local:
            tk.Button(btn_row, text="🔍 测试连接",
                      command=lambda kv=key_var, c=card, d=w: self._test_card_from_dialog(c, kv.get(), d),
                      font=("Microsoft YaHei", 9), width=12).pack(side="left", padx=4)
            tk.Button(btn_row, text="📋 获取模型列表",
                      command=lambda kv=key_var, c=card, d=w: self._list_models_from_dialog(c, kv.get(), d),
                      font=("Microsoft YaHei", 9), width=14).pack(side="left", padx=4)
        tk.Button(btn_row, text="保存", command=_save,
                  bg="#1677ff", fg="white", font=("Microsoft YaHei", 9),
                  width=10).pack(side="left", padx=4)
        tk.Button(btn_row, text="取消", command=w.destroy,
                  font=("Microsoft YaHei", 9), width=8).pack(side="left", padx=4)

    def _add_card(self, is_visual):
        """添加新卡片"""
        pool_key = "visual_cards" if is_visual else "text_cards"
        card_id = f"custom_{int(time.time())}"
        new_card = {
            "id": card_id, "name": "新模型",
            "provider": "", "type": "visual" if is_visual else "text",
            "model_id": "", "base_url": "https://",
            "api_key": "", "builtin": False, "extra": {}
        }
        self.cards[pool_key].append(new_card)
        # 刷新下拉选项和卡片池
        self._render_card_pools()
        # 打开编辑
        self._edit_card_dialog(new_card)

    def _delete_card(self, card):
        """删除自定义卡片"""
        if card.get("builtin"):
            messagebox.showinfo("提示", "内置模型不可删除")
            return
        if not messagebox.askyesno("确认", f"确定删除「{card['name']}」？"):
            return

        # 从池中移除
        for key in ["visual_cards", "text_cards"]:
            self.cards[key] = [c for c in self.cards.get(key, []) if c["id"] != card["id"]]

        # 如果槽位用了这张卡，切回第一个
        for slot_key in ["ocr", "proofread", "translate"]:
            if self.slot_vars[slot_key].get() == card["id"]:
                pool = "visual" if slot_key == "ocr" else "text"
                fallback = self._all_visual_ids() if pool == "visual" else self._all_text_ids()
                self.slot_vars[slot_key].set(fallback[0] if fallback else "")

        self._render_card_pools()
        self._update_status(f"已删除 {card['name']}")

    def _test_card(self, card):
        """测试单张卡片连接"""
        self._do_test_connection(card)

    def _test_card_from_dialog(self, card, api_key, dialog):
        """从编辑弹窗测试连接（使用弹窗中未保存的key）"""
        self._do_test_connection(card, api_key_override=api_key, dialog=dialog)

    def _list_models_from_dialog(self, card, api_key, dialog, model_id_entry_var=None):
        """从编辑弹窗获取模型列表（单选应用模式）

        Args:
            model_id_entry_var: 编辑弹窗里 model_id 输入框的 StringVar，
                                选中模型后写回这里。None 时只显示，不写回。
        """
        temp_card = dict(card)
        temp_card["api_key"] = api_key
        self._list_models(temp_card, dialog=dialog, on_apply_callback=model_id_entry_var)

    def _list_models(self, card, dialog=None, on_apply_callback=None):
        """一键获取模型列表 + 诊断。

        设计目标：用户能用一张 API Key 拉到供应商所有可用模型，
        选中其中之一即可把卡片 model_id 切到该模型（自由换同供应商的其他模型）。

        Args:
            on_apply_callback: 选中"应用"后：
                - 若为 StringVar：set(选中的 model_id)
                - 若为 callable：调用 callback(model_id)
                - None：只展示，不写回
        """
        is_local = card.get("is_local", False)
        if is_local:
            messagebox.showinfo("模型列表", f"{card['name']}\n本地引擎，无需获取模型列表", parent=dialog)
            return

        api_key = card.get("api_key", "")
        if not api_key:
            messagebox.showwarning("提示", f"{card['name']}\n请先填写 API Key", parent=dialog)
            return

        base_url = card.get("base_url", "")
        is_visual = card.get("type") == "visual"
        # 视觉卡（GLM-OCR）的 base_url 现在是 SDK 根，OpenAI SDK 直接吃；
        # 旧的 layout_parsing 完整 URL 也能被解析：取其父路径。
        sdk_base = base_url
        if sdk_base.endswith("/layout_parsing"):
            sdk_base = sdk_base[: -len("/layout_parsing")]

        self._update_status(f"正在获取 {card['name']} 模型列表...")

        def _run():
            import socket
            from urllib.parse import urlparse

            lines = [f"🔍 {card['name']} 诊断报告", "=" * 40, ""]

            # Step 1: DNS + TCP
            try:
                parsed = urlparse(sdk_base)
                host = parsed.hostname
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                lines.append(f"[1] DNS 解析 {host}")
                ip = socket.gethostbyname(host)
                lines.append(f"    → {ip}")
                lines.append(f"[2] TCP 连接 {host}:{port}")
                sock = socket.create_connection((host, port), timeout=5)
                sock.close()
                lines.append(f"    → 连接成功")
            except Exception as e:
                lines.append(f"    ❌ 网络不通: {e}")
                lines.append("")
                lines.append("建议：检查网络/代理/VPN")
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "\n".join(lines), dialog))
                return

            # Step 2: 获取模型列表（GET /models）
            lines.append(f"[3] 获取模型列表 (GET {sdk_base}/models)")
            model_ids = []
            try:
                # 用最小依赖：requests 或 urllib，避免 openai SDK 对视觉端点的强约束
                import requests as _req
                r = _req.get(f"{sdk_base}/models",
                             headers={"Authorization": f"Bearer {api_key}"},
                             timeout=15,
                             proxies={"http": None, "https": None})
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                data = r.json()
                # OpenAI 风格：{"data": [{"id": "..."}, ...]}
                items = data.get("data") if isinstance(data, dict) else None
                if items is None and isinstance(data, list):
                    items = data
                if items is None:
                    # 智谱 GLM 的 /models 端点返回结构兼容
                    items = data.get("models") if isinstance(data, dict) else []
                for m in items or []:
                    mid = m.get("id") if isinstance(m, dict) else str(m)
                    if mid:
                        model_ids.append(mid)
            except Exception as e:
                lines.append(f"    ❌ 获取失败: {e}")
                lines.append("")
                lines.append("💡 提示：")
                lines.append(f"   · 确认 Base URL 正确（SDK 根目录，不含 /chat/completions 等）：{sdk_base}")
                lines.append(f"   · 视觉模型供应商可能不提供 /models 端点，可手动填 model_id")
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "\n".join(lines), dialog))
                return

            if not model_ids:
                lines.append("    ⚠ 返回数据中未找到模型 id")
                lines.append("    可能该供应商不提供模型列表，请手动填 model_id")
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "\n".join(lines), dialog))
                return

            lines.append(f"    → 成功！共 {len(model_ids)} 个模型")
            self.root.after(0, lambda: self._show_model_picker(
                card, model_ids, on_apply_callback, dialog, "\n".join(lines)))
            self._update_status(f"{card['name']}：找到 {len(model_ids)} 个模型，请选择")

        threading.Thread(target=_run, daemon=True).start()

    def _show_model_picker(self, card, model_ids, on_apply_callback, parent_dialog, diag_text):
        """单选 Listbox 弹窗，让用户选一个模型并应用回卡片。"""
        w = tk.Toplevel(self.root)
        w.title(f"选择模型 - {card.get('name', '')}")
        w.geometry("480x460")
        w.transient(self.root)
        if parent_dialog:
            w.transient(parent_dialog)
        w.grab_set()

        tk.Label(w, text=f"供应商：{card.get('provider', '')}    共 {len(model_ids)} 个模型",
                 font=("Microsoft YaHei", 9), fg="#555").pack(anchor="w", padx=10, pady=(8, 2))
        tk.Label(w, text="选中一项后点「应用」，会把该 model_id 写回当前卡片。",
                 font=("Microsoft YaHei", 8), fg="#888").pack(anchor="w", padx=10, pady=(0, 6))

        list_frame = tk.Frame(w); list_frame.pack(fill="both", expand=True, padx=10, pady=4)
        lb = tk.Listbox(list_frame, font=("Consolas", 9), selectmode="single",
                        activestyle="dotbox")
        current_mid = card.get("model_id", "")
        for i, mid in enumerate(model_ids):
            lb.insert(tk.END, mid)
            if mid == current_mid:
                lb.selection_set(i)
                lb.activate(i)
        sb = ttk.Scrollbar(list_frame, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        lb.pack(side="left", fill="both", expand=True); sb.pack(side="right", fill="y")

        status_var = tk.StringVar(value="")
        tk.Label(w, textvariable=status_var, font=("Microsoft YaHei", 8),
                 fg="#1677ff").pack(anchor="w", padx=10, pady=(2, 4))

        def _apply():
            sel = lb.curselection()
            if not sel:
                status_var.set("请先在列表中选中一项")
                return
            chosen = lb.get(sel[0])

            # 写回卡片（持久化）
            card["model_id"] = chosen
            try:
                with open(MODEL_CARDS_FILE, "w", encoding="utf-8") as f:
                    json.dump(self.cards, f, ensure_ascii=False, indent=2)
            except Exception as e:
                status_var.set(f"保存失败：{e}")
                return

            # 写回编辑弹窗里的 model_id 输入框（如果是从编辑弹窗拉起的）
            if on_apply_callback is not None:
                try:
                    if hasattr(on_apply_callback, "set"):
                        on_apply_callback.set(chosen)
                    elif callable(on_apply_callback):
                        on_apply_callback(chosen)
                except Exception:
                    pass

            self._render_card_pools()
            self._update_status(f"{card['name']} model_id 已切换为 {chosen}")
            status_var.set(f"✅ 已应用：{chosen}")
            # 关闭选择弹窗
            w.destroy()

        btn_row = tk.Frame(w); btn_row.pack(fill="x", padx=10, pady=(4, 10))
        tk.Button(btn_row, text="✅ 应用", command=_apply,
                  bg="#1677ff", fg="white", font=("Microsoft YaHei", 9, "bold"),
                  width=12).pack(side="left", padx=4)
        tk.Button(btn_row, text="复制模型ID", width=12,
                  font=("Microsoft YaHei", 9),
                  command=lambda: (self.root.clipboard_clear(),
                                   self.root.clipboard_append(lb.get(lb.curselection()[0]) if lb.curselection() else ""),
                                   status_var.set("已复制到剪贴板"))).pack(side="left", padx=4)
        tk.Button(btn_row, text="关闭", command=w.destroy,
                  font=("Microsoft YaHei", 9), width=8).pack(side="right", padx=4)

    def _test_all_connections(self):
        """测试所有槽位选中的模型"""
        for slot_key, pool_type in [("ocr", "visual"), ("proofread", "text"), ("translate", "text")]:
            card_id = self.slot_vars[slot_key].get()
            card = self._find_card(card_id, pool_type)
            if card:
                self._do_test_connection(card)

    def _do_test_connection(self, card, api_key_override=None, dialog=None):
        """执行连接测试

        按卡片类型分流：
        - 文本卡（DeepSeek/Qwen 等）：发 chat.completions "hi" 测试
        - 视觉卡（GLM-OCR 等）：layout_parsing 不是 chat 接口，
          改为发一张小测试图，看是否返回 OCR 文本
        - 本地卡：直接报"无需网络"
        """
        is_local = card.get("is_local", False)
        if is_local:
            messagebox.showinfo("测试结果", f"✅ {card['name']}\n本地引擎，无需网络连接", parent=dialog)
            return

        api_key = api_key_override or card.get("api_key", "")
        if not api_key:
            msg = f"⚠️ {card['name']}\nAPI Key 未填写，跳过测试"
            if dialog:
                messagebox.showwarning("提示", msg, parent=dialog)
            else:
                self._update_status(msg)
            return

        is_visual = card.get("type") == "visual"
        base_url = card.get("base_url", "")
        model_id = card.get("model_id", "")

        if is_visual:
            self._update_status(f"正在测试 {card['name']}（OCR 接口）...")
            self._test_visual_card(card, api_key, base_url, model_id, dialog)
        else:
            self._update_status(f"正在测试 {card['name']} ...")
            self._test_text_card(card, api_key, base_url, model_id, dialog)

    def _test_text_card(self, card, api_key, base_url, model_id, dialog):
        """文本卡（chat.completions 接口）测试"""
        def _run():
            from openai import OpenAI
            import httpx

            lines = [f"🔍 {card['name']} 连接测试", ""]
            try:
                client = OpenAI(api_key=api_key, base_url=base_url, max_retries=0,
                                timeout=httpx.Timeout(15.0, connect=5.0))
                resp = client.chat.completions.create(
                    model=model_id,
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=5
                )
                reply = resp.choices[0].message.content[:60]
                lines.append(f"✅ 连接成功！")
                lines.append(f"   模型: {model_id}")
                lines.append(f"   回复: {reply}")
                self.root.after(0, lambda: self._show_test_result(
                    True, card['name'], "\n".join(lines), dialog))
            except Exception as e:
                err_str = str(e)
                lines.append(f"❌ 连接失败")
                lines.append(f"   Base URL: {base_url}")
                lines.append(f"   模型: {model_id}")
                lines.append(f"   错误: {err_str[:300]}")
                lines.append("")
                lines.append("💡 试试「获取模型列表」做全面诊断")
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _test_visual_card(self, card, api_key, base_url, model_id, dialog):
        """视觉卡（GLM layout_parsing 接口）测试 —— 发一张小测试图，看能否拿到 OCR 文本。

        用一张内置的极小测试图（纯白 32x32），GLM-OCR 返回 200 + 非空 md_results，
        或 400/404 提示"图片太小"都视为"端点+鉴权正常"（因为只要到达了模型层就证明
        base_url/key 对了）。401/403 视为 Key 错，连接超时视为网络错。
        """
        def _run():
            import base64 as _b64
            import io
            import requests as _req
            try:
                from PIL import Image
            except ImportError:
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "Pillow 未安装，无法生成测试图", dialog))
                return

            # 32x32 纯白测试图
            buf = io.BytesIO()
            Image.new("RGB", (32, 32), (255, 255, 255)).save(buf, format="JPEG", quality=90)
            img_b64 = _b64.b64encode(buf.getvalue()).decode("ascii")

            # 约定 base_url = SDK 根（到 /v4）；兼容旧的完整 layout_parsing URL
            endpoint = base_url
            if not endpoint.endswith("/layout_parsing"):
                endpoint = endpoint.rstrip("/") + "/layout_parsing"

            lines = [f"🔍 {card['name']} 连接测试（layout_parsing 接口）", ""]
            lines.append(f"   端点: {endpoint}")
            lines.append(f"   模型: {model_id}")
            try:
                resp = _req.post(
                    endpoint,
                    json={"model": model_id, "file": f"data:image/jpeg;base64,{img_b64}"},
                    headers={"Authorization": f"Bearer {api_key}",
                             "Content-Type": "application/json"},
                    timeout=30,
                    proxies={"http": None, "https": None},
                )
                code = resp.status_code
                # 只要不是 401/403/网络错，都说明 endpoint + key 是对的
                if code == 200:
                    body = resp.json() if resp.text else {}
                    md = (body.get("md_results") or "") if isinstance(body, dict) else ""
                    if md.strip():
                        lines.append(f"✅ 连接成功！OCR 接口可正常调用")
                        lines.append(f"   返回文本前 60 字: {md[:60]}")
                        ok = True
                    else:
                        lines.append(f"✅ 端点可达（HTTP 200，但测试图为空白，无 OCR 内容）")
                        lines.append(f"   → 端点和 Key 正常，正式图能识别")
                        ok = True
                elif code in (400, 404, 422):
                    # 这些通常是"测试图太小/格式问题"——说明请求到达了模型层
                    lines.append(f"✅ 端点可达（HTTP {code}，测试图被模型拒收，属正常）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = True
                elif code in (401, 403):
                    lines.append(f"❌ 鉴权失败（HTTP {code}）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → API Key 无效或权限不足")
                    ok = False
                else:
                    lines.append(f"❌ HTTP {code}")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = False
            except Exception as e:
                lines.append(f"❌ 网络异常: {e}")
                lines.append("   → 检查代理/VPN/网络")
                ok = False

            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _show_test_result(self, ok, name, detail, dialog=None):
        if ok:
            msg = f"✅ {name}\n连接成功！"
            self._update_status(f"{name} 连接成功 ✅")
        else:
            msg = f"❌ {name}\n{detail}"
            self._update_status(f"{name} 连接失败 ❌")
        if dialog:
            messagebox.showinfo("测试结果", msg, parent=dialog)
        else:
            messagebox.showinfo("测试结果", msg)

    def _reload_from_env(self):
        """从 .env 文件重新加载 API Key 到卡片"""
        env_path = os.path.join(os.path.dirname(__file__), ".env")
        if not os.path.exists(env_path):
            messagebox.showinfo("提示", "未找到 .env 文件")
            return

        env = {}
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")

        # 回填到卡片
        glm_key = env.get("GLM_API_KEY", "")
        ds_key = env.get("DEEPSEEK_API_KEY", "")
        ds_model = env.get("DEEPSEEK_MODEL", "")
        ds_url = env.get("DEEPSEEK_BASE_URL", "")
        qwen_key = env.get("QWEN_MT_API_KEY", "")
        qwen_model = env.get("QWEN_MT_MODEL", "")
        qwen_url = env.get("QWEN_MT_BASE_URL", "")

        for card in self.cards.get("visual_cards", []):
            if card["id"] == "glm-ocr" and glm_key:
                card["api_key"] = glm_key

        for card in self.cards.get("text_cards", []):
            if card["id"] == "deepseek":
                if ds_key: card["api_key"] = ds_key
                if ds_model: card["model_id"] = ds_model
                if ds_url: card["base_url"] = ds_url
            elif card["id"] == "qwen-mt":
                if qwen_key: card["api_key"] = qwen_key
                if qwen_model: card["model_id"] = qwen_model
                if qwen_url: card["base_url"] = qwen_url

        self._save_cards()
        self._render_card_pools()
        self._update_status("已从 .env 重新加载")


if __name__ == "__main__":
    # 使用TkinterDnD支持拖拽
    if HAS_DND:
        root = TkinterDnD.Tk()
    else:
        root = tk.Tk()
    BatchOCRGUI(root)
    root.mainloop()
