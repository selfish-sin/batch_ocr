"""
T6 生成管线唯一入口
负责：db 页记录 → 六阶段（collect → polish → evidence → llm_structure → assemble → render）
      → {md, epub, report}。任何阶段失败都自动兜底 + 报告标 review，绝不中断出书。

progress_cb 协议（供 GUI/CLI 消费）：
- {"type": "stage", "stage": "...", ...}  六阶段进度（对应 [STATUS]）
- {"type": "event", "event": "llm_degraded"|"recognition_incomplete"|"book_done", ...}
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from core.epub_generator import EpubOptions
from core.generation.assemble import assemble_blocks, delivery_verdict
from core.generation.evidence import collect_evidence
from core.generation.llm_structure import (
    anchor_spread_ok, extract_glm_headings, recover_structure,
)
from core.generation.metadata import PAGES_FOR_METADATA, extract_metadata
from core.generation.polish import (
    compute_cache_key,
    load_outline_cache,
    outline_cache_usable,
    polish_page_blocks,
    save_outline_cache,
)
from core.generation.providers import (
    BUDGET_ERROR_TYPE, LLMCascade, load_struct_layers, struct_signature,
)
from core.generation.render import pack_epub, render_markdown, render_txt
from core.output_manager import _collect_page_blocks

logger = logging.getLogger(__name__)

# 大书阈值：页数达到这个量级还判「无章节」，大概率是 OCR 丢了章头而不是真没章节。
# 小册子/单篇/讲义（<30 页）判空仍按合法 no_chapters 处理，不打扰用户。
_LARGE_BOOK_PAGES = 30


class GenerateOptions:
    """管线选项（向后兼容：缺省全用 v2 默认）。

    - structure: "llm"（默认，走 ④）| "none"（跳过结构恢复，直接降级切章）
    - epub: 是否生成 EPUB（缺 markdown 库时上层禁用，md 不受影响）
    """

    def __init__(self, file_path: str = "", cache_dir: str = "",
                 structure: str | None = None, epub: bool = True,
                 epub_options: "EpubOptions | None" = None,
                 cover_path: str | None = None,
                 save_report_path: str | None = None,
                 generation_budget_sec: float = 300.0,
                 layer_cooldown_sec: float = 1800.0):
        self.file_path = file_path
        self.cache_dir = cache_dir or "output/structure_cache"
        # structure 默认值单点内联（原在 EpubOptions.structure，2026-12-10 S2 迁移：
        # 该字段与 EPUB 无关，删 EPUB 时不能连带丢失默认值）
        self.structure = structure or "llm"
        self.epub = bool(epub)
        self.epub_options = epub_options or EpubOptions()
        self.cover_path = cover_path
        self.save_report_path = save_report_path
        # 整本生成预算（秒）：<=0 关闭。只约束 ④ 结构 LLM 的新增请求。
        self.generation_budget_sec = max(0.0, float(generation_budget_sec or 0.0))
        self.layer_cooldown_sec = max(0.0, float(layer_cooldown_sec or 0.0))


def _resolve_cover(title: str, author: str, options: GenerateOptions,
                   output_dir: str, images_dir: str | None,
                   chapters: int, words_wan: int | None = None) -> tuple[str | None, str]:
    """定封面：显式传入 > 源文件同名图 > 按书名自动生成 > 无。

    title/author 用**归一后的书内书名**（见 title.resolve_book_title），不用原始文件名。
    自动生成的封面与图片资产同库（<output>/assets/covers/），内容寻址命名，
    重复输出同一本书直接复用；生成失败只是没封面，不影响出书。
    chapters/words_wan 只进封面底行「约 N 万字 · 全 M 章」与缓存摘要。
    返回 (封面路径|None, 来源说明) 供 report 记账。
    """
    if options.cover_path:
        return options.cover_path, "explicit"
    if options.file_path:
        from core.generation.cover import find_sibling_cover
        found = find_sibling_cover(options.file_path)
        if found:
            return found, "source_file"
    if not options.epub_options.auto_cover:
        return None, "none"
    from core.generation.cover import generate_cover
    cache_dir = (Path(images_dir).parent / "covers" if images_dir
                 else Path(output_dir) / "assets" / "covers")
    path = generate_cover(title, cache_dir, author=author,
                          chapters=chapters, words_wan=words_wan)
    return (path, "generated") if path else (None, "none")


def _emit(progress_cb, payload: dict) -> None:
    if progress_cb is not None:
        try:
            progress_cb(payload)
        except Exception:
            pass  # 进度回调失败不能影响出书


def _normalize_pages(pages: list) -> list:
    """输入归一化：db 页记录原样；已是 page_blocks（含 content 无 ocr_status 键）
    的转伪 db 行，让 _collect_page_blocks 统一处理（含跨页合并）。

    save_epub_output 的调用方（GUI 重输出 / 通用入口）两种输入都要支持。
    """
    if not pages:
        return pages
    first = pages[0] if isinstance(pages[0], dict) else None
    if first is None or "content" not in first or "ocr_status" in first:
        return pages
    out: list[dict] = []
    for p in pages:
        if not isinstance(p, dict):
            continue
        is_err = bool(p.get("is_error"))
        out.append({
            "page_num": p.get("page_num", 0),
            "ocr_status": "error" if is_err else "done",
            "ocr_md_text": (p.get("content") or "") if not is_err else "",
            "ocr_text": "",
            "ocr_engine": p.get("engine"),
            "ocr_words_json": p.get("words_json"),
            "error_msg": (p.get("content") or "OCR 未生成结果") if is_err else None,
        })
    return out


def generate(output_dir: str, filename: str, pages: list,
             options: "GenerateOptions | None" = None,
             progress_cb=None, images_dir: str | None = None) -> dict:
    """唯一入口。pages: db 页面记录（含 ocr_status/ocr_md_text/...）。

    images_dir：图片资产目录（output/assets/images）。渲染常发生在临时 staging 目录里，
    资产目录不在 staging 下，必须显式传进来，否则 EPUB 图片全被判死链删掉。

    返回 {"md": str|None, "txt": str|None, "epub": str|None, "report": dict}。
    """
    t_all = time.time()
    options = options or GenerateOptions()
    # 整本预算从 generate 入口开始计时，而不是从结构阶段开始：
    # 前面页面规整/证据收集耗时也要计入，避免慢书靠前置阶段绕过预算。
    gen_started_mono = time.monotonic()
    budget_sec = max(0.0, float(getattr(options, "generation_budget_sec", 300.0) or 0.0))
    deadline = gen_started_mono + budget_sec if budget_sec > 0 else None
    stages: dict = {}
    report: dict = {
        "file": options.file_path or filename,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pipeline": "v2",
        "structure_mode": None,
        "cache_hit": False,
        "quality": {},
        "llm_calls": [],
        "structure_source": None,   # cache / llm / none —— 本次结构恢复的来源
        "active_models": [],        # 脱敏的生效层「名称(模型)」列表
        "outline_final": [],
        "degradation": None,
        "chapters": [],
        "recognition": {"pending_pages": 0, "error_pages": 0},
        "epubcheck": {"pass": True, "message": ""},
        "cover": {"mode": "none", "path": None},
    }

    # ── ① collect ──
    t0 = time.time()
    pages = _normalize_pages(list(pages))
    blocks = _collect_page_blocks(pages)
    rec = {"pending_pages": 0, "error_pages": 0}
    for p in pages:
        status = p.get("ocr_status")
        if status == "pending":
            rec["pending_pages"] += 1
        elif status == "error":
            rec["error_pages"] += 1
    report["recognition"] = rec
    stages["collect"] = {"ms": int((time.time() - t0) * 1000), "pages": len(blocks)}
    _emit(progress_cb, {"type": "stage", "stage": "collect", "pages": len(blocks),
                        "pending": rec["pending_pages"], "error": rec["error_pages"]})
    if rec["pending_pages"] or rec["error_pages"]:
        _emit(progress_cb, {"type": "event", "event": "recognition_incomplete",
                            "file": report["file"], **rec})

    # ── ② page_polish + 缓存 key ──
    t0 = time.time()
    blocks = polish_page_blocks(blocks)
    # 结构层配置在缓存 key 之前读一次：换模型/端点后旧 outline 不再命中。
    # 实例在 ④ 复用，避免同一轮两次读文件拿到不同配置。
    struct_layers = load_struct_layers()
    cache_key = compute_cache_key(
        options.file_path or filename, blocks, struct_signature(struct_layers))
    # 脱敏展示：只取 name/model，绝不进 api_key（日志规范）
    # getattr 容错测试替身/旧配置对象（可能没有 display_name 属性）
    report["active_models"] = [
        f"{getattr(l, 'display_name', '') or getattr(l, 'model', '') or 'L'}"
        f"({getattr(l, 'model', '')})"
        for l in struct_layers
    ]
    stages["polish"] = {"ms": int((time.time() - t0) * 1000), "pages": len(blocks)}
    _emit(progress_cb, {"type": "stage", "stage": "polish", "pages": len(blocks)})

    # ── ③ evidence ──
    t0 = time.time()
    evidence = collect_evidence(blocks)
    stages["evidence"] = {"ms": int((time.time() - t0) * 1000),
                          "candidate_lines": evidence["meta"]["candidate_lines"],
                          "toc_pages": evidence["toc_pages"]}
    _emit(progress_cb, {"type": "stage", "stage": "evidence",
                        "candidate_lines": evidence["meta"]["candidate_lines"],
                        "toc_pages": evidence["toc_pages"]})

    # ── ④ llm_structure（含缓存）──
    t0 = time.time()
    # 阶段一开始就报一次：LLM 结构恢复可能卡几十秒到几分钟，前端心跳需要知道
    # 当前在「结构分析」，而不是停留在上一个阶段（2026-12-05 用户反馈）。
    _emit(progress_cb, {"type": "stage", "stage": "llm", "phase": "start",
                        "pages": len(blocks)})
    # 书名先用规则清洗版：喂给 LLM 的提示就不带下载站/格式噪音，
    # LLM 顺带产出的规范书名在 ④ 之后合并（零额外调用，见 title.resolve_book_title）
    from core.generation.title import resolve_book_title
    title_info = resolve_book_title(filename)
    book_title = title_info["title"]
    ran_llm = False          # 本轮是否真的调过 LLM（决定要不要写缓存）
    structure = {
        "outline": [], "mode": None, "toc_pages": [],
        "loose_toc_pages": list(evidence["toc_pages"]),
        "front_matter_end_hint": None, "back_matter_start_hint": None,
        "cache_hit": False, "llm_calls": [], "gate_forced": False,
        "llm_book_title": None,
    }
    if options.structure == "none":
        # 显式跳过 ④：直接走降级切章
        report["structure_source"] = "none"
    else:
        cached = load_outline_cache(options.cache_dir, cache_key)
        if not outline_cache_usable(cached):
            # 过期/不可信的降级条目当 miss：给恢复后的 LLM 重试机会
            cached = None
        if cached:
            # 旧版质检门没有锚点分散度判据，坏大纲（全锚同一页）会一直命中缓存；
            # 这里用同一判据复核，坏缓存当 miss，只让这些书重跑 LLM——
            # 不升 OUTLINE_RULES_VERSION（那会让 695 个缓存全废、全库重跑）。
            _spread_ok, _spread_msg = anchor_spread_ok(cached.get("outline") or [])
            if not _spread_ok:
                logger.warning("淘汰坏 outline 缓存（%s）：%s", filename, _spread_msg)
                cached = None
        if cached:
            structure.update({
                "outline": cached.get("outline") or [],
                "mode": cached.get("structure_mode"),
                "toc_pages": cached.get("toc_pages") or [],
                "front_matter_end_hint": cached.get("front_matter_end_hint"),
                "back_matter_start_hint": cached.get("back_matter_start_hint"),
                "gate_forced": bool(cached.get("gate_forced")),
                "llm_book_title": cached.get("llm_book_title"),
                "_restored_degradation": cached.get("degradation"),
                "cache_hit": True,
            })
            # llm_calls 只记「本次运行」的调用——缓存命中 = 本次零调用（C2 口径）
            report["cache_hit"] = True
            report["structure_source"] = "cache"
        else:
            # 只有真要走 LLM（非缓存、非 structure=none、且配了层）才计时上报预算
            if deadline is not None and struct_layers:
                report["generation_budget"] = {
                    "limit_sec": budget_sec,
                    "elapsed_sec": round(time.monotonic() - gen_started_mono, 1),
                    "exhausted": False,
                }
                _emit(progress_cb, {"type": "event", "event": "llm_budget",
                                    "phase": "start", "budget_sec": budget_sec})
            cascade = LLMCascade(
                struct_layers,
                # 层决策（开始/超时/失败/切换）走 [EVENT] 进前端日志
                on_event=lambda ev: _emit(progress_cb, {"type": "event", **ev}),
                deadline=deadline,
                cooldown_sec=getattr(options, "layer_cooldown_sec", 1800.0),
                budget_limit_sec=budget_sec,
                budget_started=gen_started_mono,
            )
            if not cascade.layers:
                # 未配置结构层：降级，不假装成品
                structure["llm_calls"] = []
                report["structure_source"] = "none"
            else:
                ran_llm = True
                report["structure_source"] = "llm"
                rec_struct = recover_structure(
                    book_title, evidence, blocks, cascade,
                    on_event=lambda ev: _emit(progress_cb, {"type": "event", **ev}))
                structure.update({
                    "llm_calls": rec_struct.get("llm_calls") or [],
                    "gate_forced": bool(rec_struct.get("gate_forced")),
                    # LLM 顺带产出的规范书名（成功/降级都留着，校验在 title 模块）
                    "llm_book_title": rec_struct.get("book_title"),
                })
                if rec_struct.get("ok"):
                    structure.update({
                        "outline": rec_struct.get("outline") or [],
                        "mode": rec_struct.get("mode"),
                        "toc_pages": rec_struct.get("toc_pages") or [],
                        "front_matter_end_hint": rec_struct.get("front_matter_end_hint"),
                        "back_matter_start_hint": rec_struct.get("back_matter_start_hint"),
                    })
                else:
                    # 层失败/质检用尽 → 降级（GLM 标题或整本一章），
                    # 具体模式在下方结构模式判定处定，随后与成功路径一起写缓存
                    _emit(progress_cb, {"type": "event", "event": "llm_degraded",
                                        "file": report["file"],
                                        "error_type": rec_struct.get("error"),
                                        "mode": "glm_headings|single_chapter"})
    # 生效层口径：只列「本轮真正调用过」的层。配置里的后备链全部列出来会让人
    # 误以为每层都跑了（2026-11-29 用户实测「一下全列出来」）；缓存命中/未配置
    # 则为空，由界面显示「未调用」。
    seen_layers: set[str] = set()
    actual_layers: list[str] = []
    for call in structure.get("llm_calls") or []:
        name = (call.get("layer") or "").strip()
        model = (call.get("model") or "").strip()
        label = f"{name}({model})" if model else name
        if not label:
            continue
        if call.get("ok") is False:
            label += "·失败"
        if label not in seen_layers:
            seen_layers.add(label)
            actual_layers.append(label)
    report["active_models"] = actual_layers
    if "generation_budget" in report:
        report["generation_budget"]["elapsed_sec"] = round(
            time.monotonic() - gen_started_mono, 1)
        report["generation_budget"]["exhausted"] = any(
            call.get("error_type") == BUDGET_ERROR_TYPE
            for call in structure.get("llm_calls") or [])
    stages["llm"] = {"ms": int((time.time() - t0) * 1000),
                     "cache_hit": structure["cache_hit"],
                     "calls": len(structure["llm_calls"])}
    _emit(progress_cb, {"type": "stage", "stage": "llm",
                        "cache_hit": structure["cache_hit"],
                        "calls": len(structure["llm_calls"]),
                        "structure_source": report["structure_source"],
                        "active_models": report["active_models"]})

    # ── 书名定稿：LLM 书名（④ 副产物，零额外调用）优先，规则清洗版兜底 ──
    title_info = resolve_book_title(filename, structure.get("llm_book_title"))
    book_title = title_info["title"]
    report["book_title"] = title_info
    if title_info["source"] == "llm":
        logger.info("书名归一：%s → %s（LLM）", filename, book_title)

    # ── 版权页元数据（作者/出版社/年份）：只读前 5 页文本，零额外调用 ──
    # 与书名归一互补：书名解决「这本书叫什么」，元数据解决「谁出的、哪一年」。
    # 抽不到就是空串，绝不猜——错作者比空更难被用户发现。
    meta_text = "\n".join(
        b["content"] for b in blocks[:PAGES_FOR_METADATA] if not b.get("is_error"))
    metadata = extract_metadata(meta_text)
    report["metadata"] = metadata

    # 结构模式判定（含降级）与 degradation 记账
    mode = structure.get("mode")
    degradation = None
    if mode is None:
        if extract_glm_headings(blocks):
            mode, degradation = "glm_headings", "glm_headings"
        else:
            mode, degradation = "single_chapter", "single_chapter"
    elif mode == "no_chapters":
        if structure.get("gate_forced"):
            degradation = "gate_forced_no_chapters"
        elif len(blocks) >= _LARGE_BOOK_PAGES:
            # 大书判空极可能是 OCR 丢了章头、目录也没识别出来——LLM 看不到证据
            # 不等于这本书没有章节。记为降级：交付判定转 review，缓存走 6h TTL
            # 重试（旧行为是判 pass + 永久缓存，整本塌成一章且用户无感）。
            degradation = "no_chapters_large"
    # 缓存还原的降级口径（glm_headings/single_chapter）保持原判，不因命中而丢失
    if degradation is None and structure.get("_restored_degradation"):
        degradation = structure["_restored_degradation"]
    report["structure_mode"] = mode
    report["degradation"] = degradation
    report["llm_calls"] = list(structure.get("llm_calls") or [])

    # 本轮真的跑过 LLM 才写缓存（命中/未配层不写）。降级结果也缓存——内容没变
    # 就不必每次重输出都烧 3 轮×N 层调用；degraded 条目受 outline_cache_usable
    # 的 TTL 约束，LLM 服务恢复后自动失效重试
    if ran_llm:
        save_outline_cache(options.cache_dir, cache_key, {
            "book": book_title, "content_hash": cache_key,
            "llm_book_title": structure.get("llm_book_title"),
            "outline": structure["outline"],
            "structure_mode": mode,
            "toc_pages": structure["toc_pages"],
            "front_matter_end_hint": structure["front_matter_end_hint"],
            "back_matter_start_hint": structure["back_matter_start_hint"],
            "gate_forced": bool(structure.get("gate_forced")),
            "degradation": degradation,
            "degraded": bool(degradation),
            "llm_stats": structure["llm_calls"],
            "created_at": report["generated_at"],
            "saved_epoch": time.time(),
        })

    # ── ⑤ assemble ──
    t0 = time.time()
    structure["mode"] = mode
    assembled = assemble_blocks(blocks, structure)
    report["outline_final"] = assembled["outline_final"]
    report["conservation"] = assembled["conservation"]
    report["quality"]["shell_chapters"] = assembled.get("shell_chapters") or []
    report["chapters"] = [{"title": c["title"], "start_page": c["start_page"],
                           "chars": c["chars"]} for c in assembled["chapters"]]
    stages["assemble"] = {"ms": int((time.time() - t0) * 1000),
                          "chapters": len(assembled["chapters"]),
                          "ratio": assembled["conservation"]["ratio"]}
    _emit(progress_cb, {"type": "stage", "stage": "assemble",
                        "chapters": len(assembled["chapters"]),
                        "ratio": assembled["conservation"]["ratio"]})

    # ── ⑥ render ──
    t0 = time.time()
    # 每章 clean_publish_markdown 一次（幂等），MD/EPUB 共用——
    # 计划 T6「唯一出出口」：圈号脚注/点引线/元数据清洗对两种格式同时生效
    from core.text_utils import clean_publish_markdown, resolve_own_image_refs
    for ch in assembled["chapters"]:
        ch["md"] = clean_publish_markdown(ch.get("md") or "")
    md_text = render_markdown(assembled["chapters"], book_title)
    # 图片引用收口：资产目录里没有文件的引用整条删掉，MD 里不留点不开的死链
    # （EPUB 侧 pack_epub 用同一套口径，前缀换成 ../Images/）。
    if images_dir and "![" in md_text:
        md_text, _ = resolve_own_image_refs(md_text, images_dir)
    txt_text = render_txt(assembled["chapters"], book_title)

    # ── 成品内容质量档位（与离线体检共用 core.quality_scan 一份判据）──
    # 只写报告与日志，**不进 delivery_verdict**：存量书不因口径变化被自动改判
    # （spec §4.5-3）。images_dir 必须传，否则所有图片引用都会被算成死链。
    try:
        from core.quality_scan import (quality_tier, readiness_warnings,
                                       scan_markdown, scan_readiness)
        _scan = scan_markdown(md_text, images_dir=images_dir or None)
        _ready = scan_readiness(md_text)
        report["content_quality"] = {
            "tier": quality_tier(_scan),
            "repeated_blocks": _scan["repeated_blocks"],
            "repeated_lines": _scan["repeated_lines"],
            "incomplete_marks": _scan["incomplete_marks"],
            "residues": _scan["residues"],
            "dead_image_refs": _scan["dead_image_refs"],
            # 就绪度：只进报告与 review_reasons，不进 delivery_verdict
            "readiness": _ready,
            "readiness_warnings": readiness_warnings(_ready),
        }
        logger.info("内容质量档位：%s", report["content_quality"]["tier"])
    except Exception as exc:   # 检查自身失败不能连坐出书（spec §4.2-1）
        logger.warning("内容质量检查失败（不影响交付）: %s", exc)
        report["content_quality"] = {"tier": "未能检查", "error": str(exc)}

    epub_path, epubcheck = None, {"pass": True, "message": "未生成 EPUB"}
    cover_path, cover_mode = None, "none"
    if options.epub:
        # 字数口径 = OCR 全文字符数（TXT 纯文本）；不足 5000 字 round 成 0 → 不显
        words_wan = round(len(txt_text) / 10000) or None
        cover_path, cover_mode = _resolve_cover(
            book_title, title_info["author"], options, output_dir, images_dir,
            len(assembled["chapters"]), words_wan)
        # filename 决定输出路径与 book id（归属稳定），book_title 只进元数据
        epub_path, epubcheck = pack_epub(assembled["chapters"], filename,
                                         output_dir, options.epub_options,
                                         cover_path, images_dir=images_dir,
                                         book_title=book_title,
                                         # 版权页作者比书名后缀可靠；两者都没有就留空
                                         creator=title_info["author"] or metadata["author"],
                                         contributor=metadata.get("contributor") or None,
                                         publisher=metadata["publisher"],
                                         date=metadata["year"])
    report["cover"] = {"mode": cover_mode,
                       "path": str(cover_path) if cover_path else None}
    report["epubcheck"] = epubcheck
    stages["render"] = {"ms": int((time.time() - t0) * 1000),
                        "epubcheck": epubcheck["pass"]}
    _emit(progress_cb, {"type": "stage", "stage": "render",
                        "epubcheck": epubcheck["pass"]})

    # ── 硬交付线 ──
    overall = delivery_verdict(report)
    report["stages"] = stages
    report["total_ms"] = int((time.time() - t_all) * 1000)

    # 需复核原因（前端日志标红用）
    reasons: list[str] = []
    if report["structure_mode"] == "single_chapter":
        reasons.append("LLM 结构恢复失败，整本一章兜底")
    if report.get("degradation") == "gate_forced_no_chapters":
        reasons.append("质检门放行：LLM 坚持无章节但与证据矛盾")
    if report.get("degradation") == "no_chapters_large":
        reasons.append(
            f"{len(blocks)} 页的书判为无章节（疑似 OCR 丢了章头，结构可能全平）"
            "，需人工核对目录")
    if not report["conservation"].get("ok"):
        if report["conservation"].get("over"):
            reasons.append(
                f"字数守恒 {report['conservation']['ratio']:.0%} > 110%"
                "（切章区间重叠或内容重复，需人工核对）")
        else:
            reasons.append(f"字数守恒 {report['conservation']['ratio']:.0%} < 95%")
    if not report["epubcheck"].get("pass"):
        reasons.append("epubcheck 未通过")
    if report["recognition"].get("pending_pages") or report["recognition"].get("error_pages"):
        reasons.append("存在识别未完成页（正文中以⚠块标注）")
    # 就绪度提示（目录死链/超长行/空节）：只提示，不参与 delivery_verdict
    reasons.extend((report.get("content_quality") or {}).get("readiness_warnings") or [])
    report["review_reasons"] = reasons

    if options.save_report_path:
        try:
            import json
            from pathlib import Path
            p = Path(options.save_report_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            pass  # 报告落盘失败不阻断

    _emit(progress_cb, {"type": "event", "event": "book_done",
                        "file": report["file"], "overall": overall,
                        "structure_mode": report["structure_mode"],
                        "ratio": report["conservation"]["ratio"],
                        "chapters": len(assembled["chapters"]),
                        "review_reasons": reasons,
                        # 内容质量档位（良好/一般/建议复核）：结算页按批汇总显示，
                        # 不进 delivery_verdict（口径变更不改判存量书）
                        "quality_tier": (report.get("content_quality") or {}).get("tier", ""),
                        "report_path": options.save_report_path})

    return {"md": md_text, "txt": txt_text, "epub": epub_path, "report": report}
