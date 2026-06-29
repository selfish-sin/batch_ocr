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
    db.add_log(fid, "INFO", f"文本识别: {filepath}")

    all_text, error_pages = [], []
    fb_pages, sfb_pages, nfb_pages, page_errs = [], [], [], []
    total_pages = 0; render_dpi = "N/A"; ocr_times = []; used_engine = "rapid"

    if file_type == "pdf":
        total_pages = get_pdf_page_count(filepath)
        db.update_file_pages(fid, total_pages)
        render_dpi = 150 if total_pages > 300 else (200 if total_pages > 100 else 300)
        for pn in range(1, total_pages + 1): db.add_page(fid, pn)

        tli = analyze_pdf_text_layer(filepath)
        _status(file=filename, pages=f"0/{total_pages}", stage="预检",
                scan=tli["reason"], text_ratio=tli["text_ratio"], dpi=render_dpi)
        db.add_log(fid, "INFO", f"预检: {tli['reason']}, 文本比例={tli['text_ratio']}")

        if not tli["needs_ocr"] and not force:
            for item in extract_pdf_text_pages(filepath):
                pn, txt = item["page_num"], item.get("text", "")
                db.update_page_ocr(fid, pn, "done", text=txt, confidence=1.0, engine="pdf_text", words=[])
                all_text.append(f"--- 第{pn}页 ---\n{txt}")
                db.increment_processed(fid)
                _status(file=filename, pages=f"{pn}/{total_pages}", stage="文本识别",
                        engine="pdf_text", conf="100%", dpi=render_dpi)
            db.add_log(fid, "INFO", "文本层抽取完成，跳过OCR")
            used_engine = "pdf_text"
        else:
            pnums = (set(range(1, total_pages + 1)) if force
                     else {p["page_num"] for p in db.get_pending_pages(fid)})
            for pn, img in pdf_to_images(filepath, dpi=render_dpi):
                if pn not in pnums:
                    pd = db.get_page(fid, pn)
                    if pd and pd.get("ocr_text"):
                        all_text.append(f"--- 第{pn}页 ---\n{pd['ocr_text']}")
                    continue

                ok, ps = False, time.time()
                res = {"confidence": 0, "text": ""}; le = None
                for att in range(max_retries + 1):
                    try:
                        im = preprocess_image(img) if is_low_quality_image(img) else img
                        res = ocr.ocr_image(im)
                        eng = res.get("engine", "rapid")
                        if res.get("text"):
                            fb = _fb(fid, pn, res, eng, db, fb_pages, sfb_pages, nfb_pages, page_errs)
                            db.update_page_ocr(fid, pn, "done", text=res["text"],
                                               confidence=res.get("confidence"), engine=eng,
                                               words=res.get("words",[]), error_msg=fb)
                            all_text.append(f"--- 第{pn}页 ---\n{res['text']}")
                            db.increment_processed(fid)
                            ok = True; used_engine = eng; break
                        le = res.get("error") or "empty_ocr_text"
                        if att < max_retries: db.increment_page_retry(fid, pn); time.sleep(0.5)
                    except Exception as e:
                        le = str(e)
                        if att < max_retries: db.increment_page_retry(fid, pn); time.sleep(1)

                if not ok:
                    error_pages.append(pn)
                    all_text.append(f"--- 第{pn}页 [识别失败] ---\n")
                    db.update_page_ocr(fid, pn, "error", error_msg=le or "ocr_failed")
                    db.increment_processed(fid)
                    page_errs.append({"page":pn,"type":"ocr_failed","reason":le or "","fallback":"none"})

                pe = time.time() - ps; ocr_times.append(pe); at = sum(ocr_times)/len(ocr_times)
                rem = total_pages - len(all_text)
                et = f"{int(rem*at//60)}分{int(rem*at%60)}秒" if rem > 0 else "完成"
                _status(file=filename, pages=f"{len(all_text)}/{total_pages}", stage="文本识别",
                        engine=used_engine, avg=f"{at:.1f}s", eta=et, err=len(error_pages),
                        conf=f"{res.get('confidence',0)*100:.0f}%", dpi=render_dpi)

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
    ai_ps, total = [], len(dps)

    for idx, pd in enumerate(dps):
        # 二次校订：用翻译后的中文文本；其他模式：用OCR原文
        if ai_mode == "proofread_final":
            pt = pd.get("translated_text") or pd.get("ocr_text") or ""
        else:
            pt = pd.get("ocr_text") or ""
        if not pt.strip(): continue
        _status(file=filename, pages=f"{idx+1}/{total}", stage=stage_label, engine="deepseek")
        try:
            ar = ai_processor.process_text(pt, mode=ai_mode)
            ai_ps.append({"page_num": pd["page_num"], "mode": ar.get("mode"),
                          "text": ar.get("text", ""), "quality": ar.get("quality", {})})
            if ar.get("mode") == "translate":
                db.update_page_ai(fid, pd["page_num"], translated_text=ar.get("text",""),
                                  quality_score=ar.get("quality",{}).get("score"))
            else:
                db.update_page_ai(fid, pd["page_num"], proofread_text=ar.get("text",""),
                                  quality_score=ar.get("quality",{}).get("score"))
        except Exception as e:
            db.add_log(fid, "WARNING", f"第{pd['page_num']}页{stage_label}失败: {e}")

    md = dc = None
    if ai_ps:
        md = save_ai_markdown(output_dir, filename, ai_ps)
        if "docx" in (formats or set()):
            dc = save_ai_docx(output_dir, filename, ai_ps)
            db.update_file_outputs(fid, docx_path=dc or None)

    db.mark_stage(fid, ai_mode, "done" if ai_ps else "skipped")
    db.add_log(fid, "INFO", f"{stage_label}完成: {len(ai_ps)}页")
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
                 clean_pdf=False, formats=None, force=False, workers=1):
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
                # 智能语言检测：外文→初步校订→翻译→二次校订，中文→校订
                if stats.get("is_foreign") and "translate" not in stages and ai_processor:
                    print(f"  [*] 外文文献，自动：初步校订→翻译→二次校订  {Path(fp).name}", flush=True)
                    _status(file=Path(fp).name, stage="初步校订", engine="deepseek")
                    run_pre_proofread(db, ai_processor, fp, output_dir, formats, force)
                    _status(file=Path(fp).name, stage="文献翻译", engine="deepseek")
                    run_translate(db, ai_processor, fp, output_dir, formats, force)
                    _status(file=Path(fp).name, stage="二次校订", engine="deepseek")
                    run_final_proofread(db, ai_processor, fp, output_dir, formats, force)
                    db.mark_stage(fid, "proofread", "done")
                    fr["translate"] = "auto"
                    fr["proofread"] = "auto"
                elif not stats.get("is_foreign"):
                    print(f"  [*] 中文文献，跳过翻译  {Path(fp).name}", flush=True)
            elif st == "translate":
                if ai_processor:
                    _, res = run_translate(db, ai_processor, fp, output_dir, formats, force)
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
    if need_ai:
        gp = os.path.join(os.path.dirname(__file__), "glossary", "default.yaml")
        ai_processor = DeepSeekProcessor(glossary=GlossaryManager(gp), db=db)
        print(f"   DeepSeek: {'就绪' if ai_processor.available else '未配置APIKey'}")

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
                           ai_processor=ai_processor, clean_pdf=args.clean_pdf,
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
