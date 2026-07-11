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

import os, sys, time, logging, argparse, json as _json, threading, uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# 跳过当前文件的信号文件路径（与 gui.py 保持一致）
SKIP_SIGNAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".skip_signal")


def _skip_requested() -> bool:
    """检查 GUI 是否请求跳过当前文件"""
    try:
        return os.path.exists(SKIP_SIGNAL_FILE)
    except Exception:
        return False


def _clear_skip_signal():
    """消费（删除）跳过信号文件"""
    try:
        if os.path.exists(SKIP_SIGNAL_FILE):
            os.remove(SKIP_SIGNAL_FILE)
    except Exception:
        pass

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
                                  generate_html_report, save_markdown_output)
from core.pdf_generator import generate_text_pdf
from core.utils import setup_logging, ensure_dir, Timer
from core.text_utils import fix_ocr_spacing, fix_ocr_punctuation

logger = logging.getLogger(__name__)

# ─── 状态输出 ──────────────────────────────────────────────
def _status(**kw):
    print(f"[STATUS] {_json.dumps(kw, ensure_ascii=False)}", flush=True)


# ─── v4.2.2 资源记账：run_id 全局 ──────────────────────────
# main() 启动时生成一次（uuid4），用 _flush_usage 把 OCR/AI 累积的 usage 写入 DB。
# 多文件并发场景下每文件末尾 flush 一次，避免 usage_log 无限堆积。
_CURRENT_RUN_ID = None

def _flush_ocr_usage(db, ocr, fid=None):
    """从 OCR router 取走累积的 usage_log，整批写入 db.usage_calls。
    返回写入条数。fid 用于把 usage 关联到具体文件（外层调时传）。
    """
    if ocr is None:
        return 0
    if not hasattr(ocr, "take_usage"):
        # 简单兜底：将来加新 OCR 类忘了接 take_usage，至少日志提醒一下，避免静默漏账
        logger.warning(f"{type(ocr).__name__} 未实现 take_usage()，本次 OCR 调用不会记账")
        return 0
    items = ocr.take_usage()
    if not items:
        return 0
    rows = []
    for m in items:
        rows.append({
            "run_id": _CURRENT_RUN_ID,
            "file_id": fid,
            "engine": m.get("engine", "unknown"),
            "model": m.get("model"),
            "stage": m.get("stage", "recognize"),
            "elapsed_sec": m.get("elapsed_sec", 0.0),
            "prompt_tokens": m.get("prompt_tokens"),
            "completion_tokens": m.get("completion_tokens"),
            "total_tokens": m.get("total_tokens"),
            "status": m.get("status", "ok"),
            "error_type": m.get("error_type"),
            "extra": m.get("extra"),
            # page_num 在 OCR 阶段没单独记（GLM/Rapid 不带 page），统一 None，靠 file_id + 时间定位
        })
    db.add_usage_calls_batch(rows)
    return len(rows)

def _flush_ai_usage(db, proc, fid=None, page_num=None, default_stage=None):
    """从 DeepSeekProcessor（校订或翻译实例）取走 usage_log 写库。返回写入条数。"""
    if proc is None:
        return 0
    if not hasattr(proc, "take_usage"):
        # 简单兜底：将来接 ClaudeProcessor/GeminiProcessor 等新类忘了接 take_usage，日志提醒一下
        logger.warning(f"{type(proc).__name__} 未实现 take_usage()，本次 AI 调用不会记账")
        return 0
    items = proc.take_usage()
    if not items:
        return 0
    rows = []
    for m in items:
        rows.append({
            "run_id": _CURRENT_RUN_ID,
            "file_id": fid,
            "page_num": m.get("page_num") or page_num,
            "engine": m.get("engine", "unknown"),
            "model": m.get("model"),
            "stage": m.get("stage") or default_stage,
            "elapsed_sec": m.get("elapsed_sec", 0.0),
            "prompt_tokens": m.get("prompt_tokens"),
            "completion_tokens": m.get("completion_tokens"),
            "total_tokens": m.get("total_tokens"),
            "status": m.get("status", "ok"),
            "error_type": m.get("error_type"),
            "extra": m.get("extra"),
        })
    db.add_usage_calls_batch(rows)
    return len(rows)


def detect_language_foreign(text: str) -> bool:
    """检测文本是否为外文（非中文为主）。
    使用更大样本和更低阈值（20%），避免中文学术文献因大量外文人名/术语被误判。
    """
    import re
    if not text.strip():
        return False
    # 扩展Unicode范围：中日韩统一表意文字 + 扩展A/B区
    cjk = len(re.findall(r'[\u4E00-\u9FFF\u3400-\u4DBF]', text))
    total = len(text.replace('\n', '').replace(' ', ''))
    if total == 0:
        return False
    # 只有中文占比不到20%时才认为是外文（学术文献常有大量英文引用，40%太容易误判）
    return cjk / total < 0.2


