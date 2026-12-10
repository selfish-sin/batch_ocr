"""
T5 切章与守恒 + 硬交付线

设计约束（.zcode/plans/v2-refactor-final.md T5 / 执行增补 1）：
- 章条目经 locate_title_in_pages 找锚点（与质检门共用同一匹配器），页池排除目录页
- 两行拆分标题（「第一章」+「绪论」）拼接再匹配；未命中条目归前章，不造占位章
- 首锚点前 → 前言章；back_matter 起点 → 附录章
- 字数守恒（修正口径）：分母排除错误/空白/目录页/图表占位页；<95% 逐级追回，仍不达标照常出书
- 跨页合并 _merge_cross_page_paragraphs 已在 _collect_page_blocks 阶段全页跑过（保持现顺序）
"""

from __future__ import annotations

import re

from core.generation.evidence import expand_toc_page_range
from core.generation.llm_structure import extract_glm_headings, locate_title_in_pages
from core.text_utils import _BACK_MATTER_RE, _normalize_title, is_back_matter as _is_back_matter

# 图表占位页：整页只有 [图]/[表]/[公式] 等占位符（守恒分母排除项）
_CHART_PLACEHOLDER_RE = re.compile(r"^\[?(?:图|表|公式|图片|表格|插图)[\d．.\-\s]*\]?$")
# 前置类章标题：首个锚点是这类标题时，前置内容并入该章（不再另造「前言」章，
# 避免 LLM 大纲本身含「序/前言」时出现重复章——K3 福柯实跑踩过）
_FRONT_MATTER_TITLE_RE = re.compile(
    r"^(?:自序|代序|序言|序|前言|导言|引言|导读|献词|致谢|编者按|出版说明)")
CONSERVATION_RATIO = 0.95
# 守恒上限：切章区间重叠会让同一批页进两章、分子翻倍（实测 1.4424），
# 只查下限的旧口径放这种重复书过交付线。章标题行/前置合并让 ratio 天然
# 略高于 1，故阈值留到 1.10。
CONSERVATION_RATIO_MAX = 1.10

# 小节标题提升：结构层只让 LLM 输出卷/章两级，章内小节靠 `###` 才能
# 形成三级目录。直接提升
# OCR 自带的 `##` 标记：不改提示词、outline 缓存不失效；不再猜独立
# 短行（跨页断行/正文首行会混进目录，2026-12-08 实测）。
# 前后必须是正文长段」兜底。
_SECTION_MAX_CHARS = 30
_SECTION_MAX_PER_CHAPTER = 20
_SECTION_TRAILING_PUNCT = tuple("。！？；：，、,.;:!?…")
# 页眉/页码行：`2 / 现象学和科学基础`、`第一章 不同的实在区域 / 3`、
# `第一章 标题 11`。这类行独立成段且两侧是长正文，会被误当小节标题
#（2026-12-08《胡塞尔》重出实测，目录里混进一堆页眉）。
_SECTION_HEADER_RE = re.compile(
    r"^\d{1,4}\s*[/／|｜]"
    r"|[/／|｜]\s*\d{1,4}\s*$"
    r"|^第[一二三四五六七八九十百零〇\d]{1,3}[章节].{0,24}\s\d{1,4}$")
# 篇标题（上篇/中篇/下篇/第X篇）本身可以没有正文，不算空壳章。
_PART_TITLE_RE = re.compile(r"^(?:上|中|下)篇|^第[一二三四五六七八九十百零〇\d]{1,3}篇")
# 章级标记（第X章/第X篇/上中下篇）由切章消费，不能当章内小节
_CHAPTER_TITLE_RE = re.compile(r"^第[一二三四五六七八九十百零〇\d]{1,3}[章节篇部回卷集]|^[上中下]篇")


def _sections_enabled() -> bool:
    """`generation.sections.enabled`，缺省开；读配置失败按开处理（可关闭的增强项）。"""
    try:
        import yaml
        from core.runtime_paths import writable_root
        cfg = yaml.safe_load((writable_root() / "config.yaml").read_text(
            encoding="utf-8")) or {}
        node = ((cfg.get("generation") or {}).get("sections") or {})
        return bool(node.get("enabled", True))
    except Exception:
        return True


