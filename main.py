"""
批量OCR处理系统 v4.0 - 环节式工作流（批量支持）

环节：
  ① 文本识别 — 扫描件走OCR，可复制件直接抽文本
  ② 文献翻译 — 外文→中文（可选）
  ③ 文字校订 — 优化格式/标点/段落，不改字（默认）
  ④ 文档生成 — 可搜索PDF/排版PDF/txt/docx/报告

用法：
  python main.py --input ./pdfs                         # 标准流程
  python main.py --input ./pdfs --translate             # 翻译+校订
  python main.py --input ./pdfs --noclean               # 不校订
  python main.py --input ./pdfs --stages recognize      # 仅文本识别
"""

import os, sys, time, logging, argparse, json as _json, threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from tqdm import tqdm
from core.env_loader import load_env; load_env()
from core.database import Database
from core.scanner import scan_directory, get_file_type
from core.ocr_engine import RapidOCREngine
from core.glm_ocr_adapter import GLMOCREngine
from core.ocr_router import OCREngineRouter
from core.pdf_utils import (get_pdf_page_count, pdf_to_images, image_to_array,
                             analyze_pdf_text_layer, extract_pdf_text_pages)
from core.pdf_embedder import create_searchable_pdf
from core.preprocessor import preprocess_image, is_low_quality_image
from core.glossary import GlossaryManager
from core.ai_processor import DeepSeekProcessor
from core.output_manager import (save_ai_markdown, save_ai_docx,
                                  generate_html_report)
from core.pdf_generator import generate_text_pdf
from core.utils import setup_logging, ensure_dir, Timer
from core.text_utils import fix_ocr_spacing, fix_ocr_punctuation

logger = logging.getLogger(__name__)

# ─── 状态输出 ──────────────────────────────────────────────
def _status(**kw):
    print(f"[STATUS] {_json.dumps(kw, ensure_ascii=False)}", flush=True)

def detect_language_foreign(text: str) -> bool:
    """检测文本是否为外文（非中文为主）。中文占比<40%视为外文。"""
    import re
    if not text.strip():
        return False
    cjk = len(re.findall(r'[一-鿿]', text))
    total = len(text.replace('\n', '').replace(' ', ''))
    if total == 0:
        return False
    return cjk / total < 0.4


