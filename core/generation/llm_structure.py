"""
T2 结构恢复 + 确定性质检门 + 自动重试回路（本版核心）

设计约束（.zcode/plans/v2-refactor-final.md T2 / 执行增补 1）：
- LLM 结构输出不轻信：过确定性质检门（代码裁决）才用
- 不过门带反馈自动重试最多 2 次；重试用尽 → 返回失败由 pipeline 降级
- 匹配器 match_title_in_pages 校验与切章共用；搜索页池排除目录页——
  章名必然出现在目录页，不排除会把所有章锚到目录页
- 错误一律带 error_type 不抛（项目硬约定）
"""

from __future__ import annotations

import logging
import re

from core.generation.evidence import (
    build_evidence_prompt, expand_toc_page_range, normalize_page_numbers,
)
from core.text_utils import _normalize_title

logger = logging.getLogger(__name__)

# 正文在 prompts/structure_system.md（版本头 + 全文），**代码里不留第二份副本**
# ——两份必然漂移。加载失败置空串：recover_structure 返回 missing_prompt，
# pipeline 走现有降级出书（标题切章 / 整本一章 + 标需复核），不假装成功。
try:
    from core.prompts import get as _get_prompt

    SYSTEM_PROMPT = _get_prompt("structure_system")
except Exception as _exc:  # noqa: BLE001
    logger.error("结构恢复提示词加载失败（将降级出书）: %s", _exc)
    SYSTEM_PROMPT = ""

_MD_HEADING_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*$")
_MIN_HIT_RATE = 0.6
_MAX_CHAPTERS = 120
_MAX_ENTRIES = 300
# 锚点分散度：LLM 把整本大纲锚到同一页（丛书总目/目录页误判）时，切章会塌缩成
# 几个空壳章 + 一两个巨型章（2026-12-08《胡塞尔著作集 第4卷》实测：8 章全锚第 1 页，
# 全书 17.5 万字堆进 2 章）。少于 5 章的书不判——短文/组诗的多章同页可能合法。
_MIN_ANCHOR_SAMPLE = 5
_MIN_ANCHOR_SPREAD = 0.5


def anchor_spread_ok(outline) -> tuple[bool, str]:
    """章级锚点是否足够分散。返回 (ok, 反馈)。纯函数：质检门与缓存复核共用。"""
    anchors = [e.get("anchor_page") for e in (outline or [])
               if isinstance(e, dict) and e.get("level") in (1, 2)
               and isinstance(e.get("anchor_page"), int)]
    if len(anchors) < _MIN_ANCHOR_SAMPLE:
        return True, ""
    distinct = len(set(anchors))
    if distinct == 1:
        return False, (f"大纲 {len(anchors)} 章全部锚定在第 {anchors[0]} 页，"
                       "疑似把丛书总目/目录页误当正文")
    ratio = distinct / float(len(anchors))
    if ratio < _MIN_ANCHOR_SPREAD:
        return False, (f"大纲锚点过度集中（{distinct} 个不同页 / {len(anchors)} 章），"
                       "疑似把丛书总目/目录页误当正文")
    return True, ""
# 兜底：产出 Markdown 标题的云端引擎（db 里的 engine 字符串，不是卡片 id）
# 哪些引擎的页文本带可用的 Markdown 标题（GLM 标题切章降级级）。
# 2026-12-04：原先只有 glm/vlm，GLM 退役后这一级对主力引擎全失效——
# MinerU 页本来就是带 `#` 的 Markdown、Xiaomi 也输出标题，漏掉它们会让
# LLM 结构恢复一失败就直接掉到「整本一章」。rapid/pdf_text 是纯文本，不纳入。
_HEADING_ENGINES = ("glm", "vlm", "mineru", "xiaomi")


def _norm_hit(ln: str, norm: str) -> bool:
    """单行归一化后与目标标题是否命中：完全相等，或一侧含另一侧且短者 ≥4 字。"""
    if not ln:
        return False
    if ln == norm:
        return True
    shorter = norm if len(norm) <= len(ln) else ln
    if len(shorter) < 4:
        return False
    return norm in ln or ln in norm