def _promote_sections(chapters: list[dict]) -> None:
    """把章内 OCR 自带的 `## ` 小节标记提升为 `### `，供 nav 二级目录。

    不再从「独立短行」猜标题：跨页断行、正文首行都独立成段，猜文本会把
    正文混进目录、同时漏掉真标记的小节（2026-12-08《三个国际的历史》实测：
    360 个 ## 全没进目录，三条正文断行反倒进了）。章级 `## 第X章` 由切章
    消费，这里跳过；不改正文字符。
    """
    for ch in chapters:
        if ch.get("front_matter") or ch.get("level", 0) == 0:
            continue
        md = ch.get("md") or ""
        if not md.strip():
            continue
        lines = md.split("\n")
        picked: list[int] = []
        for i, line in enumerate(lines):
            text = line.strip()
            if not text.startswith("## "):
                continue
            title = text[3:].strip()
            if not title or len(title) > _SECTION_MAX_CHARS:
                continue
            if title.endswith(_SECTION_TRAILING_PUNCT):
                continue
            if _SECTION_HEADER_RE.search(title):
                continue
            if _CHAPTER_TITLE_RE.match(title):
                continue
            if title == (ch.get("title") or "").strip():
                continue
            picked.append(i)
        if not picked:
            continue
        for i in picked[:_SECTION_MAX_PER_CHAPTER]:
            lines[i] = "### " + lines[i].strip()[3:].lstrip()
        ch["md"] = "\n".join(lines)

def _strip_consumed_heading(md: str, title: str) -> str:
    """切章锚点行已被用作章标题，从章内容里去掉，避免 h1+h2 双重渲染。

    只看第一个非空行：是标题（# 前缀或短行）且 norm 等于章名 → 丢弃该行。
    """
    if not md or not title:
        return md
    lines = md.splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s:
            continue
        m = re.match(r"^#{1,6}\s+(.+?)\s*$", s)
        cand = m.group(1) if m else (s if len(s) <= 40 else None)
        if cand and _normalize_title(cand) == _normalize_title(title):
            return "\n".join(lines[i + 1:]).lstrip("\n")
        return md  # 首行不是该章标题，原样返回
    return md


def _page_view(pb: dict) -> str:
    """页面内容视图：错误页转「⚠️ 识别失败」引用块（永远有字，不中断出书）。"""
    if pb.get("is_error"):
        return (f"> ⚠️ 识别失败（页 {pb.get('page_num')}）："
                f"{(pb.get('content') or 'OCR 未生成结果').strip()}")
    return pb.get("content") or ""


# ⚠️ 引用块：分母明确排除错误页，分子侧的 ⚠ 块是渲染层补的标记、不是内容，
# 不剥掉会让「有错误页的书」守恒虚高（实测小书 fixture ratio 1.31）。
_WARN_BLOCK_RE = re.compile(r"^> ⚠️ 识别失败（页 \d+）：.*$", re.M)


def _is_chart_placeholder(pb: dict) -> bool:
    content = (pb.get("content") or "").strip()
    return bool(content) and _CHART_PLACEHOLDER_RE.fullmatch(content)