# ═══════════════════════════════════════════════════════════
#  环节一：文本识别
# ═══════════════════════════════════════════════════════════
def run_recognize(db, ocr, filepath, output_dir, max_retries=2, force=False, force_ocr=False):
    """文本识别 — 扫描件走OCR，可复制件直接抽取文本层；force_ocr=True 时强制走硬识别。返回 (file_id, pages_text, stats_dict)"""
    file_type = get_file_type(filepath)
    filename = Path(filepath).stem
    fr = db.add_file(filepath)
    fid = fr["id"]

    if db.is_stage_done(fid, "recognize") and not force:
        dps = db.get_done_pages(fid)
        pages = [f"--- 第{p['page_num']}页 ---\n{(p.get('ocr_text') or '')}" for p in dps]
        # 缓存命中也要做语言检测：取前10页共5000字符样本
        sample = "\n".join(pages[:10])[:5000] if pages else ""
        is_foreign = detect_language_foreign(sample)
        return fid, pages, {"pages": len(dps), "engine": dps[0].get("ocr_engine","") if dps else "cached", "time": "0s",
                            "is_foreign": is_foreign, "language": "foreign" if is_foreign else "chinese"}

    db.update_file_status(fid, "processing")
    db.reset_processed(fid)
    db.add_log(fid, "INFO", f"文本识别: {filepath}")

    all_text, error_pages = [], []
    fb_pages, sfb_pages, nfb_pages, page_errs = [], [], [], []
    tli = None; total_pages = 0; render_dpi = "N/A"; ocr_times = []; used_engine = "rapid"

    try:
        if file_type == "pdf":
            total_pages = get_pdf_page_count(filepath)
            db.update_file_pages(fid, total_pages)

            # 先分析PDF文本层（预检失败不中断流程）
            try: tli = analyze_pdf_text_layer(filepath)
            except Exception as e:
                logger.warning(f"PDF文本层预检失败，默认走OCR: {e}")
                tli = {"total_pages": total_pages, "sampled_pages": 0, "text_pages": 0,
                       "text_ratio": 0, "needs_ocr": True, "reason": "preflight_failed"}

            # 强制OCR：忽略文本层预检结果，强制走硬识别
            if force_ocr:
                tli["needs_ocr"] = True
                tli["reason"] = "force_ocr"

            # 调节DPI：引擎感知 — GLM视觉模型低DPI即可，RapidOCR需要更高分辨率
            glm_ok = ocr and ocr.glm and ocr.glm.available
            if glm_ok:
                render_dpi = 100  # GLM-OCR 视觉模型 100 DPI 绰绰有余，大幅节省渲染内存
            else:
                render_dpi = 150 if total_pages > 300 else (200 if total_pages > 100 else 300)
            if tli and tli.get("text_ratio", 0) > 0.3:
                render_dpi = max(144, render_dpi - 56)

            for pn in range(1, total_pages + 1): db.add_page(fid, pn)
            _status(file=filename, pages=f"0/{total_pages}", stage="预检",
                    scan=tli.get("reason", "unknown"), text_ratio=tli.get("text_ratio", 0), dpi=render_dpi)
            db.add_log(fid, "INFO", f"预检: {tli.get('reason', 'unknown')}, 文本比例={tli.get('text_ratio', 0)}")

            if tli and not tli.get("needs_ocr", True) and not force:
                t0 = time.time(); pdf_times = []
                for item in extract_pdf_text_pages(filepath):
                    # PDF 文字抽取也支持跳过
                    if _skip_requested():
                        db.update_file_status(fid, "skipped")
                        db.add_log(fid, "WARNING", "用户请求跳过此文件（文字抽取阶段）")
                        return fid, all_text, {"pages": total_pages, "errors": error_pages,
                                                "engine": "pdf_text", "skipped": True,
                                                "is_foreign": False, "language": "chinese"}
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
                ocr_workers = min(2, max(1, (os.cpu_count() or 4) // 4))
                skip_flag = {"skip": False}
                with ThreadPoolExecutor(max_workers=ocr_workers) as ocr_pool:
                    futs = {ocr_pool.submit(_ocr_worker, pn, img): pn
                            for pn, img in ocr_tasks}
                    for fut in as_completed(futs):
                        # 检测跳过信号：一旦检测到，取消所有未完成任务
                        if _skip_requested():
                            skip_flag["skip"] = True
                            for f in futs:
                                f.cancel()
                            break
                        r = fut.result()
                        with ocr_lock:
                            completed_ocr += 1
                            pn = r["page_num"]
                            if r.get("ok"):
                                db.update_page_ocr(fid, pn, "done",
                                    text=r["text"], md_text=r.get("md_raw", ""),
                                    confidence=r.get("confidence"),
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

                # 用户请求跳过：标记文件状态，跳出整个文件的处理
                if skip_flag["skip"]:
                    db.update_file_status(fid, "skipped")
                    db.add_log(fid, "WARNING", "用户请求跳过此文件")
                    return fid, all_text, {"pages": total_pages, "errors": error_pages,
                                            "engine": used_engine, "skipped": True,
                                            "is_foreign": False, "language": "chinese"}

        else:
            total_pages = 1; db.update_file_pages(fid, 1); db.add_page(fid, 1)
            im = image_to_array(filepath)
            im = preprocess_image(im) if is_low_quality_image(im) else im
            res = ocr.ocr_image(im); eng = res.get("engine", "rapid"); used_engine = eng
            if res.get("text"):
                fb = _fb(fid, 1, res, eng, db, fb_pages, sfb_pages, nfb_pages, page_errs)
                db.update_page_ocr(fid, 1, "done", text=res["text"],
                                   md_text=res.get("md_raw", ""),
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
        _flush_ocr_usage(db, ocr, fid=fid)
        return fid, all_text, {"pages": total_pages, "errors": error_pages, "engine": used_engine,
                                "is_foreign": False, "language": "chinese", "fatal_error": str(e)}

    # v4.2.2 落 OCR usage：本文件 OCR 结束，取走累积的 usage_log 写库
    _flush_ocr_usage(db, ocr, fid=fid)

    # 检测语言：取前10页共5000字符作为样本（500字太短，学术文献英文引用多易误判）
    sample = "\n".join(all_text[:10])[:5000] if all_text else ""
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

def run_pre_proofread(db, ai_processor, filepath, output_dir, formats=None, force=False,
                      batch_size=40):
    """初步校订：仅修正断行/标点/OCR错误，为翻译做准备。外文专用。"""
    return _run_ai(db, ai_processor, "proofread", filepath, output_dir, formats, force,
                   label="初步校订", batch_page_size=batch_size)


def run_translate(db, ai_processor, filepath, output_dir, formats=None, force=False):
    """文献翻译：初步校订后翻译。"""
    return _run_ai(db, ai_processor, "translate", filepath, output_dir, formats, force,
                   label="文献翻译")


def run_final_proofread(db, ai_processor, filepath, output_dir, formats=None, force=False):
    """二次校订：翻译后优化格式/标点/段落。处理的是翻译后的中文文本。"""
    return _run_ai(db, ai_processor, "proofread_final", filepath, output_dir, formats, force,
                   label="二次校订")


def _run_ai(db, ai_processor, ai_mode, filepath, output_dir, formats, force, label=None,
            batch_page_size=40):
    stage_label = label or ("文献翻译" if ai_mode == "translate" else "文字校订")
    filename = Path(filepath).stem
    fr = db.add_file(filepath); fid = fr["id"]

    if db.is_stage_done(fid, ai_mode) and not force:
        return fid, {"status": "skipped"}

    db.add_log(fid, "INFO", f"{stage_label}: {filepath}")
    dps = db.get_done_pages(fid)
    ai_times = []

    # 过滤出有文本的页面
    # 关键：proofread 环节如果该页已有 translated_text（外文文件翻译过），
    # 应该校订"译文"而不是回去校订英文原文。否则翻译成果被覆盖、_ai.md 变回英文。
    # （注意：旧版外文文件跑过一次后，proofread_text 列里存的是英文原稿格式整理结果，
    #  这里只读 translated_text 是对的；本函数下方会把校订结果写回 proofread_text，
    #  由 output_manager 在 MD 输出时按"translated 优先"取用。）
    tasks = []
    for pd in dps:
        if ai_mode in ("proofread", "proofread_final"):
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
    engine_name = getattr(ai_processor, 'model', 'unknown')

    # 校对/翻译模式：批量 batch_page_size 页/次（128K模型建议5-10页，1M模型可40页）
    # v4.5：翻译也启用批量模式，利用 translate_batch 的缓存 + system/user 拆分
    batch_size = batch_page_size if ai_mode in ("proofread", "proofread_final", "translate") else 1

    if batch_size > 1:
        # 批量处理
        batches = [tasks[i:i+batch_size] for i in range(0, task_count, batch_size)]

        def _batch_worker(batch):
            t0 = time.time()
            bpages = [{"num": pd["page_num"], "text": text} for pd, text in batch]
            try:
                if ai_mode == "translate":
                    tb_result = ai_processor.translate_batch(bpages)
                    results = tb_result["pages"]
                    cache = tb_result.get("cache", [])
                else:
                    pb_result = ai_processor.proofread_batch(bpages, mode=ai_mode)
                    results = pb_result["pages"]
                    cache = pb_result.get("cache", [])
                elapsed = time.time() - t0
                # 兜底：补上没有返回的页面
                for pd, text in batch:
                    if pd["page_num"] not in results:
                        results[pd["page_num"]] = text
                return {"batch": batch, "results": results, "cache": cache, "elapsed": elapsed, "ok": True}
            except Exception as e:
                return {"batch": batch, "elapsed": time.time() - t0, "error": str(e), "ok": False}

        with ThreadPoolExecutor(max_workers=6) as pool:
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

                    # 写入校对缓存（线程安全：都在 lock 内）
                    if result.get("cache"):
                        for source, target, hash_val, score, domain in result["cache"]:
                            db.add_translation_memory(source, target, hash_val, score, domain)

                    ai_times.append(result["elapsed"] / max(len(result["batch"]), 1))
                    at = sum(ai_times) / len(ai_times) if ai_times else 0
                    rem = task_count - completed
                    et = f"{int(rem*at//60)}分{int(rem*at%60)}秒" if rem > 0 and at > 0 else "计算中"
                    _status(file=filename, pages=f"{completed}/{task_count}", stage=stage_label,
                            engine=engine_name, avg=f"{at:.1f}s", eta=et, batch=f"x{batch_size}")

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
                    "cache": ar.get("cache", []),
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

                    # 写入缓存（线程安全：都在 lock 内）
                    if result.get("cache"):
                        for source, target, hash_val, score, domain in result["cache"]:
                            db.add_translation_memory(source, target, hash_val, score, domain)

                    at = sum(ai_times) / len(ai_times) if ai_times else 0
                    rem = task_count - completed
                    et = f"{int(rem*at//60)}分{int(rem*at%60)}秒" if rem > 0 and at > 0 else "计算中"
                    _status(file=filename, pages=f"{completed}/{task_count}", stage=stage_label,
                            engine=engine_name, avg=f"{at:.1f}s", eta=et)

    # 按页码排序（并发可能导致乱序）
    ai_ps.sort(key=lambda x: x["page_num"])

    # v4.2.2 落 AI usage：取走 processor 累积的 usage_log，整批写库
    _flush_ai_usage(db, ai_processor, fid=fid, default_stage=ai_mode)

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

    md = None
    if "md" in formats:
        try:
            md = save_markdown_output(output_dir, filename, dps)
            _status(file=filename, stage="文档生成", step="Markdown", conf="100%")
        except Exception as e:
            db.add_log(fid, "WARNING", f"Markdown输出失败: {e}")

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

    # 只有实际生成了输出才标 done（避免空输出被永久跳过）
    outputs_generated = [x for x in [ot, md, sp, cp, rp] if x]
    if outputs_generated:
        db.mark_stage(fid, "output", "done")
        db.add_log(fid, "INFO", f"文档生成完成: {', '.join(Path(x).name for x in outputs_generated)}")
    else:
        db.mark_stage(fid, "output", "error")
        db.add_log(fid, "ERROR", "文档生成：所有输出均失败，请检查日志")
    return fid, {"txt": ot, "md": md, "pdf": sp, "clean_pdf": cp, "report": rp, "generated": outputs_generated}


# ═══════════════════════════════════════════════════════════
#  批量工作流
# ═══════════════════════════════════════════════════════════
def run_workflow(db, ocr, files, output_dir, stages=None, ai_processor=None,
                 translate_processor=None, clean_pdf=False, formats=None, force=False, workers=1,
                 max_retries=2, report_failed_pages=True, force_ocr=False,
                 auto_translate=False, noclean=False, batch_size=40):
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
        # 开工前先检查是否被请求跳过（来自上一个文件遗留的信号）
        if _skip_requested():
            _clear_skip_signal()
            print(f"  [SKIP] 跳过文件: {Path(fp).name}", flush=True)
            _status(file=Path(fp).name, stage="跳过", batch=f"{files.index(fp)+1}/{len(files)}")
            return {"file": fp, "skipped": True}

        _status(file=Path(fp).name, stage="开始", batch=f"{files.index(fp)+1}/{len(files)}")
        fr = {}
        for st in stages:
            # 每个环节开始前再检查一次跳过信号
            if _skip_requested():
                _clear_skip_signal()
                print(f"  [SKIP] 跳过文件（环节{st}中）: {Path(fp).name}", flush=True)
                fr[st] = "skipped_by_user"
                break
            if st == "recognize":
                fid, _, stats = run_recognize(db, ocr, fp, output_dir,
                                               max_retries=max_retries, force=force,
                                               force_ocr=force_ocr)
                fr["recognize"] = stats
                # 保存语言检测结果，供翻译阶段使用
                fr["_is_foreign"] = stats.get("is_foreign", False)
                # 用户跳过了这个文件：不再走后续环节
                if stats.get("skipped"):
                    print(f"  [SKIP] 文件已被跳过，跳过后续环节: {Path(fp).name}", flush=True)
                    break
                # 标准流程日志：语言提示（可见，不控制逻辑）
                if auto_translate:
                    if fr["_is_foreign"]:
                        print(f"  [*] 外文文献，将翻译（含清洗）→校订  {Path(fp).name}", flush=True)
                    else:
                        print(f"  [*] 中文文献，跳过翻译  {Path(fp).name}", flush=True)
            elif st == "translate":
                # 自定义模式专用（用户已勾选"文献翻译"checkbox）
                # 标准流程走 auto_translate 逻辑，由 proofread 阶段统一处理
                if not auto_translate:
                    tr_proc = translate_processor or ai_processor
                    if tr_proc:
                        eng = getattr(tr_proc, "model", "unknown")
                        _status(file=Path(fp).name, stage="文献翻译", engine=eng)
                        _, res = run_translate(db, tr_proc, fp, output_dir, formats, force)
                        fr["translate"] = res
                    else:
                        print(f"  [X] 无可用翻译引擎,跳过此环节: {Path(fp).name}", flush=True)
                        fr["translate"] = "skipped_no_engine"
                else:
                    # auto_translate=True 时，翻译由 proofread 前置处理，这里跳过
                    pass
            elif st == "proofread":
                # 标准流程（auto_translate=True）：外文先翻译再校订，中文直接校订
                # 自定义模式（auto_translate=False）：只校订，翻译由 translate 阶段处理
                if auto_translate and fr.get("_is_foreign"):
                    tr_proc = translate_processor or ai_processor
                    if tr_proc:
                        eng = getattr(tr_proc, "model", "unknown")
                        _status(file=Path(fp).name, stage="文献翻译", engine=eng)
                        _, res = run_translate(db, tr_proc, fp, output_dir, formats, force)
                        fr["translate"] = res if res != "skipped" else "auto"
                    else:
                        print(f"  [X] 无可用翻译引擎，跳过翻译: {Path(fp).name}", flush=True)
                        fr["translate"] = "skipped_no_engine"

                if ai_processor and not noclean:
                    _, res = run_proofread(db, ai_processor, fp, output_dir, formats, force,
                                          batch_size=batch_size)
                    fr["proofread"] = res
                else:
                    print(f"  [·] 文字校订：已关闭（--noclean）  {Path(fp).name}", flush=True)
                    fr["proofread"] = "skipped_noclean"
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
#  模型卡片配置读取
# ═══════════════════════════════════════════════════════════

def _load_model_cards():
    """加载 model_cards.json，不存在返回 None"""
    import json as _json
    cards_path = os.path.join(os.path.dirname(__file__), "model_cards.json")
    if os.path.exists(cards_path):
        try:
            with open(cards_path, "r", encoding="utf-8") as f:
                return _json.load(f)
        except Exception:
            pass
    return None


def _load_config():
    """加载 config.yaml —— 系统行为参数。

    config.yaml 里的项现在被代码真正读取（v4.2 起接通）：
      ocr.engines.{rapid,glm}.enabled         → OCREngineRouter 是否启用对应引擎
      ocr.engines.rapid.confidence_threshold  → RapidOCR 单词置信度门槛（低于则丢弃）
      ocr.preprocess.denoise                  → 预处理是否做中值滤波
      batch.max_workers                       → 默认并发文件数（CLI --workers 的默认值）
      batch.file_filter.{extensions,min_size,max_size} → 扫描过滤
      error_handling.page_max_retries         → 单页 OCR 最大重试次数
      error_handling.report_failed_pages      → 是否把失败页写进 HTML 报告
      log.level                               → 日志级别

    之前曾存在但未实现的项（deskew/auto_rotate/enhance_dpi）已删除。
    重复其它来源的项（output_path/resume/skip_existing 等）已删除。
    """
    cfg_path = os.path.join(os.path.dirname(__file__), "config.yaml")
    defaults = {
        "ocr": {
            "engines": {
                "rapid": {"enabled": True, "confidence_threshold": 0.0},
                "glm":   {"enabled": True},
            },
            "preprocess": {"denoise": True},
        },
        "batch": {
            "max_workers": 1,
            "file_filter": {
                "extensions": [".pdf", ".jpg", ".jpeg", ".png", ".tiff", ".tif", ".bmp", ".webp"],
                "min_size": 0, "max_size": 1024000,
            },
        },
        "error_handling": {
            "page_max_retries": 2,
            "report_failed_pages": True,
        },
        "log": {"level": "INFO"},
    }
    if not os.path.exists(cfg_path):
        return defaults
    try:
        import yaml
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        print(f"[!] config.yaml 解析失败，使用默认值: {e}")
        return defaults

    # 合并：用户值优先，缺失走默认
    def _merge(base, override):
        for k, v in (override or {}).items():
            if isinstance(v, dict) and isinstance(base.get(k), dict):
                _merge(base[k], v)
            else:
                base[k] = v
        return base
    return _merge(defaults, data)


def _find_card_by_slot(cards, slot_key, pool_type):
    """根据槽位找到对应的卡片"""
    if not cards or "slots" not in cards:
        return None
    card_id = cards["slots"].get(slot_key)
    if not card_id:
        return None
    pool_key = "visual_cards" if pool_type == "visual" else "text_cards"
    for card in cards.get(pool_key, []):
        if card.get("id") == card_id:
            return card
    return None


# ═══════════════════════════════════════════════════════════
#  v4.2.2 资源记账 — 汇总打印 + markdown 报告
# ═══════════════════════════════════════════════════════════
def _fmt_seconds(sec):
    """把秒数格式化成 1h04m / 38m12s / 12s 这种紧凑形式。"""
    try:
        s = float(sec or 0)
    except Exception:
        return "0s"
    if s < 60:
        return f"{s:.1f}s"
    m = int(s // 60)
    sec_left = int(s % 60)
    if m < 60:
        return f"{m}m{sec_left:02d}s"
    h = int(m // 60)
    m_left = int(m % 60)
    return f"{h}h{m_left:02d}m"


def _fmt_int(n):
    """None → '-'；否则千分位。"""
    if n is None:
        return "-"
    try:
        return f"{int(n):,}"
    except Exception:
        return str(n)


def _print_usage_summary(db, run_id, output_dir, elapsed_str=None):
    """打印资源消耗汇总到 CLI，并把同样内容写成 markdown 报告。
    返回报告文件路径（output/usage/{run_id}.md）。
    """
    summary = db.get_run_summary(run_id)
    if not summary:
        print("  ── 资源消耗 ──（无数据）")
        return None
    run = summary["run"]
    by_engine = summary["by_engine"]
    calls_all = db.get_run_calls(run_id)

    # 按引擎聚合 + 拆分 ok/error
    engine_order = ["glm", "deepseek", "qwen-mt", "rapid"]
    by_engine_sorted = sorted(by_engine, key=lambda x: engine_order.index(x["engine"]) if x["engine"] in engine_order else 99)
    err_by_engine = {}
    for c in calls_all:
        if c.get("status") == "error":
            err_by_engine[c["engine"]] = err_by_engine.get(c["engine"], 0) + 1

    # CLI 输出
    print(f"\n  ── 资源消耗（运行 {run_id}）──")
    for e in by_engine_sorted:
        eng = e["engine"]
        calls = e["calls"]
        elapsed = e["total_elapsed"]
        pt = _fmt_int(e["prompt"])
        ct = _fmt_int(e["completion"])
        tt = _fmt_int(e["total"])
        err = err_by_engine.get(eng, 0)
        err_str = f"  失败 {err}" if err else ""
        token_note = "" if e["total"] is not None else "  (API 未提供 token)"
        print(f"  [{eng:>9}]  {calls:>4} 次调用  耗时 {_fmt_seconds(elapsed):>8}"
              f"  prompt {pt} / completion {ct} / total {tt}{token_note}{err_str}")
    if elapsed_str:
        print(f"  本次总计耗时: {elapsed_str}")
    print(f"  状态: {run.get('status', '?')}")

    # Markdown 报告
    md_lines = []
    md_lines.append(f"# 处理报告 {run.get('started_at', '')[:19].replace('T', ' ')}")
    md_lines.append("")
    md_lines.append("## 概要")
    md_lines.append(f"- 运行 ID: `{run_id}`")
    cli_args = run.get("cli_args") or ""
    stages_json = run.get("stages") or ""
    md_lines.append(f"- 启动时间: {run.get('started_at', '')}")
    md_lines.append(f"- 结束时间: {run.get('finished_at', '')}")
    md_lines.append(f"- 总耗时: {_fmt_seconds(run.get('elapsed_sec'))}")
    md_lines.append(f"- 状态: {run.get('status', '')}")
    md_lines.append(f"- 命令行参数: `{cli_args}`")
    md_lines.append(f"- 环节: {stages_json}")
    md_lines.append(f"- 文件数: {run.get('file_count', 0)}")
    md_lines.append(f"- 总页数: {run.get('total_pages', 0)}")
    md_lines.append("")

    md_lines.append("## 各引擎用量")
    md_lines.append("| 引擎 | 调用次数 | 成功 | 失败 | 耗时 | prompt | completion | total | token 来源 |")
    md_lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for e in by_engine_sorted:
        eng = e["engine"]
        calls = e["calls"]
        ok = calls - err_by_engine.get(eng, 0)
        err = err_by_engine.get(eng, 0)
        token_src = "API 报告" if e["total"] is not None else "API 未提供"
        md_lines.append(f"| {eng} | {calls} | {ok} | {err} | {_fmt_seconds(e['total_elapsed'])} | "
                        f"{_fmt_int(e['prompt'])} | {_fmt_int(e['completion'])} | "
                        f"{_fmt_int(e['total'])} | {token_src} |")
    md_lines.append("")

    # 失败/兜底明细（前 50 条）
    errs = [c for c in calls_all if c.get("status") == "error"]
    if errs:
        md_lines.append("## 失败/兜底调用")
        md_lines.append("| 时间 | 引擎 | 页号 | 耗时 | 错误类型 | 备注 |")
        md_lines.append("|---|---|---:|---:|---|---|")
        for c in errs[:50]:
            extra = c.get("extra") or ""
            md_lines.append(f"| {c.get('created_at', '')[:19]} | {c.get('engine', '')} | "
                            f"{c.get('page_num') if c.get('page_num') is not None else '-'} | "
                            f"{_fmt_seconds(c.get('elapsed_sec'))} | "
                            f"{c.get('error_type', '')} | {extra[:80]} |")
        if len(errs) > 50:
            md_lines.append(f"\n*...还有 {len(errs) - 50} 条失败记录省略，详见 SQLite usage_calls 表。*")
        md_lines.append("")

    # 文件输出清单（从 logs_file 表反查，或者直接 walk output）
    md_lines.append("## 输出目录")
    md_lines.append(f"```\n{os.path.abspath(output_dir)}/\n```")
    md_lines.append("")
    md_lines.append("---")
    md_lines.append(f"*本报告由批量OCR处理系统 v4.2.2 自动生成。*")

    report_dir = ensure_dir(os.path.join(output_dir, "usage"))
    report_path = os.path.join(report_dir, f"{run_id}.md")
    try:
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("\n".join(md_lines))
        print(f"  资源报告: {report_path}")
    except Exception as e:
        print(f"  [!] 资源报告写入失败: {e}")
        return None
    return report_path


# ═══════════════════════════════════════════════════════════
#  命令行入口
# ═══════════════════════════════════════════════════════════
def main():
    p = argparse.ArgumentParser(description="批量OCR处理系统 v4.0")
    p.add_argument("--input", "-i", required=True, help="输入文件夹或文件")
    p.add_argument("--output", "-o", default="./output", help="输出目录")
    p.add_argument("--workers", "-w", type=int, default=None, help="并发文件数（默认读 config.yaml batch.max_workers）")
    p.add_argument("--force", action="store_true", help="忽略缓存")
    p.add_argument("--translate", action="store_true", help="强制启用文献翻译（标准流程自动判断）")
    p.add_argument("--auto-translate", action="store_true", help="自动检测外文并翻译（标准流程专用）")
    p.add_argument("--noclean", action="store_true", help="关闭文字校订AI处理器（保留proofread环节）")
    p.add_argument("--force-ocr", action="store_true", help="强制硬识别，跳过可复制文本层（即使PDF有文字也走OCR）")
    p.add_argument("--clean-pdf", action="store_true", help="额外生成排版PDF")
    p.add_argument("--formats", default="txt,pdf,report", help="输出格式: txt,md,pdf,docx,report")
    p.add_argument("--stages", default="recognize,proofread,output",
                   help="环节: recognize,translate,proofread,output")
    p.add_argument("--batch-size", type=int, default=40,
                   help="校对每批页数（128K模型建议5-10，1M模型可40，默认40）")
    args = p.parse_args()

    formats = set(args.formats.split(","))
    stages = [s.strip() for s in args.stages.split(",") if s.strip()]

    # 加载 config.yaml（v4.2 起真正生效）
    cfg = _load_config()
    log_level = (cfg.get("log", {}) or {}).get("level", "INFO")
    ff = (cfg.get("batch", {}) or {}).get("file_filter", {}) or {}
    file_filter_ext = set(ff.get("extensions") or [])
    file_filter_min = int(ff.get("min_size", 0) or 0)
    file_filter_max = int(ff.get("max_size", 1024000) or 1024000)
    # 默认并发数来自 config.yaml batch.max_workers（CLI 显式指定时优先 CLI）
    default_workers = int((cfg.get("batch", {}) or {}).get("max_workers", 1) or 1)
    if args.workers is None:
        args.workers = default_workers

    # 日志
    log_dir = ensure_dir(os.path.join(args.output, "logs"))
    setup_logging(log_level, os.path.join(log_dir, "batch_ocr.log"))

    print("\n" + "=" * 60)
    print("  批量OCR处理系统 v4.0")
    print("=" * 60)

    # 扫描
    print(f"\n[OK] 导入: {args.input}")
    try:
        files = scan_directory(args.input,
                                extensions=file_filter_ext or None,
                                min_size=file_filter_min,
                                max_size=file_filter_max)
    except FileNotFoundError as e: print(f"[X] {e}"); sys.exit(1)
    if not files: print("[X] 未找到支持的文件"); sys.exit(1)
    print(f"   找到 {len(files)} 个文件")

    # 初始化引擎
    print(f"\n[*] 初始化引擎...")
    db = Database(os.path.join(args.output, "batch_ocr.db"))
    # config.yaml 控制是否启用各 OCR 引擎
    ocr_eng_cfg = (cfg.get("ocr", {}) or {}).get("engines", {}) or {}
    rapid_enabled = (ocr_eng_cfg.get("rapid", {}) or {}).get("enabled", True)
    glm_enabled   = (ocr_eng_cfg.get("glm", {})   or {}).get("enabled", True)
    rapid_conf_thresh = float((ocr_eng_cfg.get("rapid", {}) or {}).get("confidence_threshold", 0.0) or 0.0)

    # ── RapidOCR（本地兜底引擎）──
    # 构造失败（依赖缺失 / 版本不兼容 / 模型缓存损坏等）不再抛异常，
    # 而是降级为“不可用”，让 GLM 主力引擎继续工作，避免整个管线崩溃。
    rapid = None
    if rapid_enabled:
        try:
            rapid = RapidOCREngine(confidence_threshold=rapid_conf_thresh)
        except Exception as e:  # 极端兜底：构造器本身意外抛异常时也不让进程挂掉
            logger.error(f"RapidOCR 引擎构造异常: {e}", exc_info=True)
            rapid = None

    # ── 从 model_cards.json 读取模型配置 ──
    glm = None
    cards = _load_model_cards()
    if glm_enabled:
        try:
            glm = GLMOCREngine()
            if cards:
                # OCR 槽位
                ocr_card = _find_card_by_slot(cards, "ocr", "visual")
                if ocr_card and not ocr_card.get("is_local") and ocr_card.get("api_key"):
                    glm = GLMOCREngine(
                        api_key=ocr_card["api_key"],
                        base_url=ocr_card.get("base_url"),
                        model=ocr_card.get("model_id") or None,
                        qpm=ocr_card.get("extra", {}).get("qpm", 60),
                        max_concurrent=ocr_card.get("extra", {}).get("max_concurrent", 2))
                elif ocr_card and ocr_card.get("is_local"):
                    glm = None  # 用默认的 RapidOCR 兜底
        except Exception as e:
            logger.error(f"GLM 引擎构造异常: {e}", exc_info=True)
            glm = None

    ocr = OCREngineRouter(rapid, glm)

    # ── 引擎可用性（供状态展示与优雅退出判断）──
    rapid_ok = rapid is not None and getattr(rapid, "available", False)
    glm_ok = glm is not None and getattr(glm, "available", False)
    if rapid is not None and not rapid_ok and rapid.init_error:
        etype, emsg = rapid.init_error
        print(f"   [X] RapidOCR 不可用（{etype}）：{emsg}（将仅靠 GLM 主力引擎）", flush=True)
    else:
        print(f"   RapidOCR: {'就绪' if rapid_ok else ('未启用' if not rapid_enabled else '不可用')}", flush=True)
    print(f"   GLM: {'就绪' if glm_ok else '未启用/未配置APIKey'}", flush=True)
    print(f"   环节: {' → '.join(stages)}", flush=True)

    # ── 没有任何可用 OCR 引擎：给出明确、可操作的诊断后优雅退出 ──
    if not rapid_ok and not glm_ok:
        print("\n[!] 没有可用的 OCR 引擎，无法继续处理：", flush=True)
        print("    · RapidOCR 未安装/初始化失败 → 运行：pip install rapidocr-onnxruntime", flush=True)
        print("      若怀疑模型缓存损坏，可删除 RapidOCR 模型缓存目录后重试", flush=True)
        print("      （默认缓存位于用户目录下的 .cache/rapidocr_onnxruntime 或模型默认路径）。", flush=True)
        print("    · GLM-OCR 未配置 API Key → 在 GUI 模型配置中填入 GLM_API_KEY，", flush=True)
        print("      或在 config.yaml 将 ocr.engines.glm.enabled 设为 true 并配置环境变量 GLM_API_KEY。", flush=True)
        sys.exit(2)
    trans_mode = "自动" if args.auto_translate else ("开" if args.translate else "关")
    print(f"   翻译: {trans_mode}  校订: {'关' if args.noclean else '开'}")

    # AI
    need_ai = "translate" in stages or "proofread" in stages
    ai_processor = None
    translate_processor = None
    if need_ai:
        gp = os.path.join(os.path.dirname(__file__), "glossary", "default.yaml")

        # 校订槽位
        prf_card = _find_card_by_slot(cards, "proofread", "text") if cards else None
        if prf_card:
            ai_processor = DeepSeekProcessor(
                api_key=prf_card.get("api_key"),
                base_url=prf_card.get("base_url", "https://api.deepseek.com"),
                model=prf_card.get("model_id", "deepseek-chat"),
                glossary=GlossaryManager(gp), db=db,
                qpm=prf_card.get("extra", {}).get("qpm", 60))
        else:
            # 兼容旧 .env
            ds_model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
            ai_processor = DeepSeekProcessor(
                model=ds_model, glossary=GlossaryManager(gp), db=db)
        print(f"   校订 ({prf_card['name'] if prf_card else 'DeepSeek'}): "
              f"{'就绪' if ai_processor.available else '未配置APIKey'}")

        # 翻译槽位
        tr_card = _find_card_by_slot(cards, "translate", "text") if cards else None
        if tr_card and tr_card.get("api_key"):
            translate_processor = DeepSeekProcessor(
                api_key=tr_card["api_key"],
                base_url=tr_card.get("base_url", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
                model=tr_card.get("model_id", "qwen-mt-plus"),
                glossary=GlossaryManager(gp), db=db,
                qpm=tr_card.get("extra", {}).get("qpm", 60))
            print(f"   翻译 ({tr_card['name']}): "
                  f"{'就绪' if translate_processor.available else '未配置APIKey'}")
        elif tr_card and not tr_card.get("api_key"):
            # 卡片选了但未配 API Key：尝试 .env 兜底
            qwen_key = os.getenv("QWEN_MT_API_KEY")
            if qwen_key:
                qwen_model = os.getenv("QWEN_MT_MODEL", tr_card.get("model_id", "qwen-mt-plus"))
                qwen_url  = os.getenv("QWEN_MT_BASE_URL",
                                      tr_card.get("base_url",
                                                  "https://dashscope.aliyuncs.com/compatible-mode/v1"))
                translate_processor = DeepSeekProcessor(
                    api_key=qwen_key, base_url=qwen_url,
                    model=qwen_model, glossary=GlossaryManager(gp), db=db)
                print(f"   翻译 ({tr_card['name']}) [env]: "
                      f"{'就绪' if translate_processor.available else '未配置APIKey'}")
            else:
                print(f"   [X] 翻译 ({tr_card['name']}): 未配置 API Key,翻译将不可用")
                translate_processor = None
        else:
            # 兼容旧 .env
            qwen_key = os.getenv("QWEN_MT_API_KEY")
            if qwen_key:
                qwen_model = os.getenv("QWEN_MT_MODEL", "qwen-mt-plus")
                qwen_url  = os.getenv("QWEN_MT_BASE_URL",
                                     "https://dashscope.aliyuncs.com/compatible-mode/v1")
                translate_processor = DeepSeekProcessor(
                    api_key=qwen_key, base_url=qwen_url,
                    model=qwen_model, glossary=GlossaryManager(gp), db=db)
                print(f"   Qwen-MT ({qwen_model}): "
                      f"{'就绪' if translate_processor.available else '未配置APIKey'}")
            else:
                print(f"   [X] 翻译: 未配置 Qwen-MT API Key,翻译将不可用")
                translate_processor = None

    # 智能判断：--auto-translate 时启用外文自动翻译（标准流程）
    # 自定义模式：stages 由用户明确选择，flag 不篡改列表
    auto_translate = args.auto_translate and "recognize" in stages

    # 环节摘要（含 auto 标注）
    stage_desc = stages.copy()
    if auto_translate and "translate" not in stage_desc:
        stage_desc.append("(*翻译)")  # 仅作标注，不改列表

    ensure_dir(args.output)

    ensure_dir(args.output)

    # 输出格式摘要
    fmt_desc = ", ".join(sorted(formats))
    extra = []
    if args.clean_pdf: extra.append("排版PDF")
    print(f"\n[>] 输出: {fmt_desc}" + (f" + {', '.join(extra)}" if extra else ""))
    print(f"    排版PDF: {'开' if args.clean_pdf else '关'}  目录: {os.path.abspath(args.output)}/")
    print(f"    环节: {' → '.join(stage_desc)}  并发: {args.workers}")
    print(f"    共 {len(files)} 个文件\n")

    # v4.2.2 — 资源记账：生成 run_id 并登记开始
    global _CURRENT_RUN_ID
    _CURRENT_RUN_ID = uuid.uuid4().hex[:12]
    db.start_run(_CURRENT_RUN_ID,
                 cli_args={"input": args.input, "output": args.output,
                           "translate": args.translate, "noclean": args.noclean,
                           "clean_pdf": args.clean_pdf, "formats": sorted(formats),
                           "workers": args.workers, "force": args.force},
                 stages=stages, file_count=len(files))
    print(f"    本次运行 ID: {_CURRENT_RUN_ID}")

    tm = Timer().start()
    err_cfg = (cfg.get("error_handling", {}) or {})
    results = run_workflow(db, ocr, files, args.output, stages=stages,
                           ai_processor=ai_processor, translate_processor=translate_processor,
                           clean_pdf=args.clean_pdf,
                           formats=formats, force=args.force, workers=args.workers,
                           max_retries=int(err_cfg.get("page_max_retries", 2) or 2),
                           report_failed_pages=bool(err_cfg.get("report_failed_pages", True)),
                           force_ocr=args.force_ocr, auto_translate=auto_translate,
                           noclean=args.noclean, batch_size=args.batch_size)
    elapsed = tm.elapsed_str()
    elapsed_sec = tm.elapsed()
    st = db.get_stats()

    # 收尾前最后一次 flush（防止 _run_ai 异常路径留下未写 usage）
    _flush_ocr_usage(db, ocr)
    if ai_processor: _flush_ai_usage(db, ai_processor, default_stage="proofread")
    if translate_processor: _flush_ai_usage(db, translate_processor, default_stage="translate")

    # 判定运行状态
    any_error = any(r.get("error") for r in results)
    any_done = any(not r.get("error") and not r.get("skipped") for r in results)
    if any_error and any_done:
        run_status = "partial"
    elif any_error and not any_done:
        run_status = "error"
    else:
        run_status = "ok"
    db.finish_run(_CURRENT_RUN_ID, run_status)

    print(f"\n{'=' * 60}")
    print(f"  处理完成！")
    print(f"{'=' * 60}")
    print(f"  [*] 耗时: {elapsed}")
    print(f"  [#] 文件: {st['total_files']}  成功: {st['done_files']}  失败: {st['error_files']}")
    print(f"  [=] 页面: {st['done_pages']}/{st['total_pages']}")
    print(f"  [>] 输出目录: {os.path.abspath(args.output)}/")

    # v4.2.2 资源消耗汇总
    usage_report_path = _print_usage_summary(db, _CURRENT_RUN_ID, args.output, elapsed_str=elapsed)

    # 输出文件清单 — 从结果中直接取
    print(f"\n  ── 输出文件 ──")
    for r in results:
        if r.get("error"): continue
        fn = Path(r.get("file", "")).stem
        if not fn: continue
        out = r.get("output", {})
        if isinstance(out, dict) and out.get("status") == "skipped":
            print(f"    ⏭ {fn}: 已跳过（之前已完成）")
            continue
        shown = False
        for key, label in [("txt", "TXT"), ("md", "Markdown"), ("pdf", "可搜索PDF"), ("clean_pdf", "排版PDF"), ("report", "报告")]:
            p = out.get(key) if isinstance(out, dict) else None
            if p:
                size_str = ""
                try: size_str = f" ({Path(p).stat().st_size / 1024 / 1024:.1f} MB)" if os.path.exists(p) else ""
                except: pass
                print(f"    📄 {label}: {p}{size_str}")
                shown = True
        if not shown:
            print(f"    ❌ {fn}: 无输出文件")
    print(f"{'=' * 60}\n")

    errs = [r for r in results if r.get("error")]
    if errs:
        print("[!] 失败文件:")
        for r in errs: print(f"   - {Path(r['file']).name}: {r['error']}")
    db.close()


if __name__ == "__main__":
    main()
