"""成品内容质量的单一判据（交付前自检与离线体检共用同一份实现）。

坑点 41 的教训：同一口径不能有第二个出口。所以「扫描 / 分级 / 档位」只在这里，
`core/generation/pipeline.py`（交付时）与 `scripts/audit_books.py`（离线）
都调本模块，禁止各写一份。

覆盖已经踩过的坑：
- 坑点 51：云端「一页吞掉后面若干页」→ 同一 6 行块在成品里重复 2~3 次
- 坑点 44：整页复读机话（字符全合法，识别质量门拦不住）
- 坑点 37/42/46：云端 HTML 表格标记、本地 `<fcel>` 方言、裸 `images/` 路径
- 硬交付线：⚠️ 识别失败块 / 空壳成品 / 图片死链
- 坑点 58：教材模板行、纯符号行不算内容重复

判据刻意保守：宁可漏报，不可把合法排版刷成「需复核」。
"""

from __future__ import annotations

import re
from pathlib import Path

MIN_CHARS = 200
MIN_LINES = 3
REPEAT_LINE_MIN_LEN = 20
REPEAT_LINE_MIN_COUNT = 20
# 只有 1~2 处重复块常是合法重复（引文重现、目录与正文重章名）。实跑 376 本
# 后按绝对数分级：>=5 处才当高置信，其余列为「提示」，不淹没真问题。
REPEAT_BLOCK_REVIEW_MIN = 5

# 合法的自有图片引用（内容哈希命名）。先摘掉再查裸路径，避免把好图当残留。
_OWN_IMAGE = re.compile(r"!\[[^\]]*\]\((images/([A-Za-z0-9._-]+))\)")
_INCOMPLETE = re.compile(
    r"⚠️?\s*识别失败|识别失败（页\s*\d+）|\[识别失败\]|\[未处理\]|识别未完成")
_RESIDUES: dict[str, re.Pattern[str]] = {
    "html_table": re.compile(r"</?(?:table|thead|tbody|tr|td|th)\b", re.I),
    "table_marks": re.compile(r"\b(?:complex_table|simple_table)\b"),
    "xiaomi_dialect": re.compile(r"(?:&lt;|<)(?:fcel|lcel|ucel|ecel|nl)(?:&gt;|>)", re.I),
    "bare_image_path": re.compile(r"images/[A-Za-z0-9._/-]+"),
}
# 教材模板行：小标题（【实验室及其他检查】）、「一、诊断」序号标题、「1. 诊断」。
# 每节固定出现、6 行整块相同的组合在教材里是排版模板而非内容重复——中西医结合
# 内科学实跑 98 个「重复块」全是这种。整块过半是模板行时不计重复。
# 注意「第一章 绪论」这类章标题**不是**模板行（章号后不是顿号/句点），不能吃掉。
_TEMPLATE_LINE = re.compile(
    r"^(?:【[^】]*】|[一二三四五六七八九十百]{1,3}[、.．]|\d{1,2}[、.．])")
# 纯符号行（项目符号、分隔线残片）：无字母/汉字/数字，重复它们没有信息量。
_SYMBOL_ONLY = re.compile(r"^[^\w\u4e00-\u9fff]+$")

TIER_GOOD = "良好"
TIER_FAIR = "一般"
TIER_REVIEW = "建议复核"


def content_lines(text: str) -> list[str]:
    """有效正文行：去首尾空白、丢空行与纯表格分隔行。

    重复块判据只比「实打实的文字行」，避免空行数量差异把同一段内容拆散。
    """
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.fullmatch(r"[|:\-\s]+", line):
            continue
        out.append(line)
    return out


def is_template_line(line: str) -> bool:
    """教材模板行（【…】小标题 / 「一、」「1.」序号标题）。"""
    return bool(_TEMPLATE_LINE.match(line))


def is_content_line(line: str) -> bool:
    """有实质内容的行：纯符号（`•`、`---`）与 3 字以内的碎片不算。"""
    return len(line) > 3 and not _SYMBOL_ONLY.match(line)


def repeated_blocks(lines: list[str], window: int = 6) -> tuple[int, list[int]]:
    """非重叠 window 行块的完全重复数，以及重复块首次出现的行号。

    用非重叠分块而不是滑窗：滑窗下相邻窗口错一行就近似相同，会把任何
    长段落都刷成「重复」。完全相同的 6 行块在正常正文里几乎不会出现。

    整块过半是模板行时跳过；整块过半是无实质内容的短碎片/纯符号行时同样跳过。
    真实重复块夹一两行小标题或符号行仍照常检出。
    """
    seen: dict[str, int] = {}
    dup_lines: list[int] = []
    for i in range(0, len(lines) - window + 1, window):
        chunk = lines[i:i + window]
        if sum(1 for x in chunk if is_template_line(x)) > window // 2:
            continue
        if sum(1 for x in chunk if not is_content_line(x)) > window // 2:
            continue
        block = "\n".join(chunk)
        if block in seen:
            dup_lines.append(i + 1)
        else:
            seen[block] = i + 1
    return len(dup_lines), dup_lines