def _build_anchors(page_blocks: list[dict], structure: dict, skip_pages: set) -> list[dict]:
    """生成章锚点列表 [{title, level, pi, li, anchor_page}]，按页序，norm 去重。

    - 有 outline（llm 模式）：outline 条目逐个定位；未命中条目归前章（不造占位章）
    - 无 outline（no_chapters/glm_headings 兜底）：GLM 页 level≤2 标题切章
    """
    outline = structure.get("outline") or []
    anchors: list[dict] = []
    seen: set[str] = set()

    def push(entry: dict) -> None:
        norm = _normalize_title(entry["title"])
        if not norm or norm in seen:
            return
        loc = locate_title_in_pages(entry["title"], page_blocks,
                                    skip_pages=skip_pages, two_line=True)
        if loc is None:
            return  # 未命中：内容归前章
        seen.add(norm)
        anchors.append({
            "title": entry["title"], "level": entry.get("level", 2),
            "pi": loc[0], "li": loc[1],
            "anchor_page": page_blocks[loc[0]].get("page_num"),
        })

    if outline:
        for e in outline:
            if not (isinstance(e, dict) and e.get("title")):
                continue
            # 只按卷/章（level≤2）切章：节（level 3）留在章内作正文标题，
            # 否则中医教材类「第一节/一、」条目会把书切成几百个碎片章
            if int(e.get("level") or 2) >= 3:
                continue
            push({"title": e["title"], "level": e.get("level", 2)})
    else:
        for h in extract_glm_headings(page_blocks):
            push({"title": h["title"], "level": h.get("level", 2)})

    anchors.sort(key=lambda a: (a["pi"], a["li"]))
    return anchors


# 页码锚点不计入字数守恒：<!-- page:N --> 是结构标记，不是正文
_PAGE_MARKER_RE = re.compile(r"<!--\s*page:\d+\s*-->\n*")


def _content_chars(md: str, *, keep_warn: bool = False) -> int:
    """正文有效字符数：剥掉页码锚点（可选保留 ⚠ 块，口径见 _conservation）。"""
    s = _PAGE_MARKER_RE.sub("", md or "")
    if not keep_warn:
        s = _WARN_BLOCK_RE.sub("", s)
    return len(s)


def _slice_md(page_blocks: list[dict], start_pi: int, start_li: int,
              end_pi: int, end_li: int, skip_pages: set) -> str:
    """半开区间 [start, end) 的 md 切片：跳过目录页/图表占位页；错误页转引用块。

    - 同页双锚点（start_pi == end_pi）：直接切行区间
    - end 为 (len(page_blocks), 0)：表示到全书末尾，最后整页都收
    - end 锚点在页中间时，该页 [0, end_li) 行属于**前一章**——
      早期版本把锚点页整个划给下一章，锚点前的半页内容被静默丢弃
      （K3 温病学守恒 67% 的根因）
    """
    if not page_blocks:
        # 09-04 半截 PDF 事故防线②：上游识别产出 0 页时空列表一路滑到这里，
        # 裸 IndexError（list index out of range）毫无排查价值——抛带语义的错误
        raise ValueError(
            "page_blocks 为空：上游识别产出 0 页（检查 recognize 是否假 done / "
            "PDF 是否残缺）")
    if start_pi >= len(page_blocks):
        raise ValueError(
            f"start_pi={start_pi} 越界（page_blocks 共 {len(page_blocks)} 页）——"
            "锚点与页块列表不一致")
    if start_pi == end_pi:
        pb = page_blocks[start_pi]
        if pb.get("page_num") in skip_pages or _is_chart_placeholder(pb):
            return ""
        lines = _page_view(pb).splitlines()
        body = "\n".join(lines[start_li:end_li]) if end_li > start_li else ""
        return _with_page_marker(pb, body) if body.strip() else ""

    parts: list[str] = []
    # 上界含 end_pi（收该页前 end_li 行），封顶在最后一页
    for pi in range(start_pi, min(end_pi + 1, len(page_blocks))):
        if pi == end_pi and end_li <= 0:
            break  # 锚点在 end_pi 行 0：整页属于下一章
        pb = page_blocks[pi]
        if pb.get("page_num") in skip_pages or _is_chart_placeholder(pb):
            continue
        lines = _page_view(pb).splitlines()
        s = start_li if pi == start_pi else 0
        e = len(lines)
        if pi == end_pi and end_li > 0:
            e = end_li
        if e <= s:
            continue
        body = "\n".join(lines[s:e])
        if body.strip():
            parts.append(_with_page_marker(pb, body))
    return "\n\n".join(parts)


