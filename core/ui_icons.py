"""UI 图标 —— 统一到 Windows 系统图标字体（Segoe Fluent Icons / Segoe MDL2 Assets）。

为什么有这个模块：
    GUI 原先拿 emoji（✅ 📋 🔍 ⚠️）和字符符号（○ ● ◆ ◐）当图标用——字形来自系统
    emoji 字体，彩色、风格跳、基线与中文不齐，和「柔青铜 + 浅暖灰」的主题不搭。
    这里把全部界面图标收口到 Windows 11 自带的 Fluent 图标字体上（单色、等线、
    线性风格，与主题同色）：

    - 零第三方依赖（Pillow 已是项目依赖），零二进制资源入库（字形取自系统字体文件）；
    - 按主题色在内存光栅化 + 缓存 PhotoImage，同图标同尺寸同角度只渲染一次；
    - 字体 / Pillow / Tk 任一不可用 → available() 为 False，调用方退回纯文字，不崩。

用法：
    from core.ui_icons import tk_icon, glyph, split_emoji, available

    img = tk_icon("folder", 12, T.ACCENT)   # 按钮 / 标签 image=（需已存在 Tk root）
    ch = glyph("check-circle")              # Text widget 内联字形（配 font_family()）
    runs = split_emoji("✅ 完成")            # [(glyph, True), (" 完成", False)]

图标名与字形对照见 NAMES；emoji 对照见 EMOJI_TO_ICON。全部经渲染校验表人工核对过
（见 CONTEXT.md 坑点 28）。
"""
from __future__ import annotations

import os

try:
    from PIL import Image, ImageDraw, ImageFont
    _HAS_PIL = True
except Exception:  # Pillow 缺失 → 整体降级为纯文字
    _HAS_PIL = False

# 优先 Win11 的 Segoe Fluent Icons，退回 Win10 的 Segoe MDL2 Assets（两套码位兼容）
_FONT_FILES = ("SegoeIcons.ttf", "segmdl2.ttf")
_FONT_DIRS = (
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Windows", "Fonts"),
)

_SS = 8                # 超采样倍率：小尺寸下笔画更平滑
_FILL_RATIO = 0.92     # 字形占图标框比例（留视觉呼吸，避免贴边）

try:
    _LANCZOS = Image.Resampling.LANCZOS
    _ROTATE = Image.Resampling.BICUBIC
except AttributeError:  # Pillow < 9.1
    _LANCZOS = Image.LANCZOS
    _ROTATE = Image.BICUBIC


# ── 图标名 → 字形码位（Segoe Fluent Icons / MDL2 通用）───────────────────────
NAMES = {
    # 基础操作
    "play": 0xE768, "pause": 0xE769, "stop": 0xE71A, "next": 0xE893,
    "prev": 0xE892, "refresh": 0xE72C, "sync": 0xE895, "save": 0xE74E,
    "trash": 0xE74D, "edit": 0xE70F, "add": 0xE710, "close": 0xE711,
    "check": 0xE73E, "check-circle": 0xE930, "error": 0xE783, "warning": 0xE7BA,
    "info": 0xE946, "search": 0xE721, "settings": 0xE713, "sliders": 0xE9E9,
    # 文件 / 文档
    "folder": 0xE8B7, "folder-fill": 0xE8D5, "folder-open": 0xE8DA,
    "doc": 0xE8A5, "page": 0xE7C3, "doc-lines": 0xE9F9, "list": 0xE9A3,
    "flow": 0xE8FD, "book": 0xE82D, "image": 0xE91B, "filter": 0xE71C,
    # 状态 / 指标
    "history": 0xE81C, "clock": 0xE917, "chart": 0xE907, "chart-bar": 0xE904,
    "ring": 0xE91F, "key": 0xE8D7, "bulb": 0xE82F, "chip": 0xE950,
    # 传输 / 连接
    "download": 0xE896, "upload": 0xE898, "open-external": 0xE8A7,
    "link": 0xE71B, "globe": 0xE909, "power": 0xE7E8,
    "undo": 0xE7A7, "redo": 0xE7A6, "people": 0xE716,
}

# ── emoji / 字符符号 → 图标名（日志区与遗留文案里的符号统一换线性图标）─────────
EMOJI_TO_ICON = {
    "✅": "check-circle", "☑": "check-circle", "🟢": "ring",
    "✔": "check", "✓": "check",
    "❌": "error", "✖": "close", "✗": "close", "❎": "close",
    "⚠️": "warning", "⚠": "warning", "🟡": "ring", "🔴": "ring",
    "📄": "doc", "📃": "doc", "📑": "doc-lines", "📕": "book", "📗": "book",
    "📘": "book", "📖": "book", "📰": "page", "📦": "doc-lines",
    "📊": "chart", "📈": "chart", "🔍": "search", "🔎": "search",
    "🔑": "key", "🗝": "key", "💡": "bulb", "⏭": "next", "⏮": "prev",
    "⏹": "stop", "▶️": "play", "▶": "play", "⏸": "pause",
    "📋": "list", "🧾": "doc-lines", "🗂": "folder", "📁": "folder",
    "🔄": "refresh", "🛠": "settings", "🚀": "open-external", "💾": "save",
}