# ═══════════════════════════════════════════════════════════
#  环节一：文本识别
# ═══════════════════════════════════════════════════════════
def run_recognize(db, ocr, filepath, output_dir, max_retries=2, force=False):
    """文本识别 — 扫描件走OCR，可复制件直接抽取文本层。返回 (file_id, pages_text, stats_dict)"""
    file_type = get_file_type(filepath)
    filename = Path(filepath).stem
    fr = db.add_file(filepath)
    fid = fr["id"]

    if db.is_stage_done(fid, "recognize") and not force:
        dps = db.get_done_pages(fid)
        pages = [f"--- 第{p['page_num']}页 ---\n{(p.get('ocr_text') or '')}" for p in dps]
        # 缓存命中也要做语言检测：前500字的文本样本
        sample = "\n".join(pages[:3])[:500] if pages else ""
        is_foreign = detect_language_foreign(sample)
        return fid, pages, {"pages": len(dps), "engine": dps[0].get("ocr_engine","") if dps else "cached", "time": "0s",
                            "is_foreign": is_foreign, "language": "foreign" if is_foreign else "chinese"}

    db.update_file_status(fid, "processing")
    db.reset_processed(fid)
    db.add_log(fid, "INFO", f"文本识别: {filepath}")

    all_text, error_pages = [], []
    fb_pages, sfb_pages, nfb_pages, page_errs = [], [], [], []
    total_pages = 0; render_dpi = "N/A"; ocr_times = []; used_engine = "rapid"

    try:
        if file_type == "pdf":
            total_pages = get_pdf_page_count(filepath)
            db.update_file_pages(fid, total_pages)

            # 先分析PDF文本层
            tli = analyze_pdf_text_layer(filepath)

            # 调节DPI：富文本层PDF进一步提升速度
            render_dpi = 150 if total_pages > 300 else (200 if total_pages > 100 else 300)
            if tli["text_ratio"] > 0.3:
                render_dpi = max(144, render_dpi - 56)

            for pn in range(1, total_pages + 1): db.add_page(fid, pn)
            _status(file=filename, pages=f"0/{total_pages}", stage="预检",
                    scan=tli["reason"], text_ratio=tli["text_ratio"], dpi=render_dpi)
            db.add_log(fid, "INFO", f"预检: {tli['reason']}, 文本比例={tli['text_ratio']}")

            if not tli["needs_ocr"] and not force:
                t0 = time.time(); pdf_times = []
                for item in extract_pdf_text_pages(filepath):
                    pn, txt = item["page_num"], item.get("text", "")
                    db.update_page_ocr(fid, pn, "done", text=txt, confidence=1.0, engine="pdf_text", words=[])
                    all_text.append(f"--- 第{pn}页 ---\n{txt}")
                    db.increment_processed(fid)
                    pe = time.time() - t0; pdf_times.append(pe)
                    at = sum(pdf_times) / len(pdf_times) if pdf_times else 0
                    rem = total_pages - pn
                    et = f"{int(rem*at//60)}分{int(rem*at%60)}秒" if rem > 0 else "完成"
                    _status(file=filename, pages=f"{pn}/{total_pages}", stage="文本识别",
                            engine="pdf_text", conf="100%", avg=f"{at:.1f}s", eta=et, dpi=render_dpi)
                db.add_log(fid, "INFO", "文本层抽取完成，跳过OCR")
                used_engine = "pdf_text"
            else:
                pnums = (set(range(1, total_pages + 1)) if force
                         else {p["page_num"] for p in db.get_pending_pages(fid)})
                # 收集待处理页面（含图片）
                ocr_tasks = []
                for pn, img in pdf_to_images(filepath, dpi=render_dpi):
                    if pn not in pnums:
                        pd = db.get_page(fid, pn)
                        if pd and pd.get("ocr_text"):
                            all_text.append(f"--- 第{pn}页 ---\n{pd['ocr_text']}")
                        continue
                    ocr_tasks.append((pn, img))

                ocr_lock = threading.Lock()
                completed_ocr = 0

                def _ocr_worker(pn, img):
                    im = preprocess_image(img) if is_low_quality_image(img) else img
                    for att in range(max_retries + 1):
                        try:
                            res = ocr.ocr_image(im)
                            if res.get("text"):
                                eng = res.get("engine", "rapid")
                                fb = _fb(fid, pn, res, eng, db,
                                         fb_pages, sfb_pages, nfb_pages, page_errs)
                                return {
                                    "page_num": pn, "text": res["text"],
                                    "confidence": res.get("confidence", 0),
                                    "engine": eng, "error_msg": fb,
                                    "ok": True
                                }
                            le = res.get("error") or "empty_ocr_text"
                            if att < max_retries:
                                with ocr_lock: db.increment_page_retry(fid, pn)
                                time.sleep(0.5)
                        except Exception as e:
                            le = str(e)
                            if att < max_retries:
                                with ocr_lock: db.increment_page_retry(fid, pn)
                                time.sleep(1)
                    return {
                        "page_num": pn, "ok": False,
                        "error_msg": le or "ocr_failed"
                    }

                results_by_page = {}
                ocr_workers = min(4, (os.cpu_count() or 4) // 2)
                with ThreadPoolExecutor(max_workers=ocr_workers) as ocr_pool:
                    futs = {ocr_pool.submit(_ocr_worker, pn, img): pn
                            for pn, img in ocr_tasks}
                    for fut in as_completed(futs):
                        r = fut.result()
                        with ocr_lock:
                            completed_ocr += 1
                            pn = r["page_num"]
                            if r.get("ok"):
                                db.update_page_ocr(fid, pn, "done",
                                    text=r["text"], confidence=r.get("confidence"),
                                    engine=r.get("engine"), words=[],
                                    error_msg=r.get("error_msg"))
                                results_by_page[pn] = r
                                used_engine = r["engine"]
                            else:
                                error_pages.append(pn)
                                db.update_page_ocr(fid, pn, "error",
                                    error_msg=r.get("error_msg"))
                                results_by_page[pn] = {"text": "", "ok": False,
                                    "page_num": pn, "error_msg": r.get("error_msg")}
                                page_errs.append({"page": pn, "type": "ocr_failed",
                                    "reason": r.get("error_msg", ""), "fallback": "none"})
                            db.increment_processed(fid)
                            _status(file=filename,
                                    pages=f"{completed_ocr}/{len(ocr_tasks)}",
                                    stage="文本识别",
                                    engine=used_engine,
                                    err=len(error_pages),
                                    dpi=render_dpi)

                # 按页码排序写入 all_text
                for pn in sorted(results_by_page.keys()):
                    r = results_by_page[pn]
                    if r.get("ok"):
                        all_text.append(f"--- 第{pn}页 ---\n{r['text']}")
                    else:
                        all_text.append(f"--- 第{pn}页 [识别失败] ---\n")

        else:
            total_pages = 1; db.update_file_pages(fid, 1); db.add_page(fid, 1)
            im = image_to_array(filepath)
            im = preprocess_image(im) if is_low_quality_image(im) else im
            res = ocr.ocr_image(im); eng = res.get("engine", "rapid"); used_engine = eng
            if res.get("text"):
                fb = _fb(fid, 1, res, eng, db, fb_pages, sfb_pages, nfb_pages, page_errs)
                db.update_page_ocr(fid, 1, "done", text=res["text"],
                                   confidence=res.get("confidence"), engine=eng,
                                   words=res.get("words",[]), error_msg=fb)
                all_text.append(res["text"])
            else:
                err = res.get("error") or "empty_ocr_text"
                error_pages.append(1)
                page_errs.append({"page":1,"type":"ocr_failed","reason":err,"fallback":"none"})
                db.update_page_ocr(fid, 1, "error", error_msg=err)
            db.increment_processed(fid)
            _status(file=filename, pages="1/1", stage="文本识别", engine=eng,
                    conf=f"{res.get('confidence',0)*100:.0f}%", dpi=render_dpi)

        db.update_file_status(fid, "done")
        db.mark_stage(fid, "recognize", "done")

    except Exception as e:
        logger.error(f"文本识别异常: {e}", exc_info=True)
        db.update_file_status(fid, "error", error_msg=f"run_recognize: {e}")
        db.add_log(fid, "ERROR", f"文本识别中断: {e}")
        # 已处理的页面仍然返回（可恢复），但标记文件为错误
        return fid, all_text, {"pages": total_pages, "errors": error_pages, "engine": used_engine,
                                "is_foreign": False, "language": "chinese", "fatal_error": str(e)}

    # 检测语言：前500字的文本样本
    sample = "\n".join(all_text[:3])[:500] if all_text else ""
    is_foreign = detect_language_foreign(sample)
    return fid, all_text, {"pages": total_pages, "errors": error_pages, "engine": used_engine,
                            "is_foreign": is_foreign, "language": "foreign" if is_foreign else "chinese"}


def _fb(fid, pn, result, eng, db, fb_p, sf_p, nf_p, pe):
    """记录 GLM 兜底信息"""
    if not result.get("fallback_from"): return None
    et = result.get("fallback_error_type") or "unknown"
    reason = result.get("fallback_reason") or ""
    fb_p.append(pn)
    if et == "sensitive_content": sf_p.append(pn)
    if et in ("network_error", "network_timeout"): nf_p.append(pn)
    msg = f"GLM→{eng}: {et}"
    db.add_log(fid, "WARNING", f"第{pn}页 {msg}")
    pe.append({"page": pn, "type": et, "reason": reason, "fallback": eng})
    return msg


# ═══════════════════════════════════════════════════════════
#  环节二：文字校订 / 文献翻译
# ═══════════════════════════════════════════════════════════

def run_pre_proofread(db, ai_processor, filepath, output_dir, formats=None, force=False):
    """初步校订：仅修正断行/标点/OCR错误，为翻译做准备。外文专用。"""
    return _run_ai(db, ai_processor, "proofread", filepath, output_dir, formats, force,
                   label="初步校订")


def run_translate(db, ai_processor, filepath, output_dir, formats=None, force=False):
    """文献翻译：初步校订后翻译。"""
    return _run_ai(db, ai_processor, "translate", filepath, output_dir, formats, force,
                   label="文献翻译")


def run_final_proofread(db, ai_processor, filepath, output_dir, formats=None, force=False):
    """二次校订：翻译后优化格式/标点/段落。处理的是翻译后的中文文本。"""
    return _run_ai(db, ai_processor, "proofread_final", filepath, output_dir, formats, force,
                   label="二次校订")


def _run_ai(db, ai_processor, ai_mode, filepath, output_dir, formats, force, label=None):
    stage_label = label or ("文献翻译" if ai_mode == "translate" else "文字校订")
    filename = Path(filepath).stem
    fr = db.add_file(filepath); fid = fr["id"]

    if db.is_stage_done(fid, ai_mode) and not force:
        return fid, {"status": "skipped"}

    db.add_log(fid, "INFO", f"{stage_label}: {filepath}")
    ensure_dir(os.path.join(output_dir, "translations"))
    dps = db.get_done_pages(fid)
    ai_times = []

    # 过滤出有文本的页面
    tasks = []
    for pd in dps:
        if ai_mode == "proofread_final":
            pt = pd.get("translated_text") or pd.get("ocr_text") or ""
        else:
            pt = pd.get("ocr_text") or ""
        if not pt.strip():
            continue
        tasks.append((pd, pt))

    task_count = len(tasks)
    ai_ps = []
    completed = 0
    lock = threading.Lock()

    # 校对模式：批量10页/次（利用V4 Flash 1M上下文）
    batch_size = 10 if ai_mode in ("proofread", "proofread_final") else 1

    if batch_size > 1:
        # 批量处理
        batches = [tasks[i:i+batch_size] for i in range(0, task_count, batch_size)]

        def _batch_worker(batch):
            t0 = time.time()
            bpages = [{"num": pd["page_num"], "text": text} for pd, text in batch]
            try:
                raw = ai_processor.proofread_batch(bpages)
                elapsed = time.time() - t0
                # 解析响应，按 ===PAGE_N=== 分隔（容忍标记前后的空白/换行变化）
                import re
                results = {}
                # 用更宽容的 pattern：允许标记前后有空白或额外字符
                pattern = r'===?\s*PAGE[_\s]*(\d+)\s*===?\s*([\s\S]*?)(?=\s*===?\s*PAGE[_\s]*\d+\s*===?|\Z)'
                for m in re.finditer(pattern, raw):
                    pnum = int(m.group(1))
                    results[pnum] = m.group(2).strip()
                # 如果 regex 没匹配到任何页面（AI 没按要求返回标记），整个 batch 用原文兜底
                if not results:
                    logger.warning(f"批量校对 regex 未匹配到 PAGE 标记，使用原文兜底。raw 前200字: {raw[:200]}")
                    for pd, text in batch:
                        results[pd["page_num"]] = text
                # 补上没有返回的页面（用原文本兜底）
                for pd, text in batch:
                    if pd["page_num"] not in results:
                        results[pd["page_num"]] = text
                return {"batch": batch, "results": results, "elapsed": elapsed, "ok": True}
            except Exception as e:
                return {"batch": batch, "elapsed": time.time() - t0, "error": str(e), "ok": False}

        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(_batch_worker, b) for b in batches]
            for fut in as_completed(futs):
                result = fut.result()
                with lock:
                    for pd, text in result["batch"]:
                        completed += 1
                        pn = pd["page_num"]
                        if result.get("ok"):
                            proofed = result["results"].get(pn, text)
                            pitem = {"page_num": pn, "text": proofed, "mode": ai_mode,
                                     "quality": {}, "elapsed": result["elapsed"] / len(result["batch"])}
                            ai_ps.append(pitem)
                            if ai_mode == "translate":
                                db.update_page_ai(fid, pn, translated_text=proofed)
                            else:
                                db.update_page_ai(fid, pn, proofread_text=proofed)
                        else:
                            logger.warning(f"  批量校对 第{pn}页附近 失败: {result['error']}")
                            db.add_log(fid, "WARNING", f"批量校对失败: {result['error']}")

                        ai_times.append(result["elapsed"] / max(len(result["batch"]), 1))
                        at = sum(ai_times) / len(ai_times) if ai_times else 0
                        rem = task_count - completed
                        et = f"{int(rem*at//60)}分{int(rem*at%60)}秒" if rem > 0 and at > 0 else "计算中"
                        _status(file=filename, pages=f"{completed}/{task_count}", stage=stage_label,
                                engine="deepseek", avg=f"{at:.1f}s", eta=et, batch=f"x{batch_size}")

    else:
        # 逐页处理（翻译等不能批量的模式）
        def _worker(pd, text):
            t0 = time.time()
            try:
                ar = ai_processor.process_text(text, mode=ai_mode)
                elapsed = time.time() - t0
                return {
                    "page_num": pd["page_num"], "mode": ar.get("mode"),
                    "text": ar.get("text", ""), "quality": ar.get("quality", {}),
                    "elapsed": elapsed, "ok": True
                }
            except Exception as e:
                return {
                    "page_num": pd["page_num"], "elapsed": time.time() - t0,
                    "error": str(e), "ok": False
                }

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {pool.submit(_worker, pd, text): pd for pd, text in tasks}
            for fut in as_completed(futures):
                result = fut.result()
                with lock:
                    completed += 1
                    if result.get("ok"):
                        ai_ps.append(result)
                        ai_times.append(result["elapsed"])
                        if ai_mode == "translate":
                            db.update_page_ai(fid, result["page_num"],
                                              translated_text=result["text"],
                                              quality_score=result["quality"].get("score"))
                        else:
                            db.update_page_ai(fid, result["page_num"],
                                              proofread_text=result["text"],
                                              quality_score=result["quality"].get("score"))
                        if result["elapsed"] > 5:
                            logger.info(f"  第{result['page_num']}页 {stage_label}完成 ({result['elapsed']:.1f}s)")
                    else:
                        logger.warning(f"  第{result['page_num']}页 {stage_label}失败 ({result['elapsed']:.1f}s): {result['error']}")
                        db.add_log(fid, "WARNING", f"第{result['page_num']}页{stage_label}失败: {result['error']}")

                    at = sum(ai_times) / len(ai_times) if ai_times else 0
                    rem = task_count - completed
                    et = f"{int(rem*at//60)}分{int(rem*at%60)}秒" if rem > 0 and at > 0 else "计算中"
                    _status(file=filename, pages=f"{completed}/{task_count}", stage=stage_label,
                            engine="deepseek", avg=f"{at:.1f}s", eta=et)

    # 按页码排序（并发可能导致乱序）
    ai_ps.sort(key=lambda x: x["page_num"])

    md = dc = None
    if ai_ps:
        md = save_ai_markdown(output_dir, filename, ai_ps)
        if "docx" in (formats or set()):
            dc = save_ai_docx(output_dir, filename, ai_ps)
            db.update_file_outputs(fid, docx_path=dc or None)

    db.mark_stage(fid, ai_mode, "done" if ai_ps else "skipped")
    db.add_log(fid, "INFO", f"{stage_label}完成: {len(ai_ps)}/{task_count}页 (并发x3)")
    return fid, {"pages": len(ai_ps), "markdown": md, "docx": dc}