def _with_page_marker(pb: dict, body: str) -> str:
    """页首插 `<!-- page:N -->`：给 MD 保留页码坐标（agent 生成 page-list / 校对定位）。

    注释在 clean_publish_markdown 里整段隔离，不会被尖括号清洗破坏。
    """
    return f"<!-- page:{pb.get('page_num', 0)} -->\n\n{body}"


def _find_appendix_start(page_blocks: list[dict], structure: dict) -> int | None:
    """附录起点：back_matter_start_hint（须在书尾部）或首行即后置材料标题的页。

    hint 合法性约束：后置材料必然在书尾（≥60% 页位）。LLM 偶尔把目录区/
    前言误报成附录起点（K3 温病学：hint=14/301 → 全书被并成一个「附录」章），
    前部 hint 直接忽略，回落到内容检测。
    """
    hint = structure.get("back_matter_start_hint")
    total = page_blocks[-1].get("page_num") if page_blocks else 0
    if (hint is not None and isinstance(hint, int)
            and total and hint >= max(1, int(total * 0.6))):
        for pi, pb in enumerate(page_blocks):
            if pb.get("page_num") >= hint:
                return pi
    for pi, pb in enumerate(page_blocks):
        if pb.get("is_error"):
            continue
        # 内容检测只在书后半部跑：前半部孤字母/短行（德文书「I」「A」行）
        # 会误触发 _BACK_MATTER_RE 把书腰斩（回归实测黑格尔守恒 1.4%）
        if total and pb.get("page_num", 0) < total * 0.5:
            continue
        view = _page_view(pb)
        first = next((l.strip() for l in view.splitlines() if l.strip()), "")
        if first and _is_back_matter(view) and _BACK_MATTER_RE.match(first):
            return pi
    return None