def repeated_lines(lines: list[str]) -> int:
    """整行复读（坑点 44 的成品残留）。

    沿用坑点 44 的归一化口径：表格行、标题行、目录式短行先剔除。实跑 376 本
    发现，试卷每页重复的「| 得分 | 评卷人 |」、书签书里出现几十次的篇名都是
    合法排版，不是模型自回归复读；不排除会把一半以上的书刷成需复核。
    宁可漏报，不可刷屏。
    """
    candidates = (
        x for x in lines
        if len(x) >= REPEAT_LINE_MIN_LEN
        and "|" not in x
        and not x.startswith("#")
        and not re.match(r"^第[一二三四五六七八九十百\d]+[篇章节]", x)
    )
    counts = {}
    for line in candidates:
        counts[line] = counts.get(line, 0) + 1
    return sum(1 for c in counts.values() if c >= REPEAT_LINE_MIN_COUNT)


def scan_markdown(text: str, *, images_dir: Path | str | None = None,
                  window: int = 6) -> dict:
    """纯函数：扫描单本 md 文本，返回问题字段（不落盘、不抛异常）。

    images_dir：图片资产目录。**传 None 会把所有自有图片引用都算成死链**，
    交付侧必须传真实目录（pipeline 传 assets/images）。
    """
    lines = content_lines(text)
    without_images = _OWN_IMAGE.sub("", text)
    residues = {k: len(p.findall(without_images)) for k, p in _RESIDUES.items()}
    residues = {k: v for k, v in residues.items() if v}
    incomplete = len(_INCOMPLETE.findall(text))

    img_dir = Path(images_dir) if images_dir is not None else None
    dead = 0
    for _, name in _OWN_IMAGE.findall(text):
        if img_dir is None or not (img_dir / name).is_file():
            dead += 1

    # 重复块同样只看纯文字段落：表格书每页重复的表头会刷出一堆假命中。
    # 行号仍是 content_lines 的有效行序号（不含空行），报告里已按此口径标注。
    # ★不要在行序列上预过滤纯符号/短碎片行：非重叠分块对行数极度敏感，
    # 删行让块边界整体平移，反而拼出新假重复（实测 review 30→35）。
    block_lines = [x for x in lines if "|" not in x and not x.startswith("#")]
    dup_blocks, dup_at = repeated_blocks(block_lines, window)
    dup_lines = repeated_lines(lines)
    chars = len(text.strip())
    return {
        "chars": chars,
        "lines": len(lines),
        "repeated_blocks": dup_blocks,
        "repeated_blocks_at": dup_at[:20],
        "repeated_lines": dup_lines,
        "incomplete_marks": incomplete,
        "residues": residues,
        "dead_image_refs": dead,
        "empty_shell": chars < MIN_CHARS or len(lines) < MIN_LINES,
    }


def classify(result: dict, window: int = 6) -> tuple[str, list[str]]:
    """把 scan_markdown 的结果分级：ok / warn / review + 人话明细。

    `scripts/audit_books.py` 的 severity 与交付侧的质量档位都从这里出，
    保证「同一本书在交付时和离线体检时判得一样」。
    """
    high: list[str] = []   # 高置信：值得人立刻看
    low: list[str] = []    # 提示：可能是合法排版，别刷屏
    if result.get("empty_shell"):
        high.append("疑似空壳（正文过短）")
    if result.get("repeated_blocks"):
        n = result["repeated_blocks"]
        at = ",".join(str(x) for x in result.get("repeated_blocks_at", [])[:5])
        msg = f"连续 {window} 行块重复 {n} 处（有效行序号 {at}）"
        (high if n >= REPEAT_BLOCK_REVIEW_MIN else low).append(msg)
    if result.get("repeated_lines"):
        low.append(f"整行复读 {result['repeated_lines']} 种（已排除表格/标题/目录行）")
    if result.get("incomplete_marks"):
        high.append(f"识别未完成标记 {result['incomplete_marks']} 处")
    if result.get("residues"):
        high.append("清洗残留 " + ", ".join(
            f"{k}={v}" for k, v in result["residues"].items()))
    if result.get("dead_image_refs"):
        high.append(f"图片引用找不到文件 {result['dead_image_refs']} 处")
    severity = "review" if high else ("warn" if low else "ok")
    return severity, high + [f"（提示）{x}" for x in low]


def quality_tier(result: dict, window: int = 6) -> str:
    """质量档位：良好 / 一般 / 建议复核（severity 的用户语言映射）。

    不新增状态机：交付判定仍以四绿为准，档位只影响展示与离线清单。
    """
    severity, _ = classify(result, window)
    if severity == "ok":
        return TIER_GOOD
    if severity == "warn":
        return TIER_FAIR
    return TIER_REVIEW
