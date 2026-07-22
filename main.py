"""批量 OCR 处理系统 — OCR 识别与 Markdown 输出。"""

import hashlib
import os, sys, time, logging, argparse, json as _json, threading, uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED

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
from core.mineru_ocr_adapter import MinerUOCREngine
from core.paddleocr_vl_adapter import PaddleOCRVLEngine
from core.ocr_router import OCREngineRouter
from core.pdf_utils import (get_pdf_page_count, pdf_to_images, image_to_array,
                             analyze_pdf_text_layer, extract_pdf_text_pages)
from core.preprocessor import preprocess_image, is_low_quality_image
from core.output_manager import save_markdown_output
from core.utils import setup_logging, ensure_dir, Timer

logger = logging.getLogger(__name__)

# ─── 状态输出 ──────────────────────────────────────────────
def _status(**kw):
    print(f"[STATUS] {_json.dumps(kw, ensure_ascii=False)}", flush=True)


# ─── v4.2.2 资源记账：run_id 全局 ──────────────────────────
# main() 启动时生成一次（uuid4），用 _flush_usage 把 OCR 累积的 usage 写入 DB。
# 多文件并发场景下每文件末尾 flush 一次，避免 usage_log 无限堆积。
_CURRENT_RUN_ID = None

def _flush_ocr_usage(db, ocr, fid=None):
    """从 OCR router 取走累积的 usage_log，整批写入 db.usage_calls。\n    返回写入条数。fid 用于把 usage 关联到具体文件（外层调时传）。\n    """
    if ocr is None:
        return 0
    if not hasattr(ocr, "take_usage"):
        logger.warning(f"{type(ocr).__name__} 未实现 take_usage()，本次 OCR 调用不会记账")
        return 0
    items = ocr.take_usage()
    if not items:
        return 0
    rows = []
    for m in items:
        rows.append({
            "run_id": _CURRENT_RUN_ID,
            "file_id": m.get("file_id", fid),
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
        })
    db.add_usage_calls_batch(rows)
    return len(rows)


def _thread_local_ocr_router(base):
    """为当前 worker 线程构建主 router 的镜像，用于多 worker 并发 OCR。

    RapidOCR 不保证线程安全（见 core/ocr_engine.py 类注释：多 worker 应各自
    create_engine()），因此把主 router 中的 RapidOCR 替换为本线程独立创建的
    实例；GLM/MinerU/PaddleOCR-VL 为网络/服务端引擎，继续与主 router 共享
    （共享同一限流器才能保持 QPM/并发限制有效）。
    用量记账列表与主 router 共享同一 list/lock，_flush_ocr_usage() 经主
    router 的 take_usage() 仍能收集到本线程记录的 RapidOCR 明细。
    """
    base_rapid = getattr(base, "rapid", None)
    if base_rapid is None or not isinstance(base, OCREngineRouter):
        return base
    local_rapid = RapidOCREngine.create_engine()
    local_rapid.confidence_threshold = getattr(base_rapid, "confidence_threshold", 0.0)
    primary = local_rapid if base.primary is base_rapid else base.primary
    fallbacks = [(eid, local_rapid if eng is base_rapid else eng)
                 for eid, eng in base._fallbacks]
    clone = OCREngineRouter(
        rapid_engine=local_rapid,
        primary_engine=primary,
        primary_engine_id=base.primary_engine_id,
        fallback_engines=fallbacks,
    )
    # 与主 router 共享用量记账存储，由主 router 统一 take_usage()
    clone._fallback_usage = base._fallback_usage
    clone._fallback_lock = base._fallback_lock
    return clone


# ═══════════════════════════════════════════════════════════
#  环节一：文本识别
# ═══════════════════════════════════════════════════════════
def _is_blank_page(img, threshold=0.995) -> bool:
    """检测图片是否为空白页（白色像素占比超过 threshold）。
    
    避免对空白页走完整 fallback 链浪费时间。
    用 200x200 缩略图采样，threshold 0.995 确保只有几乎全白的页才被跳过。
    """
    try:
        from PIL import Image as _PILImage
        if isinstance(img, _PILImage.Image):
            pil_img = img
        else:
            import numpy as np
            pil_img = _PILImage.fromarray(img)
        
        # 缩小到 200x200 快速检测
        small = pil_img.convert('L').resize((200, 200))
        pixels = list(small.getdata())
        white_count = sum(1 for p in pixels if p > 240)
        white_ratio = white_count / len(pixels)
        return white_ratio >= threshold
    except Exception:
        return False  # 检测失败不拦截