def assemble_blocks(page_blocks: list[dict], structure: dict,
                    *, sections_enabled: bool | None = None) -> dict:
    """⑤ 切章 + 字数守恒。返回：
    {chapters, outline_final, conservation, mode, skipped_chapters}
    chapters: [{title, md, level, front_matter, start_page, chars}]
    """
    if not page_blocks:
        # 09-04 半截 PDF 事故防线②：0 页进入组装会在切片/守恒处裸抛 IndexError，
        # 这里直接给可排查的语义错误
        raise ValueError(
            "assemble_blocks: page_blocks 为空——上游识别 0 页或结果未落库，拒绝空组装")
    # 锚点跳过页 = 宽松判定 ∪ LLM toc_pages ∪ 连续块补齐（与质检门同口径，
    # 保证「校验命中 = 切章命中」）
    # LLM 的 toc_pages 可能是字符串页码，偶尔还会是 dict（实测
    # `unhashable type: 'dict'` 崩在 set()）——先交给 expand_toc_page_range
    # 逐项归一，非法项内部丢弃；不要先 set()。
    skip_pages = set(expand_toc_page_range(
        list(structure.get("toc_pages") or [])
        + list(structure.get("loose_toc_pages") or [])))
    anchors = _build_anchors(page_blocks, structure, skip_pages)
    mode = structure.get("mode") or "single_chapter"

    # 附录起点（把后续页收进「附录」章）
    appendix_pi = _find_appendix_start(page_blocks, structure)
    if appendix_pi is not None:
        anchors = [a for a in anchors if a["pi"] < appendix_pi]

    chapters: list[dict] = []
    outline_final: list[dict] = []

    if anchors:
        # 前言章：第一个锚点前的非排除内容（含封面/版权/序）
        front_md = _slice_md(page_blocks, 0, 0, anchors[0]["pi"], anchors[0]["li"],
                             skip_pages)
        if not front_md.strip():
            front_md = ""
    elif appendix_pi is not None:
        # 无章锚点但有附录：前置页必须成「前言」章——否则 [0, appendix) 的内容
        # 无人认领，守恒直接崩（回归实测黑格尔 1.4%）
        front_md = _slice_md(page_blocks, 0, 0, appendix_pi, 0, skip_pages)
    else:
        # 全无锚点：整本一章（no_chapters/single_chapter 兜底）
        front_md = ""
        whole = _slice_md(page_blocks, 0, 0, len(page_blocks), 0, skip_pages)
        if whole.strip():
            chapters.append({"title": "", "md": whole, "level": 2,
                             "front_matter": False,
                             "start_page": page_blocks[0].get("page_num"),
                             "chars": len(whole),
                             "conserved_chars": _content_chars(whole)})
        return {"chapters": chapters, "outline_final": [], "conservation":
                _conservation(page_blocks, chapters, skip_pages),
                "mode": mode, "skipped_chapters": [], "shell_chapters": []}

    # 首锚点是前置类标题（序/前言/导言…）→ 前置内容并入该章，不另造「前言」章
    merge_front = bool(
        anchors and front_md
        and _FRONT_MATTER_TITLE_RE.match(anchors[0]["title"].strip()))
    if front_md and not merge_front:
        chapters.append({"title": "前言", "md": front_md, "level": 0,
                         "front_matter": True,
                         "start_page": page_blocks[0].get("page_num"),
                         "chars": len(front_md),
                         "conserved_chars": _content_chars(front_md)})

    # 按锚点逐章切
    for i, a in enumerate(anchors):
        if i == len(anchors) - 1:
            # 末章必须在附录起点收口：无附录时到书尾，有附录时到 appendix_pi。
            # 少了这个收口，[a_last, len) 会把附录区整段包进末章，而下面的
            # 附录章 [appendix_pi, len) 又原样切一遍——同一批页进两章，
            # 成品里附录内容出现两次（实测针灸治疗学：404 个重复 6 行块、
            # 守恒 1.4424，而交付线只查守恒下限，这种书照样判 pass）。
            end_pi, end_li = ((appendix_pi, 0) if appendix_pi is not None
                              else (len(page_blocks), 0))
        else:
            end_pi, end_li = (anchors[i + 1]["pi"], anchors[i + 1]["li"])
        md = _slice_md(page_blocks, a["pi"], a["li"], end_pi, end_li, skip_pages)
        if i == 0 and merge_front:
            md = f"{front_md.strip()}\n\n{md}" if md.strip() else front_md
        if not md.strip():
            continue  # 空章不落（无空章硬要求）
        # 守恒基数按剥离前的原始切片算：标题行没有被丢，只是改以章名呈现
        # conserved_chars 同在剥离前算，只多剥一层 ⚠️ 引用块（错误页不进
        # 分母，⚠ 块是渲染层标记不是内容）
        chars = _content_chars(md, keep_warn=True)
        conserved = _content_chars(md)
        md = _strip_consumed_heading(md, a["title"])
        chapters.append({"title": a["title"], "md": md, "level": a["level"],
                         "front_matter": False, "start_page": a["anchor_page"],
                         "chars": chars, "conserved_chars": conserved})
        outline_final.append({"title": a["title"], "level": a["level"],
                              "anchor_page": a["anchor_page"]})

    # 附录章
    if appendix_pi is not None:
        md = _slice_md(page_blocks, appendix_pi, 0, len(page_blocks), 0, skip_pages)
        if md.strip():
            chapters.append({"title": "附录", "md": md, "level": 2,
                             "front_matter": False,
                             "start_page": page_blocks[appendix_pi].get("page_num"),
                             "chars": _content_chars(md, keep_warn=True),
                             "conserved_chars": _content_chars(md)})

    # 小节标题提升（规则法）：只在切章后做，不动 chars/conserved_chars
    #（守恒按切片口径算，加 `### ` 前缀不影响）。
    if sections_enabled is None:
        sections_enabled = _sections_enabled()
    if sections_enabled:
        _promote_sections(chapters)

    # 空壳章护栏：只报告不阻断（合法短章不能误伤），供交付报告/GUI 可见。
    shell = [{"title": c.get("title") or "", "chars": int(c.get("chars") or 0)}
             for c in chapters
             if not c.get("front_matter")
             and not _PART_TITLE_RE.match(c.get("title") or "")
             and int(c.get("chars") or 0) < 100]
    has_huge = any(int(c.get("chars") or 0) > 30000 for c in chapters)
    shell_chapters = shell if (shell and has_huge) else []

    conservation = _conservation(page_blocks, chapters, skip_pages)
    return {"chapters": chapters, "outline_final": outline_final,
            "conservation": conservation, "mode": mode, "skipped_chapters": [],
            "shell_chapters": shell_chapters}