# 向后兼容别名
run_proofread = run_pre_proofread  # 中文文献的文字校订 = 初步校订
run_translate_stage = run_translate
run_final_proofread_stage = run_final_proofread


# ═══════════════════════════════════════════════════════════
#  环节三：文档生成
# ═══════════════════════════════════════════════════════════
def run_output(db, filepath, output_dir, formats=None, clean_pdf=False, force=False):
    filename = Path(filepath).stem; file_type = get_file_type(filepath)
    fr = db.add_file(filepath); fid = fr["id"]
    formats = formats or {"txt", "pdf", "report"}

    if db.is_stage_done(fid, "output") and not force:
        return fid, {"status": "skipped"}

    db.add_log(fid, "INFO", f"文档生成: {filepath}")
    _status(file=filename, stage="文档生成", step="开始")

    dps = db.get_done_pages(fid)
    pages = [f"--- 第{p['page_num']}页 ---\n{(p.get('ocr_text') or '')}" for p in dps]

    ot = None
    if "txt" in formats:
        od = ensure_dir(os.path.join(output_dir, "texts"))
        ot = os.path.join(od, f"{filename}.txt")
        with open(ot, "w", encoding="utf-8") as f:
            f.write(fix_ocr_punctuation(fix_ocr_spacing("\n\n".join(pages))))
        db.update_file_outputs(fid, text_path=ot)
        _status(file=filename, stage="文档生成", step="纯文本", conf="100%")

    sp = None
    if file_type == "pdf" and "pdf" in formats:
        od = ensure_dir(os.path.join(output_dir, "pdfs"))
        sp = os.path.join(od, f"{filename}_searchable.pdf")
        try:
            create_searchable_pdf(filepath, sp, dps)
            db.update_file_outputs(fid, pdf_path=sp)
            _status(file=filename, stage="文档生成", step="可搜索PDF", conf="100%")
        except Exception as e:
            db.add_log(fid, "WARNING", f"可搜索PDF失败: {e}")

    cp = None
    if clean_pdf:
        try:
            cp = generate_text_pdf(output_dir, filename, dps, use_ai_text=True)
        except Exception as e:
            db.add_log(fid, "WARNING", f"排版PDF失败: {e}")

    rp = None
    if "report" in formats:
        fp = {"status": "done", "pages": len(dps), "output": ot, "searchable_pdf": sp, "clean_pdf": cp}
        try:
            rp = generate_html_report(output_dir, filename, fp)
            db.update_file_outputs(fid, report_path=rp)
        except Exception as e:
            db.add_log(fid, "WARNING", f"HTML报告失败: {e}")

    db.mark_stage(fid, "output", "done")
    db.add_log(fid, "INFO", "文档生成完成")
    return fid, {"txt": ot, "pdf": sp, "clean_pdf": cp, "report": rp}


