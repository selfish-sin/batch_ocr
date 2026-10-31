"""EPUB 自动封面：没有封面图时，按书名生成一张可复现的简体书封。

设计取向（"书卷气"，不抢正文）：
- 尺寸 1200×1800（2:3），JPEG q88 + progressive：各阅读器缩略图裁剪比例一致，
  文件通常 100~250KB，不会让 EPUB 体积翻倍。
- 配色：6 组低饱和古典色（黛青/赭石/松绿/绛紫/墨灰/绛赭），按书名哈希取色——
  同一本书永远同一张封面（可复现、可缓存），不同书之间有区分度。
- 版式：竖向渐变底 + 书名首字大字水印 + 双线细边框 + 顶部小字（OCR 精校·全 N 章）
  + 中部书名（自动换行、自动字号，最多 4 行）+ 金色短横线 + 作者 + 底部注脚。
- 字体：只用系统里能画中文的字体（微软雅黑/思源黑体/Noto CJK/PingFang…
  可用 BATCH_OCR_COVER_FONT / _BOLD 环境变量指定）。找不到 CJK 字体就**返回 None**，
  绝不用 PIL 默认位图字体画中文（会变成方块，比没有封面更糟）。

封面是增强项：任何异常都吞掉并返回 None，不能连坐正文/EPUB 交付。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

COVER_W, COVER_H = 1200, 1800
# 版式变更时 +1：旧缓存按文件名版本号自然失效，不用手动清目录
COVER_VERSION = 1

_TITLE_MAX_WIDTH = 840       # 书名可用宽度（左右各留 180px 安全边）
_TITLE_MAX_LINES = 4
_TITLE_MAX_HEIGHT = 640      # 书名块最高；超了降字号，仍超则截断加省略号
_TITLE_SIZES = (136, 126, 116, 106, 96, 86, 76, 66, 56)
_LINE_SPACING = 1.34

# 每组：(渐变上, 渐变下, 强调色(金/浅褐), 文字色)
_PALETTES = (
    ("#1f2b36", "#37505f", "#c9a86a", "#f4efe4"),  # 黛青
    ("#3a2a20", "#6a4a33", "#d8b183", "#f7efe2"),  # 赭石
    ("#1e3029", "#356052", "#c3a878", "#f2ecdf"),  # 松绿
    ("#2b2133", "#4a3559", "#cbb07a", "#f3eee4"),  # 绛紫
    ("#232326", "#3b3b42", "#bda76e", "#f2f0ea"),  # 墨灰
    ("#341f21", "#5f3234", "#d6b78c", "#f7ece1"),  # 绛赭
)

# 中文字体候选：只取「能画中文」的，跨平台各给几条常见路径
_FONT_CANDIDATES = {
    "bold": (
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
    "regular": (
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
}

# 行首禁则 / 行尾禁则（中文排印基本规则，避免「，」起行、「（」收行）
_NO_LINE_START = "、，。；：！？）〕】》」』…—·,.;:!?)]}\"'"
_NO_LINE_END = "（〔【《「『([{\"'"
_CJK = r"\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff00-\uffef"
# 括号/书名号内的短语作为整体参与折行（「（第9版）」不从中间劈开）
_TOKEN_RE = re.compile(
    rf"（[^（）]{{1,12}}）|\([^()]{{1,12}}\)|《[^《》]{{1,20}}》"
    rf"|[A-Za-z0-9][A-Za-z0-9'’.\-]*|[{_CJK}]|[^\s{_CJK}]")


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
def _load_font(size: int, bold: bool):
    path = _font_file(bold)
    if not path:
        return None
    from PIL import ImageFont
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return None


def _palette(seed: str) -> tuple[tuple[int, int, int], ...]:
    idx = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) % len(_PALETTES)
    top, bottom, accent, ink = _PALETTES[idx]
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


def _fit_title(text: str) -> tuple[object, list[str], int] | None:
    """自动字号 + 折行：返回 (font, lines, line_height)。"""
    for size in _TITLE_SIZES:
        font = _load_font(size, bold=True) or _load_font(size, bold=False)
        if font is None:
            return None
        line_h = int(size * _LINE_SPACING)
        lines = _wrap_title(text, font, _TITLE_MAX_WIDTH)
        if len(lines) <= _TITLE_MAX_LINES and len(lines) * line_h <= _TITLE_MAX_HEIGHT:
            return font, lines, line_h
    # 最小字号仍放不下 → 截断加省略号（保证封面不被书名挤爆）
    size = _TITLE_SIZES[-1]
    font = _load_font(size, bold=True) or _load_font(size, bold=False)
    if font is None:
        return None
    line_h = int(size * _LINE_SPACING)
    lines = _wrap_title(text, font, _TITLE_MAX_WIDTH)
    if len(lines) > _TITLE_MAX_LINES:
        lines = lines[:_TITLE_MAX_LINES]
        tail = lines[-1]
        while tail and font.getlength(tail + "…") > _TITLE_MAX_WIDTH:
            tail = tail[:-1]
        lines[-1] = (tail or lines[-1][:1]) + "…"
    return font, lines, line_h


def _normalize_title(title: str) -> str:
    text = re.sub(r"[*_`#>]+", " ", title or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text or "未命名"


def _cover_bytes(title: str, kicker: str, author: str) -> bytes | None:
    """渲染整张封面到内存 JPEG 字节。"""
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageOps
    except Exception:
        return None
    if _font_file(False) is None and _font_file(True) is None:
        return None

    w, h = COVER_W, COVER_H
    top, bottom, accent, ink = _palette(title)
    img = _gradient(w, h, top, bottom)

    # 柔和暗角：中心亮、四角压暗，避免整张纯渐变的塑料感
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).ellipse(
        [-w * 0.22, -h * 0.18, w * 1.22, h * 1.18], fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(160))
    img = Image.composite(img, Image.new("RGB", (w, h), (0, 0, 0)),
                          mask.point(lambda v: 110 + v * 145 // 255))

    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # 双线细边框
    d.rectangle([70, 70, w - 70, h - 70], outline=accent + (105,), width=2)
    d.rectangle([86, 86, w - 86, h - 86], outline=accent + (55,), width=1)

    small = _load_font(30, bold=False)

    # 顶部小字 + 菱形引导符
    if small is not None and kicker:
        d.text((w // 2, 232), kicker, font=small, anchor="mm",
               fill=accent + (215,))
        d.polygon([(w // 2, 292), (w // 2 + 9, 301),
                   (w // 2, 310), (w // 2 - 9, 301)], fill=accent + (150,))

    # 中部书名
    fitted = _fit_title(title)
    if fitted is None:
        return None
    font, lines, line_h = fitted
    block_h = len(lines) * line_h
    center_y = int(h * 0.45)
    y = center_y - block_h // 2 + line_h // 2
    for line in lines:
        d.text((w // 2, y), line, font=font, anchor="mm", fill=ink + (255,))
        y += line_h

    # 金色短横线
    rule_y = center_y + block_h // 2 + 56
    d.rectangle([w // 2 - 70, rule_y, w // 2 + 70, rule_y + 3],
                fill=accent + (230,))

    # 作者
    if author:
        author_font = _load_font(42, bold=False)
        if author_font is not None:
            d.text((w // 2, rule_y + 84), author, font=author_font,
                   anchor="mm", fill=ink + (205,))

    # 底部注脚
    if small is not None:
        d.text((w // 2, h - 168), "batch_ocr · 文字识别自动排印", font=small,
               anchor="mm", fill=ink + (130,))

    img = Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")
    from io import BytesIO
    buf = BytesIO()
    img.save(buf, "JPEG", quality=88, optimize=True, progressive=True)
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
                   author: str = "", kicker: str = "OCR 精校 · 电子书") -> str | None:
    """生成（或复用缓存）封面 JPG，返回绝对路径；不可用/失败返回 None。

    缓存名 = 版式版本 + 书名/作者/顶栏的摘要，同一本书重复输出零额外开销；
    写盘走临时文件 + os.replace，多线程同时出书不会读到半个文件。
    """
    title = _normalize_title(book_title)
    try:
        digest = hashlib.sha1(
            f"{COVER_VERSION}|{title}|{author}|{kicker}".encode("utf-8")
        ).hexdigest()[:16]
        out_dir = Path(cache_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = (out_dir / f"cover-v{COVER_VERSION}-{digest}.jpg").resolve()
        if out.is_file() and out.stat().st_size > 0:
            return str(out)
        blob = _cover_bytes(title, kicker, author)
        if not blob:
            logger.info("封面跳过：本机找不到可用中文字体（可设 BATCH_OCR_COVER_FONT）")
            return None
        fd, tmp = tempfile.mkstemp(dir=str(out_dir), suffix=".jpg.tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(blob)
            os.replace(tmp, out)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return str(out)
    except Exception as exc:  # 封面是增强项：失败不影响出书
        logger.warning("封面生成失败，本次不出封面：%s", exc)
        return None