def _conservation(page_blocks: list[dict], chapters: list[dict],
                  skip_pages: set) -> dict:
    """字数守恒（修正口径 C1）。

    分母 = Σ 非错误、非空白、非目录页、非图表占位页的 content 字符数；
    分子 = Σ 各章 md 字符数（切章后、渲染清洗前——清洗损失不在此口径内）。
    """
    excluded = {"toc_pages": 0, "blank": 0, "error": 0, "chart": 0}
    denominator = 0
    for pb in page_blocks:
        content = (pb.get("content") or "").strip()
        if pb.get("is_error"):
            excluded["error"] += 1
            continue
        if not content:
            excluded["blank"] += 1
            continue
        if pb.get("page_num") in skip_pages:
            excluded["toc_pages"] += 1
            continue
        if _is_chart_placeholder(pb):
            excluded["chart"] += 1
            continue
        denominator += len(content)

    # 分子剥掉 ⚠️ 引用块：错误页不进分母，分子侧的 ⚠ 块是渲染层标记不是
    # 内容——不剥会让有错误页的书 ratio 虚高，误触上限门。conserved_chars
    # 由 assemble 在切片上现算（剥标题行前的口径，与 chars 对齐）。
    numerator = sum(ch.get("conserved_chars",
                           _content_chars(ch.get("md", "")))
                    for ch in chapters)
    ratio = (numerator / denominator) if denominator else 0.0
    ok = ratio >= CONSERVATION_RATIO
    # 上限同样要查：切章区间重叠（末章未在附录起点收口）会让同一批页进两章，
    # 分子翻倍——实测针灸治疗学 ratio 1.4424，成品里附录内容原样出现两次，
    # 而旧口径只判 <95%，这种重复书照样判 pass。宁可按 1.0 判：章标题行
    # 与前置合并会让 ratio 天然略高于 1，留到 1.10 以上才判异常。
    over = ratio > CONSERVATION_RATIO_MAX
    return {"denominator": denominator, "numerator": numerator,
            "ratio": round(ratio, 4), "ok": ok and not over,
            "over": over, "excluded": excluded}


def delivery_verdict(report: dict) -> str:
    """硬交付线：三绿 = pass（成品），任一不达标 = review（需人工复核）。

    三绿：① 守恒 ≥95%；② structure_mode 有依据（llm / no_chapters /
    glm_headings；single_chapter 是 LLM 全败兜底 → review）；③ 识别完整
    （无 pending/error 页——正文里以「⚠️ 识别失败」呈现的页不算成品）。
    缺 recognition 键按 0 处理（不落库的裸报告不误伤）。

    2026-12-10：EPUB 生成下线，epubcheck 从交付门移除（原四绿 → 三绿）。
    就绪度指标（目录死链/超长行/空节）只进 `content_quality.readiness`
    与 `review_reasons`，**不进 overall**：存量书不因口径变化被自动改判。
    """
    structure_ok = (
        report.get("structure_mode") in ("llm", "no_chapters", "glm_headings")
        # 大书判空（no_chapters_large）结构可疑：整本塌成一章且用户无感，
        # 不能算绿——进 review 让人看一眼目录（小册子判空不受影响）。
        and report.get("degradation") != "no_chapters_large"
    )
    conserv_ok = bool((report.get("conservation") or {}).get("ok"))
    rec = report.get("recognition") or {}
    recognition_ok = not (rec.get("pending_pages") or rec.get("error_pages"))
    quality = report.setdefault("quality", {})
    quality["gates"] = {"conservation": conserv_ok,
                        "structure": structure_ok, "recognition": recognition_ok}
    overall = "pass" if (structure_ok and conserv_ok and recognition_ok) else "review"
    quality["overall"] = overall
    return overall