# ═══════════════════════════════════════════════════════════
#  批量工作流
# ═══════════════════════════════════════════════════════════
def run_workflow(db, ocr, files, output_dir, stages=None, ai_processor=None,
                 translate_processor=None, clean_pdf=False, formats=None, force=False, workers=1):
    """批量执行环节 — 每个文件依次经过指定 stages"""
    stages = stages or ["recognize", "proofread", "output"]
    formats = formats or {"txt", "pdf", "report"}
    results = []

    total_pages = 0
    for f in files:
        try:
            total_pages += get_pdf_page_count(f) if get_file_type(f) == "pdf" else 1
        except Exception:
            total_pages += 1

    def do(fp):
        _status(file=Path(fp).name, stage="开始", batch=f"{files.index(fp)+1}/{len(files)}")
        fr = {}
        for st in stages:
            if st == "recognize":
                fid, _, stats = run_recognize(db, ocr, fp, output_dir, force=force)
                fr["recognize"] = stats
                # 智能语言检测：外文→翻译(含OCR清洗)→校订，中文→校订
                if stats.get("is_foreign") and "translate" not in stages and ai_processor:
                    print(f"  [*] 外文文献，自动：翻译(含清洗)→校订  {Path(fp).name}", flush=True)
                    eng = "qwen-mt" if translate_processor and translate_processor is not ai_processor else "deepseek"
                    _status(file=Path(fp).name, stage="文献翻译", engine=eng)
                    run_translate(db, translate_processor or ai_processor, fp, output_dir, formats, force)
                    fr["translate"] = "auto"
                elif not stats.get("is_foreign"):
                    print(f"  [*] 中文文献，跳过翻译  {Path(fp).name}", flush=True)
            elif st == "translate":
                if translate_processor or ai_processor:
                    _, res = run_translate(db, translate_processor or ai_processor, fp, output_dir, formats, force)
                    fr["translate"] = res
            elif st == "proofread":
                if ai_processor:
                    _, res = run_proofread(db, ai_processor, fp, output_dir, formats, force)
                    fr["proofread"] = res
            elif st == "output":
                _, res = run_output(db, fp, output_dir, formats, clean_pdf, force)
                fr["output"] = res
        return {"file": fp, **fr}

    if workers <= 1:
        with tqdm(total=total_pages, desc="处理进度", unit="页") as pbar:
            for fp in files:
                results.append(do(fp))
                pbar.update(1)
    else:
        with tqdm(total=total_pages, desc="处理进度", unit="页") as pbar:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(do, fp): fp for fp in files}
                for fut in as_completed(futs):
                    try: results.append(fut.result())
                    except Exception as e: results.append({"file": futs[fut], "error": str(e)})
                    pbar.update(1)
    return results