_cache_img: dict = {}
_cache_tk: dict = {}
_font_path = None
_font_family = None
_probed = False


def _probe():
    """探测图标字体（一次）。返回 (路径, Tk 字体族名) 或 (None, None)。"""
    global _font_path, _font_family, _probed
    if _probed:
        return _font_path, _font_family
    _probed = True
    if not _HAS_PIL:
        return None, None
    for d in _FONT_DIRS:
        if not d or not os.path.isdir(d):
            continue
        for fname in _FONT_FILES:
            p = os.path.join(d, fname)
            if os.path.isfile(p):
                try:
                    fam = ImageFont.truetype(p, 16).getname()[0]
                except Exception:
                    fam = None
                if fam:
                    _font_path, _font_family = p, fam
                    return _font_path, _font_family
    return None, None


def available() -> bool:
    """当前环境能否使用图标（字体 + Pillow 都在）。"""
    return _probe()[0] is not None


def font_family():
    """图标字体族名（Tk 字体用），不可用时 None。"""
    return _probe()[1]


def glyph(name):
    """图标名 → 单个字形字符（Text widget 内联用），不可用时 None。"""
    if not available():
        return None
    cp = NAMES.get(name)
    return chr(cp) if cp else None


def symbol(fallback: str):
    """把一段含 emoji 的文案转成图标字形版（保留非 emoji 文字）。

    供不区分字体的 Text/Label 使用（图标字形用图标字体渲染才正确，
    Label 场景请用 tk_icon + compound）。不可用时原样返回。
    """
    if not available():
        return fallback
    out = []
    i = 0
    while i < len(fallback):
        two = fallback[i:i + 2]
        one = fallback[i]
        key = two if two in EMOJI_TO_ICON else (one if one in EMOJI_TO_ICON else None)
        if key:
            ch = glyph(EMOJI_TO_ICON[key])
            if ch:
                out.append(ch)
                i += len(key)
                continue
        out.append(one)
        i += 1
    return "".join(out)


def split_emoji(text):
    """按 emoji 边界切段：[(片段, 是否图标), ...]，供 Text widget 分段打 tag。

    不可用时返回 [(text, False)]，调用方按普通文本插入即可。
    """
    if not available() or not text:
        return [(text, False)]
    runs = []
    buf = []
    i = 0
    while i < len(text):
        two = text[i:i + 2]
        one = text[i]
        key = two if two in EMOJI_TO_ICON else (one if one in EMOJI_TO_ICON else None)
        ch = glyph(EMOJI_TO_ICON[key]) if key else None
        if ch:
            if buf:
                runs.append(("".join(buf), False))
                buf = []
            runs.append((ch, True))
            i += len(key)
            continue
        buf.append(one)
        i += 1
    if buf:
        runs.append(("".join(buf), False))
    return runs


def render(name, size=12, color="#3E4550", angle=0):
    """光栅化成 PIL RGBA 图（宽=高=size）。不可用/名字未知返回 None。"""
    path, _fam = _probe()
    cp = NAMES.get(name)
    if not path or not cp:
        return None
    key = (name, int(size), color, int(angle) % 360)
    if key in _cache_img:
        return _cache_img[key]

    px = max(6, int(size))
    box = px * _SS                              # 目标像素框（超采样后）
    canvas_px = box * 2                          # 画布留足余量，杜绝裁切
    font_px = max(6, int(round(box * _FILL_RATIO)))
    img = Image.new("RGBA", (canvas_px, canvas_px), (0, 0, 0, 0))
    try:
        font = ImageFont.truetype(path, font_px)
        ImageDraw.Draw(img).text(
            (canvas_px // 2, canvas_px // 2), chr(cp),
            font=font, fill=color, anchor="mm", embedded_color=False,
        )
    except Exception:
        return None

    # 以字形框中心裁出正方形 → 等比缩到目标尺寸（保留字体自身的视觉大小差异）
    left = (canvas_px - box) // 2
    img = img.crop((left, left, left + box, left + box))
    img = img.resize((px, px), _LANCZOS)
    if angle % 360:
        img = img.rotate(angle % 360, resample=_ROTATE, expand=False)
    _cache_img[key] = img
    return img


def tk_icon(name, size=12, color="#3E4550", angle=0):
    """光栅化成 Tk PhotoImage（需已存在 Tk root）。不可用时 None。

    调用方必须持有返回对象引用（本模块已强缓存，无需额外保活）。
    """
    path, _fam = _probe()
    if not path:
        return None
    key = (name, int(size), color, int(angle) % 360)
    if key in _cache_tk:
        return _cache_tk[key]
    if _cache_img.get(key) is None and render(name, size, color, angle) is None:
        return None
    try:
        from PIL import ImageTk
        photo = ImageTk.PhotoImage(_cache_img[key])
    except Exception:
        return None
    _cache_tk[key] = photo
    return photo


def clear_cache():
    """释放图标缓存（测试或主题切换用）。"""
    _cache_img.clear()
    _cache_tk.clear()
