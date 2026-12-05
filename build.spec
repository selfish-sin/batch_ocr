# -*- mode: python ; coding: utf-8 -*-
"""BatchOCR PyInstaller 配置：GUI + CLI 双入口（onedir，共享 _internal）。

用法（项目 venv，构建副本内执行）：
    venv\\Scripts\\python.exe -m PyInstaller build.spec --clean --noconfirm
产物：
    dist\\BatchOCR\\BatchOCR.exe       GUI
    dist\\BatchOCR\\BatchOCR_CLI.exe   CLI（GUI 内部用它启动识别子进程）

用户数据（.env / config.yaml / model_cards.json / output）不写进包：
冻结态由 core.runtime_paths 定位到 EXE 同目录，首次运行只复制默认模板。
"""

import importlib.util
import os

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

ROOT = os.path.abspath(SPECPATH)  # noqa: F821 — PyInstaller 注入


def _existing(path):
    return path if os.path.exists(path) else None


def _pair(src, dest):
    return (src, dest) if os.path.exists(src) else None


# ── 只读资源（resource_root）：默认模板、提示词、图标、epubcheck、封面字体 ──
datas = [
    _pair(os.path.join(ROOT, "config.yaml"), "."),
    _pair(os.path.join(ROOT, "model_cards.json"), "."),
    _pair(os.path.join(ROOT, ".env.example"), "."),
    _pair(os.path.join(ROOT, "prompts"), "prompts"),
    _pair(os.path.join(ROOT, "QQ_1783700246356_256x256.ico"), "."),
    _pair(os.path.join(ROOT, "core", "paddleocr_worker.py"), "core"),
    _pair(os.path.join(ROOT, "output", "assets", "fonts",
                       "LXGWWenKai-Regular.ttf"), "output/assets/fonts"),
    _pair(os.path.join(ROOT, "tools", "epubcheck", "epubcheck-5.3.0"),
          "tools/epubcheck/epubcheck-5.3.0"),
]
datas = [d for d in datas if d]

# 第三方包的数据文件（拖拽库带 tkdnd 二进制；RapidOCR 带模型/字典）
for _pkg in ("tkinterdnd2", "rapidocr_onnxruntime"):
    try:
        datas += collect_data_files(_pkg)
    except Exception:
        pass

binaries = []
try:
    binaries += collect_dynamic_libs("onnxruntime")
except Exception:
    pass

# ── 隐式导入：静态分析看不到的扩展/后端 ──
hiddenimports = [
    "rapidocr_onnxruntime",
    "onnxruntime",
    "fitz",
    "pymupdf",
    "PIL",
    "yaml",
    "openai",
    "requests",
    "docx",
    "markdown",
    "latex2mathml.converter",
    "tkinterdnd2",
    "pystray",
    "pystray._win32",
]
# markdown 扩展按名字动态加载，必须显式列
hiddenimports += [
    "markdown.extensions.abbr",
    "markdown.extensions.def_list",
    "markdown.extensions.fenced_code",
    "markdown.extensions.footnotes",
    "markdown.extensions.md_in_html",
    "markdown.extensions.tables",
    "markdown.extensions.sane_lists",
]
try:
    hiddenimports += collect_submodules("rapidocr_onnxruntime")
except Exception:
    pass

# 只保留当前解释器里真实存在的隐式导入，避免满屏 "Hidden import not found"
hiddenimports = [m for m in dict.fromkeys(hiddenimports)
                 if importlib.util.find_spec(m.split(".")[0]) is not None]

excludes = [
    "matplotlib", "scipy", "pandas", "tensorflow", "torch", "keras",
    "sklearn", "IPython", "pytest", "notebook",
]

_icon = _existing(os.path.join(ROOT, "QQ_1783700246356_256x256.ico"))


def _analysis(script):
    return Analysis(
        [os.path.join(ROOT, script)],
        pathex=[ROOT],
        binaries=binaries,
        datas=datas,
        hiddenimports=hiddenimports,
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=excludes,
        noarchive=False,
    )


a_gui = _analysis("gui.py")
a_cli = _analysis("main.py")

pyz_gui = PYZ(a_gui.pure)
pyz_cli = PYZ(a_cli.pure)

exe_gui = EXE(
    pyz_gui,
    a_gui.scripts,
    [],
    exclude_binaries=True,
    name="BatchOCR",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=_icon,
)

exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="BatchOCR_CLI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=_icon,
)


def _dedupe(toc):
    """两个 Analysis 会带同一批 DLL/PYD：按目标路径去重，保留第一份。"""
    seen = {}
    for entry in toc:
        dest = entry[0] if isinstance(entry, (tuple, list)) else entry
        seen.setdefault(dest, entry)
    return list(seen.values())


coll = COLLECT(
    exe_gui,
    exe_cli,
    _dedupe(a_gui.binaries + a_cli.binaries),
    _dedupe(a_gui.datas + a_cli.datas),
    strip=False,
    upx=False,
    name="BatchOCR",
)
