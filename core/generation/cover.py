"""EPUB 自动封面 v2：没有封面图时，按书名生成一张可复现的书封。

设计取向（2026-11-04 风格 demo 逐轮拍板后并入，视觉基准 `_jobs/cover_demo/out/`）：

- 尺寸 1200×1800（2:3）JPEG q90 progressive：各阅读器缩略图裁剪比例一致。
- 配色：8 组高对比深底（近白墨 #f9f5ea + 亮金强调，对比度 ≥8:1），按书名哈希取色；
  纸面版式（古籍 / 分栏右半）墨色 #241f18。
- 版式 A/B/C 按书名哈希分配（同书永远同一张）：
  A 古籍竖排（宣纸 + 纸纹 + 双线框 + 竖排书名/作者列）
  B 现代大字（深色渐变 + 首字大水印 + 横排大标题 + 暗色光晕）
  C 分栏式（左深色竖排栏 + 右侧宣纸留白）
- D AI 插画（可选增强）：SenseNova U1.5-Lite 生成纯背景，PIL 叠字；失败/超时/无 Key
  一律退回程序化模板。背景 PNG 按 title+author 哈希缓存，重跑只重新叠字零成本。
  默认关（2026-11-27 用户拍板）：开关在 config.yaml `output.cover.ai`，GUI「产出」栏
  可直接勾选；`BATCH_OCR_COVER_AI=1/0` 作为临时覆盖（测试/命令行），优先级更高。
- 底行统一「约 N 万字 · 全 M 章」，缺一项只显另一项，都缺显「电子书」。
- 全图不出现「精校」字样、不盖印章、不加 batch_ocr 注脚（用户明示）。
- 字体：霞鹜文楷（无 Bold，用 PIL stroke_width 伪粗），可用 BATCH_OCR_COVER_FONT /
  _BOLD 覆盖。找不到 CJK 字体就**返回 None**，绝不用 PIL 默认位图字体画中文。

封面是增强项：任何异常都吞掉并返回 None，不能连坐正文/EPUB 交付。
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path

from core.env_loader import load_env
from core.runtime_paths import resource_root, writable_root

logger = logging.getLogger(__name__)

COVER_W, COVER_H = 1200, 1800
# 版式变更时 +1：旧缓存按文件名版本号自然失效，不用手动清目录
COVER_VERSION = 2

_PROJECT_ROOT = resource_root()
# 随项目分发的霞鹜文楷（OFL 可分发），机器本地资产：output/ 已 gitignore；
# 打包时作为只读资源带进包内
_BUNDLED_FONT = _PROJECT_ROOT / "output" / "assets" / "fonts" / "LXGWWenKai-Regular.ttf"

# 横排大标题（B/AI）：152px 起档，可用 900×700
_HERO_SIZES = (152, 140, 128, 118, 108, 98, 88, 78, 68)
_HERO_MAX_WIDTH = 900
_HERO_MAX_HEIGHT = 700
_HERO_LINE_SPACING = 1.34

# 通用折行参数（v1 契约：_fit_title/_wrap_title/_TITLE_MAX_LINES 保留给调用方与测试）
_TITLE_MAX_WIDTH = 840
_TITLE_MAX_LINES = 4
_TITLE_MAX_HEIGHT = 640
_TITLE_SIZES = (136, 126, 116, 106, 96, 86, 76, 66, 56)
_LINE_SPACING = 1.34

# 每组：(渐变上, 渐变下, 强调色(金/浅褐), 文字色) —— v2 高对比，墨色近白
_PALETTES = (
    ("#141c28", "#2c3e50", "#e2bd7a", "#f9f5ea"),  # 玄青 · 鎏金
    ("#181c22", "#2e3440", "#c9b978", "#f6f3ec"),  # 墨绀 · 黄铜
    ("#13221b", "#2c4238", "#d8b183", "#f7f3e8"),  # 松烟 · 琥珀
    ("#1e1526", "#3a2a4d", "#cbb07a", "#f6f1e9"),  # 绛紫 · 金
    ("#17171a", "#2b2b30", "#d4af6a", "#f7f5ef"),  # 玄黑 · 亮金
    ("#241610", "#4a2e1c", "#e0b06a", "#f8f2e6"),  # 赭石 · 琥珀
    ("#251014", "#4d1f26", "#e2b78a", "#f9f2e8"),  # 胭脂 · 暖金
    ("#0f2028", "#204d5e", "#9fd0c5", "#f7f6f0"),  # 黛蓝 · 月白
)

# 纸面版式（A/C 右半）：宣纸底 + 墨色字
_PAPER_TOP, _PAPER_BOT = (240, 232, 216), (227, 215, 190)
_PAPER_INK = (36, 31, 24)          # #241f18
_GOLD_PAPER = (154, 123, 69)
_INK_NEAR_WHITE = (249, 245, 234)  # #f9f5ea

# 中文字体候选：env 优先 > 随项目的霞鹜文楷 > 系统楷体/雅黑…
_FONT_CANDIDATES = {
    "regular": (
        str(_BUNDLED_FONT),
        r"C:\Windows\Fonts\STKAITI.TTF",
        r"C:\Windows\Fonts\simkai.ttf",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\Deng.ttf",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/arphic/uming.ttc",
    ),
    # 霞鹜文楷没有 Bold：伪粗靠 stroke_width，这里仍给同文件兜底
    "bold": (
        str(_BUNDLED_FONT),
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\Dengb.ttf",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\msyh.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ),
}

# 行首禁则 / 行尾禁则（中文排印基本规则，避免「，」起行、「（」收行）
_NO_LINE_START = "、，。；：！？）〕】》」』…—·,.;:!?)]}\"'"
_NO_LINE_END = "（〔【《「『([{\"'"
_CJK = r"\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff00-\uffef"
# 括号/书名号内的短语作为整体参与折行（「（第9版）」不从中间劈开）
_TOKEN_RE = re.compile(
    rf"（[^（）]{{1,12}}）|\([^()]{{1,12}}\)|《[^《》]{{1,20}}》"
    rf"|[A-Za-z0-9][A-Za-z0-9'’.\-]*|[{_CJK}]|[^\s{_CJK}]")

# AI 背景（SenseNova U1.5-Lite，免费档 1500 次/5h）
_AI_API = "https://token.sensenova.cn/v1/images/generations"
_AI_MODEL = "sensenova-u1.5-lite"
_AI_SIZE = "1024x1536"          # 原生 2:3 书封比例
# 读超时 90s：demo 遇过 180s×2 的长读超时，超过这个等待就该退回程序化模板
_AI_TIMEOUT = (10, 90)
_AI_STYLE = (
    "极简书籍封面背景插画，纯背景，不含任何文字、字母、数字、水印、印章，"
    "低饱和古典配色，大量留白，竖版构图，画面满铺到边缘，四周无留白边框"
)
# 不把书名塞进 prompt：模型见到书名文本容易把字画进图里（文字必须全由 PIL 排）
_AI_SCENE = "水墨山水与薄雾，远山与水面平远构图，蓝灰单色，纸本质感"

_TOP_LABEL = "电子书"
_ENV_READY = False


def _rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


@lru_cache(maxsize=8)
def _font_file(bold: bool) -> str | None:
    """找一个能画中文的字体文件；没有则 None（宁可不出封面）。"""
    try:
        from PIL import ImageFont
    except Exception:  # Pillow 缺失
        return None
    env_key = "BATCH_OCR_COVER_FONT_BOLD" if bold else "BATCH_OCR_COVER_FONT"
    candidates = [os.environ.get(env_key, "")] + list(
        _FONT_CANDIDATES["bold" if bold else "regular"])
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            ImageFont.truetype(path, 32)  # 能打开才算数（伪字体/损坏字体直接跳过）
        except Exception:
            continue
        return path
    return None


@lru_cache(maxsize=32)
def _load_font(size: int, bold: bool = False):
    path = _font_file(bold)
    if not path:
        return None
    from PIL import ImageFont
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return None


def _palette_index(seed: str) -> int:
    return int(hashlib.sha256((seed + "|palette").encode("utf-8")).hexdigest()[:8], 16) \
        % len(_PALETTES)


def _template_index(seed: str) -> int:
    return int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) % 3


def _palette(seed: str) -> tuple[tuple[int, int, int], ...]:
    top, bottom, accent, ink = _PALETTES[_palette_index(seed)]
    return _rgb(top), _rgb(bottom), _rgb(accent), _rgb(ink)


def _gradient(w: int, h: int, top: tuple[int, int, int],
              bottom: tuple[int, int, int]):
    from PIL import Image
    strip = Image.new("RGB", (1, h))
    px = strip.load()
    for y in range(h):
        t = y / max(1, h - 1)
        px[0, y] = tuple(int(round(a + (b - a) * t)) for a, b in zip(top, bottom))
    return strip.resize((w, h), Image.BILINEAR)


def _vignette(img, floor: int, dark: tuple[int, int, int]):
    """柔和暗角：中心亮、四角压暗，避免整张纯渐变的塑料感。"""
    from PIL import Image, ImageDraw, ImageFilter
    w, h = img.size
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).ellipse(
        [-w * 0.22, -h * 0.18, w * 1.22, h * 1.18], fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(160))
    return Image.composite(img, Image.new("RGB", (w, h), dark),
                           mask.point(lambda v: floor + v * (255 - floor) // 255))


def _grain(img, alpha: float):
    """纸面颗粒噪点，压掉渐变的数码光滑感。"""
    from PIL import Image
    noise = Image.effect_noise(img.size, 26)
    noise = Image.merge("RGB", (noise, noise, noise))
    return Image.blend(img, noise, alpha)


def _wrap(text: str, font, max_width: int) -> list[str]:
    """按像素宽度折行：西文按词、中文按字，并套用行首/行尾禁则。"""
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(text):
        if len(tok) > 1 and font.getlength(tok) > max_width:
            tokens.extend(tok)  # 超宽的整体（超长括号串）退回逐字
        else:
            tokens.append(tok)
    lines: list[str] = []
    cur = ""
    for tok in tokens:
        cand = cur + tok
        if not cur or font.getlength(cand) <= max_width:
            cur = cand
            continue
        # 标点不该出现在行首：宁可让上一行略超宽
        if tok[0] in _NO_LINE_START:
            cur = cand
            lines.append(cur)
            cur = ""
        else:
            lines.append(cur)
            cur = tok
    if cur:
        lines.append(cur)
    # 行尾禁则：把「（」类符号挪到下一行
    for i in range(len(lines) - 1):
        while lines[i] and lines[i][-1] in _NO_LINE_END:
            lines[i + 1] = lines[i][-1] + lines[i + 1]
            lines[i] = lines[i][:-1]
    return [ln for ln in lines if ln] or ([text] if text else [])


def _wrap_title(text: str, font, max_width: int) -> list[str]:
    """折行 + 救「末行孤字」：末行过短时按总宽均分重排，行数不变。"""
    lines = _wrap(text, font, max_width)
    if len(lines) < 2 or font.getlength(lines[-1]) >= max_width * 0.4:
        return lines
    rows, total, best = len(lines), font.getlength(text), lines
    for slack in (1.0, 1.06, 1.12, 1.18):
        cand = _wrap(text, font, min(max_width, int(total / rows * slack)))
        if len(cand) <= rows and font.getlength(cand[-1]) > font.getlength(best[-1]):
            best = cand
    return best


def _wrap_title_smart(text: str, font, max_width: int,
                      max_lines: int = _TITLE_MAX_LINES) -> list[str]:
    """顿号优先断行：「身份、城市与记忆」在顿号后断，不把「城市」劈成两半。"""
    if "、" in text:
        segs = re.split(r"(?<=[、])", text)  # 顿号留在前段行尾
        lines: list[str] = []
        cur = ""
        for seg in segs:
            cand = cur + seg
            if not cur or font.getlength(cand) <= max_width:
                cur = cand
            else:
                lines.append(cur)
                cur = seg
        if cur:
            lines.append(cur)
        if len(lines) <= max_lines and all(
                font.getlength(ln) <= max_width for ln in lines):
            return lines
    return _wrap_title(text, font, max_width)


def _fit_title_sized(text: str, sizes: tuple[int, ...], max_width: int,
                     max_lines: int, max_height: int, line_spacing: float,
                     wrap_fn=None) -> tuple[object, list[str], int] | None:
    """自动字号 + 折行：返回 (font, lines, line_height)；无字体返回 None。"""
    wrap = wrap_fn or _wrap_title
    picked = None
    for size in sizes:
        font = _load_font(size, bold=True) or _load_font(size, bold=False)
        if font is None:
            return None
        line_h = int(size * line_spacing)
        lines = wrap(text, font, max_width)
        if len(lines) <= max_lines and len(lines) * line_h <= max_height:
            picked = (font, lines, line_h)
            break
    if picked is not None:
        return picked
    # 最小字号仍放不下 → 截断加省略号（保证封面不被书名挤爆）
    size = sizes[-1]
    font = _load_font(size, bold=True) or _load_font(size, bold=False)
    if font is None:
        return None
    line_h = int(size * line_spacing)
    lines = wrap(text, font, max_width)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        tail = lines[-1]
        while tail and font.getlength(tail + "…") > max_width:
            tail = tail[:-1]
        lines[-1] = (tail or lines[-1][:1]) + "…"
    return font, lines, line_h


def _fit_title(text: str) -> tuple[object, list[str], int] | None:
    """v1 兼容入口：通用折行参数下的自动字号。"""
    return _fit_title_sized(text, _TITLE_SIZES, _TITLE_MAX_WIDTH,
                            _TITLE_MAX_LINES, _TITLE_MAX_HEIGHT, _LINE_SPACING)


def _normalize_title(title: str) -> str:
    text = re.sub(r"[*_`#>]+", " ", title or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text or "未命名"


def _meta_line(chapters: int | None, words_wan: int | None) -> str:
    """底行统一口径：约 N 万字 · 全 M 章；缺一项只显另一项，都缺显「电子书」。"""
    parts: list[str] = []
    if words_wan:
        parts.append(f"约 {words_wan} 万字")
    if chapters:
        parts.append(f"全 {chapters} 章")
    return " · ".join(parts) or _TOP_LABEL


def _spaced_text(d, cx: float, y: float, text: str, font,
                 fill: tuple[int, ...], spacing: float = 0.32) -> None:
    """水平字距拉开的小字（顶栏/作者/底行），居中于 cx。"""
    if font is None or not text:
        return
    sp = int(font.size * spacing)
    widths = [d.textlength(ch, font=font) for ch in text]
    total = sum(widths) + sp * (len(text) - 1)
    x = cx - total / 2
    for ch, w in zip(text, widths):
        d.text((x + w / 2, y), ch, font=font, anchor="mm", fill=fill)
        x += w + sp


def _vtext(d, cx: float, y0: float, text: str, font,
           fill: tuple[int, ...], step: float = 1.3, stroke: int = 0) -> float:
    """竖排一列（CJK 逐字下叠，空白字符只留半个字距），返回列底 y。"""
    y = y0
    for ch in text:
        if ch.isspace():
            y += font.size * 0.55
            continue
        d.text((cx, y), ch, font=font, anchor="mm", fill=fill,
               stroke_width=stroke, stroke_fill=fill)
        y += font.size * step
    return y


def _vclean(s: str) -> str:
    """竖排前清洗：顿号/逗号/冒号→间隔号（「、」排「·」），去掉连字符和空白。"""
    s = re.sub(r"[、，：]", "·", s)
    s = re.sub(r"[\s—－–-]+", "", s)
    return s


def _vcolumns(text: str, size: int, max_height: int, step: float,
              min_chars: int = 4) -> list[str]:
    """竖排分列；末列孤字按 ceil 均分重排（7+1 → 4+4）。"""
    per = max(min_chars, int(max_height / (size * step)))
    cols = [text[i:i + per] for i in range(0, len(text), per)]
    if len(cols) > 1 and len(cols[-1]) == 1:
        per = -(-len(text) // len(cols))
        cols = [text[i:i + per] for i in range(0, len(text), per)]
    return cols


def _cover_classic(title: str, author: str, meta: str):
    """版式 A：古籍竖排（宣纸 + 纸纹 + 双线框 + 竖排书名）。"""
    from PIL import Image, ImageDraw
    img = _grain(_vignette(_gradient(COVER_W, COVER_H, _PAPER_TOP, _PAPER_BOT),
                           165, (70, 58, 40)), 0.055).convert("RGBA")
    layer = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # 双线框（外粗内细，墨色）
    d.rectangle([64, 64, COVER_W - 64, COVER_H - 64],
                outline=_PAPER_INK + (160,), width=3)
    d.rectangle([82, 82, COVER_W - 82, COVER_H - 82],
                outline=_PAPER_INK + (70,), width=1)

    text = _vclean(title)
    size = 134 if len(text) <= 6 else 118
    font = _load_font(size, bold=False)
    if font is None:
        return None
    cols = _vcolumns(text, size, COVER_H - 580, 1.3)
    x = COVER_W - 232
    for col in cols:
        _vtext(d, x, 300, col, font, _PAPER_INK + (255,), 1.3, stroke=2)
        x -= 180
    leftmost = max(300, x + 170)

    # 作者：书名左侧一列小字（生产无丛书/副题数据，作者直接挨着书名列）
    if author:
        _vtext(d, max(60, leftmost - 148), 326, _vclean(author),
               _load_font(42, bold=False), _PAPER_INK + (175,), 1.32)

    # 底行章数/字数
    _spaced_text(d, COVER_W / 2, COVER_H - 116, meta,
                 _load_font(28, bold=False), _PAPER_INK + (160,), 0.4)

    return Image.alpha_composite(img, layer).convert("RGB")


def _cover_modern(title: str, author: str, meta: str):
    """版式 B：现代大字（深色渐变 + 首字水印 + 横排大标题 + 暗色光晕）。"""
    from PIL import Image, ImageDraw, ImageFilter
    top, bottom, accent, ink = _palette(title)
    img = _grain(_vignette(_gradient(COVER_W, COVER_H, top, bottom),
                           110, (0, 0, 0)), 0.04).convert("RGBA")
    layer = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # 首字大水印
    wm = next((c for c in title if "\u4e00" <= c <= "\u9fff"), None)
    if wm:
        d.text((int(COVER_W * 0.63), int(COVER_H * 0.40)), wm,
               font=_load_font(760, bold=False), anchor="mm", fill=ink + (22,))

    d.rectangle([56, 56, COVER_W - 56, COVER_H - 56],
                outline=accent + (80,), width=1)
    _spaced_text(d, COVER_W / 2, 214, _TOP_LABEL,
                 _load_font(30, bold=False), accent + (215,), 0.5)

    # 书名：152px 起档自动降号 + 顿号优先折行（霞鹜文楷无粗字重 → 描边伪粗）
    raw = re.sub(r"\s+", " ", title).strip()
    fitted = _fit_title_sized(raw, _HERO_SIZES, _HERO_MAX_WIDTH, _TITLE_MAX_LINES,
                              _HERO_MAX_HEIGHT, _HERO_LINE_SPACING, _wrap_title_smart)
    if fitted is None:
        return None
    font, lines, line_h = fitted
    block_h = len(lines) * line_h
    center = int(COVER_H * 0.44)

    y = center - block_h // 2 + line_h // 2
    halo = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    hd = ImageDraw.Draw(halo)
    for line in lines:
        hd.text((COVER_W / 2, y), line, font=font, anchor="mm",
                fill=(8, 6, 4, 150),
                stroke_width=max(3, font.size // 34), stroke_fill=(8, 6, 4, 150))
        y += line_h
    img = Image.alpha_composite(img, halo.filter(ImageFilter.GaussianBlur(10)))

    y = center - block_h // 2 + line_h // 2
    for line in lines:
        d.text((COVER_W / 2, y), line, font=font, anchor="mm",
               fill=_INK_NEAR_WHITE + (255,),
               stroke_width=max(2, font.size // 48),
               stroke_fill=_INK_NEAR_WHITE + (255,))
        y += line_h

    rule_y = center + block_h // 2 + 58
    d.rectangle([COVER_W / 2 - 72, rule_y, COVER_W / 2 + 72, rule_y + 3],
                fill=accent + (230,))
    if author:
        _spaced_text(d, COVER_W / 2, rule_y + 158, author,
                     _load_font(38, bold=False), ink + (205,), 0.4)
    _spaced_text(d, COVER_W / 2, COVER_H - 116, meta,
                 _load_font(28, bold=False), ink + (185,), 0.4)

    return Image.alpha_composite(img, layer).convert("RGB")


def _cover_split(title: str, author: str, meta: str):
    """版式 C：分栏式（左深色竖排栏 + 右侧宣纸留白）。"""
    from PIL import Image, ImageDraw
    top, bottom, accent, ink = _palette(title)
    band_w = 420
    img = _grain(_vignette(_gradient(COVER_W, COVER_H, _PAPER_TOP, _PAPER_BOT),
                           170, (80, 66, 46)), 0.05)
    band = _grain(_gradient(band_w, COVER_H, top, bottom), 0.04).convert("RGBA")
    img = img.convert("RGBA")
    img.paste(band, (0, 0))

    layer = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    # 栏右缘金线
    d.rectangle([band_w - 3, 0, band_w, COVER_H], fill=accent + (235,))

    # 栏内：竖排书名（纸色）
    text = _vclean(title)
    size = 102 if len(text) <= 8 else (86 if len(text) <= 20 else 74)
    font = _load_font(size, bold=False)
    if font is None:
        return None
    cols = _vcolumns(text, size, COVER_H - 430, 1.3)
    x = band_w / 2 + (len(cols) - 1) * size * 0.85
    for col in cols:
        _vtext(d, x, 300, col, font, (248, 243, 232, 255), 1.3, stroke=1)
        x -= size * 1.7

    # 右侧纸面：留白 + 作者
    cx = band_w + (COVER_W - band_w) / 2
    _spaced_text(d, cx, 196, _TOP_LABEL, _load_font(28, bold=False),
                 _PAPER_INK + (130,), 0.42)
    if author:
        _spaced_text(d, cx, 796, author, _load_font(42, bold=False),
                     _PAPER_INK + (210,), 0.34)
    _spaced_text(d, cx, COVER_H - 116, meta, _load_font(28, bold=False),
                 _PAPER_INK + (160,), 0.4)

    return Image.alpha_composite(img, layer).convert("RGB")


def _ai_scrim(img, color: tuple[int, int, int]):
    """上浅下深的同色压暗层，保证白色标题在插画上也压得住。"""
    from PIL import Image
    w, h = img.size
    alpha = Image.new("L", (1, h))
    px = alpha.load()
    t0, m0, b0 = 150, 40, 185
    for y in range(h):
        t = y / max(1, h - 1)
        v = (t0 + (m0 - t0) * (t / 0.35) if t < 0.35
             else m0 + (b0 - m0) * ((t - 0.35) / 0.65))
        px[0, y] = int(v)
    layer = Image.new("RGBA", (w, h), color + (255,))
    layer.putalpha(alpha.resize((w, h)))
    return Image.alpha_composite(img.convert("RGBA"), layer)


def _cover_ai(title: str, author: str, meta: str, png: bytes):
    """版式 D：AI 插画背景 + 现代大字叠字（底部实色信息带压平台水印）。"""
    from PIL import Image, ImageDraw, ImageFilter
    top, _, accent, _ = _palette(title)
    img = Image.open(io.BytesIO(png)).convert("RGB")
    scale = max(COVER_W / img.width, COVER_H / img.height)
    img = img.resize((int(img.width * scale) + 1, int(img.height * scale) + 1),
                     Image.LANCZOS)
    left = (img.width - COVER_W) // 2
    upper = (img.height - COVER_H) // 2
    img = img.crop((left, upper, left + COVER_W, upper + COVER_H))
    img = _ai_scrim(img, top)

    # 底部信息带：纯实色，彻底压住免费档右下角「日日新」水印 + 承载底行文字
    band_top = COVER_H - 210
    band = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(band)
    bd.rectangle([0, band_top, COVER_W, COVER_H], fill=top + (255,))
    bd.rectangle([0, band_top, COVER_W, band_top + 3], fill=accent + (230,))
    img = Image.alpha_composite(img, band)

    layer = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    ink = (242, 237, 226)

    _spaced_text(d, COVER_W / 2, 214, "AI 插画 · 电子书",
                 _load_font(30, bold=False), accent + (220,), 0.5)

    raw = re.sub(r"\s+", " ", title).strip()
    fitted = _fit_title_sized(raw, _HERO_SIZES, _HERO_MAX_WIDTH, _TITLE_MAX_LINES,
                              _HERO_MAX_HEIGHT, _HERO_LINE_SPACING, _wrap_title_smart)
    if fitted is None:
        return None
    font, lines, line_h = fitted
    block_h = len(lines) * line_h
    center = int(COVER_H * 0.44)

    y = center - block_h // 2 + line_h // 2
    halo = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    hd = ImageDraw.Draw(halo)
    for line in lines:
        hd.text((COVER_W / 2, y), line, font=font, anchor="mm",
                fill=(8, 6, 4, 150),
                stroke_width=max(3, font.size // 34), stroke_fill=(8, 6, 4, 150))
        y += line_h
    img = Image.alpha_composite(img, halo.filter(ImageFilter.GaussianBlur(10)))

    y = center - block_h // 2 + line_h // 2
    for line in lines:
        d.text((COVER_W / 2, y), line, font=font, anchor="mm",
               fill=(248, 244, 234),
               stroke_width=max(2, font.size // 48), stroke_fill=(248, 244, 234))
        y += line_h

    rule_y = center + block_h // 2 + 58
    d.rectangle([COVER_W / 2 - 72, rule_y, COVER_W / 2 + 72, rule_y + 3],
                fill=accent + (230,))
    if author:
        _spaced_text(d, COVER_W / 2, rule_y + 158, author,
                     _load_font(38, bold=False), ink + (205,), 0.4)
    _spaced_text(d, COVER_W / 2, COVER_H - 105, meta,
                 _load_font(28, bold=False), ink + (165,), 0.4)

    return Image.alpha_composite(img, layer).convert("RGB")


def _env_ready() -> None:
    """把项目根 .env 读进 os.environ（幂等，一次进程一次）。"""
    global _ENV_READY
    if _ENV_READY:
        return
    _ENV_READY = True
    try:
        load_env()
    except Exception as exc:  # .env 缺失/坏行不影响出书
        logger.debug("封面：读取 .env 失败，AI 增强不可用：%s", exc)


def cover_ai_enabled(config_path=None) -> bool:
    """AI 封面背景开关。

    优先级：环境变量 BATCH_OCR_COVER_AI（测试/临时覆盖） > config.yaml
    `output.cover.ai` > 默认 False（2026-11-27 用户拍板：默认不要 AI 封面）。
    配置缺失/损坏一律按关处理，不让开关问题连坐出书。
    """
    flag = os.environ.get("BATCH_OCR_COVER_AI", "").strip().lower()
    if flag in {"0", "false", "off", "no"}:
        return False
    if flag in {"1", "true", "on", "yes"}:
        return True
    path = Path(config_path) if config_path is not None else writable_root() / "config.yaml"
    try:
        import yaml  # 懒加载：无配置文件时零依赖
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        return bool(((cfg.get("output") or {}).get("cover") or {}).get("ai", False))
    except Exception:
        return False


def _ai_api_key() -> str:
    """AI 生图 Key：开关关闭时整体关闭，Key 只从 env/.env 取。"""
    if not cover_ai_enabled():
        return ""
    _env_ready()
    return (os.environ.get("SENSENOVA_API_KEY") or "").strip()


def _write_atomic(path: Path, blob: bytes) -> None:
    """临时文件 + os.replace：并发出书不会读到半个文件。"""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=path.suffix + ".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _ai_background(title: str, author: str, cache_dir: str | Path) -> bytes | None:
    """取 AI 背景 PNG（先查缓存）；无 Key/超时/接口异常一律返回 None。"""
    key = _ai_api_key()
    if not key:
        return None
    try:
        bg_dir = Path(cache_dir) / "bg"
        cached = bg_dir / (hashlib.sha1(
            f"{title}|{author}".encode("utf-8")).hexdigest() + ".png")
        if cached.is_file() and cached.stat().st_size > 0:
            return cached.read_bytes()

        import requests  # 懒加载：不用 AI 路线时零依赖成本
        resp = requests.post(
            _AI_API,
            json={"model": _AI_MODEL, "prompt": f"{_AI_STYLE}：{_AI_SCENE}",
                  "size": _AI_SIZE, "response_format": "b64_json"},
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            timeout=_AI_TIMEOUT)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        blob = base64.b64decode(resp.json()["data"][0]["b64_json"])
        bg_dir.mkdir(parents=True, exist_ok=True)  # 只在真有图可写时才建目录
        _write_atomic(cached, blob)
        logger.info("封面：AI 背景已缓存 bg=%s size=%dKB", cached.name,
                    len(blob) // 1024)
        return blob
    except Exception as exc:  # 免费档偶发长读超时：不重试，直接退程序化
        logger.warning("封面：AI 背景不可用，改用程序化模板（%s）", exc)
        return None


def _render_cover(title: str, author: str, chapters: int | None,
                  words_wan: int | None, cache_dir: str | Path):
    """渲染封面图（AI 优先，失败/无 Key 退程序化三模板）；无字体返回 None。"""
    if _font_file(True) is None and _font_file(False) is None:
        return None
    meta = _meta_line(chapters, words_wan)
    img = None
    bg = _ai_background(title, author, cache_dir)
    if bg:
        try:
            img = _cover_ai(title, author, meta, bg)
        except Exception as exc:
            logger.warning("封面：AI 背景合成失败，改用程序化模板（%s）", exc)
            img = None
    if img is None:
        idx = _template_index(title)
        builder = (_cover_classic, _cover_modern, _cover_split)[idx]
        logger.debug("封面：程序化模板 template=%d title=%s", idx, title)
        img = builder(title, author, meta)
    if img is None:
        return None
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90, optimize=True, progressive=True)
    return buf.getvalue()


def find_sibling_cover(source_path: str | Path) -> str | None:
    """源文件同目录、与书同名的封面图（书.pdf → 书.jpg/.jpeg/.png/.webp）。

    只认同名图，**不认泛化的 cover.***：批量任务里一个目录常有多本书，
    共用一张 cover.jpg 会把同一张封面套给所有书（串封面比没封面更糟）。
    通用入口 save_epub_from_file 的 cover.* 探测是另一条显式路径，不受影响。
    """
    src = Path(source_path)
    parent, stem = src.parent, src.stem
    if not stem or not parent.is_dir():
        return None
    wanted = {f"{stem}{ext}".lower() for ext in (".jpg", ".jpeg", ".png", ".webp")}
    try:
        for entry in os.scandir(parent):
            if entry.is_file() and entry.name.lower() in wanted:
                return entry.path
    except OSError:
        return None
    return None


def generate_cover(book_title: str, cache_dir: str | Path, *,
                   author: str = "", chapters: int | None = None,
                   words_wan: int | None = None) -> str | None:
    """生成（或复用缓存）封面 JPG，返回绝对路径；不可用/失败返回 None。

    缓存名 = 版式版本 + 书名/作者/章数/字数摘要，同一本书重复输出零额外开销
    （内容寻址：参数不同才是不同封面）；写盘走临时文件 + os.replace，
    多线程同时出书不会读到半个文件。
    """
    title = _normalize_title(book_title)
    try:
        digest = hashlib.sha1(
            f"{COVER_VERSION}|{title}|{author}|{chapters}|{words_wan}"
            .encode("utf-8")).hexdigest()[:16]
        out_dir = Path(cache_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = (out_dir / f"cover-v{COVER_VERSION}-{digest}.jpg").resolve()
        if out.is_file() and out.stat().st_size > 0:
            return str(out)
        blob = _render_cover(title, author, chapters, words_wan, out_dir)
        if not blob:
            logger.info("封面跳过：本机找不到可用中文字体（可设 BATCH_OCR_COVER_FONT）")
            return None
        _write_atomic(out, blob)
        return str(out)
    except Exception as exc:  # 封面是增强项：失败不影响出书
        logger.warning("封面生成失败，本次不出封面：%s", exc)
        return None
