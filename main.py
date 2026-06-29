"""
批量OCR处理系统 - 主入口
Phase 1: MVP版本
功能：扫描文件夹 → RapidOCR识别 → 输出文本文件

用法：
    python main.py --input ./pdfs
    python main.py --input ./pdfs --output ./result --workers 4
    python main.py --input 单个文件.pdf
"""

import os
import sys
import time
import logging
import argparse
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

# 修复Windows终端中文+emoji编码问题
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from tqdm import tqdm

from core.env_loader import load_env
load_env()

from core.database import Database
from core.scanner import scan_directory, get_file_type
from core.ocr_engine import RapidOCREngine
from core.glm_ocr_adapter import GLMOCREngine
from core.ocr_router import OCREngineRouter
from core.pdf_utils import get_pdf_page_count, pdf_to_images, image_to_array
from core.pdf_embedder import create_searchable_pdf, verify_searchable_pdf
from core.preprocessor import preprocess_image, is_low_quality_image
from core.glossary import GlossaryManager
from core.ai_processor import DeepSeekProcessor
from core.output_manager import save_ai_markdown, save_ai_docx, generate_html_report
from core.pdf_generator import generate_text_pdf
from core.utils import setup_logging, format_time, ensure_dir, Timer
from core.text_utils import fix_ocr_spacing, fix_ocr_punctuation

logger = logging.getLogger(__name__)