def run_recognize(db, ocr, filepath, output_dir, max_retries=2, force=False, force_ocr=False, ocr_workers=1):
    """文本识别 — 扫描件走OCR，可复制件直接抽取文本层；force_ocr=True 时强制走硬识别。返回 (file_id, pages_text, stats_dict)"""
    file_type = get_file_type(filepath)
    filename = Path(filepath).stem
    fr = db.add_file(filepath)
    fid = fr["id"]

    expected_pages = fr.get("total_pages") or (1 if file_type != "pdf" else 0)
    if file_type == "pdf" and not expected_pages:
        try:
            expected_pages = get_pdf_page_count(filepath)
        except Exception:
            expected_pages = 0

    if db.is_stage_done(fid, "recognize") and not force:
        dps = db.get_done_pages(fid)
        if not expected_pages or len(dps) >= expected_pages:
            pages = [f"--- 第{p['page_num']}页 ---\n{(p.get('ocr_text') or '')}" for p in dps]
            return fid, pages, {"pages": len(dps), "engine": dps[0].get("ocr_engine","") if dps else "cached", "time": "0s"}

    db.update_file_status(fid, "processing")
    db.reset_processed(fid)
    db.add_log(fid, "INFO", f"文本识别: {filepath}")
    if hasattr(ocr, "set_usage_context"):
        ocr.set_usage_context(fid)

    all_text, error_pages = [], []
    fb_pages, sfb_pages, nfb_pages, page_errs = [], [], [], []
    tli = None; total_pages = 0; render_dpi = "N/A"; ocr_times = []
    used_engine = getattr(ocr, "primary_engine_id", "rapid")

    try:
        if file_type == "pdf":
            total_pages = get_pdf_page_count(filepath)
            db.update_file_pages(fid, total_pages)

            try: tli = analyze_pdf_text_layer(filepath)
            except Exception as e:
                logger.warning(f"PDF文本层预检失败，默认走OCR: {e}")
                tli = {"total_pages": total_pages, "sampled_pages": 0, "text_pages": 0,
                       "text_ratio": 0, "needs_ocr": True, "reason": "preflight_failed"}

            if force_ocr:
                tli["needs_ocr"] = True
                tli["reason"] = "force_ocr"

            if ocr and hasattr(ocr, "get_recommended_dpi"):
                render_dpi = ocr.get_recommended_dpi(total_pages)
            else:
                render_dpi = 150 if total_pages > 300 else (200 if total_pages > 100 else 300)
            if tli and tli.get("text_ratio", 0) > 0.3:
                render_dpi = max(144, render_dpi - 56)

            for pn in range(1, total_pages + 1): db.add_page(fid, pn)
            _status(file=filename, pages=f"0/{total_pages}", stage="预检",
                    scan=tli.get("reason", "unknown"), text_ratio=tli.get("text_ratio", 0), dpi=render_dpi)
            db.add_log(fid, "INFO", f"预检: {tli.get('reason', 'unknown')}, 文本比例={tli.get('text_ratio', 0)}")

            text_layer_pages = None
            if tli and not tli.get("needs_ocr", True) and not force:
                text_layer_pages = extract_pdf_text_pages(filepath)
                if any(not item.get("has_text") for item in text_layer_pages):
                    tli["needs_ocr"] = True
                    tli["reason"] = "mixed_text_image_pdf"

            if tli and not tli.get("needs_ocr", True) and not force:
                t0 = time.time(); pdf_times = []
                for item in text_layer_pages or []:
                    if _skip_requested():
                        _clear_skip_signal()  # 消费信号：本次只跳过当前这一个文件
                        db.update_file_status(fid, "skipped")
                        db.add_log(fid, "WARNING", "用户请求跳过此文件（文字抽取阶段）")
                        return fid, all_text, {"pages": total_pages, "errors": error_pages,
                                                "engine": "pdf_text", "skipped": True}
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
                rendered_pages = set()

                ocr_lock = threading.Lock()
                completed_ocr = 0
                ocr_workers = (
                    1
                    if getattr(ocr, "requires_single_worker", False)
                    else ocr_workers
                )
                _tls_ocr = threading.local()

                def _thread_ocr():
                    """多 worker 并发时每个 worker 线程用独立 router 实例（内含独立
                    RapidOCR，见 core/ocr_engine.py 线程安全约束）；单 worker 时
                    直接返回共享 router，行为不变。"""
                    if ocr_workers <= 1:
                        return ocr
                    inst = getattr(_tls_ocr, "router", None)
                    if inst is None:
                        inst = _thread_local_ocr_router(ocr)
                        _tls_ocr.router = inst
                    return inst

                def _ocr_worker(pn, img):
                    # 空白页检测：白色像素占比 >98% 直接跳过，不走 OCR
                    if _is_blank_page(img):
                        with ocr_lock:
                            db.update_page(fid, pn, ocr_status='done',
                                          ocr_engine='blank_skip',
                                          ocr_text='', ocr_md_text='')
                            completed_ocr += 1
                        logger.info("空白页跳过: page=%d", pn)
                        return {"page_num": pn, "text": "",
                                "md_raw": "", "confidence": 1.0,
                                "words": [], "engine": "blank_skip",
                                "error_msg": None, "ok": True}
                    
                    im = preprocess_image(img) if is_low_quality_image(img) else img
                    # usage 上下文记在主 router 上（take_usage 按线程 id 映射 file_id）；
                    # 识别调用走本线程独立实例，避免 RapidOCR 跨线程共享
                    if hasattr(ocr, "set_usage_context"):
                        ocr.set_usage_context(fid)
                    worker_ocr = _thread_ocr()
                    for att in range(max_retries + 1):
                        try:
                            res = worker_ocr.ocr_image(im)
                            if res.get("text"):
                                eng = res.get("engine", "rapid")
                                fb = _fb(fid, pn, res, eng, db,
                                         fb_pages, sfb_pages, nfb_pages, page_errs)
                                return {
                                    "page_num": pn, "text": res["text"],
                                    "md_raw": res.get("md_raw", ""),
                                    "confidence": res.get("confidence", 0),
                                    "words": res.get("words", []),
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
                skip_flag = {"skip": False}
                # 流式取页 + 有界窗口提交：在途页图像最多 max_inflight 张，
                # 避免旧实现把整本 PDF 攒进 ocr_tasks 导致大 PDF 内存暴涨
                max_inflight = max(1, ocr_workers * 2)
                ocr_planned = len(pnums)   # 进度分母：计划 OCR 的页数
                with ThreadPoolExecutor(max_workers=ocr_workers) as ocr_pool:
                    futs = {}
                    page_iter = pdf_to_images(filepath, dpi=render_dpi)
                    exhausted = False
                    while True:
                        # 窗口有空位且页未取尽：从生成器取一页立即提交
                        if not exhausted and len(futs) < max_inflight:
                            try:
                                pn, img = next(page_iter)
                            except StopIteration:
                                exhausted = True
                                continue
                            rendered_pages.add(pn)
                            if pn not in pnums:
                                pd = db.get_page(fid, pn)
                                if pd and pd.get("ocr_text"):
                                    all_text.append(f"--- 第{pn}页 ---\n{pd['ocr_text']}")
                                continue
                            futs[ocr_pool.submit(_ocr_worker, pn, img)] = pn
                            continue
                        # 窗口满或页已取尽：先消费已完成结果，腾出窗口再继续取页
                        if not futs:
                            break
                        done, _ = wait(list(futs.keys()), return_when=FIRST_COMPLETED)
                        for fut in done:
                            futs.pop(fut, None)
                            if _skip_requested():
                                _clear_skip_signal()  # 消费信号：本次只跳过当前这一个文件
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
                                        engine=r.get("engine"), words=r.get("words", []),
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
                                        pages=f"{completed_ocr}/{ocr_planned}",
                                        stage="文本识别",
                                        engine=used_engine,
                                        err=len(error_pages),
                                        dpi=render_dpi)
                        if skip_flag["skip"]:
                            break

                    if skip_flag["skip"]:
                        # 提前结束：显式关闭生成器，释放未渲染页与 PDF 句柄
                        try:
                            page_iter.close()
                        except Exception:
                            pass
                    else:
                        # 生成器耗尽后才能确定哪些页渲染失败（与原有逻辑一致）
                        missing_pages = set(range(1, total_pages + 1)) - rendered_pages
                        for pn in sorted(missing_pages):
                            error_pages.append(pn)
                            db.update_page_ocr(fid, pn, "error", error_msg="pdf_render_failed")
                            results_by_page[pn] = {
                                "text": "", "ok": False, "page_num": pn,
                                "error_msg": "pdf_render_failed"
                            }
                            page_errs.append({"page": pn, "type": "pdf_render_failed",
                                              "reason": "PDF页面无法渲染", "fallback": "none"})
                            db.increment_processed(fid)

                for pn in sorted(results_by_page.keys()):
                    r = results_by_page[pn]
                    if r.get("ok"):
                        all_text.append(f"--- 第{pn}页 ---\n{r['text']}")
                    else:
                        all_text.append(f"--- 第{pn}页 [识别失败] ---\n")

                if skip_flag["skip"]:
                    db.update_file_status(fid, "skipped")
                    db.add_log(fid, "WARNING", "用户请求跳过此文件")
                    return fid, all_text, {"pages": total_pages, "errors": error_pages,
                                            "engine": used_engine, "skipped": True}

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

        if error_pages:
            db.update_file_status(fid, "error", error_msg=f"recognize failed pages: {error_pages}")
            db.mark_stage(fid, "recognize", "error")
        else:
            db.update_file_status(fid, "done")
            db.mark_stage(fid, "recognize", "done")

    except Exception as e:
        logger.error(f"文本识别异常: {e}", exc_info=True)
        db.update_file_status(fid, "error", error_msg=f"run_recognize: {e}")
        db.mark_stage(fid, "recognize", "error")
        db.add_log(fid, "ERROR", f"文本识别中断: {e}")
        _flush_ocr_usage(db, ocr, fid=fid)
        return fid, all_text, {"pages": total_pages, "errors": error_pages, "engine": used_engine,
                                "fatal_error": str(e)}

    _flush_ocr_usage(db, ocr, fid=fid)

    return fid, all_text, {"pages": total_pages, "errors": error_pages, "engine": used_engine}