def locate_title_in_pages(title: str, pages: list[dict], *, skip_pages=None,
                          two_line: bool = True) -> tuple[int, int] | None:
    """在页池里定位标题，返回 (page_idx, line_idx) 或 None。

    - 校验（match_title_in_pages）与切章共用本定位器，保证「校验命中 = 切章命中」
    - two_line：支持「第一章」+「绪论」拆两行的标题拼接再匹配（计划 T5）
    - skip_pages：目录页页码集合，锚点与校验都必须排除（执行增补 1）
    - 懒缓存 pb["_norm_lines"]：一行内容的归一化 ~8 个正则/次，而质检门对
      每条 outline、切章对每个锚点各扫整本一遍——同一批页块对象共用一份
    """
    norm = _normalize_title(title)
    if not norm:
        return None
    skip = normalize_page_numbers(skip_pages)
    for pi, pb in enumerate(pages):
        if pb.get("page_num") in skip:
            continue
        norms = pb.get("_norm_lines")
        if norms is None:
            norms = [_normalize_title(l.strip())
                     for l in (pb.get("content") or "").splitlines()]
            pb["_norm_lines"] = norms
        for li, ln in enumerate(norms):
            if _norm_hit(ln, norm):
                return (pi, li)
            if two_line and li + 1 < len(norms) and ln:
                # 拆两行的标题：仅当首行本身是标题的短前缀（如「第一章」）
                # 才与下一行拼接——否则任意上文行拼上标题行都会误命中
                # （K3 温病守恒回归：正文末句+章标题被拼成假锚点）
                if 2 <= len(ln) <= 12 and norm.startswith(ln):
                    joined = ln + norms[li + 1]
                    if _norm_hit(joined, norm):
                        return (pi, li)
    return None


def match_title_in_pages(title: str, pages: list[dict], *, skip_pages=None) -> int | None:
    """在页池里找标题的首个命中页（校验与切章共用同一命中逻辑）。"""
    loc = locate_title_in_pages(title, pages, skip_pages=skip_pages, two_line=True)
    if loc is None:
        return None
    return pages[loc[0]].get("page_num")


def quality_gate(outline, evidence: dict, pages: list[dict]) -> dict:
    """确定性质检门（代码裁决，不信任 LLM）。

    返回 {"ok", "feedback", "mode", "outline", "dropped"}：
    - mode: "no_chapters"（合法空大纲）| "llm"（大纲过门）| None（不合格）
    - outline: 过门后的清洗版（含 anchor_page），不合格时为空列表
    - dropped: 被丢弃的标题列表（报告用）
    """
    dropped: list[str] = []

    if not isinstance(outline, list) or not outline:
        # no_chapters 合法性核查（堵原计划漏洞）：有目录证据却判无章节 = 矛盾
        meta = evidence.get("meta", {}) if isinstance(evidence, dict) else {}
        if meta.get("has_toc_evidence") or meta.get("struct_word_count", 0) >= 3:
            return {"ok": False,
                    "feedback": "材料中含目录页或结构词（第X章/节/篇/卷≥3处）但判定无章节，请重新分析",
                    "mode": None, "outline": [], "dropped": []}
        return {"ok": True, "feedback": None, "mode": "no_chapters", "outline": [], "dropped": []}

    # 层级合法性：只收 1|2|3，越界（LLM 乱标 4/5）直接丢弃，不猜测
    clean: list[dict] = []
    for e in outline:
        title = (e.get("title") or "").strip() if isinstance(e, dict) else ""
        if not title:
            dropped.append("")
            continue
        lv = e.get("level")
        if isinstance(lv, str) and lv.strip().isdigit():
            lv = int(lv.strip())
        if not isinstance(lv, int) or lv not in (1, 2, 3):
            lv = 2 if lv is None else lv  # None 按提示词「不确定用 2」
        if lv not in (1, 2, 3):
            dropped.append(title)
            continue
        clean.append({"title": title, "level": lv, "page_hint": e.get("page_hint")})
    if not clean:
        return {"ok": False, "feedback": "outline 全部条目层级非法或被清空",
                "mode": None, "outline": [], "dropped": dropped}

    # Sanity：章数(level≤2) ∈ [1,120]，总条目 ≤300
    chapters = [e for e in clean if e["level"] in (1, 2)]
    if not chapters:
        return {"ok": False, "feedback": "outline 没有任何 level≤2 的章级条目",
                "mode": None, "outline": [], "dropped": dropped}
    if len(clean) > _MAX_ENTRIES:
        return {"ok": False, "feedback": f"outline 总条目 {len(clean)} 超过上限 {_MAX_ENTRIES}",
                "mode": None, "outline": [], "dropped": dropped}
    if len(chapters) > _MAX_CHAPTERS:
        return {"ok": False, "feedback": f"章数 {len(chapters)} 超过上限 {_MAX_CHAPTERS}",
                "mode": None, "outline": [], "dropped": dropped}

    # 命中率：每条 title 须在正文页（排除目录页）实际命中
    skip = normalize_page_numbers(evidence.get("toc_pages")) if isinstance(evidence, dict) else set()
    kept: list[dict] = []
    for e in clean:
        anchor = match_title_in_pages(e["title"], pages, skip_pages=skip)
        if anchor is None:
            dropped.append(e["title"])
        else:
            kept.append({**e, "anchor_page": anchor})
    if not kept:
        return {"ok": False, "feedback": "outline 所有条目都未在正文命中",
                "mode": None, "outline": [], "dropped": dropped}
    hit_rate = len(kept) / len(clean)
    if hit_rate < _MIN_HIT_RATE:
        return {"ok": False,
                "feedback": (f"outline 命中率 {hit_rate:.0%} < {_MIN_HIT_RATE:.0%}，"
                             f"以下标题在正文找不到：{'、'.join(d for d in dropped if d)[:200]}"),
                "mode": None, "outline": [], "dropped": dropped}

    # 锚点分散度：命中率全绿但全锚同一页，同样是坏大纲（丛书总目/目录页误判）
    spread_ok, spread_msg = anchor_spread_ok(kept)
    if not spread_ok:
        return {"ok": False,
                "feedback": spread_msg + "；请只保留本书实际章节，不要把丛书总目或目录页当章",
                "mode": None, "outline": [], "dropped": dropped}

    # 单调性：章(level≤2) 的 page_hint 须单调不减，违者丢弃
    prev = -1
    kept2: list[dict] = []
    for e in kept:
        ph = e["page_hint"]
        if e["level"] in (1, 2) and isinstance(ph, int) and ph < prev:
            dropped.append(e["title"])
            continue
        if isinstance(ph, int):
            prev = ph
        kept2.append(e)
    kept = kept2
    if not kept:
        return {"ok": False, "feedback": "outline 全部条目被单调性过滤",
                "mode": None, "outline": [], "dropped": dropped}

    # 按实际锚点页排序（LLM 顺序基本就是页序，防御性重排）
    kept.sort(key=lambda e: e["anchor_page"])
    return {"ok": True, "feedback": None, "mode": "llm", "outline": kept, "dropped": dropped}