def process_single_file(filepath: str, db: Database, ocr: RapidOCREngine,
                        output_dir: str, max_retries: int = 2,
                        progress_bar=None, ai_processor=None,
                        ai_mode: str = "none", clean_pdf: bool = False,
                        formats: set = None, force: bool = False) -> dict:
    """
    处理单个文件（PDF或图片）

    Args:
        filepath: 文件路径
        db: 数据库实例
        ocr: OCR引擎实例
        output_dir: 输出目录
        max_retries: 页面失败最大重试次数
        progress_bar: tqdm进度条（可选）

    Returns:
        {"status": "done"/"error", "pages": N, "time": "xx秒"}
    """
    timer = Timer().start()
    file_type = get_file_type(filepath)
    filename = Path(filepath).stem

    # 注册文件到数据库
    file_record = db.add_file(filepath)
    file_id = file_record["id"]

    # 如果已完成，跳过（除非 --force 强制重跑）
    if file_record["status"] == "done" and not force:
        if progress_bar:
            progress_bar.update(file_record["total_pages"])
        return {"status": "skipped", "pages": 0, "time": "0秒"}

    db.update_file_status(file_id, "processing")
    db.add_log(file_id, "INFO", f"开始处理: {filepath}")

    # 准备输出目录
    file_output_dir = ensure_dir(os.path.join(output_dir, "texts"))

    all_text = []  # 收集所有页的文字
    error_pages = []
    total_pages = 0

    try:
        if file_type == "pdf":
            # PDF文件：逐页处理
            total_pages = get_pdf_page_count(filepath)
            db.update_file_pages(file_id, total_pages)

            # 注册所有页面
            for page_num in range(1, total_pages + 1):
                db.add_page(file_id, page_num)

            # 获取待处理页面（支持断点续跑，--force时全部重跑）
            if force:
                pending_nums = set(range(1, total_pages + 1))
            else:
                pending_pages = db.get_pending_pages(file_id)
                pending_nums = {p["page_num"] for p in pending_pages}

            # 逐页OCR
            for page_num, image in pdf_to_images(filepath):
                if page_num not in pending_nums:
                    # 已处理过的页面，从数据库读取
                    page_data = db.get_page(file_id, page_num)
                    if page_data and page_data["ocr_text"]:
                        all_text.append(f"--- 第{page_num}页 ---\n{page_data['ocr_text']}")
                    if progress_bar:
                        progress_bar.update(1)
                    continue

                # OCR识别（带重试）
                success = False
                for attempt in range(max_retries + 1):
                    try:
                        # 图片质量较差时自动做温和预处理
                        ocr_image = preprocess_image(image) if is_low_quality_image(image) else image
                        result = ocr.ocr_image(ocr_image)
                        if result["text"]:
                            db.update_page_ocr(
                                file_id, page_num, "done",
                                text=result["text"],
                                confidence=result["confidence"],
                                engine=result.get("engine", "rapid"),
                                words=result.get("words", [])
                            )
                            all_text.append(f"--- 第{page_num}页 ---\n{result['text']}")
                            db.increment_processed(file_id)
                            success = True
                            break
                        elif attempt < max_retries:
                            db.increment_page_retry(file_id, page_num)
                            time.sleep(0.5)
                    except Exception as e:
                        if attempt < max_retries:
                            db.increment_page_retry(file_id, page_num)
                            time.sleep(1)
                        else:
                            db.update_page_ocr(
                                file_id, page_num, "error",
                                error_msg=str(e)
                            )

                if not success:
                    error_pages.append(page_num)
                    all_text.append(f"--- 第{page_num}页 [识别失败] ---\n")
                    db.increment_processed(file_id)

                if progress_bar:
                    progress_bar.update(1)

        else:
            # 图片文件：直接OCR
            total_pages = 1
            db.update_file_pages(file_id, 1)
            db.add_page(file_id, 1)

            image = image_to_array(filepath)
            ocr_image = preprocess_image(image) if is_low_quality_image(image) else image
            result = ocr.ocr_image(ocr_image)

            if result["text"]:
                db.update_page_ocr(file_id, 1, "done",
                                   text=result["text"],
                                   confidence=result["confidence"],
                                   engine=result.get("engine", "rapid"),
                                   words=result.get("words", []))
                all_text.append(result["text"])
                db.increment_processed(file_id)
            else:
                error_pages.append(1)

            if progress_bar:
                progress_bar.update(1)

        # 保存文本文件（最终修复，双重保险）
        output_file = None
        if not formats or "txt" in formats:
            output_file = os.path.join(file_output_dir, f"{filename}.txt")
            # 对拼接后的全文再做一次修复（防止数据库缓存等导致旧文本混入）
            final_text = fix_ocr_punctuation(fix_ocr_spacing("\n\n".join(all_text)))
            with open(output_file, "w", encoding="utf-8") as f:
                f.write(final_text)
            db.update_file_outputs(file_id, text_path=output_file)

        # 生成可搜索PDF（仅PDF输入）
        searchable_pdf = None
        if file_type == "pdf" and (not formats or "pdf" in formats):
            pdf_output_dir = ensure_dir(os.path.join(output_dir, "pdfs"))
            searchable_pdf = os.path.join(pdf_output_dir, f"{filename}_searchable.pdf")
            done_pages = db.get_done_pages(file_id)
            try:
                create_searchable_pdf(filepath, searchable_pdf, done_pages)
                verify_result = verify_searchable_pdf(searchable_pdf)
                db.update_file_outputs(file_id, pdf_path=searchable_pdf)
                db.add_log(
                    file_id,
                    "INFO",
                    f"可搜索PDF生成成功: {searchable_pdf}, 文本长度={verify_result['text_length']}"
                )
            except Exception as e:
                db.add_log(file_id, "WARNING", f"可搜索PDF生成失败: {e}")
                searchable_pdf = None

        # AI校对/翻译（可选）
        ai_markdown = None
        ai_docx = None
        ai_pages = []
        if ai_processor and ai_mode != "none":
            ai_output_dir = ensure_dir(os.path.join(output_dir, "translations"))
            done_pages = db.get_done_pages(file_id)
            for page_data in done_pages:
                page_text = page_data.get("ocr_text") or ""
                if not page_text.strip():
                    continue
                try:
                    ai_result = ai_processor.process_text(page_text, mode=ai_mode)
                    ai_pages.append({
                        "page_num": page_data["page_num"],
                        "mode": ai_result.get("mode"),
                        "text": ai_result.get("text", ""),
                        "quality": ai_result.get("quality", {})
                    })
                    if ai_result.get("mode") == "translate":
                        db.update_page_ai(
                            file_id,
                            page_data["page_num"],
                            translated_text=ai_result.get("text", ""),
                            quality_score=ai_result.get("quality", {}).get("score")
                        )
                    else:
                        db.update_page_ai(
                            file_id,
                            page_data["page_num"],
                            proofread_text=ai_result.get("text", ""),
                            quality_score=ai_result.get("quality", {}).get("score")
                        )
                except Exception as e:
                    db.add_log(file_id, "WARNING", f"第{page_data['page_num']}页AI处理失败: {e}")

            if ai_pages:
                ai_markdown = save_ai_markdown(output_dir, filename, ai_pages)
                if not formats or "docx" in formats:
                    ai_docx = save_ai_docx(output_dir, filename, ai_pages)
                    db.update_file_outputs(file_id, docx_path=ai_docx or None)

        # 生成重新排版PDF（可选）
        clean_pdf_path = None
        if clean_pdf:
            try:
                latest_pages = db.get_done_pages(file_id)
                clean_pdf_path = generate_text_pdf(output_dir, filename, latest_pages, use_ai_text=True)
                db.add_log(file_id, "INFO", f"重新排版PDF生成成功: {clean_pdf_path}")
            except Exception as e:
                db.add_log(file_id, "WARNING", f"重新排版PDF生成失败: {e}")

        # 生成HTML报告
        report_path = None
        if not formats or "report" in formats:
            file_result_preview = {
                "status": "done",
                "pages": total_pages,
                "errors": error_pages,
                "time": timer.elapsed_str(),
                "output": output_file,
                "searchable_pdf": searchable_pdf,
                "clean_pdf": clean_pdf_path,
                "ai_markdown": ai_markdown,
                "ai_docx": ai_docx,
            }
            try:
                report_path = generate_html_report(output_dir, filename, file_result_preview, ai_pages=ai_pages)
                db.update_file_outputs(file_id, report_path=report_path)
            except Exception as e:
                db.add_log(file_id, "WARNING", f"HTML报告生成失败: {e}")

        # 更新状态
        if error_pages:
            db.update_file_status(file_id, "done",
                                  error_msg=f"部分页面失败: {error_pages}")
            db.add_log(file_id, "WARNING", f"完成(有失败页): {error_pages}")
        else:
            db.update_file_status(file_id, "done")
            db.add_log(file_id, "INFO", f"处理完成，共{total_pages}页")

        return {
            "status": "done",
            "pages": total_pages,
            "errors": error_pages,
            "time": timer.elapsed_str(),
            "output": output_file,
            "searchable_pdf": searchable_pdf,
            "clean_pdf": clean_pdf_path,
            "ai_markdown": ai_markdown,
            "ai_docx": ai_docx,
            "report": report_path
        }

    except Exception as e:
        db.update_file_status(file_id, "error", error_msg=str(e))
        db.add_log(file_id, "ERROR", f"处理失败: {e}")
        logger.error(f"处理失败 [{filepath}]: {e}")
        return {"status": "error", "pages": total_pages, "time": timer.elapsed_str(), "error": str(e)}