def _fb(fid, pn, result, eng, db, fb_p, sf_p, nf_p, pe):
    """Record generic primary-engine fallback information."""
    if not result.get("fallback_from"): return None
    source = result.get("fallback_from") or "unknown"
    et = result.get("fallback_error_type") or "unknown"
    reason = result.get("fallback_reason") or ""
    fb_p.append(pn)
    if et == "sensitive_content": sf_p.append(pn)
    if et in ("network_error", "network_timeout"): nf_p.append(pn)
    msg = f"{source}→{eng}: {et}"
    db.add_log(fid, "WARNING", f"第{pn}页 {msg}")
    pe.append({"page": pn, "type": et, "reason": reason, "fallback": eng})
    return msg


# ═══════════════════════════════════════════════════════════
#  环节二：文档生成
# ═══════════════════════════════════════════════════════════
def run_output(db, filepath, output_dir, force=False, output_name=None):
    """只生成 Markdown 输出。"""
    filename = Path(filepath).stem
    fr = db.add_file(filepath)
    fid = fr["id"]

    db.add_log(fid, "INFO", f"文档生成: {filepath}")
    _status(file=filename, stage="文档生成", step="开始")

    dps = db.get_all_pages(fid) if hasattr(db, "get_all_pages") else db.get_done_pages(fid)
    try:
        md = save_markdown_output(output_dir, output_name or filename, dps)
        _status(file=filename, stage="文档生成", step="Markdown", conf="100%")
    except Exception as e:
        db.mark_stage(fid, "output", "error")
        db.add_log(fid, "ERROR", f"Markdown输出失败: {e}")
        db.update_file_status(fid, "error", error_msg=f"run_output: {e}")
        return fid, {"md": None, "generated": [], "error": str(e)}

    db.mark_stage(fid, "output", "done")
    db.add_log(fid, "INFO", f"文档生成完成: {Path(md).name}")
    return fid, {"md": md, "generated": [md]}