# ═══════════════════════════════════════════════════════════
#  命令行入口
# ═══════════════════════════════════════════════════════════
def main():
    p = argparse.ArgumentParser(description="批量OCR处理系统 v4.0")
    p.add_argument("--input", "-i", required=True, help="输入文件夹或文件")
    p.add_argument("--output", "-o", default="./output", help="输出目录")
    p.add_argument("--workers", "-w", type=int, default=1, help="并发文件数")
    p.add_argument("--force", action="store_true", help="忽略缓存")
    p.add_argument("--translate", action="store_true", help="强制启用文献翻译（标准流程自动判断）")
    p.add_argument("--noclean", action="store_true", help="关闭文字校订")
    p.add_argument("--clean-pdf", action="store_true", help="额外生成排版PDF")
    p.add_argument("--formats", default="txt,pdf,report", help="输出格式: txt,pdf,docx,report")
    p.add_argument("--stages", default="recognize,proofread,output",
                   help="环节: recognize,translate,proofread,output")
    args = p.parse_args()

    formats = set(args.formats.split(","))
    stages = [s.strip() for s in args.stages.split(",") if s.strip()]

    # 日志
    log_dir = ensure_dir(os.path.join(args.output, "logs"))
    setup_logging("INFO", os.path.join(log_dir, "batch_ocr.log"))

    print("\n" + "=" * 60)
    print("  批量OCR处理系统 v4.0")
    print("=" * 60)

    # 扫描
    print(f"\n[OK] 导入: {args.input}")
    try: files = scan_directory(args.input)
    except FileNotFoundError as e: print(f"[X] {e}"); sys.exit(1)
    if not files: print("[X] 未找到支持的文件"); sys.exit(1)
    print(f"   找到 {len(files)} 个文件")

    # 初始化引擎
    print(f"\n[*] 初始化引擎...")
    db = Database(os.path.join(args.output, "batch_ocr.db"))
    rapid = RapidOCREngine()
    glm = GLMOCREngine()
    ocr = OCREngineRouter(rapid, glm)
    print(f"   GLM: {'就绪' if glm.available else '未配置APIKey'}")
    print(f"   环节: {' → '.join(stages)}")
    print(f"   翻译: {'开' if args.translate else '关'}  校订: {'关' if args.noclean else '开'}")

    # AI
    need_ai = "translate" in stages or "proofread" in stages
    ai_processor = None
    translate_processor = None
    if need_ai:
        gp = os.path.join(os.path.dirname(__file__), "glossary", "default.yaml")
        ds_model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
        ai_processor = DeepSeekProcessor(
            model=ds_model, glossary=GlossaryManager(gp), db=db)
        print(f"   DeepSeek ({ds_model}): {'就绪' if ai_processor.available else '未配置APIKey'}")

        # Qwen-MT 翻译引擎（如果配置了）
        qwen_key = os.getenv("QWEN_MT_API_KEY")
        if qwen_key:
            qwen_model = os.getenv("QWEN_MT_MODEL", "qwen-mt-plus")
            qwen_url = os.getenv("QWEN_MT_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
            translate_processor = DeepSeekProcessor(
                api_key=qwen_key, base_url=qwen_url,
                model=qwen_model, glossary=GlossaryManager(gp), db=db)
            print(f"   Qwen-MT ({qwen_model}): {'就绪' if translate_processor.available else '未配置APIKey'}")
        else:
            translate_processor = ai_processor  # 回退到 DeepSeek

    # 智能判断：文本识别后自动检测语言，外文自动翻译，中文跳过翻译
    if not args.translate and "recognize" in stages:
        # 自动检测：启用翻译时机
        args._auto_translate = True
    else:
        args._auto_translate = False

    # 智能环节调整
    if args.translate and "translate" not in stages:
        idx = stages.index("proofread") if "proofread" in stages else len(stages)
        stages.insert(idx, "translate")
    if args.noclean and "proofread" in stages:
        stages.remove("proofread")

    ensure_dir(args.output)

    print(f"\n[>] 环节: {' → '.join(stages)}  并发: {args.workers}")
    print(f"    共 {len(files)} 个文件\n")

    tm = Timer().start()
    results = run_workflow(db, ocr, files, args.output, stages=stages,
                           ai_processor=ai_processor, translate_processor=translate_processor,
                           clean_pdf=args.clean_pdf,
                           formats=formats, force=args.force, workers=args.workers)
    elapsed = tm.elapsed_str()
    st = db.get_stats()

    print(f"\n{'=' * 60}")
    print(f"  处理完成！")
    print(f"{'=' * 60}")
    print(f"  [*] 耗时: {elapsed}")
    print(f"  [#] 文件: {st['total_files']}  成功: {st['done_files']}  失败: {st['error_files']}")
    print(f"  [=] 页面: {st['done_pages']}/{st['total_pages']}")
    print(f"  [>] 输出: {os.path.abspath(args.output)}/")
    print(f"{'=' * 60}\n")

    errs = [r for r in results if r.get("error")]
    if errs:
        print("[!] 失败文件:")
        for r in errs: print(f"   - {Path(r['file']).name}: {r['error']}")
    db.close()


if __name__ == "__main__":
    main()