def _call_entry(usage: dict, *, returned: int, matched: int, dropped: list[str],
                retry_feedback: bool) -> dict:
    """把 providers 的 usage 记录映射为报告 llm_calls 条目（T6 schema）。"""
    return {
        "layer": usage.get("layer"),
        "model": usage.get("model"),
        "attempt": usage.get("attempt"),
        "ok": bool(usage.get("ok")),
        "returned": returned,
        "matched": matched,
        "dropped": list(dropped),
        "retry_feedback": retry_feedback,
        "error_type": usage.get("error_type"),
    }


def _notify(on_event, payload: dict) -> None:
    """旁路进度事件：回调失败不能影响结构恢复。"""
    if on_event is None:
        return
    try:
        on_event(payload)
    except Exception:
        pass


def recover_structure(book_title: str, evidence: dict, pages: list[dict],
                      cascade, *, max_retries: int = 2, on_event=None) -> dict:
    """跑 ④ 阶段：cascade 重出 + 质检门带反馈重试回路。

    返回：
    - ok=True: outline/mode/toc_pages/front_matter_end_hint/back_matter_start_hint/
      llm_calls/book_title（LLM 给的规范书名，零额外调用的副产物；校验在
      core/generation/title.py，此处只透传）
    - ok=False: error=error_type 或 "quality_gate_exhausted"（pipeline 决定降级）
    - gate_forced=True：质检门误杀放行（LLM 坚持无章节但证据矛盾，按 no_chapters 放行不阻断）
    """
    system = SYSTEM_PROMPT
    if not system:
        # 提示词资产缺失：明确失败，让 pipeline 走降级出书（不空跑 LLM 白烧额度）
        return {"ok": False, "outline": [], "mode": None, "toc_pages": [],
                "front_matter_end_hint": None, "back_matter_start_hint": None,
                "llm_calls": [], "error": "missing_prompt",
                "book_title": None, "gate_forced": False}
    user = build_evidence_prompt(book_title, evidence)
    feedback: str | None = None
    llm_calls: list[dict] = []
    all_empty = True  # 每次重试都判无章节 → 最后放行（质检门误杀防护）

    for attempt in range(max_retries + 1):
        # retry_feedback 首轮就带 JSON 提示：LLM 输出非法 JSON 时 providers
        # 会在同一调用里立即重问一次（比等质检门重试更快拿到可解析输出）
        # prefer_layer 随轮次递增：上一轮的起始层没过质检门，本轮换下一层
        # 先上——弱模型反复产出不合格 outline 时强层才有出场机会
        result = cascade.chat_json(
            system, user,
            retry_feedback=feedback or "上一次输出不是合法 JSON。请检查是否被截断，"
                                        "只输出严格、完整、闭合的 JSON 本身",
            prefer_layer=attempt)
        usage = cascade.take_usage()
        if "error_type" in result:
            # 层失败：不重试质检（网络/配置问题，重试无意义），交 pipeline 降级
            for u in usage:
                llm_calls.append(_call_entry(u, returned=0, matched=0, dropped=[],
                                             retry_feedback=bool(feedback)))
            return {"ok": False, "outline": [], "mode": None, "toc_pages": [],
                    "front_matter_end_hint": None, "back_matter_start_hint": None,
                    "llm_calls": llm_calls, "error": result.get("error_type"),
                    "book_title": None, "gate_forced": False}

        outline = result.get("outline")
        if not isinstance(outline, list):
            outline = []
        toc_pages = result.get("toc_pages") if isinstance(result.get("toc_pages"), list) else []
        # 质检门的跳过页池 = 宽松判定 ∪ LLM 判定的 toc_pages，再做连续块补齐——
        # 目录续页（无点引线的「章名 页码」行）常只有 LLM 认得出，
        # 不并入的话章名会命中在目录页上、命中率和锚点全错
        ev_for_gate = dict(evidence)
        ev_for_gate["toc_pages"] = expand_toc_page_range(sorted(
            normalize_page_numbers(evidence.get("toc_pages"))
            | normalize_page_numbers(toc_pages)))
        gate = quality_gate(outline, ev_for_gate, pages)
        for u in usage:
            llm_calls.append(_call_entry(
                u, returned=len(outline), matched=len(gate["outline"]),
                dropped=gate["dropped"], retry_feedback=bool(feedback)))
        # 质检门裁决实时上报：前端要看到「为什么重试/为什么降级」
        _notify(on_event, {
            "event": "llm_gate", "ok": bool(gate["ok"]),
            "round": attempt + 1, "max_rounds": max_retries + 1,
            "mode": gate.get("mode"), "returned": len(outline),
            "matched": len(gate["outline"]),
            "feedback": (gate.get("feedback") or "")[:200],
        })

        if gate["ok"]:
            return {"ok": True, "outline": gate["outline"], "mode": gate["mode"],
                    "toc_pages": toc_pages,
                    "front_matter_end_hint": result.get("front_matter_end_hint"),
                    "back_matter_start_hint": result.get("back_matter_start_hint"),
                    "llm_calls": llm_calls, "error": None,
                    "book_title": result.get("book_title"), "gate_forced": False}

        if outline:
            all_empty = False
        feedback = gate["feedback"]
        # 带反馈重出：把质检意见拼进下一次 user 消息
        # （providers 的 retry_feedback 只在 JSON 解析失败时生效，质检重试靠这里）
        if feedback:
            user = (f"{user}\n\n你上一次的输出未通过确定性校验。"
                    f"反馈：{feedback}\n请修正后重新输出，只输出严格的 JSON 本身。")

    # 重试用尽
    if all_empty:
        # 质检门误杀防护（计划 §10）：LLM 坚持无章节，放行不阻断，标 gate_forced
        return {"ok": True, "outline": [], "mode": "no_chapters", "toc_pages": [],
                "front_matter_end_hint": None, "back_matter_start_hint": None,
                "llm_calls": llm_calls, "error": None,
                "book_title": result.get("book_title"), "gate_forced": True}
    return {"ok": False, "outline": [], "mode": None, "toc_pages": [],
            "front_matter_end_hint": None, "back_matter_start_hint": None,
            "llm_calls": llm_calls, "error": "quality_gate_exhausted",
            "book_title": result.get("book_title"), "gate_forced": False}


def extract_glm_headings(pages: list[dict]) -> list[dict]:
    """从 GLM 引擎页抽取 level≤2 原始标题，作 glm_headings 降级兜底。

    pages: page_blocks（含 engine 字段，db 里 GLM 引擎字符串是 "glm"）。
    """
    out: list[dict] = []
    for pb in pages:
        if pb.get("is_error") or pb.get("engine") not in _HEADING_ENGINES:
            continue
        content = pb.get("content") or ""
        for line in content.splitlines():
            m = _MD_HEADING_RE.match(line.strip())
            if not m:
                continue
            title = m.group(2).strip()
            if title and not title.startswith("!"):
                out.append({"title": title, "level": len(m.group(1)),
                            "page_num": pb.get("page_num")})
    return out