def main():
    """主入口"""
    parser = argparse.ArgumentParser(
        description="批量OCR处理系统 - 将PDF/图片识别为文本"
    )
    parser.add_argument("--input", "-i", required=True,
                        help="输入文件夹或单个文件路径")
    parser.add_argument("--output", "-o", default="./output",
                        help="输出目录（默认: ./output）")
    parser.add_argument("--workers", "-w", type=int, default=1,
                        help="并发处理文件数（默认: 1，建议不超过4）")
    parser.add_argument("--dpi", type=int, default=150,
                        help="PDF渲染DPI（默认: 150，对OCR够用；设为300更清晰但token翻倍）")
    parser.add_argument("--no-resume", action="store_true",
                        help="禁用断点续跑（重新处理所有文件）")
    parser.add_argument("--force", action="store_true",
                        help="强制重新处理已完成的文件（忽略断点续跑缓存）")
    parser.add_argument("--ai", choices=["none", "auto", "proofread", "translate", "polish"], default="none",
                        help="AI处理模式：none=不处理, auto=自动校对/翻译, proofread=校对, translate=翻译, polish=校对并轻度整理")
    parser.add_argument("--clean-pdf", action="store_true",
                        help="额外生成重新排版的干净PDF")
    parser.add_argument("--formats", default="txt,pdf,report",
                        help="输出格式，逗号分隔（txt,pdf,docx,report）")

    args = parser.parse_args()

    # 解析输出格式
    formats = set(args.formats.split(","))

    # 配置日志
    log_dir = ensure_dir(os.path.join(args.output, "logs"))
    setup_logging("INFO", os.path.join(log_dir, "batch_ocr.log"))

    print("\n" + "=" * 60)
    print("  批量OCR处理系统 v2.0")
    print("=" * 60)

    # 1. 扫描文件
    print(f"\n[OK] 扫描目录: {args.input}")
    try:
        files = scan_directory(args.input)
    except FileNotFoundError as e:
        print(f"[X] {e}")
        sys.exit(1)

    if not files:
        print("[X] 未找到支持的文件（PDF/图片）")
        sys.exit(1)

    print(f"   找到 {len(files)} 个文件")

    # 2. 初始化组件
    print(f"\n[*] 初始化OCR引擎...")
    db = Database(os.path.join(args.output, "batch_ocr.db"))
    rapid_ocr = RapidOCREngine()
    glm_ocr = GLMOCREngine()
    if glm_ocr.available:
        print("   GLM-OCR: 已启用")
    else:
        print("   GLM-OCR: 未设置 GLM_API_KEY，自动使用本地 RapidOCR")
    ocr = OCREngineRouter(rapid_ocr, glm_ocr)

    ai_processor = None
    if args.ai != "none":
        glossary_path = os.path.join(os.path.dirname(__file__), "glossary", "default.yaml")
        glossary = GlossaryManager(glossary_path)
        ai_processor = DeepSeekProcessor(glossary=glossary, db=db)
        if ai_processor.available:
            print(f"   DeepSeek AI: 已启用 ({args.ai})")
        else:
            print(f"   DeepSeek AI: 未设置 DEEPSEEK_API_KEY，将使用跳过模式并生成原文结果")

    ensure_dir(args.output)

    # 3. 计算总页数（用于进度条）
    print(f"[*] 统计页数...")
    total_pages = 0
    file_pages = {}
    for f in files:
        if get_file_type(f) == "pdf":
            try:
                pages = get_pdf_page_count(f)
            except Exception:
                pages = 1
        else:
            pages = 1
        file_pages[f] = pages
        total_pages += pages

    print(f"   共 {total_pages} 页待处理")

    # 4. 开始处理
    print(f"\n[>] 开始处理（并发: {args.workers}）...\n")
    timer = Timer().start()

    results = []

    if args.workers <= 1:
        # 单线程处理（简单可靠）
        with tqdm(total=total_pages, desc="OCR进度", unit="页") as pbar:
            for filepath in files:
                result = process_single_file(
                    filepath, db, ocr, args.output,
                    progress_bar=pbar,
                    ai_processor=ai_processor,
                    ai_mode=args.ai,
                    clean_pdf=args.clean_pdf,
                    formats=formats,
                    force=args.force
                )
                results.append({"file": filepath, **result})
    else:
        # 多线程处理
        # 每个worker创建独立的OCR引擎实例（RapidOCR非线程安全）
        import threading

        _engine_local = threading.local()

        def get_worker_ocr():
            """为每个worker线程获取独立的OCR引擎实例"""
            if not hasattr(_engine_local, 'ocr'):
                worker_rapid = RapidOCREngine.create_engine()
                worker_glm = GLMOCREngine()
                _engine_local.ocr = OCREngineRouter(worker_rapid, worker_glm)
            return _engine_local.ocr

        def process_with_worker_engine(filepath, db, output_dir, max_retries,
                                       pbar, ai_proc, ai_mode_val, clean_pdf_val, fmts, force_val):
            worker_ocr = get_worker_ocr()
            return process_single_file(
                filepath, db, worker_ocr, output_dir,
                max_retries, pbar, ai_proc, ai_mode_val, clean_pdf_val, fmts, force_val
            )

        with tqdm(total=total_pages, desc="OCR进度", unit="页") as pbar:
            with ThreadPoolExecutor(max_workers=args.workers) as executor:
                futures = {}
                for filepath in files:
                    future = executor.submit(
                        process_with_worker_engine,
                        filepath, db, args.output,
                        2, pbar, ai_processor, args.ai, args.clean_pdf, formats, args.force
                    )
                    futures[future] = filepath

                for future in as_completed(futures):
                    filepath = futures[future]
                    try:
                        result = future.result()
                        results.append({"file": filepath, **result})
                    except Exception as e:
                        results.append({"file": filepath, "status": "error", "error": str(e)})

    # 5. 输出报告
    elapsed = timer.elapsed_str()
    stats = db.get_stats()

    print(f"\n{'=' * 60}")
    print(f"  处理完成！")
    print(f"{'=' * 60}")
    print(f"  [*] 耗时: {elapsed}")
    print(f"  [#] 文件: {stats['total_files']} 个")
    print(f"  [O] 成功: {stats['done_files']} 个")
    print(f"  [X] 失败: {stats['error_files']} 个")
    print(f"  [=] 页面: {stats['done_pages']}/{stats['total_pages']} 页")
    print(f"  [>] 输出: {os.path.abspath(args.output)}/texts/")
    print(f"{'=' * 60}\n")

    # 列出失败的文件
    errors = [r for r in results if r.get("status") == "error"]
    if errors:
        print("[!] 失败文件:")
        for r in errors:
            print(f"   - {Path(r['file']).name}: {r.get('error', '未知错误')}")
        print()

    db.close()


if __name__ == "__main__":
    main()