# ═══════════════════════════════════════════════════════════
#  批量工作流
# ═══════════════════════════════════════════════════════════
def run_workflow(db, ocr, files, output_dir, stages=None,
                 force=False, workers=1,
                 max_retries=2, report_failed_pages=True, force_ocr=False, ocr_workers=1):
    """批量执行环节 — 每个文件依次经过指定 stages"""
    stages = stages or ["recognize", "output"]
    results = []
    stem_counts = {}
    for path in files:
        stem = Path(path).stem.casefold()
        stem_counts[stem] = stem_counts.get(stem, 0) + 1

    def output_name(fp):
        stem = Path(fp).stem
        if stem_counts.get(stem.casefold(), 0) <= 1:
            return stem
        suffix = hashlib.sha1(str(Path(fp).resolve()).encode("utf-8")).hexdigest()[:8]
        return f"{stem}_{suffix}"

    total_pages = 0
    file_page_counts = {}
    for f in files:
        try:
            count = get_pdf_page_count(f) if get_file_type(f) == "pdf" else 1
        except Exception:
            count = 1
        file_page_counts[f] = max(1, count)
        total_pages += file_page_counts[f]

    def do(fp):
        if _skip_requested():
            _clear_skip_signal()
            print(f"  [SKIP] 跳过文件: {Path(fp).name}", flush=True)
            _status(file=Path(fp).name, stage="跳过", batch=f"{files.index(fp)+1}/{len(files)}")
            return {"file": fp, "skipped": True}

        _status(file=Path(fp).name, stage="开始", batch=f"{files.index(fp)+1}/{len(files)}")
        fr = {}
        for st in stages:
            if _skip_requested():
                _clear_skip_signal()
                print(f"  [SKIP] 跳过文件（环节{st}中）: {Path(fp).name}", flush=True)
                fr[st] = "skipped_by_user"
                break
            if st == "recognize":
                fid, _, stats = run_recognize(db, ocr, fp, output_dir,
                                               max_retries=max_retries, force=force,
                                               force_ocr=force_ocr, ocr_workers=ocr_workers)
                fr["recognize"] = stats
                if stats.get("skipped"):
                    print(f"  [SKIP] 文件已被跳过，跳过后续环节: {Path(fp).name}", flush=True)
                    break
                if stats.get("fatal_error"):
                    fr["error"] = stats["fatal_error"]
                    break
                if stats.get("errors"):
                    fr["partial"] = True
            elif st == "output":
                _, res = run_output(db, fp, output_dir, force=force,
                                    output_name=output_name(fp))
                fr["output"] = res
                if res.get("error"):
                    fr["error"] = res["error"]
        return {"file": fp, **fr}

    if workers <= 1:
        with tqdm(total=total_pages, desc="处理进度", unit="页") as pbar:
            for fp in files:
                results.append(do(fp))
                pbar.update(file_page_counts.get(fp, 1))
    else:
        with tqdm(total=total_pages, desc="处理进度", unit="页") as pbar:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(do, fp): fp for fp in files}
                for fut in as_completed(futs):
                    try: results.append(fut.result())
                    except Exception as e: results.append({"file": futs[fut], "error": str(e)})
                    fp = futs[fut]
                    pbar.update(file_page_counts.get(fp, 1))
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
    """加载 config.yaml —— 系统行为参数。"""
    cfg_path = os.path.join(os.path.dirname(__file__), "config.yaml")
    defaults = {
        "ocr": {
            "engines": {
                "rapid": {"enabled": True, "confidence_threshold": 0.0},
                "glm":   {"enabled": True},
                "paddleocr_vl": {"enabled": True},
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


def _resolve_ocr_card(cards, requested_card_id=None):
    """Resolve an OCR card without silently substituting another selection."""
    source = "--ocr-card" if requested_card_id is not None else "model_cards.json:slots.ocr"
    card_id = requested_card_id
    if card_id is None:
        card_id = ((cards or {}).get("slots", {}) or {}).get("ocr")
    card_id = str(card_id or "").strip()
    if not card_id:
        raise ValueError(f"{source} 未指定 OCR 模型卡")

    card = next(
        (item for item in (cards or {}).get("visual_cards", []) if item.get("id") == card_id),
        None,
    )
    if card is None:
        available = ", ".join(
            str(item.get("id"))
            for item in (cards or {}).get("visual_cards", [])
            if item.get("id")
        ) or "无"
        raise ValueError(f"{source} 指定了无效 OCR 模型卡 {card_id!r}；可用值: {available}")
    return card, source


def _format_ocr_config_summary(engine_meta, ocr, rapid_ok, paddle_ok=None):
    """Return the non-secret runtime OCR configuration shown in console and logs."""
    card = engine_meta["card"]
    return (
        f"source={engine_meta['config_source']} "
        f"card_id={card.get('id') or '-'} "
        f"card_name={card.get('name') or '-'} "
        f"model_id={card.get('model_id') or '-'} "
        f"primary={ocr.primary_engine_id} "
        f"paddle_fallback={'ready' if paddle_ok else 'unavailable'} "
        f"rapid_fallback={'ready' if rapid_ok else 'unavailable'}"
    )


def _create_ocr_router(ocr_eng_cfg, cards, requested_card_id=None):
    """Create the selected OCR primary with a full fallback chain.

    Fallback order is always: GLM → MinerU → PaddleOCR-VL → Rapid.
    The selected primary is removed from the fallback list; the rest
    are tried in order when the primary (or a prior fallback) fails.
    """
    card, config_source = _resolve_ocr_card(cards, requested_card_id)
    card_id = card["id"]
    rapid_cfg = (ocr_eng_cfg.get("rapid", {}) or {})
    glm_cfg = (ocr_eng_cfg.get("glm", {}) or {})
    paddle_cfg = (ocr_eng_cfg.get("paddleocr_vl", {}) or {})
    rapid_enabled = rapid_cfg.get("enabled", True)
    paddle_enabled = paddle_cfg.get("enabled", True)
    glm_enabled = glm_cfg.get("enabled", True)

    # --- Build all engines by card id ---
    engine_map: dict[str, tuple[str, Any]] = {}  # id -> (engine_id, engine_obj)

    # Rapid (always first to construct, cheap local engine)
    rapid = None
    if rapid_enabled:
        try:
            rapid = RapidOCREngine(
                confidence_threshold=float(rapid_cfg.get("confidence_threshold", 0.0) or 0.0)
            )
            engine_map["rapid-ocr"] = ("rapid", rapid)
        except Exception as exc:
            logger.error("RapidOCR engine construction failed: %s", exc, exc_info=True)

    # GLM
    glm_engine = None
    if glm_enabled:
        glm_card = next(
            (c for c in (cards or {}).get("visual_cards", []) if c.get("id") == "glm-ocr"),
            None,
        )
        if glm_card and glm_card.get("api_key"):
            try:
                glm_engine = GLMOCREngine(
                    api_key=glm_card.get("api_key") or None,
                    base_url=glm_card.get("base_url") or None,
                    model=glm_card.get("model_id") or None,
                    qpm=glm_card.get("extra", {}).get("qpm", 60),
                    max_concurrent=glm_card.get("extra", {}).get("max_concurrent", 2),
                )
                engine_map["glm-ocr"] = ("glm", glm_engine)
            except Exception as exc:
                logger.error("GLM OCR engine construction failed: %s", exc, exc_info=True)

    # MinerU（支持 mineru 和 mineru-pipeline 两张卡片）
    mineru_card = next(
        (c for c in (cards or {}).get("visual_cards", [])
         if c.get("id") in ("mineru", "mineru-pipeline")),
        None,
    )
    # 优先用用户选中的 MinerU 卡片（决定 backend 是 hybrid-engine 还是 pipeline）
    selected_mineru_card = next(
        (c for c in (cards or {}).get("visual_cards", [])
         if card_id == c.get("id") and card_id in ("mineru", "mineru-pipeline")),
        None,
    )
    effective_mineru_card = selected_mineru_card or mineru_card
    if effective_mineru_card:
        try:
            mineru_engine = MinerUOCREngine(effective_mineru_card)
            engine_map["mineru"] = ("mineru", mineru_engine)
            engine_map["mineru-pipeline"] = ("mineru", mineru_engine)
        except Exception as exc:
            logger.error("MinerU engine construction failed: %s", exc, exc_info=True)

    # PaddleOCR-VL
    paddle = None
    if paddle_enabled:
        paddle_card = next(
            (c for c in (cards or {}).get("visual_cards", [])
             if c.get("id") in {"paddleocr-vl", "paddleocr-vl-1.5"}),
            None,
        )
        if paddle_card:
            try:
                paddle = PaddleOCRVLEngine(paddle_card)
                engine_map[paddle_card["id"]] = ("paddleocr-vl", paddle)
            except Exception as exc:
                logger.error("PaddleOCR-VL engine construction failed: %s", exc, exc_info=True)

    # --- Resolve primary ---
    primary = None
    primary_id = "none"
    if card_id in engine_map:
        primary_id, primary = engine_map[card_id]
    elif rapid is not None:
        # If the selected card failed to construct, fall back to Rapid as primary
        primary = rapid
        primary_id = "rapid"

    # --- Build fallback chain: GLM → MinerU → PaddleOCR-VL → Rapid ---
    # (excluding the primary itself)
    fallback_order = ["glm-ocr", "mineru", "paddleocr-vl", "paddleocr-vl-1.5", "rapid-ocr"]
    fallback_engines: list[tuple[str, Any]] = []
    seen_ids: set[str] = set()
    for fid in fallback_order:
        if fid == card_id:
            continue  # skip primary
        if fid not in engine_map:
            logger.info("Fallback 引擎 %s 未配置或未构建成功，跳过", fid)
            continue
        eid, engine = engine_map[fid]
        if eid in seen_ids or engine is None:
            continue
        seen_ids.add(eid)
        is_available = getattr(engine, "available", True)
        if is_available:
            logger.info("Fallback 引擎 %s 已就绪", eid)
        else:
            logger.warning("Fallback 引擎 %s 不可用 (available=False)，仍加入链路以备恢复", eid)
        fallback_engines.append((eid, engine))

    return OCREngineRouter(
        rapid_engine=rapid,
        primary_engine=primary,
        primary_engine_id=primary_id,
        fallback_engines=fallback_engines,
    ), {
        "card": card,
        "config_source": config_source,
        "rapid_enabled": rapid_enabled,
        "paddle_enabled": paddle_enabled,
        "paddle": paddle,
    }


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
    """打印资源消耗汇总到 CLI，并把同样内容写成 markdown 报告。\n    返回报告文件路径（output/usage/{run_id}.md）。\n    """
    summary = db.get_run_summary(run_id)
    if not summary:
        print("  ── 资源消耗 ──（无数据）")
        return None
    run = summary["run"]
    by_engine = summary["by_engine"]
    calls_all = db.get_run_calls(run_id)

    engine_order = ["glm", "mineru", "paddleocr-vl", "rapid"]
    by_engine_sorted = sorted(by_engine, key=lambda x: engine_order.index(x["engine"]) if x["engine"] in engine_order else 99)
    err_by_engine = {}
    for c in calls_all:
        if c.get("status") == "error":
            err_by_engine[c["engine"]] = err_by_engine.get(c["engine"], 0) + 1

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
    p.add_argument("--force-ocr", action="store_true", help="强制硬识别，跳过可复制文本层（即使PDF有文字也走OCR）")
    p.add_argument("--ocr-card", help="本次运行使用的 OCR 模型卡 ID（默认读取 model_cards.json 的 slots.ocr）")
    p.add_argument("--formats", default="md", choices=["md"], help="输出格式: md")
    p.add_argument("--stages", default="recognize,output",
                   help="环节: recognize,output")
    args = p.parse_args()

    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    unknown_stages = sorted(set(stages) - {"recognize", "output"})
    if unknown_stages:
        p.error(f"未知环节: {', '.join(unknown_stages)}；可选值为 recognize,output")

    cfg = _load_config()
    log_level = (cfg.get("log", {}) or {}).get("level", "INFO")

    ff = (cfg.get("batch", {}) or {}).get("file_filter", {}) or {}
    file_filter_ext = set(ff.get("extensions") or [])
    file_filter_min = int(ff.get("min_size", 0) or 0)
    file_filter_max = int(ff.get("max_size", 1024000) or 1024000)
    default_workers = int((cfg.get("batch", {}) or {}).get("max_workers", 1) or 1)
    if args.workers is None:
        args.workers = default_workers

    log_dir = ensure_dir(os.path.join(args.output, "logs"))
    setup_logging(log_level, os.path.join(log_dir, "batch_ocr.log"))

    print("\n" + "=" * 60)
    print("  批量OCR处理系统 v4.0")
    print("=" * 60)

    print(f"\n[OK] 导入: {args.input}")
    try:
        files = scan_directory(args.input,
                                extensions=file_filter_ext or None,
                                min_size=file_filter_min,
                                max_size=file_filter_max)
    except FileNotFoundError as e: print(f"[X] {e}"); sys.exit(1)
    if not files: print("[X] 未找到支持的文件"); sys.exit(1)
    print(f"   找到 {len(files)} 个文件")

    print(f"\n[*] 初始化引擎...")
    db = Database(os.path.join(args.output, "batch_ocr.db"))
    cards = _load_model_cards()
    ocr_eng_cfg = (cfg.get("ocr", {}) or {}).get("engines", {}) or {}
    try:
        ocr, engine_meta = _create_ocr_router(
            ocr_eng_cfg, cards, requested_card_id=args.ocr_card
        )
    except ValueError as exc:
        logger.error("Invalid OCR model configuration: %s", exc)
        p.error(str(exc))

    rapid = ocr.rapid
    rapid_ok = rapid is not None and getattr(rapid, "available", False)
    paddle = engine_meta.get("paddle")
    paddle_ok = paddle is not None and getattr(paddle, "available", False)
    primary_ok = ocr.primary_available
    if rapid is not None and not rapid_ok and getattr(rapid, "init_error", None):
        etype, emsg = rapid.init_error
        print(f"   [X] RapidOCR 不可用（{etype}）：{emsg}", flush=True)
    else:
        print(f"   RapidOCR 兜底: {'就绪' if rapid_ok else ('未启用' if not engine_meta['rapid_enabled'] else '不可用')}", flush=True)
    print(f"   主引擎 {ocr.primary_engine_id}: {'就绪' if primary_ok else '配置不可用'}", flush=True)
    print(
        f"   PaddleOCR-VL fallback: {'ready' if paddle_ok else ('disabled' if not engine_meta['paddle_enabled'] else 'unavailable')}",
        flush=True,
    )
    config_summary = _format_ocr_config_summary(engine_meta, ocr, rapid_ok, paddle_ok)
    print(f"   模型配置: {config_summary}", flush=True)
    logger.info("OCR runtime configuration: %s", config_summary)
    print(f"   环节: {' → '.join(stages)}", flush=True)

    if not ocr.has_available_engine:
        print("\n[!] 没有可用的 OCR 引擎，无法继续处理：", flush=True)
        print("    · RapidOCR 未安装/初始化失败 → 运行：pip install rapidocr-onnxruntime", flush=True)
        print(f"    · 所选主引擎 {ocr.primary_engine_id} 配置或依赖不可用", flush=True)
        sys.exit(2)

    if paddle_ok and args.workers != 1:
        logger.info("PaddleOCR-VL requires a single OCR worker; overriding workers=%s to 1", args.workers)
        print("   PaddleOCR-VL requires one worker; using workers=1", flush=True)
        args.workers = 1

    ensure_dir(args.output)

    print(f"\n[>] 输出: Markdown")
    print(f"    目录: {os.path.abspath(args.output)}/")
    print(f"    环节: {' → '.join(stages)}  并发: {args.workers}")
    print(f"    共 {len(files)} 个文件\n")

    global _CURRENT_RUN_ID
    _CURRENT_RUN_ID = uuid.uuid4().hex[:12]
    db.start_run(_CURRENT_RUN_ID,
                 cli_args={"input": args.input, "output": args.output,
                           "formats": ["md"],
                           "workers": args.workers, "force": args.force},
                 stages=stages, file_count=len(files))
    print(f"    本次运行 ID: {_CURRENT_RUN_ID}")

    tm = Timer().start()
    err_cfg = (cfg.get("error_handling", {}) or {})
    results = run_workflow(db, ocr, files, args.output, stages=stages,
                           force=args.force, workers=args.workers,
                           max_retries=int(err_cfg.get("page_max_retries", 2) or 2),
                           report_failed_pages=bool(err_cfg.get("report_failed_pages", True)),
                           force_ocr=args.force_ocr,
                           ocr_workers=int((cfg.get("batch", {}) or {}).get("ocr_workers", 1) or 1))
    elapsed = tm.elapsed_str()
    elapsed_sec = tm.elapsed()
    st = db.get_stats()

    _flush_ocr_usage(db, ocr)

    any_error = any(r.get("error") for r in results)
    any_partial = any(r.get("partial") for r in results)
    any_done = any(not r.get("error") and not r.get("skipped") for r in results)
    if (any_error or any_partial) and any_done:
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

    usage_report_path = _print_usage_summary(db, _CURRENT_RUN_ID, args.output, elapsed_str=elapsed)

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
        for key, label in [("md", "Markdown")]:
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
