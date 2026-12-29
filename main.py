"""批量 OCR 处理系统 — OCR 识别与 Markdown 输出。"""

import hashlib
import os, sys, time, logging, argparse, json as _json, threading, uuid, re, weakref
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from typing import Any

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from core.runtime_paths import (
    default_output_dir, ensure_runtime_files, writable_root,
)

_PRINT_LOCK = threading.Lock()


def _safe_print(*args, **kwargs):
    """线程安全的 stdout 输出：串行化多线程输出并吞掉管道断开导致的 OSError。

    Windows 上 GUI 管道接管 stdout 时，多 lane 线程并发 print(..., flush=True)
    或管道瞬时异常会抛 [Errno 22] Invalid argument 击穿整条 lane（2026-12-15 实测）；
    同时加锁可避免多线程行交错撕裂 [STATUS]/[EVENT] 协议行。
    """
    with _PRINT_LOCK:
        try:
            print(*args, **kwargs)
        except OSError:
            pass

# 跳过当前文件的信号文件路径（与 gui.py 保持一致；冻结态在 EXE 同目录）
SKIP_SIGNAL_FILE = os.path.join(str(writable_root()), ".skip_signal")
# 书级暂停信号（与 gui.py 保持一致）：存在即暂停，只在书边界生效
PAUSE_SIGNAL_FILE = os.path.join(str(writable_root()), ".pause_signal")


class _SkipBatchPreview(Exception):
    """多 lane 运行时只有首 lane 打批次预览，其余 lane 用这个哨兵跳过。"""


def _pause_requested() -> bool:
    """GUI 是否已请求暂停（只在书边界检查，不打断在飞云端块）。"""
    try:
        return os.path.exists(PAUSE_SIGNAL_FILE)
    except Exception:
        return False


def _clear_pause_signal():
    """清理暂停信号（启动时清陈旧、停止时清残留）。"""
    try:
        if os.path.exists(PAUSE_SIGNAL_FILE):
            os.remove(PAUSE_SIGNAL_FILE)
    except Exception:
        pass


# 当前线程正在处理的书（规范化路径）：单文件跳过要能回答「跳哪一本」。
# 引擎构造时传进来的 cancel_check 是无参回调，拿不到书名，只能靠 thread-local。
_TLS = threading.local()


def _cancel_targets():
    """读取取消信号。

    返回 None=无信号；set()=旧语义（跳过「当前这本」）；否则=精确取消名单。
    兼容旧格式：空文件或时间戳文本都按「跳过当前」处理。
    """
    if not os.path.exists(SKIP_SIGNAL_FILE):
        return None
    try:
        with open(SKIP_SIGNAL_FILE, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return set()
    if not raw:
        return set()
    try:
        data = _json.loads(raw)
    except ValueError:
        return set()
    files = data.get("files") if isinstance(data, dict) else data
    if not isinstance(files, list):
        return set()
    return {norm_file_key(p) for p in files
            if isinstance(p, str) and p.strip()}


def _current_book(file: str = "") -> str:
    return norm_file_key(file) if file else getattr(_TLS, "file", "")


# 取消信号的读-改-写/读-删都要串行：Windows 上多个线程同时 open 同一文件时，
# 谁先 remove 会撞到其他线程还没关的句柄（PermissionError），只靠 remove 的
# 原子性不成立——实测 4 线程抢空信号出现过 0 命中（谁都删不掉）。
_CANCEL_LOCK = threading.Lock()


def _skip_requested(file: str = "") -> bool:
    """本线程当前的书是否被请求取消。

    无信号 → False；精确名单 → 只命中名单里的书（其他书照跑，这是
    「单独取消某一本」的关键）；旧空信号 → 跳过当前这本。

    旧语义必须**原子消费**：多 lane 并发时 4 条 lane 会同时看到同一个空信号，
    不串行就一次跳过 4 本。锁内「读 + 删」，删成功的那个线程才是 True。
    """
    with _CANCEL_LOCK:
        targets = _cancel_targets()
        if targets is None:
            return False
        if not targets:
            try:
                os.remove(SKIP_SIGNAL_FILE)
            except OSError:
                return False
            return True
        cur = _current_book(file)
        return bool(cur) and cur in targets


def _consume_cancel(file: str = ""):
    """消费一次取消：精确名单只移除当前这本，其他书的目标必须留着。

    读-改-写要加锁：两条 lane 同时取消不同书时，无锁会互相覆盖名单、
    丢掉其中一本的目标（那本就会继续跑）。
    """
    with _CANCEL_LOCK:
        targets = _cancel_targets()
        if targets is None:
            return
        if not targets:
            _clear_skip_signal()
            return
        cur = _current_book(file)
        if not cur:
            return
        targets.discard(cur)
        if not targets:
            _clear_skip_signal()
            return
        try:
            with open(SKIP_SIGNAL_FILE, "w", encoding="utf-8") as fh:
                _json.dump({"files": sorted(targets)}, fh, ensure_ascii=False)
        except OSError:
            pass


def _clear_skip_signal():
    """清空所有取消目标（启动前清理陈旧信号 / 名单被消费完）"""
    try:
        if os.path.exists(SKIP_SIGNAL_FILE):
            os.remove(SKIP_SIGNAL_FILE)
    except Exception:
        pass


# 启动期批次互斥（必须在重依赖 import 之前跑）：2026-11-26 实测两个 GUI 同时点
# 「开始」时，重复启动的那个会先花几十秒 import torch/onnx，期间一直活着、看不出
# 异常；等它走到 main() 里的互斥判定早就晚了。这里在 import 阶段就按 --output
# 判重，输的那个 1 秒内 exit(2)，不去抢显存/模型文件。
_BATCH_LOCK_READY = False


def _early_batch_guard():
    global _BATCH_LOCK_READY
    if "--output" not in sys.argv or "--allow-concurrent" in sys.argv:
        return
    try:
        idx = sys.argv.index("--output")
        out = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else ""
        if not out:
            return
        from core.single_instance import batch_mutex_name, is_first_instance
        if not is_first_instance(name=batch_mutex_name(out)):
            _safe_print(f"[X] 已取消：{os.path.abspath(out)} 已有批次在运行"
                  "（重复启动，或另一个窗口先点了开始）。")
            sys.exit(2)
        _BATCH_LOCK_READY = True
    except SystemExit:
        raise
    except OSError as exc:
        # 互斥体创建失败必须 fail-closed，不能退化成「不影响跑批」
        try:
            _safe_print(f"[X] 无法创建批次互斥体，拒绝启动以避免重复批次: {exc}")
        except OSError:
            pass
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001 — 判重失败不阻断正常跑批
        try:
            _safe_print(f"[!] 启动期批次判重失败（不影响跑批）: {exc}")
        except OSError:
            pass


_early_batch_guard()


def _acquire_batch_mutex(output_dir) -> bool:
    """持有批次互斥体；创建失败给出可读中文报错并 fail-closed 退出。"""
    from core.single_instance import batch_mutex_name, is_first_instance
    try:
        return is_first_instance(name=batch_mutex_name(output_dir))
    except OSError as exc:
        _safe_print(f"[X] 无法创建批次互斥体，拒绝启动以避免重复批次: {exc}")
        sys.exit(2)

from tqdm import tqdm
from core.env_loader import load_env; ensure_runtime_files(); load_env()
from core.database import Database
from core.engine_lanes import (AutoBookQueue, LEGACY_CARD_IDS, OutputPool,
                               PauseController, auto_lane_page_cap,
                               card_engine_id, card_has_adapter,
                               canonical_card_id,
                               group_files_by_card,
                               norm_file_key, primary_card_problem,
                               read_engine_manifest_ex,
                               ready_auto_pool, resolve_card_for)
from core.scanner import scan_directory, get_file_type
from core.ocr_engine import RapidOCREngine
from core.paddleocr_adapter import PaddleOCREngine
from core.ocr_router import OCREngineRouter, assess_ocr_quality
from core.pdf_utils import (get_pdf_page_count, pdf_to_images, image_to_array,
                             extract_pdf_text_pages)
from core.preprocessor import preprocess_image, is_low_quality_image
from core.output_manager import save_markdown_output
from core.mineru_cloud_adapter import MinerUCloudEngine
from core.auto_dispatch import AutoDispatchEngine
from core.xf_ocr_adapter import XFOCREngine
from core.xiaomi_ocr_adapter import XiaomiOCREngine
from core.ocr_chains import chain_config_from_mapping, load_chain_config, resolve_chains
from core.utils import setup_logging, ensure_dir, Timer, page_hint
from core.single_instance import batch_mutex_name, is_first_instance
from core.page_integrity import check_page_integrity, compress_page_nums
from core.jev_sampling import judge_and_store, judge_config
from core.ocr_judge import build_judge_client
from core.page_review import (
    PageReviewClient,
    report_path as page_review_report_path,
    review_book as review_pages,
    review_settings as page_review_settings,
    write_report as write_page_review_report,
)

logger = logging.getLogger(__name__)

# Jev 抽查是旁路：默认关闭，配置只读可选键 `ocr.judge`（缺键=不调用）。
_JEV_CONFIG = judge_config({})
_JEV_CARDS: dict = {}
_JEV_CLIENT = None
_JEV_CLIENT_TRIED = False

# 完结后页级复核：默认开启，只出报告，不改页/不改状态。
# 模块导入时先关着——只有 main() 里的 _init_page_review(cfg) 才按 config 打开，
# 避免测试/脚本直接调 run_output 时误打真实 API（要花钱）。
_PAGE_REVIEW_CFG: dict = {"enabled": False}
_PAGE_REVIEW_CLIENT = None
_PAGE_REVIEW_POOL = None
_PAGE_REVIEW_FUTURES: list = []

# ─── 状态输出 ──────────────────────────────────────────────
def _status(**kw):
    try:
        _safe_print(f"[STATUS] {_json.dumps(kw, ensure_ascii=False)}", flush=True)
    except OSError:
        # GUI 子进程 stdout 管道断开（GUI 进程已退出/管道破裂）：
        # 08-23 实测 18 本书因这里抛 [Errno 22] 被 _safe_do 误标 error，
        # 书本身已处理完。状态上报失败不影响识别，吞掉继续。
        pass


def _fail_reason(*parts, limit=200) -> str:
    """失败原因压成一行人话短因（GUI 任务行/结算页直接展示，坑点 52）。

    只取第一行、剥掉内部前缀、截断到 limit：界面上一行 200 字已经够看，
    全量细节留在日志区。**调用方要尽量传病根**（fatal_error / error_msg /
    页清单）而不是「文本识别异常: <某异常>」这种末梢症状——后者解释不了
    为什么坏，用户看完还是不知道该做什么。
    """
    out = ""
    for p in parts:
        if p is None:
            continue
        s = str(p).strip()
        if s:
            out = f"{out}；{s}" if out else s
    if not out:
        return ""
    s = out.splitlines()[0]
    s = re.sub(r"^(run_recognize|run_output|uncaught)\s*[:：]\s*", "", s)
    return s[:limit]


# v2 六阶段的 GUI 显示名（F4 契约）
_V2_STAGE_LABELS = {
    "collect": "页面收集", "polish": "逐页规整", "evidence": "证据收集",
    "llm": "结构分析", "assemble": "锚点切章", "render": "渲染打包",
}


def _v2_progress_cb(filename):
    """把管线 progress dict 转成 [STATUS]/[EVENT] 行协议（F1 契约）。"""
    def _cb(d: dict):
        try:
            d = dict(d)
            if d.get("type") == "event":
                d.pop("type", None)
                _safe_print(f"[EVENT] {_json.dumps(d, ensure_ascii=False)}", flush=True)
                return
            d.pop("type", None)
            stage = d.pop("stage", "")
            _status(file=filename, stage="文档生成",
                    step=_V2_STAGE_LABELS.get(stage, stage), **d)
        except Exception:
            pass  # 进度输出失败不影响出书
    return _cb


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
            "page_num": m.get("page_num"),  # 文档级引擎整文档记一条，page_num=None
            "prompt_tokens": m.get("prompt_tokens"),
            "completion_tokens": m.get("completion_tokens"),
            "total_tokens": m.get("total_tokens"),
            "status": m.get("status", "ok"),
            "error_type": m.get("error_type"),
            "extra": m.get("extra"),
        })
    # ★记账写库失败绝不能连坐识别结果：本函数的调用点在 run_recognize 的
    # try/except 之外，一次 WAL 写锁超时（busy_timeout=5000 抛 OperationalError）
    # 就会让异常穿出去 → 文件被标 error、输出环节根本不跑 → 几百页识别白干。
    # 记账是旁路，失败只记日志（2026-10-10 排查）。
    try:
        db.add_usage_calls_batch(rows)
    except Exception as e:
        logger.error("用量记账写库失败（不影响识别结果）: %s", e, exc_info=True)
        return 0
    return len(rows)


def _sync_processed_pages(db, fid):
    """把 processed_pages 收口成「实际 done 页数」。

    增量计数在救援链里会对同一页重复 +1（MinerU 补漏、主引擎重试、
    paddle/rapid 最后救援各再 +1），`increment_processed` 又是裸 `+1` 不去重，
    库里实测 97 本 processed_pages > total_pages（最离谱 691/592）。
    续跑选页走 get_done_pages 不受影响，但 GUI 缓存面板直接显示这个数，
    任何按它判断「够不够、跳过」的新逻辑都会漏页——识别收尾时统一收口。
    """
    try:
        done = len(db.get_done_pages(fid))
        db.set_processed_pages(fid, done)
        return done
    except Exception as e:
        logger.warning("收口 processed_pages 失败: %s", e)
        return None


def _page_integrity(db, fid, total_pages=None, expected_done=None):
    """读库做页完整性校验（漏页 / 归位 / 残留失败标记）。

    只读，不阻断任何流程：识别收尾与输出预检共用同一份判据，
    避免两处各写一套「数了几个 pending/error」的口径。
    """
    if total_pages is None:
        try:
            fr = db.get_file_by_id(fid) or {}
            total_pages = int(fr.get("total_pages") or 0)
        except Exception:
            total_pages = 0
    pages = db.get_all_pages(fid) if hasattr(db, "get_all_pages") else db.get_done_pages(fid)
    return check_page_integrity(total_pages, pages, expected_done=expected_done)


def _clear_stale_failure_marks(db, fid, stale_pages):
    """把「已成功但仍带失败标记」的页清干净。

    页状态已是 done（正文非空），error_msg 里残留的 ocr_failed/pdf_render_failed
    等只是打回时的历史标记；不清会让后续排查误以为该页仍失败。
    """
    cleared = 0
    for pn in stale_pages or []:
        try:
            db.update_page_ocr(fid, pn, "done", error_msg=None)
            cleared += 1
        except Exception as e:
            logger.warning("清除页%d 失败标记出错: %s", pn, e)
    return cleared


def _report_page_integrity(db, fid, filename, total_pages=None, expected_done=None):
    """识别收尾统一校验：先去掉残留失败标记，再报告仍未归位/漏掉的页。"""
    try:
        integ = _page_integrity(db, fid, total_pages, expected_done=expected_done)
        if integ["stale_marks"]:
            cleared = _clear_stale_failure_marks(db, fid, integ["stale_marks"])
            if cleared:
                logger.info("[完整性] %s: 清除 %d 页残留失败标记（%s）",
                            filename, cleared,
                            compress_page_nums(integ["stale_marks"]))
                # 清完复算，避免把已处理的问题再报一遍
                integ = _page_integrity(db, fid, total_pages, expected_done=expected_done)
        if integ["ok"]:
            logger.info("[完整性] %s: %d/%d 页齐全，无残留失败标记",
                        filename, integ["done"], integ["total_pages"] or integ["rows"])
        else:
            for line in integ["issues"]:
                logger.warning("[完整性] %s: %s", filename, line)
            db.add_log(fid, "WARNING", "页完整性校验未通过: " + "; ".join(integ["issues"]))
        return integ
    except Exception as e:
        logger.warning("页完整性校验失败（不阻断识别）: %s", e)
        return None


def _thread_local_ocr_router(base):
    """为当前 worker 线程构建主 router 的镜像，用于多 worker 并发 OCR。

    RapidOCR 不保证线程安全（见 core/ocr_engine.py 类注释：多 worker 应各自
    create_engine()），因此把主 router 中的 RapidOCR 替换为本线程独立创建的
    实例；其余引擎（Xiaomi-OCR-0 / PaddleOCR worker）继续与主 router 共享。
    与主 router 共享记账容器/文件上下文，以及同一主引擎的熔断状态；主
    router 的 take_usage() 多次 drain 仍能收集本线程的 RapidOCR 明细。
    """
    base_rapid = getattr(base, "rapid", None)
    if base_rapid is None or not isinstance(base, OCREngineRouter):
        return base
    thr = float(getattr(base_rapid, "confidence_threshold", 0.0) or 0.0)
    local_rapid = RapidOCREngine(confidence_threshold=thr, lazy=True)
    primary = local_rapid if base.primary is base_rapid else base.primary
    fallbacks = [(eid, local_rapid if eng is base_rapid else eng)
                 for eid, eng in base._fallbacks]
    clone = OCREngineRouter(
        rapid_engine=local_rapid,
        primary_engine=primary,
        primary_engine_id=base.primary_engine_id,
        fallback_engines=fallbacks,
        # 与主 router 保持一致（线程镜像只换 Rapid 实例，熔断/等待参数不重设默认值）
        cb_failure_threshold=base._cb_threshold,
        cb_cooldown_sec=base._cb_cooldown_sec,
        cb_cooldown_cap=base._cb_cooldown_cap,
        cb_quality_failure_limit=base._cb_quality_limit,
        # 文档级链必须随镜像携带：漏传则多 worker 下丢掉 SoMark 小米前替代
        # 或 MinerU 后置补漏，直接退化成 xiaomi→rapid。
        early_document_fallback=list(
            getattr(base, "early_document_fallbacks", None) or []),
        document_fallback=base.document_fallback,
        document_fallback_wait_seconds=base.document_fallback_wait_seconds,
        quality_gate_enabled=base.quality_gate_enabled,
    )
    # 与主 router 共享用量记账存储，由主 router 统一 take_usage()
    clone.share_worker_state(base)
    return clone


# ═══════════════════════════════════════════════════════════
#  环节一：文本识别
# ═══════════════════════════════════════════════════════════
def _is_blank_page(img, threshold=0.995) -> bool:
    """检测图片是否为空白页（近全白）。

    缩略到 200x200 用 numpy 统计；threshold=0.995 表示约 99.5% 像素接近白色才跳过。
    检测失败时返回 False，不拦截后续 OCR。
    """
    try:
        import numpy as np
        from PIL import Image as _PILImage
        if isinstance(img, _PILImage.Image):
            arr = np.asarray(img.convert("L").resize((200, 200)), dtype=np.uint8)
        else:
            arr = np.asarray(img)
            if arr.ndim == 3:
                # 简易灰度
                arr = (0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).astype(np.uint8)
            if arr.shape[0] > 200 or arr.shape[1] > 200:
                pil = _PILImage.fromarray(arr).resize((200, 200))
                arr = np.asarray(pil, dtype=np.uint8)
        if arr.size == 0:
            return False
        white_ratio = float(np.count_nonzero(arr > 240)) / float(arr.size)
        return white_ratio >= threshold
    except Exception:
        return False


def repair_blank_error_pages(db, dpi=150):
    """一次性维护函数（T8）：按 0.98 复判规则改写历史「识别失败且无文本」的 error 页。

    背景：旧版重试穷尽后没有放宽复判空白页，约 28 页近空白图被记成 error，
    成为「空页感」主体。只处理 error 且 error_msg 指向空结果/OCR 失败的页；
    重新渲染该页后复判，近全白 ≥98% → done + engine=blank_inferred。
    返回修复的 (file_id, page_num) 列表。
    """
    fixed: list[tuple[int, int]] = []
    rows = db.conn.execute(
        "select f.id as fid, f.path, p.page_num from files f "
        "join pages p on p.file_id = f.id "
        "where p.ocr_status = 'error' and coalesce(p.error_msg, '') in "
        "('empty_ocr_text', 'ocr_failed') "
        "and coalesce(p.ocr_text, '') = '' and coalesce(p.ocr_md_text, '') = ''"
    ).fetchall()
    if not rows:
        return fixed
    # 按文件分组，只渲染目标页，并保留 PDF 中不可见的短标题文字层。
    by_file: dict[int, dict] = {}
    for r in rows:
        by_file.setdefault(r["fid"], {"path": r["path"], "pages": set()})["pages"].add(r["page_num"])
    for fid, info in by_file.items():
        try:
            ftype = get_file_type(info["path"])
            targets = info["pages"]
            if ftype == "pdf":
                text_fallback = {
                    int(item["page_num"]): item["text"]
                    for item in extract_pdf_text_pages(info["path"])
                    if (item.get("text") or "").strip()
                }
                for pn, img in pdf_to_images(info["path"], dpi=dpi, only_pages=targets):
                    if pn not in targets:
                        continue
                    result = _blank_terminal_judge(img, pn, text_fallback)
                    if result is None:
                        continue
                    db.update_page_ocr(fid, pn, "done", text=result["text"],
                                       md_text=result["md_raw"], confidence=result["confidence"],
                                       engine=result["engine"], words=result["words"],
                                       error_msg=result["error_msg"])
                    fixed.append((fid, pn))
            else:
                im = image_to_array(info["path"])
                if 1 in targets and _is_blank_page(im, threshold=0.98):
                    db.update_page_ocr(fid, 1, "done", text="", md_text="",
                                       confidence=1.0, engine="blank_inferred", words=[],
                                       error_msg=None)
                    fixed.append((fid, 1))
            repaired_file = any(fixed_fid == fid for fixed_fid, _ in fixed)
            if repaired_file:
                db.mark_stage(fid, "output", "pending")
            # 该文件所有页完成才恢复 done；仍有 pending 页时保持未完成状态。
            remaining = db.conn.execute(
                "select count(*) c from pages where file_id=? and ocr_status != 'done'",
                (fid,)).fetchone()["c"]
            if not remaining and repaired_file:
                db.update_file_status(fid, "done")
                db.mark_stage(fid, "recognize", "done")
                db.add_log(fid, "INFO", "repair_blank: 复判空白页后恢复 done")
        except Exception as e:
            logger.warning("repair_blank 处理文件 %s 失败: %s", info["path"], e)
    return fixed


# 稀薄文本层阈值（2026-11-25）：整本文本层平均字符/页低于此值 → 判为「空心文本层」，全本转 OCR。
# 实测坏例：25~53 字符/页；正常可复制文本层是 700~2900 字符/页。
# 页数下限：只对成规模的书生效，避免把 1~2 页的小文件误判。
_THIN_TEXT_LAYER_AVG_CHARS = 120
_THIN_TEXT_LAYER_MIN_PAGES = 20


def _classify_pdf_pages(filepath, total_pages, force_ocr=False):
    """把 PDF 每一页分成「可抽文本」与「需要 OCR」。

    非 force_ocr 时始终全量扫文本层（成本远低于渲染 OCR），从而正确处理混合 PDF：
    有字的页走 pdf_text，无字的页再 OCR。

    force_ocr 时仍然提取文本层作为兜底（text_fallback），OCR 优先但失败时回退文本层，
    避免混合 PDF 中某类页面整页失败。

    返回: (text_by_page: dict[int,str], ocr_pages: set[int], reason: str, text_ratio: float,
           text_fallback: dict[int,str])
    """
    items = extract_pdf_text_pages(filepath)
    # 构建文本层兜底表（所有有文本的页都记录）
    text_fallback = {}
    for item in items:
        pn = int(item["page_num"])
        # has_text 只决定是否跳过 OCR（默认至少 20 字符）；短章题也要保留兜底。
        if (item.get("text") or "").strip():
            text_fallback[pn] = item["text"]

    if force_ocr:
        # 全部走 OCR，但保留文本层兜底
        return {}, set(range(1, total_pages + 1)), "force_ocr", 0.0, text_fallback

    text_by_page = {}
    ocr_pages = set()
    for item in items:
        pn = int(item["page_num"])
        if item.get("has_text"):
            text_by_page[pn] = item.get("text") or ""
        else:
            ocr_pages.add(pn)
    # 文本层可能漏页号（异常时），补进 OCR
    seen = set(text_by_page) | ocr_pages
    for pn in range(1, total_pages + 1):
        if pn not in seen:
            ocr_pages.add(pn)

    n = max(total_pages, 1)
    text_ratio = round(len(text_by_page) / n, 3)
    # ★稀薄文本层检测（2026-11-25）：有些扫描件 PDF 带**残缺文本层**——
    # 每页只有几十个字符（页码/水印/半个标题），has_text 的 20 字符门槛刚好越过，
    # 于是整本被判「可抽文本层」→ 图像内容整本丢失，实测 4 本：
    # 《零基础学单片机》25 字符/页、中医临床家·丁光迪 47、SSReader Print 49、wakeman 53
    # （正常页是 700~2900 字符/页）。**宁可多花一次 OCR 也不能交付空心书**。
    if text_by_page and not force_ocr:
        avg = sum(len(t) for t in text_by_page.values()) / len(text_by_page)
        if avg < _THIN_TEXT_LAYER_AVG_CHARS and len(text_by_page) >= _THIN_TEXT_LAYER_MIN_PAGES:
            ocr_pages = set(range(1, total_pages + 1))
            text_by_page = {}
            text_ratio = 0.0
            reason_extra = "thin_text_layer(avg=%.0f)" % avg
            logger.info("PDF 文本层稀薄（均 %.0f 字符/页 < %d）→ 全本转 OCR: %s",
                        avg, _THIN_TEXT_LAYER_AVG_CHARS, filepath)
            return {}, ocr_pages, reason_extra, text_ratio, text_fallback
    if not ocr_pages:
        reason = "text_pdf"
    elif not text_by_page:
        reason = "scanned_or_image_pdf"
    else:
        reason = "mixed_text_image_pdf"
    return text_by_page, ocr_pages, reason, text_ratio, text_fallback


def _emit_event(**payload) -> None:
    """发一条 [EVENT] 行（F1 协议，gui._handle_event 消费）。通知失败不影响识别。"""
    try:
        _safe_print(f"[EVENT] {_json.dumps(payload, ensure_ascii=False)}", flush=True)
    except Exception:
        pass


def _init_jev_run(config, cards) -> None:
    """每批只读一次配置；卡片 enabled 唯一生效，读不到卡片回落 config。"""
    global _JEV_CONFIG, _JEV_CARDS, _JEV_CLIENT, _JEV_CLIENT_TRIED
    _JEV_CONFIG = judge_config(config, cards)
    _JEV_CARDS = cards or {}
    _JEV_CLIENT = None
    _JEV_CLIENT_TRIED = False
    logger.info("Jev 判分决策：enabled=%s", bool(_JEV_CONFIG.get("enabled")))
    _emit_event(event="jev_decision",
                enabled=bool(_JEV_CONFIG.get("enabled")),
                sample_rate=_JEV_CONFIG.get("sample_rate"),
                max_blocks=_JEV_CONFIG.get("max_blocks_per_book"))


def _jev_client():
    """惰性构建；缺 Key/构建失败只跳过抽查，绝不让 OCR 失败。"""
    global _JEV_CLIENT, _JEV_CLIENT_TRIED
    if _JEV_CLIENT_TRIED:
        return _JEV_CLIENT
    _JEV_CLIENT_TRIED = True
    if not _JEV_CONFIG.get("enabled"):
        return None
    try:
        client = build_judge_client(_JEV_CARDS)
        if not getattr(client, "available", False):
            logger.warning("Jev 抽查已开启但缺少 API Key；本次跳过抽查（不影响识别）")
            return None
        _JEV_CLIENT = client
        return client
    except Exception as exc:  # noqa: BLE001 — 旁路初始化失败不连坐识别
        logger.warning("Jev 客户端初始化失败，本次跳过抽查: %s", exc)
        return None


def _emit_jev_summary(filename, stat) -> None:
    """抽查摘要单独发事件；没有样本/错误就不打扰 GUI。"""
    if not stat or not (stat.get("scored") or stat.get("errors")):
        return
    _emit_event(event="jev_summary", file=filename,
                scored=int(stat.get("scored") or 0),
                low=int(stat.get("low") or 0),
                errors=int(stat.get("errors") or 0))


def _init_page_review(config, cards=None) -> None:
    """每批只读一次配置。卡片 enabled 唯一生效；读不到卡片/配置就关闭。"""
    global _PAGE_REVIEW_CFG, _PAGE_REVIEW_CLIENT
    if cards is None:
        logger.warning("model_cards.json 未读到：页级复核按关闭处理（fail-closed）")
    _PAGE_REVIEW_CFG = page_review_settings(config, cards)
    _PAGE_REVIEW_CLIENT = None
    has_card = bool(cards) and any(
        isinstance(c, dict) and (c.get("id") == "page-review"
                                 or c.get("type") == "page_review")
        for c in (cards.get("judge_cards") or []))
    source = "card" if has_card else "config"
    logger.info("完结复核决策：enabled=%s source=%s model=%s pages=%s",
                bool(_PAGE_REVIEW_CFG.get("enabled")), source,
                _PAGE_REVIEW_CFG.get("model"), _PAGE_REVIEW_CFG.get("pages"))
    _emit_event(event="page_review_decision",
                enabled=bool(_PAGE_REVIEW_CFG.get("enabled")),
                source=source,
                model=_PAGE_REVIEW_CFG.get("model"),
                pages=_PAGE_REVIEW_CFG.get("pages"))


def _page_review_client():
    global _PAGE_REVIEW_CLIENT
    if _PAGE_REVIEW_CLIENT is not None:
        return _PAGE_REVIEW_CLIENT
    if not _PAGE_REVIEW_CFG.get("enabled"):
        return None
    env_name = _PAGE_REVIEW_CFG.get("api_key_env") or ""
    key = os.getenv(env_name, "") if env_name else ""
    if not key:
        logger.warning("页级复核已开启但缺少 %s；本次跳过（不影响交付）", env_name)
        return None
    _PAGE_REVIEW_CLIENT = PageReviewClient(
        key,
        base_url=_PAGE_REVIEW_CFG.get("base_url") or "",
        model=_PAGE_REVIEW_CFG.get("model") or "",
        timeout=float(_PAGE_REVIEW_CFG.get("timeout") or 90),
    )
    return _PAGE_REVIEW_CLIENT


def _run_page_review(filename, filepath, pages, stem, output_dir) -> None:
    """后台复核一本；异常只记 WARNING，绝不冒泡到交付链。"""
    try:
        client = _page_review_client()
        if client is None:
            return
        result = review_pages(filepath, pages, _PAGE_REVIEW_CFG, client)
        if not result.get("sampled") and not result.get("failed"):
            return
        path = write_page_review_report(
            page_review_report_path(output_dir, stem), filename, result)
        _emit_event(event="page_review", file=filename,
                    sampled=int(result.get("sampled") or 0),
                    flagged=int(result.get("flagged") or 0),
                    failed=int(result.get("failed") or 0),
                    errors=int(result.get("error_count") or 0),
                    cost=float(result.get("cost") or 0),
                    report=str(path),
                    threshold_exceeded=bool(result.get("threshold_exceeded")))
    except Exception as exc:  # noqa: BLE001 — 复核是旁路，绝不连坐交付
        logger.warning("页级复核异常 %s: %s", filename, exc)


def _submit_page_review(filename, filepath, pages, stem, output_dir,
                        force=False) -> None:
    """登记到复核线程池；已有报告且非 force 时跳过（避免重复花钱）。"""
    global _PAGE_REVIEW_POOL
    if not _PAGE_REVIEW_CFG.get("enabled"):
        return
    try:
        if page_review_report_path(output_dir, stem).exists() and not force:
            return
    except OSError:
        pass
    if _PAGE_REVIEW_POOL is None:
        _PAGE_REVIEW_POOL = ThreadPoolExecutor(max_workers=2,
                                               thread_name_prefix="page-review")
    rows = [dict(p) for p in (pages or [])]
    _PAGE_REVIEW_FUTURES.append(
        _PAGE_REVIEW_POOL.submit(_run_page_review, filename, filepath,
                                 rows, stem, output_dir))


def _drain_page_reviews(timeout: float = 180.0) -> None:
    """批量收尾：等复核线程结束（有上限），避免进程先退、事件丢失。"""
    global _PAGE_REVIEW_POOL
    pool = _PAGE_REVIEW_POOL
    if pool is None:
        return
    try:
        wait(list(_PAGE_REVIEW_FUTURES), timeout=timeout)
    except Exception:
        pass
    finally:
        _PAGE_REVIEW_POOL = None
        _PAGE_REVIEW_FUTURES.clear()
        pool.shutdown(wait=False)


def _doc_degrade_reason(res: dict, errors: dict, written: set, requested: int):
    """文档级云端解析的降级原因（None = 正常，不必打扰用户）。

    优先报永久性错误（Key/额度/鉴权——重试无意义，必须人工处理）；没有永久
    错误但整本 0 成功时也要报：MinerU 作主引擎，云端解析失败等于这一本退回
    本地逐页链，速度与质量都换了档（2026-10-10 方剂学：上传写超时 → 160 页
    全退逐页慢爬，用户只看到「跑得特别慢」而不知道为什么）。
    """
    if _is_cancelled(res):
        ids = ", ".join(str(x) for x in (res.get("submission_ids") or []))
        suffix = (f"; remote task may continue (task IDs: {ids})" if ids
                  else "; remote task status is unknown")
        return f"cancelled: local polling stopped{suffix}", False
    if _document_result_uncertain(res):
        ids = ", ".join(str(x) for x in (res.get("submission_ids") or []))
        suffix = f" (task IDs: {ids})" if ids else ""
        return ("submitted_result_unknown: cloud task was accepted but no result "
                f"was retrieved{suffix}; automatic document fallback stopped"), False
    etype = str(res.get("error_type") or "").split(":", 1)[0].strip()
    if etype in _PERMANENT_ERROR_TYPES:
        return f"{etype}: {res.get('error') or ''}".strip(), True
    for raw in (errors or {}).values():
        et = str(raw).split(":", 1)[0].strip()
        if et in _PERMANENT_ERROR_TYPES:
            return f"{et}（部分页失败）", True
    if requested and not written:
        first = next(iter((errors or {}).values()), "") or res.get("error") or ""
        if not str(first).strip():
            # 云端 done、ZIP 也解出来了，但整本零文本：不是报错，是该页真没字
            # （整页图/空白）。2026-12-01 控制论 p19 就是这样，日志只剩空冒号。
            first = "云端返回空文本（该页可能无文字/整页图）"
        return f"整本云端解析未出结果，已退回逐页链：{str(first)[:160]}", False
    return None


def _cancelled_error_type(value) -> bool:
    """错误类型是否「用户取消」（兼容 `cancelled: 用户请求跳过/停止` 这类带后缀写法）。

    统一用前缀比较：本项目已有「错误消息含冒号导致 split 切出垃圾值」的先例
    （MinerU quota_error / auth_error 到不了熔断），精确相等迟早会漏判。
    """
    return str(value or "").split(":", 1)[0].strip() == "cancelled"


def _is_cancelled(res: dict) -> bool:
    """本书这次文档级调用是否被用户取消。

    取消**不一定**落在顶层 error_type：云端 client 把它降级成逐页
    `errors[pn] = "cancelled: …"`（MinerUClient._merge），顶层 error_type 往往为空。
    只看顶层会把「取消」误判成「结果未知」
    ——不换云端是对的，但当前文件会继续逐页识别、最后记成 done 而不是 skipped。
    """
    if res.get("cancelled") is True:
        return True
    if _cancelled_error_type(res.get("error_type")):
        return True
    return any(_cancelled_error_type(v) for v in (res.get("errors") or {}).values())


def _document_submission_made(res: dict) -> bool:
    """Whether this document call created a remote job/batch.

    A submitted call is a billing/idempotency boundary even when it returned
    some pages: unresolved pages may use the local page chain, but must not be
    uploaded to another document provider.
    """
    raw_ids = res.get("submission_ids")
    return bool(res.get("submitted") is True or raw_ids)


def _document_result_uncertain(res: dict) -> bool:
    if _is_cancelled(res):
        return False
    return bool(not res.get("pages") and _document_submission_made(res))


# ─── 云端提交账本（P1）：提交即落库，重跑先取结果再决定要不要重传 ───
# 租约：长任务轮询期间会持续心跳刷新，故正常轮询不会被抢；进程被杀后租约
# 自然过期，重跑才能接手（宁可晚 15 分钟，也不要两个进程同时拉同一个任务）。
_SUBMISSION_LEASE_SEC = 900.0
# 单条提交最多被恢复取回几次：远端任务早就死了还一直挂账只会拖慢每本书启动。
_SUBMISSION_MAX_POLLS = 3


def _worker_owner() -> str:
    """租约持有者标识（账本里靠它区分「谁在盯这个任务」）。"""
    host = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "host"
    return f"{host}:{os.getpid()}"


# 同一引擎实例可能被多个 lane 的 router 共享（shared_engines）；sink 是实例属性，
# 并发注入会串 file_id。按实例串行化「注入 → ocr_document → 恢复」区间。
_SUBMISSION_SINK_ENGINE_LOCKS: dict = {}
_SUBMISSION_SINK_LOCK_GUARD = threading.Lock()
# 不可 weakref 的引擎无法按实例登记，回退为全局串行，绝不退化成「每次新建锁」
_SUBMISSION_SINK_FALLBACK_LOCK = threading.Lock()


def _engine_sink_lock(engine):
    key = id(engine)
    with _SUBMISSION_SINK_LOCK_GUARD:
        entry = _SUBMISSION_SINK_ENGINE_LOCKS.get(key)
        if entry is not None and entry[1]() is engine:
            return entry[0]
        # 清理已回收实例的旧槽位：长驻服务（API 每 job 新建引擎）不能无限累积
        for stale_key, (_, stale_ref) in list(_SUBMISSION_SINK_ENGINE_LOCKS.items()):
            if stale_ref() is None:
                _SUBMISSION_SINK_ENGINE_LOCKS.pop(stale_key, None)
        try:
            ref = weakref.ref(engine)
        except TypeError:
            return _SUBMISSION_SINK_FALLBACK_LOCK
        lock = threading.Lock()
        _SUBMISSION_SINK_ENGINE_LOCKS[key] = (lock, ref)
        return lock


def _make_submission_sink(db, fid, engine_tag, tracker=None):
    """生成提交账本回调，供云端适配器在**发请求之前**预留/落账。

    两阶段协议（返回 dict 即表示支持）：
      1. 发请求前调用，rec 里没有 submission_id → 原子预留未决页并写 unknown；
         返回 `{"ok": bool, "pages": [...], "error_type": ...}`。
         `ok=False` 表示账本不可用，**绝不能发请求**；`pages=[]` 表示同家已有
         未决提交覆盖这些页，调用方应跳过（或只提交返回的子集）。
      2. 拿到任务 ID 后用同一个 rec 再调一次 → 同一行升级为 submitted。
    整块放弃：rec 带 `abandon=True` 且没有 submission_id → 把本阶段刚预留的行
    收口为 lost（该块不会上传），避免留下无主的 unknown 抑制行。
    返回 None 的旧式旁路回调保持兼容：调用方自己把 submission_id 写回 rec，
    不再二次调用（避免同一回调收到两条记录）。

    heartbeat=True 只刷新 last_polled_at / 租约，不改状态、不加轮询次数。
    """
    owner = _worker_owner()

    def _sink(record, heartbeat=False):
        rec = record if isinstance(record, dict) else {}
        key = str(rec.get("ledger_key") or "") or uuid.uuid4().hex
        rec["ledger_key"] = key
        if heartbeat:
            ok = db.heartbeat_submission(key, owner=owner,
                                         lease_sec=_SUBMISSION_LEASE_SEC)
            return {"ok": bool(ok), "error_type": None if ok else "ledger_error"}
        if rec.get("abandon"):
            # 整块放弃：预留行由本阶段创建、从未上传，收口 lost 释放页
            ok = db.finish_submission_by_key(key, "lost")
            return {"ok": bool(ok), "error_type": None if ok else "ledger_error",
                    "pages": []}
        pages = [int(p) for p in (rec.get("pages") or [])]
        sid = str(rec.get("submission_id") or "")
        engine = str(rec.get("engine") or engine_tag)
        try:
            if not sid:
                # 发请求前：先问哪些页没被同家未决 attempt 占用，再原子预留。
                # 两步都失败时抛给下面的 ledger_error 分支，禁止 POST。
                free = db.get_unreserved_submission_pages(fid, engine, pages,
                                                          exclude_key=key)
                claimed = (db.reserve_submission_attempt({
                    "idempotency_key": key, "file_id": fid, "engine": engine,
                    "pages": free, "owner": owner,
                    "meta": {"error_type": rec.get("error_type")},
                }) if free else [])
                if not claimed:
                    return {"ok": True, "pages": [], "error_type": None,
                            "reason": "pages_already_pending"}
                rec["pages"] = list(claimed)
                if tracker is not None:
                    tracker["claimed"][key] = list(claimed)
                return {"ok": True, "pages": list(claimed), "error_type": None}
            # 拿到 ID 后更新同一行；写入失败必须让调用方看得见
            ok = db.record_submission({
                "submission_id": sid,
                "file_id": fid,
                "engine": engine,
                "pages": pages,
                "submitted_at": rec.get("submitted_at"),
                "status": "submitted",
                "billing_units": 1,  # 云端文档级按份计费：一次提交 = 1 份
                "idempotency_key": key,
                "owner": owner,
                "lease_until": time.time() + _SUBMISSION_LEASE_SEC,
                "meta": {"error_type": rec.get("error_type")},
            })
            if not ok:
                logger.warning("提交账本升级失败（key=%s）：远端任务 %s 可能仍挂着",
                               key, sid)
                return {"ok": False, "error_type": "ledger_error", "pages": pages}
            if tracker is not None:
                tracker["claimed"][key] = list(pages)
            return {"ok": True, "error_type": None, "pages": pages}
        except Exception as e:  # noqa: BLE001 — 账本故障转成稳定错误类型给调用方
            logger.warning("提交账本落库失败（禁止本次远端提交）: %s", e)
            return {"ok": False, "error_type": "ledger_error", "pages": []}

    return _sink


def _finalize_submission_records(db, res):
    """文档级调用返回后按真实结果收口账本。

    - 本块所有页都在返回页里 → resolved（结果已取回）；
    - 适配器声明 ``final=True``（同步引擎，本次结果就是终局）→ 缺页 lost，
      远端不会再返回缺失页，必须释放页预留；
    - 有任务 ID 但没拿到结果 → 保持 submitted，下次运行先按 ID 取（不重传）；
    - 没有 ID 且是确定性失败 → lost（远端不可能有可回取的任务）；
    - 其余无 ID 情况 → unknown（响应可能丢包），同家重叠页继续抑制；
    - 用户取消 → cancelled（远端可能仍在跑，但用户已明确不要结果）。
    """
    records = res.get("submission_records") or []
    if not records:
        return
    cancelled = _is_cancelled(res)
    pages = res.get("pages") or {}
    errors = res.get("errors") or {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        key = str(rec.get("ledger_key") or "")
        if not key:
            continue
        sid = str(rec.get("submission_id") or "")
        rec_pages = [int(p) for p in (rec.get("pages") or [])]
        if cancelled:
            status = "cancelled"
        elif rec_pages and all(p in pages for p in rec_pages):
            status = "resolved"
        elif rec.get("final"):
            # 同步引擎没有任务 ID 可回取：这一次返回就是最终结果，缺页释放
            status = "lost"
        elif sid:
            # 远端异步任务已取回本块部分页且缺页仅为空页/无未决错误（非超时/断连），
            # 说明该远端任务已达终态、重查也不会多出内容，应直接收口 resolved，
            # 避免含 1~2 页空白页的正常块永久悬挂在 submitted。
            rec_err = str(rec.get("error_type") or "").split(":", 1)[0].strip()
            missing = [p for p in rec_pages if p not in pages]
            missing_errs = [
                str(errors.get(p) or "").split(":", 1)[0].strip()
                for p in missing
            ]
            chunk_completed = (
                bool(rec_pages)
                and any(p in pages for p in rec_pages)
                and not rec_err
                and all(e in ("", "empty", "empty_result") for e in missing_errs)
            )
            status = "resolved" if chunk_completed else "submitted"
        else:
            etype = str(rec.get("error_type") or "").split(":", 1)[0].strip()
            status = ("lost" if etype in _PERMANENT_ERROR_TYPES
                      or etype in ("bad_request", "invalid_response") else "unknown")
        db.finish_submission_by_key(key, status)


def _submission_engines(ocr) -> list:
    """能按任务 ID 回取结果的引擎实例（含 auto 卡内部的候选引擎）。"""
    out, seen = [], set()
    candidates = [getattr(ocr, "primary", None)]
    # SoMark 这类「小米前文档替代」也可能是异步提交，必须一起回取，
    # 否则续跑时会把它当新任务重复上传（双倍计费）。
    candidates.extend(list(getattr(ocr, "early_document_fallbacks", None) or []))
    candidates.extend(list(getattr(ocr, "document_fallbacks", None) or []))
    for eng in candidates:
        if eng is None:
            continue
        stack = [eng]
        stack.extend(inner for _eid, inner in
                     (getattr(eng, "document_engines", None) or []))
        for item in stack:
            eid = str(getattr(item, "engine_id", "") or "")
            if not eid or eid in seen:
                continue
            if not callable(getattr(item, "recover_document_submission", None)):
                continue
            seen.add(eid)
            out.append(item)
    return out


def _write_document_pages(db, fid, pages, pnums, results_by_page, engine_tag,
                          page_engines=None):
    """把文档级云端返回的页写库（空页/质检不过的页留给逐页兜底）。

    ``page_engines`` 是 auto 编排层给出的「按页真实引擎」；多接手时同一批结果
    可能来自不同云端，整批用 res.engine 会把先前的页错记到最后一家名下。
    返回已写入页码集合。文档级主链路与「恢复已提交任务」共用同一套写入口径。
    """
    written: set = set()
    page_engines = page_engines or {}
    for pn in sorted(pnums):
        md = (pages.get(pn) or "").strip()
        if not md:
            continue  # 空页/失败页留给逐页兜底
        pn_engine = str(page_engines.get(pn) or engine_tag)
        # 质量门（坑点23 同款保守判据，纯文本分支——MinerU 无页面图可判截断）：
        # 补漏救出的多是难点页，坏页以 0.95 置信度混进生成管线比失败更糟；
        # 不合格页不落库，留给逐页兜底链（paddle→rapid）重试
        ok, reason = assess_ocr_quality(md)
        if not ok:
            logger.warning("%s 页 %d 文本质检不过(%s)，留给逐页兜底",
                           engine_tag, pn, reason)
            continue
        db.update_page_ocr(fid, pn, "done", text=md, md_text=md,
                           confidence=0.95, engine=pn_engine, words=[],
                           error_msg=None)
        results_by_page[pn] = {"page_num": pn, "text": md, "ok": True,
                               "engine": pn_engine}
        db.increment_processed(fid)
        written.add(pn)
    return written


def _recover_cloud_submissions(db, ocr, fid, pnums, results_by_page, total_pages,
                               filename, used_engine, output_dir=None):
    """开始识别前，先按账本取回「上次已提交但没拿到结果」的云端任务。

    提交是计费/幂等边界：进程被杀或轮询失败时远端可能仍在跑并已扣额度，
    直接重传就是双倍计费。这里只按任务 ID 去取（不上传），取回的页直接落库；
    取不到再交原链路。返回 (剩余 pnums, 生效引擎名)。
    """
    try:
        rows = db.get_recoverable_submissions(fid)
    except Exception as e:
        logger.warning("读取云端提交账本失败（跳过恢复）: %s", e)
        return pnums, used_engine
    if not rows:
        return pnums, used_engine
    engines = {str(getattr(e, "engine_id", "")): e for e in _submission_engines(ocr)}
    assets_dir = os.path.join(output_dir, "assets") if output_dir else None
    owner = _worker_owner()
    written_all: set = set()
    for row in rows:
        pages = [int(p) for p in (row.get("pages") or [])]
        missing = [p for p in pages if p in pnums]
        sid = str(row.get("submission_id") or "")
        engine_id = str(row.get("engine") or "")
        if not missing:
            # 这些页已被本地链/其他引擎补齐，远端结果不再需要
            db.finish_submission(row["id"], "resolved")
            continue
        engine = engines.get(engine_id)
        if not sid or engine is None:
            # 没有任务 ID（无从回取）或该引擎已不在配置里：收口，别再挂账
            db.finish_submission(row["id"], "lost")
            continue
        attempts = int(row.get("poll_attempts") or 0)
        if attempts >= _SUBMISSION_MAX_POLLS:
            logger.warning("%s 云端提交 %s 已取回 %d 次仍无结果，停止重试；"
                           "账本保留 unknown（远端可能仍在跑，同家页不重提）",
                           filename, sid, attempts)
            db.finish_submission(row["id"], "unknown")
            continue
        if not db.claim_submission(row["id"], owner, _SUBMISSION_LEASE_SEC):
            continue  # 别的进程/lane 正在轮询，不双重拉取
        logger.warning("%s 恢复云端提交 %s（%s，%d 页），先取结果不重传",
                       filename, sid, engine_id, len(missing))
        db.add_log(fid, "INFO",
                   f"恢复已提交的云端任务 {sid}（{engine_id}）：先取结果，不重新上传")
        try:
            # 恢复必须传「当初提交的完整块页序」：云端 ZIP/JSON 按块内 0 基顺序
            # 排列，只传 missing 子集会让 expected_pages 与实际不符，直接抛
            # out_of_range → 恢复失败 → 标 lost → 原链路重传（双倍计费）。
            fetch_pages = pages or missing
            got = engine.recover_document_submission(
                sid, fetch_pages, assets_dir=assets_dir) or {}
        except Exception as e:  # noqa: BLE001 — 恢复失败不连坐识别
            logger.warning("恢复云端提交 %s 异常: %s", sid, e)
            got = {"ok": False, "error_type": "internal_error", "error": str(e)}
        # 取回后只保留本书还缺的页（其余页已被本地链补齐）
        got_pages = {p: t for p, t in (got.get("pages") or {}).items()
                     if p in missing}
        written = _write_document_pages(db, fid, got_pages, missing,
                                        results_by_page, engine_id)
        returned = all(p in got_pages for p in missing)
        etype = str(got.get("error_type") or "").split(":", 1)[0].strip()
        terminal = (etype in _PERMANENT_ERROR_TYPES
                    or etype in ("bad_request", "invalid_response",
                                 "task_failed", "not_found"))
        if returned:
            db.finish_submission(row["id"], "resolved", poll_attempts_inc=1)
        elif terminal:
            # 远端明确拒绝了这次任务（任务被删/参数错）：可以收口释放页预留
            logger.warning("%s 云端提交 %s 被远端拒绝（%s），收口为 lost",
                           filename, sid, etype or "no_result")
            db.finish_submission(row["id"], "lost", poll_attempts_inc=1)
        elif attempts + 1 >= _SUBMISSION_MAX_POLLS:
            # 轮询次数用尽 ≠ 远端没接单：保留 unknown，只停止自动轮询。
            logger.warning("%s 云端提交 %s 取回 %d 次仍无结果，保留 unknown",
                           filename, sid, attempts + 1)
            db.finish_submission(row["id"], "unknown", poll_attempts_inc=1)
        else:
            db.finish_submission(row["id"], "submitted", poll_attempts_inc=1)
        if written:
            written_all |= written
            used_engine = engine_id or used_engine
            _status(file=filename, pages=f"{len(written_all)}/{total_pages}",
                    stage="文本识别", engine=used_engine)
    if written_all:
        logger.info("%s 云端提交恢复：取回 %d 页，剩余 %d 页继续原链路",
                    filename, len(written_all), len(pnums - written_all))
        db.add_log(fid, "INFO",
                   f"恢复云端任务取回 {len(written_all)} 页（未重新上传）")
    return pnums - written_all, used_engine


def _document_ocr_pages(db, engine, fid, filepath, pnums, results_by_page,
                        render_dpi, total_pages, filename, output_dir=None,
                        outcome=None, notify_degrade=True):
    """文档级 OCR（MinerU 云）：整 PDF 上传解析，成功页直接落库。

    engine: 文档级引擎（MinerUCloudEngine，须有 ocr_document()）。
    空 md 页不写（留给逐页兜底做 blank 0.98 终判/降级 OCR）。返回已写入页码集合。
    """
    if engine is None or not getattr(engine, "ocr_document", None):
        logger.warning("document_level 引擎缺少 ocr_document()，跳过文档级 OCR")
        return set()
    # 续跑透明化：文档级引擎按 pnums 只导出/上传**未完成的页**
    # （core/mineru_api.parse_pdf → _chunk_ranges(page_nums)），已识别页不重传。
    # 但云端按**块**计费（默认 190 页/块；单块超 200MB 还会二分重切），不是按本、
    # 也不是「剩余页数就算 1 份」。份数讲错，用户会拿错口径做预算（2026-11-25）。
    try:
        already = db.get_file_by_id(fid) or {}
        done_before = int(already.get("processed_pages") or 0)
    except Exception:
        done_before = 0
    # 引擎名要看**真正干活的那家**：自动分发卡（auto-ocr）的 engine_id 是
    # "auto"，直接用它会把这个名字写进日志与落库记录（2026-11-26 复核发现）。
    _eng_tag = str(getattr(engine, "active_engine_id", "")
                   or getattr(engine, "engine_id", "") or "cloud")
    if done_before > 0:
        from core.mineru_api import DEFAULT_CHUNK_PAGES
        chunk_pages = int(getattr(engine, "chunk_pages", 0)
                          or getattr(getattr(engine, "client", None), "chunk_pages", 0)
                          or DEFAULT_CHUNK_PAGES)
        chunks = -(-len(pnums) // chunk_pages)
        msg = (f"续跑：只上传未完成的 {len(pnums)} 页"
               f"（已识别 {done_before}/{total_pages} 页跳过）；"
               f"按 {chunk_pages} 页/块计约 {chunks} 份额度"
               f"（单块超 200MB 会二分，实际可能更多）")
        logger.info("%s: %s", filename, msg)
        db.add_log(fid, "INFO", msg)
    # 云端解析是一段**无输出**的长阻塞（正常几分钟到大半小时），期间 GUI 收不到
    # 任何状态行，只能靠「等待响应 Ns」心跳——而那个心跳既说不出在干什么，
    # 也不带任何有用信息。这里先把「在干什么、大概多久」讲清楚，
    # GUI 据此显示「云端解析中」而不是干等（2026-10-10 用户反馈）。
    _est = max(1, round(len(pnums) / 3))  # 实测约 3 页/秒（vlm），仅作量级提示
    # 状态与日志都用引擎自己的名字：自动分发卡的 engine_id 是 "auto"，
    # 用它会把这个名字写进 GUI 状态行。
    _status(file=filename, stage="云端解析", engine=_eng_tag,
            pages=f"0/{len(pnums)}", scan="上传未完成页解析中", conf="")
    logger.info("%s 云端解析开始：%s，%d 页，预计 %d~%d 分钟",
                _eng_tag, filename, len(pnums), max(1, _est // 60), max(2, _est // 30))
    # 图片资产目录：内容寻址共享库 `<output_dir>/assets/images/<sha>.<ext>`——文件名就是
    # 内容哈希，所有书共用一份，重复图天然去重。共享而非按 fid 分目录，是为了让
    # 交付层（MD 随附 images/ 目录）不必知道 fid 也能取到图，续跑与重输出同理。
    assets_dir = os.path.join(output_dir, "assets") if output_dir else None
    # 提交账本：先注入落库回调，云端**发请求之前**就会落一条记录——
    # 进程被杀时上层仍知道「远端可能有任务」，否则重跑只能重传（双倍计费）
    _sink_tracker = {"claimed": {}}
    _sink = _make_submission_sink(db, fid, _eng_tag, tracker=_sink_tracker)
    _set_sink = getattr(engine, "set_submission_sink", None)
    res = None
    with _engine_sink_lock(engine):
        # 必须在锁内读取旧 sink：锁外读取可能拿到并发另一本书刚注入的值
        _old_sink = getattr(engine, "submission_sink", None)
        if callable(_set_sink):
            try:
                _set_sink(_sink)
            except Exception as e:  # noqa: BLE001 — 旁路记账
                logger.warning("注入提交账本失败（不影响识别）: %s", e)
        try:
            res = engine.ocr_document(filepath, sorted(pnums), assets_dir=assets_dir)
        except Exception as exc:  # noqa: BLE001 — 适配器异常降级为整本失败
            # 此前这里没有 try：SoMark/Paddle/Unisound 里未包装的异常（如图片下载
            # OSError）会一路穿到 run_recognize 的 except，整本 fatal、不再走文档兜底
            # 与逐页救援。这里把它降级成「本家整本失败」，后续链照常接管。
            logger.exception("%s 文档级解析未捕获异常，降级为整本失败", _eng_tag)
            res = {"ok": False, "pages": {}, "engine": _eng_tag,
                   "errors": {pn: f"internal_error: {exc}" for pn in pnums},
                   "error_type": "internal_error", "error": str(exc)}
        finally:
            # 同实例串行跑下一本书时必须换回自己的 sink，避免串 file_id
            if callable(_set_sink):
                try:
                    _set_sink(_old_sink)
                except Exception:  # noqa: BLE001 — 旁路记账
                    logger.warning("恢复提交账本回调失败", exc_info=True)
    # 异常穿出 ocr_document 时适配器来不及回传 submission_records：
    # 把本次调用已预留但未在 res 中出现的行补进 records，交给统一收口。
    # 无 submission_id 且非确定性失败时收口为 unknown 是「防双倍计费」的既定
    # 权衡（远端可能已接单），不强行标 lost 放行重传。
    _finalized_keys = {
        str(r.get("ledger_key") or "") for r in (res.get("submission_records") or [])
        if isinstance(r, dict)
    }
    _orphan_records = [
        {"ledger_key": k, "pages": list(p), "engine": _eng_tag,
         "error_type": "internal_error"}
        for k, p in _sink_tracker["claimed"].items()
        if k not in _finalized_keys
    ]
    if _orphan_records:
        res.setdefault("submission_records", []).extend(_orphan_records)
    # 返回后按真实结果收口（取回→resolved；有 ID 无结果→留给下次先取结果）
    try:
        _finalize_submission_records(db, res)
    except Exception as e:  # noqa: BLE001 — 旁路记账
        logger.warning("提交账本收口失败（不影响识别）: %s", e)
    if _document_result_uncertain(res):
        res["submission_state"] = "submitted_result_unknown"
    if outcome is not None:
        outcome.clear()
        outcome.update(res)
    # 额度是按「提交份数」扣的，且**提交即扣**；usage 却缓冲在引擎内存里，
    # 原本要等整本识别阶段收尾才落库——这一本只要被中断/进程被杀，已经烧掉的
    # 份数在账上就完全不可见（2026-10-10 方剂学实测：文档级提交+重试至少 6 份，
    # usage_calls 里 0 条）。故紧贴消费处落账一次（引擎自己的 take_usage 排空，
    # 路由后续再 drain 不会重复）。
    _flush_ocr_usage(db, engine, fid)
    # 真正回页的引擎（自动分发可能已换过一家）：日志/状态/事件都用它
    _used_tag = str(res.get("engine") or _eng_tag)
    pages = res.get("pages") or {}
    errors = res.get("errors") or {}
    written = _write_document_pages(db, fid, pages, pnums, results_by_page, _used_tag,
                                    page_engines=res.get("page_engines"))

    if errors:
        # 页号压缩 + 按原因归并：444 页 empty 曾把一整本页号全打出来（4000+ 字符），
        # 界面看起来像「一堆报错」且掩盖了真正的失败原因。
        _reason_pages: dict = {}
        for _pn, _msg in errors.items():
            _reason_pages.setdefault(str(_msg)[:120], []).append(_pn)
        _summary = "; ".join(
            f"{compress_page_nums(_pns)}: {_reason}"
            for _reason, _pns in _reason_pages.items())
        # 纯空白/剩余免费额度切片不算失败：会由后续兜底链接手，降 INFO 不刷 WARNING。
        _benign_prefixes = {"empty", "empty_result", "quota_partial_skip"}
        _all_benign = all(
            str(_msg).split(":", 1)[0].strip() in _benign_prefixes
            for _msg in errors.values())
        if _all_benign:
            logger.info("%s 云端未出 %d 页（空白/剩余额度切片，转后续兜底）: %s",
                        _used_tag, len(errors), _summary)
        else:
            logger.warning("%s 部分页失败 %d 页: %s", _used_tag, len(errors), _summary)
    # 主引擎降级要让用户**看见**（不只是日志里一行）。兜底时代降级无所谓，
    # 文档级引擎作主引擎时降级=交付质量与速度换档，用户该收到桌面通知。
    # 兜底引擎自身降级（如 SoMark 剩余额度不够切块）不发事件、不写 DB WARN：
    # 后面还有整条兜底链补漏，避免制造「主引擎需要你处理」的假警报。
    degrade = (_doc_degrade_reason(res, errors, written, len(pnums))
               if notify_degrade else None)
    if degrade:
        reason, permanent = degrade
        logger.warning("%s: 云端解析降级 → %s", filename, reason)
        db.add_log(fid, "WARN", f"云端解析降级：{reason}")
        _emit_event(event="ocr_degraded", engine=_used_tag, file=filename,
                    reason=reason[:200], permanent=permanent)
    if written:
        # 文件日志与 db 同口径：文档级引擎成功时静默曾导致「看不到它干活」被误判不可用（09-05）
        # 未返回页要与「显式失败」分开报：这些页会静默转逐页链（本地引擎），
        # 一本里就混进了两种引擎的排版风格——不写出来用户只看到「成功 N 页」会以为全云端。
        missing = len(pnums) - len(written) - len(errors)
        tail = f"，未返回 {missing} 页（转逐页兜底）" if missing > 0 else ""
        logger.info("%s 文档级 OCR: 成功 %d 页，失败 %d 页%s",
                    _used_tag, len(written), len(errors), tail)
        db.add_log(fid, "INFO",
                   f"{_used_tag} 文档级 OCR: 成功 {len(written)} 页，"
                   f"失败 {len(errors)} 页{tail}")
        _status(file=filename, pages=f"{len(written)}/{total_pages}", stage="文本识别",
                engine=_used_tag, dpi=render_dpi)
    return written


def _apply_document_pages(db, engine, fid, filepath, pnums, results_by_page,
                          render_dpi, total_pages, filename, used_engine,
                          output_dir=None, outcome=None, notify_degrade=True):
    """整本走文档级引擎：成功页直接落库，剩余页退回逐页处理。

    返回 (剩余 pnums, 生效引擎名)。主引擎为文档级（2.5）与文档级兜底（2.6）共用。
    """
    doc_written = _document_ocr_pages(
        db, engine, fid, filepath, pnums, results_by_page,
        render_dpi=render_dpi, total_pages=total_pages, filename=filename,
        output_dir=output_dir, outcome=outcome, notify_degrade=notify_degrade,
    )
    if doc_written:
        # 自动分发引擎的 engine_id 是 "auto"，真正干活的是它选中的云端引擎：
        # 统计/日志要记真实名（last_engine_id），否则「引擎=auto」混进用量表。
        used_engine = (getattr(engine, "last_engine_id", "")
                       or getattr(engine, "engine_id", used_engine))
        # 已写页从逐页兜底集合剔除，避免重复 OCR
        pnums = pnums - doc_written
    return pnums, used_engine


# 兼容旧 config 字段 document_fallback_min_pages：云 OCR 免费后文档级兜底不再
# 按页数门槛跳过（空缺页集合才不试），该值仅保留给诊断/旧配置读取。
_DOC_FALLBACK_MIN_PAGES = 50


_BLANK_PRECHECK_MAX_PAGES = 30


def _filter_blank_pages_before_cloud(db, fid, filepath, pnums, results_by_page,
                                     text_fallback=None):
    """二道云端文档级救援前快速筛除空白页（避免白传云端 + 虚假降级告警）。

    仅当剩余缺页 ≤30 且源文件真实存在时才渲染 100 DPI 做空白检：整本失败
    （数百页）时不白花渲染时间，直接交给下一家云端。保留坑点 26 短文本兜底。
    """
    if (not pnums or len(pnums) > _BLANK_PRECHECK_MAX_PAGES
            or not filepath or not os.path.isfile(filepath)
            or not str(filepath).lower().endswith(".pdf")):
        return pnums
    skipped: set[int] = set()
    fb_map = text_fallback or {}
    try:
        for pn, img in pdf_to_images(filepath, dpi=100, only_pages=set(pnums)):
            if pn not in pnums or not _is_blank_page(img):
                continue
            fb_text = str(fb_map.get(pn, "") or "")
            if len(fb_text.strip()) >= 2:
                db.update_page_ocr(
                    fid, pn, "done", text=fb_text, md_text="",
                    confidence=0.5, engine="pdf_text_fallback",
                    words=[], error_msg="blank_render, fallback=pdf_text",
                )
                results_by_page[pn] = {
                    "page_num": pn, "text": fb_text, "ok": True,
                    "engine": "pdf_text_fallback",
                }
                logger.info("云端救援前空白页文本层兜底: page=%d", pn)
            else:
                db.update_page_ocr(
                    fid, pn, "done", text="", md_text="",
                    confidence=1.0, engine="blank_skip", words=[],
                    error_msg=None,
                )
                results_by_page[pn] = {
                    "page_num": pn, "text": "", "ok": True,
                    "engine": "blank_skip",
                }
                logger.info("云端救援前跳过空白页: page=%d", pn)
            db.increment_processed(fid)
            skipped.add(pn)
    except Exception as exc:  # noqa: BLE001 — 预检失败不阻断云端兜底
        logger.warning("云端救援前空白页预检失败（跳过预检继续救援）: %s", exc)
        return pnums
    return pnums - skipped


def _try_document_chain(db, ocr, fid, filepath, pnums, results_by_page,
                        render_dpi, total_pages, filename, used_engine,
                        output_dir=None, outcome=None, tried_engines=None,
                        text_fallback=None):
    """文档级主引擎留下缺页时，按兜底链让后续**已配置且可用的文档级云端**接手。

    云 OCR 免费：首家 unknown/partial 不再阻止换家；每家只拿到当时尚缺的页，
    已写入的页不会被覆盖。取消是唯一停止边界。
    返回 (剩余 pnums, 生效引擎名, 本次已试过的引擎 id 列表)——后者要传给
    _rescue_with_document_fallback，避免同一家被试两遍。
    """
    tried: list[str] = []
    # 文档级主引擎缺结果时，先试「小米前文档替代」（SoMark），再试后置 MinerU；
    # 两者都只传剩余未完成页，不会重复计费。
    _chains = (list(getattr(ocr, "early_document_fallbacks", None) or [])
               + list(getattr(ocr, "document_fallbacks", None) or []))
    chain = [e for e in _chains
             if getattr(e, "available", False)
             and e is not getattr(ocr, "primary", None)]
    if not pnums or not chain:
        return pnums, used_engine, tried
    # 先快速筛除少量空白页：真空白页不再上传第二家云端制造虚假降级告警
    pnums = _filter_blank_pages_before_cloud(
        db, fid, filepath, pnums, results_by_page, text_fallback=text_fallback)
    if not pnums:
        return pnums, used_engine, tried
    for engine in chain:
        if not pnums:
            break
        eid = getattr(engine, "engine_id", "document")
        tried.append(eid)
        if tried_engines is not None and not any(
                engine is seen for seen in tried_engines):
            tried_engines.append(engine)
        attempt_outcome = {}
        logger.info("文档级主引擎后剩余 %d 页，交云端兜底 %s 补漏",
                    len(pnums), eid)
        pnums, used_engine = _apply_document_pages(
            db, engine, fid, filepath, pnums, results_by_page,
            render_dpi=render_dpi, total_pages=total_pages, filename=filename,
            used_engine=used_engine, output_dir=output_dir, outcome=attempt_outcome,
            notify_degrade=False,
        )
        if outcome is not None:
            outcome.clear()
            outcome.update(attempt_outcome)
        if _is_cancelled(attempt_outcome):
            # 用户取消后不能再向任何云端提交后续块
            tried.extend(getattr(item, "engine_id", "document") for item in chain)
            break
    return pnums, used_engine, tried


def _rescue_with_document_fallback(db, ocr, fid, filepath, error_pages, results_by_page,
                                   render_dpi, total_pages, filename, used_engine,
                                   output_dir=None, skip_ids=(), outcome=None,
                                   chain=None, phase="本地链未救回", skip_engines=()):
    """按顺序把失败页交文档级云端链救援。

    默认链是后置 MinerU（2026-11-25 重构，用户要求 MinerU 后排）；传入
    chain/phase 可复用同一套救援逻辑做「小米前云端替代」（SoMark）。链上每个
    引擎各自 try：一个不可用/失败不影响下一个，救回的页立即从待救援集合剔除。
    skip_ids：本次已经试过的引擎 id；skip_engines：同一批试过的引擎实例
    （多卡/替身可能共用 engine_id，按实例再去重一次）。
    返回 (剩余 error_pages, 生效引擎名)。被救页保留在 page_errs 作审计。
    """
    if not error_pages:
        return error_pages, used_engine
    if chain is None:
        chain = list(getattr(ocr, "document_fallbacks", None) or [])
    for engine in chain:
        if not error_pages:
            break
        eid = getattr(engine, "engine_id", "document")
        if eid in (skip_ids or ()) or any(
                engine is seen for seen in (skip_engines or ())):
            logger.info("文档级兜底 %s 本次已试过，跳过（不重复上传）", eid)
            continue
        if not getattr(engine, "available", False):
            logger.info("文档级兜底 %s 不可用，跳过", eid)
            continue
        rescue_pages = sorted(set(error_pages))
        logger.info("%s：剩余 %d 页 [%s] 交文档级兜底 %s",
                    phase, len(rescue_pages), filename, eid)
        attempt_outcome = {}
        rescued = _document_ocr_pages(
            db, engine, fid, filepath, rescue_pages, results_by_page,
            render_dpi=render_dpi, total_pages=total_pages, filename=filename,
            output_dir=output_dir, outcome=attempt_outcome,
            notify_degrade=False,
        )
        if outcome is not None:
            outcome.clear()
            outcome.update(attempt_outcome)
        if _is_cancelled(attempt_outcome):
            break
        if rescued:
            used_engine = eid
            error_pages = [p for p in error_pages if p not in rescued]
    return error_pages, used_engine


def _blank_terminal_judge(img, pn, text_fallback):
    """重试/补漏穷尽后的空白终判（0.98 阈值）：近全白页按空白收尾。

    历史坑点：28 页「全链空」实为漏判空白页；但「全链空」也可能是不可见
    文字层标题页——文本层有字先兜底（坑点 26）。返回结果 dict 或 None
    （非空白页，交给后续兜底/标 error）。
    """
    if not _is_blank_page(img, threshold=0.98):
        return None
    fb_text = (text_fallback or {}).get(pn, "")
    if len(fb_text.strip()) >= 2:
        logger.info("空白终判被文本层兜底: page=%d", pn)
        return {
            "page_num": pn, "text": fb_text, "md_raw": "",
            "confidence": 0.5, "words": [],
            "engine": "pdf_text_fallback",
            "error_msg": "blank_inferred, fallback=pdf_text", "ok": True,
        }
    logger.info("复判为空白页: page=%d", pn)
    return {
        "page_num": pn, "text": "", "md_raw": "",
        "confidence": 1.0, "words": [], "engine": "blank_inferred",
        "error_msg": None, "ok": True,
    }


def _fallback_rescue_pages(db, ocr, fid, error_pages, results_by_page,
                           failed_images, used_engine):
    """文档级补漏后仍失败的页，用本地 fallback 链（paddle→rapid）逐页最后救援。

    只在配了 document_fallback 时调用（此时主引擎失败页未试过 per-page 链，
    循环后的 MinerU 补漏先接管；仍漏的页这里补最后一层）。
    返回 (剩余 error_pages, 生效引擎名)。
    """
    if not error_pages or not hasattr(ocr, "ocr_fallback_only"):
        return error_pages, used_engine
    remaining = set(error_pages)
    for pn in sorted(remaining):
        img = failed_images.get(pn)
        if img is None:
            continue  # 渲染失败页（pdf_render_failed）无图可补
        try:
            res = ocr.ocr_fallback_only(img)
        except Exception as exc:
            logger.error("fallback 补漏异常: page=%d error=%s", pn, exc)
            continue
        if res.get("text") and not res.get("error"):
            eng = res.get("engine", "rapid")
            db.update_page_ocr(fid, pn, "done", text=res["text"],
                               md_text=res.get("md_raw", ""),
                               confidence=res.get("confidence", 0),
                               engine=eng, words=res.get("words", []), error_msg=None)
            results_by_page[pn] = {"page_num": pn, "text": res["text"], "ok": True,
                                   "engine": eng}
            db.increment_processed(fid)
            used_engine = eng
            logger.info("fallback 补漏成功: page=%d engine=%s", pn, eng)
            remaining.discard(pn)
        else:
            logger.warning("fallback 补漏失败: page=%d engine=%s error=%s",
                           pn, res.get("engine"),
                           (res.get("error") or "empty_ocr_text")[:120])
    return sorted(remaining), used_engine


_RECOVERY_POLL_INTERVAL = 2.0  # 主引擎恢复等待的轮询间隔（秒）

# 永久性错误类型：重试无意义（配置/账号问题，不会自愈），逐页重试只会白烧
# 云端调用（quota_error 时一本书每页 3 次必败调用）。命中即断出交给兜底链。
_PERMANENT_ERROR_TYPES = frozenset({"missing_api_key", "auth_error", "quota_error"})

# 瞬时错误：抖动可能自愈，逐页重试仍有意义（区别于 sensitive/low_quality 这类页面属性）
_TRANSIENT_ERROR_TYPES = frozenset({
    "network_error", "server_error", "rate_limited", "timeout", "endpoint_error",
})


def _wait_for_primary_recovery(ocr, max_wait=None) -> bool:
    """主引擎冷却/熔断恢复中：轮询等待恢复，返回是否经历了等待。

    每 _RECOVERY_POLL_INTERVAL 秒查一次 primary_ok，恢复即提前返回（不干等满）。
    预计恢复时长超过 max_wait → 不等待直接返回 False（白等不如早切，省书时间；
    config ocr.document_fallback_wait_seconds 可调，默认 120s）。
    """
    if max_wait is None:
        max_wait = float(getattr(ocr, "document_fallback_wait_seconds", 120.0) or 120.0)
    wait = float(getattr(ocr, "primary_recovery_seconds", 0.0) or 0.0)
    if wait <= 0:
        return False
    if wait > max_wait:
        logger.warning(
            "主引擎 %s 恢复需 %.0fs，超过等待上限 %.0fs，不等待直接走文档级兜底",
            ocr.primary_engine_id, wait, max_wait)
        return False
    logger.warning("主引擎 %s 冷却/熔断恢复中，轮询等待最多 %.0fs（避免整本烧 MinerU 额度）",
                   ocr.primary_engine_id, max_wait)
    waited = 0.0
    while waited < wait:
        time.sleep(_RECOVERY_POLL_INTERVAL)
        waited += _RECOVERY_POLL_INTERVAL
        if ocr.primary_ok:
            logger.info("主引擎 %s 已恢复，提前继续（等待 %.0fs）", ocr.primary_engine_id, waited)
            return True
    return True


def _retry_pages_with_primary(db, ocr, fid, error_pages, results_by_page,
                              failed_images, used_engine):
    """主引擎冷却/熔断恢复后，把失败页先用主引擎重试一遍（省 MinerU 额度）。

    返回 (剩余 error_pages, 生效引擎名)。只处理有缓存图片的页。
    """
    remaining = set(error_pages)
    for pn in sorted(remaining):
        img = failed_images.get(pn)
        if img is None:
            continue
        try:
            res = ocr.ocr_image(img)
        except Exception as exc:
            logger.error("主引擎恢复重试异常: page=%d error=%s", pn, exc)
            continue
        if res.get("text") and not res.get("error"):
            eng = res.get("engine") or ocr.primary_engine_id or "rapid"
            db.update_page_ocr(fid, pn, "done", text=res["text"],
                               md_text=res.get("md_raw", ""),
                               confidence=res.get("confidence", 0),
                               engine=eng, words=res.get("words", []), error_msg=None)
            results_by_page[pn] = {"page_num": pn, "text": res["text"], "ok": True,
                                   "engine": eng}
            db.increment_processed(fid)
            used_engine = eng
            logger.info("主引擎恢复后重试成功: page=%d engine=%s", pn, eng)
            remaining.discard(pn)
    return sorted(remaining), used_engine


def run_recognize(db, ocr, filepath, output_dir, max_retries=2, force=False, force_ocr=False,
                  ocr_workers=1, denoise=True, max_inflight=0):
    """文本识别 — 扫描件走OCR，可复制件直接抽取文本层；force_ocr=True 时强制走硬识别。返回 (file_id, pages_text, stats_dict)"""
    file_type = get_file_type(filepath)
    filename = Path(filepath).stem
    fr = db.add_file(filepath)
    fid = fr.get("id")
    if not isinstance(fid, int) or isinstance(fid, bool) or fid <= 0:
        # 绝不带着空 id 往下走：add_page/update_page_ocr 的 WHERE 会全部落空，
        # 最后只在 0 页门禁报「引擎没产出」，把归档 bug 伪装成 OCR 故障。
        row = db.get_file_by_path(filepath) or {}
        resolved = row.get("id")
        if isinstance(resolved, int) and not isinstance(resolved, bool) and resolved > 0:
            fid = resolved
        else:
            raise RuntimeError(
                f"run_recognize 拿不到有效 file_id: path={filepath!r} "
                f"add_file 返回={fr!r} 复查行={row!r}")
    # 整本降级是按书生效的：这里清位，避免上一本的 DeepSeek 复读拖累下一本。
    if hasattr(ocr, "clear_book_demotion"):
        ocr.clear_book_demotion()

    expected_pages = fr.get("total_pages") or (1 if file_type != "pdf" else 0)
    if file_type == "pdf" and not expected_pages:
        try:
            expected_pages = get_pdf_page_count(filepath)
        except Exception:
            expected_pages = 0

    # force / force_ocr 任一为真都绕过「整文件已完成」缓存
    if db.is_stage_done(fid, "recognize") and not force and not force_ocr:
        dps = db.get_done_pages(fid)
        if not expected_pages or len(dps) >= expected_pages:
            pages = [f"--- 第{p['page_num']}页 ---\n{(p.get('ocr_text') or '')}" for p in dps]
            return fid, pages, {"pages": len(dps), "engine": dps[0].get("ocr_engine","") if dps else "cached", "time": "0s"}

    # 一旦重新进入识别（强制 OCR / 失败页续跑），已有输出就不能再按 done 复用。
    db.mark_stage(fid, "output", "pending")
    db.update_file_status(fid, "processing")
    # 重跑归零；断点续跑保留已完成页数，避免进度条/统计被清掉
    if force or force_ocr:
        db.reset_processed(fid)
    else:
        done_n = len(db.get_done_pages(fid))
        if hasattr(db, "set_processed_pages"):
            db.set_processed_pages(fid, done_n)
        else:
            db.reset_processed(fid)
    db.add_log(fid, "INFO", f"文本识别: {filepath}")
    if hasattr(ocr, "set_usage_context"):
        ocr.set_usage_context(fid)

    all_text, error_pages = [], []
    fb_pages, sfb_pages, nfb_pages, page_errs = [], [], [], []
    tli = None; total_pages = 0; render_dpi = "N/A"; ocr_times = []
    used_engine = getattr(ocr, "primary_engine_id", "rapid")
    # 统一按页收集，最后再按页序拼 all_text（避免缓存页/OCR页顺序错乱）
    results_by_page = {}
    failed_images: dict[int, Any] = {}  # 失败页原图缓存（文档级补漏后 paddle/rapid 最后救援用）
    skip_flag = {"skip": False}
    # Jev 质量抽查：只在有 bbox 的逐页 OCR 成功结果上跑，失败不连坐页状态。
    judge_client = _jev_client()
    judge_budget = ({"left": int(_JEV_CONFIG.get("max_blocks_per_book") or 0)}
                    if judge_client else None)
    judge_stat = {"scored": 0, "low": 0, "errors": 0}
    judge_lock = threading.Lock()

    try:
        if file_type == "pdf":
            total_pages = get_pdf_page_count(filepath)
            db.update_file_pages(fid, total_pages)
            for pn in range(1, total_pages + 1):
                db.add_page(fid, pn)

            text_by_page, ocr_needed, class_reason, class_ratio, text_fallback = _classify_pdf_pages(
                filepath, total_pages, force_ocr=force_ocr
            )

            if ocr and hasattr(ocr, "get_recommended_dpi"):
                render_dpi = ocr.get_recommended_dpi(total_pages)
            else:
                render_dpi = 150 if total_pages > 300 else (200 if total_pages > 100 else 300)
            if class_ratio > 0.3 and not force_ocr:
                # 混合 PDF 文本页走文本层，OCR 页可降 DPI；但降后不低于 144，
                # 且基准本身低于 144 时（小米 120）不得反向抬高
                if isinstance(render_dpi, (int, float)):
                    render_dpi = max(min(int(render_dpi), 144), int(render_dpi) - 56)
                else:
                    render_dpi = 144

            _status(file=filename, pages=f"0/{total_pages}", stage="预检",
                    scan=class_reason, text_ratio=class_ratio, dpi=render_dpi)
            db.add_log(
                fid, "INFO",
                f"预检: {class_reason}, 文本页={len(text_by_page)}, OCR页={len(ocr_needed)}, "
                f"文本比例={class_ratio}",
            )

            reprocess = force or force_ocr
            pending_nums = {p["page_num"] for p in db.get_pending_pages(fid)}

            # ── 1) 有文本层的页：直接写入（或断点续跑时复用缓存）──
            t0 = time.time()
            text_done = 0
            _last_text_status = t0
            _TEXT_STATUS_INTERVAL = 2.0  # 文本层页是毫秒级，每页打一行会把日志刷爆
            for pn in sorted(text_by_page.keys()):
                if _skip_requested(filepath):
                    _consume_cancel(filepath)
                    db.update_file_status(fid, "skipped")
                    db.add_log(fid, "WARNING", "用户请求跳过此文件（文字抽取阶段）")
                    return fid, all_text, {"pages": total_pages, "errors": error_pages,
                                            "engine": "pdf_text", "skipped": True}
                txt = text_by_page[pn]
                if not reprocess:
                    pd = db.get_page(fid, pn)
                    if pd and pd.get("ocr_status") == "done" and (pd.get("ocr_text") or ""):
                        results_by_page[pn] = {
                            "page_num": pn, "text": pd.get("ocr_text") or "",
                            "ok": True, "engine": pd.get("ocr_engine") or "pdf_text",
                        }
                        text_done += 1
                        continue
                # 文本层无结构化 md：显式 md_text=""，避免旧 ocr_md_text 残留压过新正文
                db.update_page_ocr(
                    fid, pn, "done", text=txt, md_text="", confidence=1.0,
                    engine="pdf_text", words=[],
                )
                results_by_page[pn] = {
                    "page_num": pn, "text": txt, "ok": True, "engine": "pdf_text",
                }
                db.increment_processed(fid)
                text_done += 1
                # 节流：末页必打，其余每 2s 一次（混合 PDF 的文本层页
                # 毫秒级翻完，逐页 _status 会把 [STATUS] 日志刷出几千行）
                _now = time.time()
                if text_done == len(text_by_page) or _now - _last_text_status >= _TEXT_STATUS_INTERVAL:
                    _last_text_status = _now
                    at = (time.time() - t0) / max(text_done, 1)
                    rem = len(text_by_page) - text_done
                    et = f"{int(rem*at//60)}分{int(rem*at%60)}秒" if rem > 0 else "完成"
                    _status(file=filename, pages=f"{text_done}/{total_pages}", stage="文本识别",
                            engine="pdf_text", conf="100%", avg=f"{at:.1f}s", eta=et, dpi=render_dpi)

            if text_by_page and not ocr_needed:
                used_engine = "pdf_text"
                db.add_log(fid, "INFO", "文本层抽取完成，全部页面跳过OCR")
            elif text_by_page and ocr_needed:
                used_engine = "mixed"
                db.add_log(
                    fid, "INFO",
                    f"混合PDF: {len(text_by_page)} 页文本层 + {len(ocr_needed)} 页OCR",
                )

            # ── 2) 需要 OCR 的页 ──
            # 本次整本试过的文档级引擎：2.5/2.6 记录，2.7 兜底救援跳过它们，
            # 否则同一家会被上传两遍（MinerU pending 一次就等满探测上限）。
            _tried_doc: list[str] = []
            _tried_doc_engines: list = []  # 按实例去重（替身可能共用 engine_id）
            _doc_outcome: dict = {}
            if ocr_needed:
                if reprocess:
                    pnums = set(ocr_needed)
                else:
                    pnums = set(ocr_needed) & pending_nums
                    # 已完成的 OCR 页直接装入 results
                    for pn in ocr_needed - pnums:
                        pd = db.get_page(fid, pn)
                        if pd and pd.get("ocr_status") == "done":
                            results_by_page[pn] = {
                                "page_num": pn,
                                "text": pd.get("ocr_text") or "",
                                "ok": True,
                                "engine": pd.get("ocr_engine") or "cached",
                            }
                        elif pd and pd.get("ocr_status") == "error":
                            # 不在 pending 却是 error 的极端情况，仍加入重试
                            pnums.add(pn)

                # ── 2.4) 先按提交账本取回「上次已提交但没拿到结果」的云端任务 ──
                # 提交即计费：远端可能仍在跑并已扣额度，直接重传就是双倍计费。
                # 这里只取结果（不上传），取回的页直接从待识别集合剔除。
                pnums, used_engine = _recover_cloud_submissions(
                    db, ocr, fid, pnums, results_by_page, total_pages,
                    filename, used_engine, output_dir=output_dir,
                )

                # ── 2.5) 文档级引擎（MinerU 云）：整文档解析，成功页直接落库 ──
                if pnums and getattr(ocr, "document_level", False) and ocr.primary_available:
                    pnums, used_engine = _apply_document_pages(
                        db, ocr.primary, fid, filepath, pnums, results_by_page,
                        render_dpi=render_dpi, total_pages=total_pages,
                        filename=filename, used_engine=used_engine,
                        output_dir=output_dir, outcome=_doc_outcome,
                    )
                    # auto 编排层内部已按配置顺序走遍候选，外部 document_fallbacks
                    # 不必重复；只有用户取消才在这里彻底停手。
                    _stop_doc_chain = (
                        getattr(ocr.primary, "engine_id", "") == "auto"
                        or _is_cancelled(_doc_outcome))
                    # 记住本次真正提交过的云端：2.7 的再救援不能向同一家重提。
                    for _eid in (list(_doc_outcome.get("tried") or [])
                                 + [str(_doc_outcome.get("engine") or "")]):
                        if _eid and _eid not in _tried_doc:
                            _tried_doc.append(_eid)
                    for _seen in (list(_doc_outcome.get("tried_engines") or [])
                                  or [ocr.primary]):
                        if not any(_seen is x for x in _tried_doc_engines):
                            _tried_doc_engines.append(_seen)
                    if _is_cancelled(_doc_outcome):
                        skip_flag["skip"] = True
                        pnums.clear()
                    elif pnums and _document_submission_made(_doc_outcome):
                        # 云 OCR 免费：已提交但没取全的页由后续已配置云端接手，
                        # 不再因为「有 submission ID」把缺口全丢给本地逐页链。
                        logger.info("%s: 云端已提交，剩余 %d 页由后续文档级云端接手",
                                    filename, len(pnums))
                    if not _stop_doc_chain and pnums:
                        _chain_outcome = {}
                        pnums, used_engine, _chain_tried = _try_document_chain(
                            db, ocr, fid, filepath, pnums, results_by_page,
                            render_dpi=render_dpi, total_pages=total_pages,
                            filename=filename, used_engine=used_engine,
                            output_dir=output_dir, outcome=_chain_outcome,
                            tried_engines=_tried_doc_engines,
                            text_fallback=text_fallback,
                        )
                        for _eid in _chain_tried:
                            if _eid not in _tried_doc:
                                _tried_doc.append(_eid)
                        if _is_cancelled(_chain_outcome):
                            skip_flag["skip"] = True
                            pnums.clear()
                # ── 2.6) 主引擎是文档级且不可用 → 整本改走兜底链 ──
                # 2026-11-25 重构：逐页主引擎（xf-ocr/xiaomi/paddle）不健康时**不再整本切云端**，
                # 交给下面的逐页循环由本地链接管（router 已改为本地优先）；只有主引擎
                # 压根没有逐页接口（MinerU 当主引擎）时才需要整本切。
                elif pnums and getattr(ocr, "document_fallbacks", None) \
                        and not getattr(ocr, "primary_has_per_page", True) \
                        and not ocr.primary_ok:
                    # 冷却/熔断通常是 30s 级：先等主引擎恢复，避免整本烧云端额度
                    _wait_for_primary_recovery(ocr)
                    if ocr.primary_ok:
                        logger.info("主引擎 %s 已恢复，不整本切文档级兜底", ocr.primary_engine_id)
                    else:
                        for _doc_engine in ocr.document_fallbacks:
                            if not pnums or not getattr(_doc_engine, "available", False):
                                continue
                            _doc_eid = getattr(_doc_engine, "engine_id", "document")
                            _tried_doc.append(_doc_eid)
                            if not any(_doc_engine is x for x in _tried_doc_engines):
                                _tried_doc_engines.append(_doc_engine)
                            logger.warning("主引擎 %s 无逐页接口且不可用，整本改走 %s",
                                           ocr.primary_engine_id, _doc_eid)
                            pnums, used_engine = _apply_document_pages(
                                db, _doc_engine, fid, filepath, pnums, results_by_page,
                                render_dpi=render_dpi, total_pages=total_pages,
                                filename=filename, used_engine=used_engine,
                                output_dir=output_dir, outcome=_doc_outcome,
                                notify_degrade=False,
                            )
                            if _is_cancelled(_doc_outcome):
                                _tried_doc.extend(
                                    getattr(doc_engine, "engine_id", "document")
                                    for doc_engine in ocr.document_fallbacks)
                                skip_flag["skip"] = True
                                pnums.clear()
                                break

                rendered_pages = set()
                ocr_lock = threading.Lock()
                completed_ocr = 0
                ocr_workers = (
                    1
                    if getattr(ocr, "requires_single_worker", False)
                    else max(1, int(ocr_workers or 1))
                )
                _tls_ocr = threading.local()

                def _thread_ocr():
                    if ocr_workers <= 1:
                        return ocr
                    inst = getattr(_tls_ocr, "router", None)
                    if inst is None:
                        inst = _thread_local_ocr_router(ocr)
                        _tls_ocr.router = inst
                    return inst

                early_doc_pairs = [
                    (str(getattr(e, "engine_id", "") or ""), e)
                    for e in (getattr(ocr, "early_document_fallbacks", None) or [])
                ]

                def _ocr_worker(pn, img):
                    # 引擎的 cancel_check 是无参回调，靠 thread-local 回答「本线程
                    # 当前哪本书」。页级线程池的线程不是 do() 那条书线程，不在这里
                    # 设置的话读到空书名 → 精确名单取消永远不命中（只有旧式空信号
                    # 会被某个 worker 读走并删除，导致只有一页被取消）。
                    _TLS.file = norm_file_key(filepath)
                    if _is_blank_page(img):
                        # 渲染全白不一定没字：混合 PDF 里「整页只有一个章标题」的页
                        # （z-library 常见不可见文字层）get_text 有字但渲染白——按空白吞掉
                        # 会丢章节锚 → 质检门 matched=0 → 整本降级 single_chapter 需复核
                        # （坑点 26）。文本层有字时用 OCR 失败链同口径（pdf_text_fallback）兜底。
                        fb_text = text_fallback.get(pn, "")
                        if len(fb_text.strip()) >= 2:
                            logger.info("空白渲染页文本层兜底: page=%d", pn)
                            return {
                                "page_num": pn, "text": fb_text, "md_raw": "",
                                "confidence": 0.5, "words": [],
                                "engine": "pdf_text_fallback",
                                "error_msg": "blank_render, fallback=pdf_text", "ok": True,
                            }
                        logger.info("空白页跳过: page=%d", pn)
                        return {
                            "page_num": pn, "text": "", "md_raw": "",
                            "confidence": 1.0, "words": [], "engine": "blank_skip",
                            "error_msg": None, "ok": True,
                        }
                    im = (
                        preprocess_image(img, denoise=denoise)
                        if is_low_quality_image(img)
                        else img
                    )
                    if hasattr(ocr, "set_usage_context"):
                        ocr.set_usage_context(fid)
                    worker_ocr = _thread_ocr()
                    le = "ocr_failed"
                    for att in range(max_retries + 1):
                        try:
                            res = worker_ocr.ocr_image(im)
                            if res.get("error_type") == "document_fallback_needed":
                                if "circuit_breaker" in (res.get("error") or ""):
                                    # 熔断中且有文档级兜底：重试无意义，直接失败等整本救援
                                    le = res.get("error") or "document_fallback_needed"
                                    break
                                if (res.get("local_chain_failed")
                                        and res.get("primary_error_type")
                                        not in _TRANSIENT_ERROR_TYPES):
                                    # 本地整条链（xiaomi→paddle→rapid）刚跑过且全败：
                                    # 再重试只是把同一条链重跑一遍，白烧时间与云端调用。
                                    # 瞬时错误（网络/5xx/限流）例外——抖动可能自愈，保留原重试预算。
                                    le = res.get("error") or "document_fallback_needed"
                                    break
                                if ((early_doc_pairs
                                     or res.get("early_document_fallback_needed"))
                                        and not res.get("local_chain_failed")):
                                    # 结构性暂缓（前置文档替代 SoMark 启用时 router 不在
                                    # 逐页层跑本地链）：重试只会原地空转。还有未试过的
                                    # 前置文档引擎则交 2.7 整批救援；否则直接跑本地兜底链。
                                    untried_early = [
                                        eid for eid, eng in early_doc_pairs
                                        if eid and eid not in _tried_doc
                                        and getattr(eng, "available", True)
                                    ]
                                    fb_fn = getattr(worker_ocr, "ocr_fallback_only", None)
                                    if untried_early or not callable(fb_fn):
                                        le = (res.get("error")
                                              or "early_document_fallback_pending")
                                        break
                                    fb_res = fb_fn(im)
                                    if fb_res.get("text") and not fb_res.get("error"):
                                        eng = fb_res.get("engine", "rapid")
                                        return {
                                            "page_num": pn, "text": fb_res["text"],
                                            "md_raw": fb_res.get("md_raw", ""),
                                            "confidence": fb_res.get("confidence", 0),
                                            "words": fb_res.get("words", []),
                                            "engine": eng, "error_msg": None,
                                            "ok": True,
                                        }
                                    le = fb_res.get("error") or "ocr_failed"
                                    break
                                # 永久性错误（key 缺失/鉴权失败/额度耗尽）：重试必败，
                                # 立即断出交文档级补漏，省下每页 max_retries 次云端调用
                                if (res.get("primary_error_type") in _PERMANENT_ERROR_TYPES
                                        or res.get("upstream_error_type")
                                        in _PERMANENT_ERROR_TYPES):
                                    _perm = res.get("primary_error_type")
                                    logger.warning(
                                        "页%d 主引擎永久错误(%s)，跳过重试交兜底", pn,
                                        _perm if _perm in _PERMANENT_ERROR_TYPES
                                        else res.get("upstream_error_type"))
                                    le = res.get("error") or "document_fallback_needed"
                                    break
                                # 主引擎单页失败（非熔断，主引擎断页漏页）：保留重试，
                                # 重试穷尽后由文档级兜底补漏（MinerU → 剩余页 paddle/rapid）
                                le = res.get("error") or "document_fallback_needed"
                                if att < max_retries:
                                    with ocr_lock:
                                        db.increment_page_retry(fid, pn)
                                    time.sleep(0.5)
                                continue
                            if res.get("text"):
                                eng = res.get("engine", "rapid")
                                fb = _fb(fid, pn, res, eng, db,
                                         fb_pages, sfb_pages, nfb_pages, page_errs)
                                # 旁路抽查：用送 OCR 的同一张图按 bbox 裁块；
                                # 只记统计，不碰 le/重试/页状态。
                                judge_cap = 0
                                with judge_lock:
                                    if judge_budget and judge_budget["left"] > 0:
                                        judge_cap = judge_budget["left"]
                                if judge_cap and res.get("words"):
                                    try:
                                        jstat = judge_and_store(
                                            judge_client, db, fid, pn,
                                            res.get("words") or [], im,
                                            rate=float(_JEV_CONFIG.get("sample_rate") or 0),
                                            cap=judge_cap, category="text")
                                        with judge_lock:
                                            judge_budget["left"] = max(
                                                0, judge_budget["left"]
                                                - int(jstat.get("sampled") or 0))
                                            for key in ("scored", "low", "errors"):
                                                judge_stat[key] += int(jstat.get(key) or 0)
                                    except Exception as exc:  # noqa: BLE001 — 抽查绝不连坐识别
                                        logger.warning(
                                            "Jev 抽查未影响识别: file=%s page=%s: %s",
                                            filename, pn, exc)
                                return {
                                    "page_num": pn, "text": res["text"],
                                    "md_raw": res.get("md_raw", ""),
                                    "confidence": res.get("confidence", 0),
                                    "words": res.get("words", []),
                                    "engine": eng, "error_msg": fb, "ok": True,
                                }
                            le = res.get("error") or "empty_ocr_text"
                            # 无文档级兜底时主引擎裸返回永久错误：同样不重试
                            if res.get("error_type") in _PERMANENT_ERROR_TYPES:
                                break
                            if att < max_retries:
                                with ocr_lock:
                                    db.increment_page_retry(fid, pn)
                                time.sleep(0.5)
                        except Exception as e:
                            le = str(e)
                            if att < max_retries:
                                with ocr_lock:
                                    db.increment_page_retry(fid, pn)
                                time.sleep(1)
                    # 重试穷尽且无文本：放宽阈值 0.98 复判空白页（T8 补漏）。
                    res = _blank_terminal_judge(img, pn, text_fallback)
                    if res is not None:
                        return res
                    # 缓存失败页原图：文档级补漏（MinerU）后仍漏的页，
                    # 用它走 paddle/rapid 最后救援，避免重渲染整本 PDF
                    with ocr_lock:
                        failed_images[pn] = img
                    return {"page_num": pn, "ok": False, "error_msg": le or "ocr_failed"}

                max_inflight = max(1, max_inflight) if max_inflight > 0 else max(1, ocr_workers * 2)
                ocr_planned = max(1, len(pnums))
                # 逐页链进度心跳：2026-11-25 实测 235 页静默跑了近 1 小时、日志一行
                # 没有（成功页原先不落日志），从外部看与卡死无法区分。
                ocr_started_at = time.time()
                ocr_last_beat = ocr_started_at
                page_t0 = {}  # future -> 提交时间
                with ThreadPoolExecutor(max_workers=ocr_workers) as ocr_pool:
                    futs = {}
                    page_iter = (
                        # 只渲染要 OCR 的页：文本层页/缓存命中页在 fitz 层直接跳过，
                        # 不再「先渲染完 150 DPI 再丢弃」（混合 PDF 的白渲染大头）
                        pdf_to_images(filepath, dpi=render_dpi,
                                      only_pages=set(pnums)) if pnums
                        else iter(())  # 文档级引擎已覆盖/全缓存：零渲染开销
                    )
                    exhausted = False
                    while True:
                        if not exhausted and len(futs) < max_inflight:
                            try:
                                pn, img = next(page_iter)
                            except StopIteration:
                                exhausted = True
                                continue
                            rendered_pages.add(pn)
                            if pn not in pnums:
                                # 双保险：即便迭代器产出了计划外的页（文档级已覆盖/
                                # 文本层/缓存命中页），也不许重复 OCR 覆盖已落库结果。
                                # 正常 pdf_to_images(only_pages=…) 在源头已过滤，
                                # 这里挡的是非标准来源（如测试注入的全量迭代器）
                                continue
                            fut = ocr_pool.submit(_ocr_worker, pn, img)
                            futs[fut] = pn
                            page_t0[fut] = time.time()
                            continue
                        if not futs:
                            break
                        done, _ = wait(list(futs.keys()), return_when=FIRST_COMPLETED)
                        for fut in done:
                            futs.pop(fut, None)
                            p_elapsed = time.time() - page_t0.pop(fut, time.time())
                            if _skip_requested(filepath):
                                _consume_cancel(filepath)
                                skip_flag["skip"] = True
                                for f in futs:
                                    f.cancel()
                                break
                            r = fut.result()
                            with ocr_lock:
                                completed_ocr += 1
                                pn = r["page_num"]
                                _now = time.time()
                                cur_engine = r.get("engine") or used_engine
                                if completed_ocr % 20 == 0 or _now - ocr_last_beat >= 60:
                                    ocr_last_beat = _now
                                    logger.info(
                                        "逐页识别进度 [%s]: %d/%d 页（失败 %d，当前引擎 %s，"
                                        "已用 %.1f 分钟）",
                                        filename, completed_ocr, ocr_planned,
                                        len(error_pages), cur_engine,
                                        (_now - ocr_started_at) / 60.0)
                                if r.get("ok"):
                                    db.update_page_ocr(
                                        fid, pn, "done",
                                        text=r.get("text") or "",
                                        md_text=r.get("md_raw", ""),
                                        confidence=r.get("confidence"),
                                        engine=r.get("engine"),
                                        words=r.get("words", []),
                                        error_msg=r.get("error_msg"),
                                    )
                                    results_by_page[pn] = r
                                    used_engine = r.get("engine") or used_engine
                                else:
                                    # OCR 失败 → 尝试文本层兜底
                                    fb_text = text_fallback.get(pn, "")
                                    if fb_text.strip():
                                        db.update_page_ocr(
                                            fid, pn, "done",
                                            text=fb_text, md_text="",
                                            confidence=0.5,
                                            engine="pdf_text_fallback",
                                            words=[],
                                            error_msg=f"ocr_failed({r.get('error_msg','')}), fallback=pdf_text",
                                        )
                                        results_by_page[pn] = {
                                            "page_num": pn, "text": fb_text, "ok": True,
                                            "engine": "pdf_text_fallback",
                                        }
                                        page_errs.append({
                                            "page": pn, "type": "ocr_failed",
                                            "reason": r.get("error_msg", ""),
                                            "fallback": "pdf_text",
                                        })
                                        logger.info(
                                            "页%d OCR失败，回退文本层兜底 (%d字符)",
                                            pn, len(fb_text),
                                        )
                                    else:
                                        error_pages.append(pn)
                                        db.update_page_ocr(
                                            fid, pn, "error", error_msg=r.get("error_msg"),
                                        )
                                        results_by_page[pn] = {
                                            "text": "", "ok": False, "page_num": pn,
                                            "error_msg": r.get("error_msg"),
                                        }
                                        page_errs.append({
                                            "page": pn, "type": "ocr_failed",
                                            "reason": r.get("error_msg", ""), "fallback": "none",
                                        })
                                db.increment_processed(fid)
                                _status(
                                    file=filename,
                                    pages=f"{len(results_by_page)}/{total_pages}",
                                    stage="文本识别",
                                    engine=used_engine,
                                    err=len(error_pages),
                                    dpi=render_dpi,
                                    page_sec=round(p_elapsed, 1),
                                )
                        if skip_flag["skip"]:
                            break

                    if skip_flag["skip"]:
                        try:
                            page_iter.close()
                        except Exception:
                            pass
                    else:
                        # 仅统计「计划 OCR 却未渲染」的页
                        missing_pages = pnums - rendered_pages
                        for pn in sorted(missing_pages):
                            error_pages.append(pn)
                            db.update_page_ocr(fid, pn, "error", error_msg="pdf_render_failed")
                            results_by_page[pn] = {
                                "text": "", "ok": False, "page_num": pn,
                                "error_msg": "pdf_render_failed",
                            }
                            page_errs.append({
                                "page": pn, "type": "pdf_render_failed",
                                "reason": "PDF页面无法渲染", "fallback": "none",
                            })
                            db.increment_processed(fid)

            # ── 2.7) 文档级救援：SoMark（小米前）→ 小米/rapid → MinerU（后置）──
            # 云 OCR 免费：本书此前提交过云端不再阻止 2.7 用**其他**已配置云端
            # 救援缺页；_tried_doc 保证同一家不重复提交，取消则由 skip_flag 停手。
            _early_doc_chain = list(getattr(ocr, "early_document_fallbacks", None) or [])
            _post_doc_chain = list(getattr(ocr, "document_fallbacks", None) or [])
            if (not skip_flag["skip"] and error_pages
                    and (_early_doc_chain or _post_doc_chain)):
                # 主引擎冷却/熔断恢复中：先等恢复、用主引擎重试失败页（省云端额度）
                if _wait_for_primary_recovery(ocr):
                    error_pages, used_engine = _retry_pages_with_primary(
                        db, ocr, fid, error_pages, results_by_page, failed_images,
                        used_engine=used_engine,
                    )
                if _early_doc_chain:
                    _early_outcome = {}
                    error_pages, used_engine = _rescue_with_document_fallback(
                        db, ocr, fid, filepath, error_pages, results_by_page,
                        render_dpi=render_dpi, total_pages=total_pages,
                        filename=filename, used_engine=used_engine,
                        output_dir=output_dir, skip_ids=_tried_doc,
                        skip_engines=_tried_doc_engines,
                        outcome=_early_outcome, chain=_early_doc_chain,
                        phase="小米前云端替代",
                    )
                    if _is_cancelled(_early_outcome):
                        skip_flag["skip"] = True
                if (not skip_flag["skip"] and error_pages and _post_doc_chain):
                    _rescue_outcome = {}
                    error_pages, used_engine = _rescue_with_document_fallback(
                        db, ocr, fid, filepath, error_pages, results_by_page,
                        render_dpi=render_dpi, total_pages=total_pages,
                        filename=filename, used_engine=used_engine,
                        output_dir=output_dir, skip_ids=_tried_doc,
                        skip_engines=_tried_doc_engines,
                        outcome=_rescue_outcome,
                    )
                    if _is_cancelled(_rescue_outcome):
                        skip_flag["skip"] = True

            # ── 2.8) 前置/后置文档救援后仍失败的页 → 逐页走本地 fallback 链 ──
            if not skip_flag["skip"] and (_early_doc_chain or _post_doc_chain):
                error_pages, used_engine = _fallback_rescue_pages(
                    db, ocr, fid, error_pages, results_by_page, failed_images,
                    used_engine=used_engine,
                )
            # 注：到这里的 error_pages 均已过页级空白终判（_ocr_worker 循环后），
            # 不再重复复判——救援失败仍标 error 是诚实口径（09-05 针灸学 page370：
            # 三层全空且非空白，371/372 成功仍整本 error；口径如需 partial 需拍板）。

            # 按页序拼装 all_text
            for pn in range(1, total_pages + 1):
                r = results_by_page.get(pn)
                if r is None:
                    all_text.append(f"--- 第{pn}页 [未处理] ---\n")
                elif r.get("ok"):
                    all_text.append(f"--- 第{pn}页 ---\n{r.get('text') or ''}")
                else:
                    all_text.append(f"--- 第{pn}页 [识别失败] ---\n")

            if skip_flag["skip"]:
                db.update_file_status(fid, "skipped")
                db.add_log(fid, "WARNING", "用户请求跳过此文件")
                _flush_ocr_usage(db, ocr, fid=fid)
                if _CURRENT_RUN_ID and total_pages:
                    try:
                        db.update_run_pages(_CURRENT_RUN_ID, total_pages)
                    except Exception:
                        pass
                return fid, all_text, {"pages": total_pages, "errors": error_pages,
                                        "engine": used_engine, "skipped": True}

        else:
            total_pages = 1; db.update_file_pages(fid, 1); db.add_page(fid, 1)
            im = image_to_array(filepath)
            if _is_blank_page(im):
                eng = "blank_skip"; used_engine = eng
                db.update_page_ocr(fid, 1, "done", text="", md_text="",
                                   confidence=1.0, engine=eng, words=[])
                all_text.append("")
                res = {"confidence": 1.0}
            else:
                im = (
                    preprocess_image(im, denoise=denoise)
                    if is_low_quality_image(im)
                    else im
                )
                res = ocr.ocr_image(im); eng = res.get("engine", "rapid"); used_engine = eng
                if not (res.get("text") and not res.get("error")) \
                        and res.get("error_type") == "document_fallback_needed" \
                        and hasattr(ocr, "ocr_fallback_only"):
                    # 单张图片没有文档级补漏（MinerU 只吃整本 PDF）：
                    # 主引擎失败后直接落本地链 paddle/rapid，不把页标死
                    res = ocr.ocr_fallback_only(im)
                    eng = res.get("engine", "rapid"); used_engine = eng
                if res.get("text"):
                    fb = _fb(fid, 1, res, eng, db, fb_pages, sfb_pages, nfb_pages, page_errs)
                    db.update_page_ocr(fid, 1, "done", text=res["text"],
                                       md_text=res.get("md_raw", ""),
                                       confidence=res.get("confidence"), engine=eng,
                                       words=res.get("words",[]), error_msg=fb)
                    all_text.append(res["text"])
                else:
                    err = res.get("error") or "empty_ocr_text"
                    if _is_blank_page(im, threshold=0.98):
                        # T8 补漏：重试穷尽后放宽复判空白（与多页路径同规则）
                        eng = "blank_inferred"
                        db.update_page_ocr(fid, 1, "done", text="", md_text="",
                                           confidence=1.0, engine=eng, words=[])
                        all_text.append("")
                        res = {"confidence": 1.0}
                    else:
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
        _sync_processed_pages(db, fid)
        if hasattr(ocr, "clear_book_demotion"):
            ocr.clear_book_demotion()
        if _CURRENT_RUN_ID and total_pages:
            try:
                db.update_run_pages(_CURRENT_RUN_ID, total_pages)
            except Exception:
                pass
        _emit_jev_summary(filename, judge_stat)
        return fid, all_text, {"pages": total_pages, "errors": error_pages,
                                "engine": used_engine, "judge": dict(judge_stat),
                                "fatal_error": str(e)}

    _flush_ocr_usage(db, ocr, fid=fid)
    _sync_processed_pages(db, fid)
    # 漏页 / 归位 / 去标记的统一校验：本次成功页必须在库里落成 done 且位置正确，
    # 打回后重新识别的页不能还挂着失败标记（残留标记自动清掉再报告）。
    integ = _report_page_integrity(
        db, fid, filename, total_pages=total_pages,
        expected_done={pn for pn, r in results_by_page.items() if r.get("ok")},
    )
    if integ.get("ok") and not error_pages and hasattr(db, "resolve_done_file_submissions"):
        # 全书页已完整落库：收口该书残留 submitted 账本，避免已完工书长期挂账
        db.resolve_done_file_submissions(fid)
    if _CURRENT_RUN_ID and total_pages:
        try:
            db.update_run_pages(_CURRENT_RUN_ID, total_pages)
        except Exception:
            pass
    if hasattr(ocr, "clear_book_demotion"):
        ocr.clear_book_demotion()

    _emit_jev_summary(filename, judge_stat)
    return fid, all_text, {"pages": total_pages, "errors": error_pages,
                            "engine": used_engine, "integrity": integ,
                            "judge": dict(judge_stat)}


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
def run_output(db, filepath, output_dir, force=False, output_name=None,
               formats=None):
    """按 formats 生成输出（md / txt）。force=False 且环节已完成时复用已有文件。

    formats: None 或 list，默认 ["md"]。可用值 "md" / "txt"。
    """
    formats = list(formats) if formats else ["md"]
    from core.output_identity import output_target
    with output_target(output_dir, filepath, output_name) as target:
        return _run_output_target(db, filepath, force, formats, target)


def _load_build_epub_module():
    """按文件路径安全加载 scripts/build_epub.py（不依赖 scripts/__init__.py）。"""
    import importlib.util
    mod_name = "build_epub"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    script_path = Path(__file__).resolve().parent / "scripts" / "build_epub.py"
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 EPUB 转换器：{script_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _build_epub_sidecar(md_path: Path, epub_path: Path, filename: str, db, fid: int,
                        *, force: bool = False) -> str | None:
    """可选后置派生：将 MD 转为 EPUB3；失败只记 WARNING，不阻断 MD/TXT 主交付。"""
    md_path = Path(md_path)
    epub_path = Path(epub_path)
    if not md_path.is_file():
        logger.warning("%s: EPUB 派生跳过，找不到 MD: %s", filename, md_path)
        db.add_log(fid, "WARNING", f"EPUB 派生跳过：找不到 MD {md_path}")
        return None
    try:
        be = _load_build_epub_module()
        if not force and be._is_uptodate(md_path, epub_path, css_path=be.DEFAULT_CSS):
            db.add_log(fid, "INFO", f"EPUB 跳过（最新）: {epub_path.name}")
            return str(epub_path)
        be.build_epub(md_path, epub_path)
        _status(file=filename, stage="文档生成", step="EPUB", conf="100%")
        db.add_log(fid, "INFO", f"EPUB 派生完成: {epub_path.name}")
        return str(epub_path)
    except Exception as e:
        logger.warning("%s: EPUB 派生失败（不影响 MD/TXT 交付）: %s", filename, e)
        db.add_log(fid, "WARNING", f"EPUB 派生失败（不影响 MD/TXT 交付）: {e}")
        return None


def _run_output_target(db, filepath, force, formats, target):
    """Generate and cache only artifacts owned by this source."""
    filename = Path(filepath).stem
    fr = db.add_file(filepath)
    fid = fr["id"]
    dps = db.get_all_pages(fid)

    want_epub = "epub" in formats
    core_formats = [f for f in formats if f in ("md", "txt")]
    if want_epub and "md" not in core_formats:
        core_formats = ["md"] + core_formats
    if not core_formats:
        core_formats = ["md"]

    md_path = target.path("md")
    txt_path = target.path("txt")
    epub_path = target.path("epub")

    # 输出前完整性校验：漏页（库里缺行）不会改变成品指纹，缓存分支也会照样
    # 跳过，所以必须放在缓存判断之前——否则缺页书永远无人发现。
    integ = _page_integrity(db, fid, total_pages=int((fr or {}).get("total_pages") or 0))
    if not integ["ok"]:
        _safe_print(f"[WARNING] {filename}: 页完整性异常（{'; '.join(integ['issues'])}），"
              f"输出可能缺页或含「⚠️ 识别失败」标注块", flush=True)
        db.add_log(fid, "WARNING", "输出前完整性校验未通过: " + "; ".join(integ["issues"]))

    # 缓存命中：所有核心格式（md/txt）文件都在才算跳过；epub 单独做派生增量判断
    want_md = "md" in core_formats
    want_txt = "txt" in core_formats
    all_cached = (
        db.is_stage_done(fid, "output") and not force
        and target.cached(dps, core_formats)
    )
    if all_cached:
        db.add_log(fid, "INFO", f"文档生成跳过（缓存）: {','.join(core_formats)}")
        _status(file=filename, stage="文档生成", step="缓存", conf="100%")
        res = {"md": str(md_path) if want_md else None,
               "txt": str(txt_path) if want_txt else None,
               "generated": [], "status": "skipped"}
        if want_epub:
            before_mtime = epub_path.stat().st_mtime if epub_path.is_file() else None
            epub_res = _build_epub_sidecar(md_path, epub_path, filename, db, fid,
                                           force=force)
            after_mtime = epub_path.stat().st_mtime if epub_path.is_file() else None
            res["epub"] = epub_res
            if epub_res and after_mtime is not None and after_mtime != before_mtime:
                res["generated"] = [epub_res]
                res.pop("status", None)
        return fid, res

    db.add_log(fid, "INFO", f"文档生成: {filepath} (formats={','.join(formats)})")
    _status(file=filename, stage="文档生成", step="开始")

    generated = []
    md_result = None
    txt_result = None
    epub_result = None
    failed = []

    # v2 生成管线：一次跑六阶段，md/txt 共享同一份切章结果
    try:
        from core.generation.pipeline import GenerateOptions
        gen_cfg = ((_load_config().get("generation") or {}).get("structure") or {})
        try:
            budget_sec = float(gen_cfg.get("budget_sec", 300))
        except (TypeError, ValueError):
            budget_sec = 300.0
        try:
            cooldown_sec = float(gen_cfg.get("layer_cooldown_sec", 1800))
        except (TypeError, ValueError):
            cooldown_sec = 1800.0
        opts = GenerateOptions(file_path=str(filepath),
                               generation_budget_sec=budget_sec,
                               layer_cooldown_sec=cooldown_sec)
        v2 = target.generate(dps, core_formats, opts, _v2_progress_cb(filename))
        report = v2.get("report") or {}
        # 假成品防线：所有页空白/被排除时 assemble 无章可交，render 兜底只剩
        # 书名标题行——这种空壳不是成品，写出+标 done = 空 md 假 done
        if not (report.get("chapters") or []):
            raise RuntimeError("v2 无有效内容（所有页均空白/被排除），不产出空壳输出")
        failed_fmts = v2.get("failed_formats") or {}
        if want_md and "md" not in failed_fmts:
            md_result = str(md_path)
            generated.append(md_result)
            _status(file=filename, stage="文档生成", step="Markdown", conf="60%")
        if want_txt and "txt" not in failed_fmts:
            txt_result = str(txt_path)
            generated.append(txt_result)
            _status(file=filename, stage="文档生成", step="TXT", conf="100%")
        # 部分格式失败：成功的照常交付，只把失败的记进日志与复核原因，
        # 绝不因为一个格式失败把其余已算好的全扔掉
        for fmt, why in failed_fmts.items():
            logger.warning("%s: 格式 %s 未产出（%s），其余格式照常交付",
                           filename, fmt, why)
            failed.append(f"{fmt}: {why}")
            db.add_log(fid, "WARNING", f"格式 {fmt} 未产出（{why}），其余格式已交付")
        # 质量摘要进日志（需复核标红由 [EVENT] book_done 承载）
        q = report.get("quality") or {}
        db.add_log(fid, "INFO",
                   f"v2 生成: mode={report.get('structure_mode')} "
                   f"守恒={(report.get('conservation') or {}).get('ratio')} "
                   f"交付={q.get('overall')}"
                   + (f" 需复核: {'; '.join(report.get('review_reasons') or [])}"
                      if q.get("overall") == "review" else ""))
    except Exception as e:
        logger.error(f"v2 生成管线失败: {e}", exc_info=True)
        db.add_log(fid, "ERROR", f"v2 生成失败: {e}")
        failed.append(f"pipeline: {e}")

    if not generated:
        db.mark_stage(fid, "output", "error")
        db.update_file_status(fid, "error", error_msg=f"run_output: {'; '.join(failed) or '无输出'}")
        return fid, {"md": None, "txt": None, "generated": [],
                     "error": "; ".join(failed) or "无输出"}

    db.mark_stage(fid, "output", "done")
    if want_epub and md_result:
        epub_result = _build_epub_sidecar(Path(md_result), epub_path, filename,
                                          db, fid, force=force)
        if epub_result:
            generated.append(epub_result)
    db.add_log(fid, "INFO", f"文档生成完成: {', '.join(Path(g).name for g in generated)}")
    # 完结复核：只读页文本 + 原 PDF，写一份报告；不改页、不阻断返回。
    _submit_page_review(filename, filepath, dps, target.stem, target.root,
                        force=force)
    res = {"md": md_result, "txt": txt_result, "generated": generated}
    if want_epub:
        res["epub"] = epub_result
    return fid, res


# ═══════════════════════════════════════════════════════════
#  批量工作流
# ═══════════════════════════════════════════════════════════


def default_ocr_workers_for_primary(primary_engine_id, primary_engine=None) -> int:
    """未显式配置时的页级并发默认值。

    云端逐页引擎（xf / deepseek / modelbest）默认 2；本地引擎、文档级云、
    编排层都保持 1。判据只看 ``primary_engine_id`` 与真实 engine_id 文本，
    不另维护一张「哪些卡是云」的名单（名单会和卡片池漂移）。
    """
    parts = [str(primary_engine_id or ""),
             str(getattr(primary_engine, "engine_id", "") or "")]
    ids = " ".join(p for p in parts if p).lower()
    if not ids:
        return 1
    local_or_single = ("xiaomi", "paddle", "rapid", "mineru", "auto",
                       "unisound", "u2", "paddleocr-vl", "somark")
    return 1 if any(key in ids for key in local_or_single) else 2


# 无历史样本时的每页耗时默认值（秒）：MinerU 实测 8 页 20.6s≈2.6s/页，
# 本地 xiaomi 热 2.7s/页、paddle 冷启 8~82s，再加出书阶段，取保守 6s/页。
DEFAULT_SEC_PER_PAGE = 6.0
# 每本书的固定开销（打开 PDF、写库、六阶段出书打包），秒。
DEFAULT_SEC_PER_BOOK = 20.0


def history_sec_per_page(db, limit=20) -> tuple[float, int]:
    """从 usage_runs 取最近 N 次成功批次的中位「秒/页」，用于耗时预估。

    返回 (sec_per_page, 样本批次数)。取中位数而不是均值：一两次被打断的
    长批次会把均值拉飞。读库失败/无样本一律回落默认值，绝不阻断批次预览。
    """
    try:
        runs = db.list_runs(limit)
    except Exception:
        return DEFAULT_SEC_PER_PAGE, 0
    rates = []
    for row in runs or []:
        try:
            pages = int(row.get("total_pages") or 0)
            sec = float(row.get("elapsed_sec") or 0)
        except (TypeError, ValueError):
            continue
        if pages > 0 and sec > 0 and (row.get("status") in (None, "ok", "partial")):
            rates.append(sec / pages)
    if not rates:
        return DEFAULT_SEC_PER_PAGE, 0
    rates.sort()
    mid = len(rates) // 2
    median = rates[mid] if len(rates) % 2 else (rates[mid - 1] + rates[mid]) / 2
    return max(1.0, min(60.0, median)), len(rates)


def estimate_batch_plan(files, page_counts, *, sizes=None, document_level=True,
                        cap=0, used=0, chunk_pages=None, max_bytes=None,
                        sec_per_page=DEFAULT_SEC_PER_PAGE,
                        sec_per_book=DEFAULT_SEC_PER_BOOK,
                        history_runs=0) -> dict:
    """批次前的客观量、云端额度与耗时粗估（纯估算，不拦截、不计费）。

    切块常量取自 core.mineru_api 的 DEFAULT_CHUNK_PAGES / MAX_FILE_BYTES，
    避免这里再写一份 190/200MB —— 口径改了而预览按老数字报会更误导。

    估计是**下界**：坑点 39 的超限块按页二分重切，实际块数可能更多；
    重试与续跑也会再扣一份。只用于「开跑前心里有数」。
    """
    from core.mineru_api import DEFAULT_CHUNK_PAGES, MAX_FILE_BYTES
    chunk_pages = max(1, int(chunk_pages or DEFAULT_CHUNK_PAGES))
    max_bytes = int(max_bytes or MAX_FILE_BYTES)
    total_pages = 0
    est = 0
    chunked = []
    per_book = []          # 每本预计份数（0=不占云端），用于算「几本会降级」
    for f in files:
        pages = max(1, int(page_counts.get(f, 1) or 1))
        total_pages += pages
        if not document_level or Path(f).suffix.lower() != ".pdf":
            per_book.append(0)      # 图片/逐页引擎不占云端份数
            continue
        if sizes is not None and f in sizes:
            size = int(sizes[f] or 0)
        else:
            try:
                size = os.path.getsize(f)
            except OSError:
                size = 0
        by_pages = -(-pages // chunk_pages)              # ceil
        by_bytes = -(-size // max_bytes) if size > 0 else 0
        n = max(1, by_pages, by_bytes)
        est += n
        per_book.append(n)
        if n > 1:
            chunked.append((Path(f).name, pages, round(size / (1024 * 1024), 1), n))
    remaining = max(0, int(cap) - int(used))

    # 额度不够时，文档级引擎是「整本上传」，所以只要一本的份数放不下就整本
    # 降级本地逐页链（不是按页降）。按清单顺序消耗剩余额度，估出降级本数。
    left = remaining
    degrade_books = 0
    for n in per_book:
        if n <= 0:
            continue
        if left >= n:
            left -= n
        else:
            degrade_books += 1

    est_seconds = int(total_pages * float(sec_per_page)
                      + len(files) * float(sec_per_book))
    return {
        "books": len(files),
        "total_pages": total_pages,
        "est_submissions": est,
        "chunked": chunked,
        "remaining": remaining,
        "shortfall": max(0, est - remaining),
        "degrade_books": degrade_books,
        "est_seconds": est_seconds,
        "sec_per_page": round(float(sec_per_page), 1),
        "history_runs": int(history_runs),
        "document_level": bool(document_level),
        "chunk_pages": chunk_pages,
        "max_bytes_mb": max_bytes // (1024 * 1024),
    }


def format_batch_preview(plan, top=5) -> list[str]:
    """批次预览的日志行 —— 单一文案出口（坑点 41：同一口径别写两遍）。

    三要素必须在开跑前一次说清：要烧多少份、兜里的够不够、跑完大概多久。
    「够不够」还要落到「几本会降级」，否则用户只知道超了、不知道影响几本。
    """
    from core.utils import format_time

    eta = int(plan.get("est_seconds") or 0)
    src = (f"按历史 {plan['history_runs']} 批均值" if plan.get("history_runs")
           else f"按默认 {plan.get('sec_per_page', DEFAULT_SEC_PER_PAGE)} 秒/页（无历史样本）")
    eta_line = (f"  [预览] 预计耗时约 {format_time(eta)}（{src}；"
                f"云端排队、二分重切、续跑都可能更长）") if eta > 0 else ""

    if not plan["document_level"]:
        lines = [f"  [预览] 本批 {plan['books']} 本 / 共 {plan['total_pages']} 页"
                 f"；当前为逐页引擎，不消耗云端额度"]
        if eta_line:
            lines.append(eta_line)
        return lines

    lines = [f"  [预览] 本批 {plan['books']} 本 / 共 {plan['total_pages']} 页"
             f" / 预计提交约 {plan['est_submissions']} 份"
             f"（按 {plan['chunk_pages']} 页·{plan['max_bytes_mb']}MB 粗估，"
             f"二分重切会更多）"]
    if plan["chunked"]:
        lines.append(f"  [预览] 需切块 {len(plan['chunked'])} 本（页数 / 体积 / 估份数）：")
        for name, pages, mb, n in plan["chunked"][:top]:
            lines.append(f"    · {name[:48]}（{pages} 页 / {mb}MB / 约 {n} 份）")
        if len(plan["chunked"]) > top:
            lines.append(f"    …另有 {len(plan['chunked']) - top} 本")
    if eta_line:
        lines.append(eta_line)
    if plan.get("degrade_books"):
        lines.append(f"  [预览] 额度不足：约 {plan['degrade_books']} 本将改走本地逐页慢链"
                     f"（需 {plan['est_submissions']} 份 / 剩 {plan['remaining']} 份）")
    else:
        lines.append(f"  [预览] 额度够用：需 {plan['est_submissions']} 份"
                     f" / 剩 {plan['remaining']} 份")
    return lines


def run_workflow(db, ocr, files, output_dir, stages=None,
                 force=False, workers=1,
                 max_retries=2, report_failed_pages=True, force_ocr=False, ocr_workers=1,
                 denoise=True, max_inflight=0, formats=None,
                 output_pool=None, pause=None, preview=True, show_progress=True):
    """批量执行环节 — 每个文件依次经过指定 stages

    formats: 输出格式 list，默认 ["md"]，透传给 run_output。可用 "md" / "txt"。
    output_pool: 非空时 output 环节异步提交（识别不等出书，下一本可立即开始）。
    pause: PauseController；书边界检查，暂停期间不开始新书。
    preview/show_progress: 多 lane 并行时只有首 lane 打开，避免重复刷屏。
    """
    stages = stages or ["recognize", "output"]
    formats = list(formats) if formats else ["md"]
    results = []
    total_pages = 0
    file_page_counts = {}
    for f in files:
        try:
            count = get_pdf_page_count(f) if get_file_type(f) == "pdf" else 1
        except Exception:
            count = 1
        file_page_counts[f] = max(1, count)
        total_pages += file_page_counts[f]

    # 跨目录重复：同一本书换了目录（重组/复制一批）就会按新路径重新建档，
    # 库里已有的 done 记录认不出来 → 整本重 OCR、再花一份额度。2026-11-25
    # 实测 14 组同名、22 本已有成品仍排进批次（《绝对反冲》已确认重跑）。
    # 只提示不跳过：目录结构可能是有意为之，跳过要留给用户决定。
    # 只对「会重新识别」的批次提示：纯输出环节不会重复花额度。
    try:
        dups = []
        if "recognize" in stages:
            for f in files:
                hits = db.find_done_same_name(Path(f).name, exclude_path=f)
                if hits:
                    dups.append((f, hits[0]))
        if dups:
            _safe_print(f"  [重复] {len(dups)} 本同名书在库里已有成品（路径不同），本次仍会重跑：")
            for f, row in dups[:5]:
                _safe_print(f"         - {Path(f).name[:44]}  ← 旧: {row.get('path')}"
                      f"（{(row.get('updated_at') or '')[:10]}）")
            if len(dups) > 5:
                _safe_print(f"         …另有 {len(dups) - 5} 本，详见日志")
            logger.warning("跨路径重复：%d 本同名文件已有 done 记录，本次将重复识别", len(dups))
    except Exception as e:
        logger.warning("跨路径重复检查失败（不影响处理）: %s", e)

    # 任务开始前的批次预览 + 当日额度（用户决策 2026-08-27：不做专属 UI，写日志即可）。
    # 免费 5000 份/天，**按提交的 PDF 文件（块）计费，不是按本、也不是按页**：
    # 190 页/块，966 页的书会切 6 块 = 6 份（2026-11-25 实测核对）。早期文案写的
    # 「按文件/一本一份」会让人把预算算少一个数量级，见 CONTEXT 坑点 61。
    # 预览只写日志：算不准、读不到 DB 都不能挡住批次（同导入期体检的放行口径）。
    try:
        if not preview:
            raise _SkipBatchPreview()
        mineru_used = db.get_mineru_daily_files()
        mineru_cap = _mineru_daily_cap()
        # 文档级云端只剩 MinerU（按提交块计份，190 页/块）；逐页引擎不上传云端、不扣额度。
        primary_id = str(getattr(ocr, "primary_engine_id", "") or "").lower()
        _primary_eng = getattr(ocr, "primary", None)
        # 自动分发卡（auto-ocr）：云端顺位只有 MinerU（按份）。
        # 预览按**首选**口径估算（识别前无法预知会不会换下一家），并单独说明；
        # 只按 primary_id 判断会把 auto 当成"非文档级"，份数/额度全错。
        _is_doc_level = bool(getattr(_primary_eng, "document_level", False)
                             or "mineru" in primary_id)
        sec_per_page, hist_runs = history_sec_per_page(db)
        # 切块页数取主引擎自己的 client（MinerU 190），不然预览口径会漂
        _chunk_pages = int(
            getattr(_primary_eng, "chunk_pages", 0)
            or getattr(getattr(_primary_eng, "client", None), "chunk_pages", 0)
            or 0)
        plan = estimate_batch_plan(
            files, file_page_counts,
            document_level=_is_doc_level,
            cap=mineru_cap, used=mineru_used,
            chunk_pages=_chunk_pages or None,
            sec_per_page=sec_per_page, history_runs=hist_runs)
        for line in format_batch_preview(plan):
            _safe_print(line, flush=True)
        _auto_chain = list(getattr(_primary_eng, "document_engines", None) or [])
        if _auto_chain:
            _safe_print(f"  [自动分发] 云端顺位 "
                  f"{' → '.join(eid for eid, _ in _auto_chain)}；"
                  f"上面的份数按首选引擎口径估算", flush=True)
        _safe_print(f"  [额度] 今日 MinerU 已用 {mineru_used} / {mineru_cap} 份"
              f"（免费额度，按提交文件计费——190 页/块、大书切多块，每块 1 份）", flush=True)
        remaining = plan["remaining"]
        need = plan["est_submissions"]
        if remaining <= 0:
            _safe_print("  [额度] ★今日额度已用尽，云端解析不再上传"
                  "（失败页改走本地逐页链）", flush=True)
            logger.warning("今日 MinerU 额度已用尽（%d/%d），本批次 %d 本不走云端",
                           mineru_used, mineru_cap, len(files))
        elif plan["document_level"] and need > remaining:
            _safe_print(f"  [额度] ★注意：本批预计需 {need} 份、剩余仅 {remaining} 份，"
                  f"预计差 {plan['shortfall']} 份，靠后的书会降级本地逐页链"
                  f"（慢很多；二分重切与重试还会多扣）", flush=True)
            logger.warning("MinerU 额度不足：本批预计 %d 份，剩余 %d 份，缺口 %d 份",
                           need, remaining, plan["shortfall"])

        # 逐页云引擎的当日用量一起呈现（单位不同，带名字写，绝不做总和）。
        _usage_today = db.get_cloud_daily_usage()
        _x_today = int((_usage_today.get("xf-ocr") or {}).get("calls") or 0)
        _safe_print(f"  [额度] 讯飞 MaaS：今日 {_x_today:,} 页"
              f"（限免至 2026-12-31 10:00，无固定上限）", flush=True)
    except _SkipBatchPreview:
        pass
    except Exception as e:
        logger.warning("批次预览 / 当日 MinerU 用量读取失败（不影响处理）: %s", e)

    # 批次序号一次算好：files.index(fp) 是 O(n) 查找，每本书要调 3~4 次
    # （do 两处 + _safe_do 一处），整批是 O(n²)——几百本的目录下能跑出
    # 可感知的卡顿，且纯粹是白比。预建 dict，未知路径回落 0（保持旧行为）。
    fp_index = {fp: i for i, fp in enumerate(files)}

    def do(fp):
        # 记录本线程当前书：引擎的 cancel_check 是无参回调，靠它判断该跳哪一本
        _TLS.file = norm_file_key(fp)
        # 多文件并发时每线程独立 Rapid 实例，避免 RapidOCR 跨线程共享
        worker_ocr = _thread_local_ocr_router(ocr) if workers > 1 else ocr
        # 书边界暂停：当前书全部块已落库后才会走到下一本，这里停住不打断在飞块
        if pause is not None:
            pause.wait_if_paused(file=Path(fp).name,
                                 stop_probe=lambda: _skip_requested(fp))
        if _skip_requested(fp):
            _consume_cancel(fp)
            # 落库 skipped：否则 GUI 清单里这本永远停在「剩余」，看不出已取消
            try:
                _row = db.get_file_by_path(fp) or {}
                if _row.get("id"):
                    db.update_file_status(_row["id"], "skipped")
            except Exception as e:  # noqa: BLE001 — 状态写入失败不影响跳过
                logger.warning("标记跳过状态失败（不影响跳过）: %s", e)
            _safe_print(f"  [SKIP] 跳过文件: {Path(fp).name}", flush=True)
            _status(file=Path(fp).name, stage="跳过", batch=f"{fp_index.get(fp, 0)+1}/{len(files)}")
            return {"file": fp, "skipped": True}

        _status(file=Path(fp).name, stage="开始", batch=f"{fp_index.get(fp, 0)+1}/{len(files)}")
        fr = {}
        for st in stages:
            if _skip_requested(fp):
                _consume_cancel(fp)
                _safe_print(f"  [SKIP] 跳过文件（环节{st}中）: {Path(fp).name}", flush=True)
                fr[st] = "skipped_by_user"
                break
            if st == "recognize":
                fid, _, stats = run_recognize(
                    db, worker_ocr, fp, output_dir,
                    max_retries=max_retries, force=force,
                    force_ocr=force_ocr, ocr_workers=ocr_workers,
                    denoise=denoise, max_inflight=max_inflight,
                )
                fr["recognize"] = stats
                if stats.get("skipped"):
                    _safe_print(f"  [SKIP] 文件已被跳过，跳过后续环节: {Path(fp).name}", flush=True)
                    break
                if stats.get("fatal_error"):
                    fr["error"] = stats["fatal_error"]
                    break
                # 0 页硬门禁：识别阶段没写回任何 done 页时，必须在识别阶段就失败。
                # 旧行为会继续进 output，最后只在 assemble 报「page_blocks 为空」，
                # 把「引擎根本没产出」伪装成「生成失败」（2026-12-01 ModelBest 事故）。
                done_pages = db.get_done_pages(fid)
                if not done_pages:
                    msg = "识别阶段 0 页产出（检查引擎是否真的写回），已跳过生成"
                    # 2026-12-04：先排除「页记录存在但归属丢失」这一类假 0 页，
                    # 否则日志永远只说引擎没产出，真正的归档 bug 被藏起来。
                    try:
                        orphans = db.orphan_page_count() if hasattr(
                            db, "orphan_page_count") else 0
                    except Exception as e:  # noqa: BLE001 — 诊断失败不阻断门禁
                        orphans = -1
                        logger.warning("孤儿页诊断失败（不影响 0 页门禁）: %s", e)
                    if orphans:
                        msg += (f"；库中有 {orphans} 条 file_id 为空的孤儿页，"
                                "优先排查归档归属而非 OCR 引擎")
                    logger.error("%s: %s", Path(fp).name, msg)
                    db.update_file_status(fid, "error", error_msg=msg)
                    db.add_log(fid, "ERROR", msg)
                    fr["error"] = msg
                    break
                if stats.get("errors"):
                    fr["partial"] = True
                    ep = sorted(int(p) for p in stats["errors"])
                    fr["partial_reason"] = _fail_reason(
                        f"识别未完成 {len(ep)} 页"
                        f"（第 {page_hint(ep)} 页），原因见日志区红色行")
            elif st == "output":
                if output_pool is not None:
                    # 出书走独立输出池：识别 lane 立即取下一本书，不占云端窗口
                    fr["_output_future"] = output_pool.submit(
                        run_output, db, fp, output_dir, force=force,
                        formats=formats)
                    pending = output_pool.pending
                    fr["output"] = {"status": "queued", "pending": pending}
                    _status(file=Path(fp).name, stage="文档生成", step="排队",
                            pending=pending)
                    _emit_event(event="output_queue", phase="submit",
                                file=Path(fp).name, pending=pending)
                    break
                _, res = run_output(db, fp, output_dir, force=force,
                                    formats=formats)
                fr["output"] = res
                if res.get("error"):
                    fr["error"] = res["error"]
        batch_idx = f"{fp_index.get(fp, 0)+1}/{len(files)}"
        if fr.get("error"):
            _status(file=Path(fp).name, stage="失败", batch=batch_idx,
                    reason=_fail_reason(fr["error"]))
        elif fr.get("partial"):
            # 部分页失败在 DB 里同样是 error，界面也标红——但必须带上原因，
            # 否则用户只看到一行红字不知道缺了哪几页（坑点 52）
            _status(file=Path(fp).name, stage="失败", batch=batch_idx,
                    reason=fr.get("partial_reason") or "部分页识别未完成")
        elif not fr.get("skipped"):
            _status(file=Path(fp).name, stage="完成", batch=batch_idx)
        return {"file": fp, **fr}

    def _safe_do(fp):
        """跑一本书并隔离未捕获异常，保证批量循环不因一本书中断。

        run_recognize/run_output 各自有 try 包裹正文，但它们摸 DB 的前置段
        （add_file/update_file_status/...）在 try 之前，WAL 锁竞争等会抛出。
        串行循环原先无保护，一本抛错即中断，后续书既不执行也不入库——
        凭空消失。此处兜底：尽力补一条 error 行，让失败可见而非丢失。
        """
        batch_idx = f"{fp_index.get(fp, 0)+1}/{len(files)}"
        try:
            return do(fp)
        except Exception as e:
            logger.exception("Book aborted (uncaught), isolating from batch: %s", fp)
            try:
                fr = db.add_file(fp)  # 幂等（INSERT OR IGNORE）
                if fr and fr.get("id"):
                    db.update_file_status(fr["id"], "error", error_msg=f"uncaught: {e}")
                    db.add_log(fr["id"], "ERROR", f"批量隔离：未捕获异常 {e}")
            except Exception:
                logger.exception("Also failed to record book failure in DB: %s", fp)
            _status(file=Path(fp).name, stage="失败", batch=batch_idx,
                    reason=_fail_reason(f"未捕获异常：{e}"))
            return {"file": fp, "error": f"uncaught: {e}"}

    if workers <= 1:
        with tqdm(total=total_pages, desc="处理进度", unit="页",
                  disable=not show_progress) as pbar:
            for fp in files:
                results.append(_safe_do(fp))
                pbar.update(file_page_counts.get(fp, 1))
    else:
        with tqdm(total=total_pages, desc="处理进度", unit="页",
                  disable=not show_progress) as pbar:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(_safe_do, fp): fp for fp in files}
                for fut in as_completed(futs):
                    fp = futs[fut]
                    results.append(fut.result())  # _safe_do 已吞所有异常
                    pbar.update(file_page_counts.get(fp, 1))
    return results


def _drain_output_futures(results):
    """收口 OutputPool 的异步出书结果（识别 lane 早已取走下一本）。"""
    for r in results or []:
        if not isinstance(r, dict):
            continue
        fut = r.pop("_output_future", None)
        if fut is None:
            continue
        try:
            res = fut.result()
        except Exception as e:  # noqa: BLE001 — 出书失败只影响该书结果
            logger.exception("出书线程异常: %s", r.get("file"))
            res = {"error": f"output: {e}"}
        # run_output 返回 (fid, 结果字典)；池化提交处没有拆包，这里补拆。
        # 不拆会让末尾「输出文件」汇总把三份成品全读成 None、误报「无输出文件」。
        if isinstance(res, tuple) and len(res) == 2:
            res = res[1]
        r["output"] = res
        if isinstance(res, dict) and res.get("error"):
            r["error"] = r.get("error") or res["error"]


def _batch_tally(results):
    """本批收尾计数：文件成功/失败/跳过 + 页面 done/total。

    results 是 run_workflow* 的返回值。注意阶段内被跳过时 r["output"]
    是字符串（"skipped_by_user"）而非 dict，这里必须容错。
    页面数只在跑过识别阶段时才有（纯出书批次为 0）。
    """
    results = [r for r in (results or []) if isinstance(r, dict)]

    def _is_skip(r):
        if r.get("skipped"):
            return True
        # 阶段内跳过：fr[st] = "skipped_by_user"（st 可能是 recognize/output）
        if any(v == "skipped_by_user" for v in r.values()):
            return True
        out = r.get("output")
        return isinstance(out, dict) and out.get("status") == "skipped"

    total = len(results)
    failed = sum(1 for r in results if r.get("error") or r.get("partial"))
    skipped = sum(1 for r in results if _is_skip(r))
    pages = sum(int((r.get("recognize") or {}).get("pages") or 0)
                for r in results)
    page_fail = sum(len((r.get("recognize") or {}).get("errors") or [])
                    for r in results)
    return {
        "total": total,
        "ok": total - failed - skipped,
        "failed": failed,
        "skipped": skipped,
        "pages": pages,
        "page_fail": page_fail,
    }


def _router_ready(ocr) -> bool:
    """这台 router 的主引擎当下是否可用（缺 Key / 冷却 / 熔断 = 不可用）。

    只读探针，异常时按「可用」处理——调度层不替路由层做健康判定。
    """
    try:
        return bool(getattr(ocr, "primary_available", True))
    except Exception:  # noqa: BLE001
        return True


def run_auto_lanes(db, routers, groups, queue, lane_cards, output_dir, *,
                   default_router, stages=None, workers=1, pause=None,
                   output_pool=None, **kwargs):
    """动态取书：每条引擎 lane 跑完一本立刻领下一本（4 家云实质并行）。

    groups: 行级手选的书（``{card_id: [path]}``），固定给对应卡片先跑完；
    queue: 「跟随默认」的书（:class:`AutoBookQueue`），谁空谁领；
    lane_cards: 参与动态取书的卡片顺序（决定首条 lane 谁打预览）。

    并发语义：每条 lane 一次一本（``workers=1``），跨 lane 并行；
    同一账号的上传串行由 ``core/account_gate`` 保证，不由这里限制。
    """
    static = {cid: list(paths) for cid, paths in (groups or {}).items() if paths}
    cards: list = []
    for cid in list(static) + list(lane_cards or []):
        if cid not in cards:
            cards.append(cid)
    if not cards:
        return []
    results: list[dict] = []
    results_lock = threading.Lock()
    lane_errors: list[tuple] = []

    def _lane(idx, card_id):
        ocr = routers.get(card_id) or default_router
        if ocr is None:
            msg = f"卡片 {card_id!r} 无可用的 OCR router"
            logger.error("%s，跳过动态取书", msg)
            with results_lock:
                lane_errors.append((card_id, msg))
            return
        preview = idx == 0
        try:
            fixed = static.get(card_id) or []
            if fixed:
                part = run_workflow(
                    db, ocr, fixed, output_dir, stages=stages, workers=1,
                    pause=pause, output_pool=output_pool,
                    preview=preview, show_progress=preview, **kwargs)
                with results_lock:
                    results.extend(part)
            cap = auto_lane_page_cap(card_id, engine=getattr(ocr, "primary", None))
            while True:
                # 引擎当下不可用（缺 Key / 冷却 / 熔断）就别领书：领了也会被
                # 路由甩给本地兜底，一本 300 页逐页跑成几十页的龟速，看起来
                # 像「卡住」。把书留给其他 lane（坑点 78）。
                if not _router_ready(ocr):
                    logger.warning("lane %s 主引擎当前不可用，本 lane 收工"
                                   "（书留给其他引擎）", card_id)
                    break
                book = queue.take(card_id, cap)
                if book is None:
                    break
                logger.info("动态取书: %s 领到 %s", card_id,
                            os.path.basename(book))
                if not _router_ready(ocr):
                    queue.put_back(book)
                    logger.warning("lane %s 领书时引擎刚转为不可用，%s 已放回队列",
                                   card_id, os.path.basename(book))
                    break
                part = run_workflow(
                    db, ocr, [book], output_dir, stages=stages, workers=1,
                    pause=pause, output_pool=output_pool,
                    preview=preview, show_progress=preview, **kwargs)
                with results_lock:
                    results.extend(part)
        except Exception as e:  # noqa: BLE001 — 单 lane 异常不拖垮其他 lane
            logger.exception("lane %s 异常终止", card_id)
            with results_lock:
                lane_errors.append((card_id, str(e)))

    threads = []
    for idx, card_id in enumerate(cards):
        t = threading.Thread(target=_lane, args=(idx, card_id),
                             name=f"auto-lane-{card_id or 'default'}", daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    if lane_errors:
        logger.error("有 %d 个 lane 异常结束: %s", len(lane_errors), lane_errors)
    return results


def run_workflow_lanes(db, routers, groups, output_dir, *, default_router,
                       stages=None, workers=1, pause=None, output_pool=None,
                       **kwargs):
    """单进程多 lane：每个卡片一个 lane，文档 lane 恒 1 本书、逐页 lane 可并行。

    routers: {card_id: OCREngineRouter}；default_router 供分组键为 None 的书使用。
    output_pool: 全 lane 共享的 OutputPool（出书与识别解耦，不占云端窗口）。
    """
    jobs = [(card_id, list(paths)) for card_id, paths in (groups or {}).items()
            if paths]
    results: list[dict] = []
    results_lock = threading.Lock()
    lane_errors: list[tuple] = []

    def _lane(idx, card_id, paths):
        ocr = routers.get(card_id) or default_router
        if ocr is None:
            msg = f"卡片 {card_id!r} 无可用的 OCR router"
            logger.error("%s，跳过 %d 本书", msg, len(paths))
            with results_lock:
                lane_errors.append((card_id, msg))
            return
        lane_workers = 1 if getattr(ocr, "document_level", False) \
            else max(1, int(workers or 1))
        try:
            part = run_workflow(
                db, ocr, paths, output_dir, stages=stages, workers=lane_workers,
                pause=pause, output_pool=output_pool,
                preview=(idx == 0), show_progress=(idx == 0), **kwargs)
            with results_lock:
                results.extend(part)
        except Exception as e:  # noqa: BLE001 — 单 lane 异常不拖垮其他 lane
            logger.exception("lane %s 异常终止", card_id)
            with results_lock:
                lane_errors.append((card_id, str(e)))

    threads = []
    for idx, (card_id, paths) in enumerate(jobs):
        t = threading.Thread(target=_lane, args=(idx, card_id, paths),
                             name=f"lane-{card_id or 'default'}", daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    if lane_errors:
        logger.error("有 %d 个 lane 异常结束: %s", len(lane_errors), lane_errors)
    return results


_ROUTER_CACHE: dict = {}


def _create_router_for(card_id, ocr_eng_cfg, cards, *, ocr_cfg,
                       shared_engines=None):
    """按卡片 id 构建（并缓存）router；本地引擎经 shared_engines 全进程共享。"""
    key = card_id or "__default__"
    cached = _ROUTER_CACHE.get(key)
    if cached is not None:
        return cached
    router, _meta = _create_ocr_router(
        ocr_eng_cfg, cards, requested_card_id=card_id,
        circuit_breaker_cfg=(ocr_cfg.get("circuit_breaker", {}) or {}),
        document_fallback_wait_seconds=ocr_cfg.get(
            "document_fallback_wait_seconds", 120.0),
        quality_gate_enabled=bool(
            (ocr_cfg.get("quality_gate", {}) or {}).get("enabled", True)),
        shared_engines=shared_engines,
    )
    _ROUTER_CACHE[key] = router
    return router


def _book_page_counts(files) -> dict:
    """自动分发的粗粒度页数：PDF 读元数据（毫秒级），图片/其他按 1 页。

    只用于负载均衡，不做校验；读不到按 1 页计并告警，不中断批次。
    """
    from core.pdf_utils import get_pdf_page_count

    counts: dict[str, int] = {}
    for p in files:
        pages = 1
        if os.path.splitext(str(p))[1].lower() == ".pdf":
            try:
                pages = max(1, int(get_pdf_page_count(p) or 1))
            except Exception as e:  # noqa: BLE001 — 页数只影响分配，不影响识别
                logger.warning("自动分发：读页数失败，按 1 页计（%s）: %s", p, e)
        counts[p] = pages
    return counts


def _print_auto_dynamic_plan(files, counts, pool, cards=None):
    """打印动态取书方案：哪几家并行、各自能领多大的书。

    不再逐本打印归属——书是运行中才被领走的（跑完一本领下一本），
    开跑前写死「某本 → 某家」反而是错的。
    """
    from core.engine_lanes import AUTO_LANE_PAGE_CAP, auto_lane_page_cap

    by_id = {str(c.get("id") or "").strip(): c
             for c in ((cards or {}).get("visual_cards") or [])
             if isinstance(c, dict)}
    caps = []
    for cid in pool:
        cap = auto_lane_page_cap(cid, by_id.get(str(cid).strip()))
        caps.append(f"{cid}（不限）" if cap == 0
                    else f"{cid}（≤{cap} 页）")
    _safe_print(f"\n[*] 自动分发：{len(pool)} 条 lane 动态取书，谁空谁领本", flush=True)
    _safe_print(f"    {' / '.join(caps)}", flush=True)
    big = sum(1 for p in files if int(counts.get(p, 1) or 1) > AUTO_LANE_PAGE_CAP)
    if big:
        _safe_print(f"    其中 {big} 本超过 {AUTO_LANE_PAGE_CAP} 页：优先给文档级云，"
              f"逐页云空闲时兜底领", flush=True)


# ═══════════════════════════════════════════════════════════
#  模型卡片配置读取
# ═══════════════════════════════════════════════════════════

def _load_model_cards():
    """加载 model_cards.json，不存在返回 None"""
    import json as _json
    cards_path = os.path.join(str(writable_root()), "model_cards.json")
    if os.path.exists(cards_path):
        try:
            with open(cards_path, "r", encoding="utf-8") as f:
                return _json.load(f)
        except Exception:
            pass
    return None


def _mineru_daily_cap():
    """MinerU 每日份数上限：config.yaml > 引擎默认常量。

    单点定义在 `core.mineru_api.DAILY_FILE_CAP`（gui.MINERU_DAILY_FILE_CAP
    引用同一常量），口径改动只改一处（2026-10-10：原来只有 gui 有 5000，
    CLI 侧是写死的字面量）。
    """
    from core.mineru_api import DAILY_FILE_CAP
    try:
        cfg = _load_config()
        cap = (((cfg.get("ocr") or {}).get("engines") or {})
               .get("mineru") or {}).get("daily_file_cap")
        cap = int(cap) if cap else DAILY_FILE_CAP
        return cap if cap > 0 else DAILY_FILE_CAP
    except Exception:
        return DAILY_FILE_CAP


def _load_config():
    """加载 config.yaml —— 系统行为参数。"""
    cfg_path = os.path.join(str(writable_root()), "config.yaml")
    defaults = {
        "ocr": {
            "engines": {
                "rapid": {"enabled": True, "confidence_threshold": 0.0},
                "xiaomi": {"enabled": True},         # 本地 VL 主引擎（llama.cpp，免 Key）
                "paddleocr": {"enabled": True},  # 中层默认：经典 PP-OCR，非 VL
                "mineru": {"enabled": True, "fallback": True,
                          "daily_file_cap": 5000,
                          "transient_cooldown_seconds": 30},  # 云端文档级（需 MINERU_API_KEY；兜底位时接主引擎失败页，主引擎位时每本计 1 份起）
                # 链默认值单点定义在 core.ocr_chains.DEFAULT_FALLBACK_ORDER。
            },
            "circuit_breaker": {"failure_threshold": 5, "cooldown_seconds": 30,
                                "max_cooldown_seconds": 300},
            "document_fallback_wait_seconds": 120,
            "quality_gate": {"enabled": True},  # 乱码文本视同识别失败走兜底
            # Jev 块级抽查：默认关；显式开才调用，缺键走这里的内置默认。
            "judge": {"enabled": False, "sample_rate": 0.05,
                      "max_blocks_per_book": 20},
            # 完结后页级复核：默认开（只出报告不改页）；缺 Key 时静默跳过。
            "page_review": {"enabled": True, "pages": 10, "threshold": 0.3,
                            "model": "mimo-v2.6-flash",
                            "base_url": "https://tokenrhythm.studio/v1/chat/completions",
                            "api_key_env": "TOKENRHYTHM_API_KEY"},
            "preprocess": {"denoise": True},
        },
        "batch": {
            "max_workers": 1,
            "output_workers": 2,       # 出书并发；与识别 lane 解耦
            "file_filter": {
                "extensions": [".pdf", ".jpg", ".jpeg", ".png", ".tiff", ".tif", ".bmp", ".webp"],
                "min_size": 0, "max_size": 1024000,
            },
        },
        "generation": {
            "structure": {
                "budget_sec": 300,
                "layer_cooldown_sec": 1800,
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
        _safe_print(f"[!] config.yaml 解析失败，使用默认值: {e}")
        return defaults

    def _merge(base, override):
        for k, v in (override or {}).items():
            if isinstance(v, dict) and isinstance(base.get(k), dict):
                _merge(base[k], v)
            else:
                base[k] = v
        return base
    return _merge(defaults, data)


def _output_workers(config: dict | None = None) -> int:
    """出书并发数：配置缺失/非法回落 2，显式 <=0 归一到 1。"""
    try:
        raw = (((config or {}).get("batch") or {}).get("output_workers", 2))
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 2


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

    # 短名 → 卡片 id（--primary rapid 这类简写；CLI 示例与手动调用都按短名）
    _short = {"rapid": "rapid-ocr", "xiaomi": "xiaomi-ocr", "xf": "xf-ocr",
              "paddle": "paddleocr",
              "modelbest": "modelbest-ocr",
              # 自动分发：不选具体引擎，由编排层按书在云端文档级引擎之间分派
              "auto": "auto-ocr", "auto-dispatch": "auto-ocr"}
    if card_id in _short:
        card_id = _short[card_id]

    # 旧 VL / MinerU 槽位 → 经典 PaddleOCR 中层
    if card_id in {"paddleocr-vl", "paddleocr-vl-1.5", "mineru", "mineru-pipeline"}:
        logger.warning("OCR 卡片 %s 已退役，解析为 paddleocr（经典中层）", card_id)
        card_id = "paddleocr"
        if requested_card_id is not None:
            source = "--ocr-card→paddleocr(migrated)"
        else:
            source = "model_cards.json:slots.ocr→paddleocr(migrated)"

    # GLM-OCR 已退役（2026-10-08，额度耗尽）：老配置槽位迁到本地 Xiaomi-OCR-0。
    # 与 gui.py 的同名迁移保持一致——否则卡片删掉后 CLI 会直接报「无效卡片」。
    if card_id == "glm-ocr":
        logger.warning("OCR 卡片 glm-ocr 已退役，解析为 xiaomi-ocr（本地首选）")
        card_id = "xiaomi-ocr"
        if requested_card_id is not None:
            source = "--ocr-card→xiaomi-ocr(migrated)"
        else:
            source = "model_cards.json:slots.ocr→xiaomi-ocr(migrated)"

    card = next(
        (item for item in (cards or {}).get("visual_cards", []) if item.get("id") == card_id),
        None,
    )
    if card is None and card_id == "paddleocr":
        card = {
            "id": "paddleocr",
            "name": "PaddleOCR（中层 / Markdown）",
            "provider": "本地引擎",
            "type": "visual",
            "is_local": True,
            "builtin": True,
            "model_id": "PP-OCRv5_mobile",
            "extra": {
                "client_python": r"D:\path\python.exe",
                "det_model": "PP-OCRv5_mobile_det",
                "rec_model": "PP-OCRv5_mobile_rec",
                "auto_start": True,
                "output_format": "md",
            },
        }
    if card is None and card_id == "rapid-ocr":
        card = {
            "id": "rapid-ocr",
            "name": "RapidOCR",
            "provider": "本地引擎",
            "type": "visual",
            "is_local": True,
            "builtin": True,
            "extra": {},
        }
    if card is None and card_id == "mineru-ocr":
        card = {
            "id": "mineru-ocr",
            "name": "MinerU Cloud（文档级 / vlm）",
            "provider": "MinerU 云",
            "type": "visual",
            "builtin": True,
            "model_id": "vlm",
            "extra": {"model_version": "vlm", "chunk_pages": 190, "qpm": 30,
                      "max_concurrent": 2, "task_timeout": 1200},
        }
    if card is None and card_id == "xf-ocr":
        card = {
            "id": "xf-ocr",
            "name": "讯飞 MaaS OCR（逐页 / xoppaddleocrv16）",
            "provider": "讯飞星辰 MaaS",
            "type": "visual",
            "builtin": True,
            "model_id": "xoppaddleocrv16",
            "extra": {"base_url":
                      "https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions"},
        }
    if card is None and card_id == "modelbest-ocr":
        card = {
            "id": "modelbest-ocr",
            "name": "ModelBest MiniCPM-OCR-1.0（逐页 / Markdown）",
            "provider": "ModelBest",
            "type": "visual",
            "builtin": True,
            "model_id": "MiniCPM-OCR-1.0",
            "extra": {},
        }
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
    auto = engine_meta.get("auto")
    auto_tail = ""
    if auto is not None:
        auto_tail = " auto_chain=" + "/".join(
            eid for eid, _ in auto.document_engines) if auto.document_engines else " auto_chain=none"
    return (
        f"source={engine_meta['config_source']} "
        f"card_id={card.get('id') or '-'} "
        f"card_name={card.get('name') or '-'} "
        f"model_id={card.get('model_id') or '-'} "
        f"primary={ocr.primary_engine_id} "
        f"paddle_mid={'ready' if paddle_ok else 'unavailable'} "
        f"rapid_fallback={'ready' if rapid_ok else 'unavailable'}"
        f"{auto_tail}"
    )


def _warmup_local_engines(ocr) -> None:
    """在批量开始前唤醒需要常驻进程的本地 OCR（PaddleOCR worker）。

    **只预热当主引擎的 paddle**（2026-10-08）：PaddleOCR worker 冷启动实测 8~82s
    （日志样本 34/35/22/26/8/43/82/52），而它全历史只处理过 366 页（对照主引擎
    7.9 万页）。它现在只是兜底链的一层，绝大多数批次一页都用不上——无条件预热等于
    每批白付几十秒。兜底时由 `ensure_ready()` 按需冷启动（主引擎失败会等它，
    那几十秒本来就必须付），不在这里提前付。

    RapidOCR 进程内加载，无需预热。失败只打日志，不中断流程。
    """
    if ocr is None:
        return
    primary = getattr(ocr, "primary", None)
    if primary is None:
        return
    primary_id = getattr(ocr, "primary_engine_id", "") or ""

    engines = []
    if primary_id == "paddleocr" or "paddle" in type(primary).__name__.lower():
        engines.append((primary_id or "paddleocr", primary))

    for eid, eng in engines:
        ensure = getattr(eng, "ensure_ready", None)
        if not callable(ensure):
            continue
        if not getattr(eng, "available", True):
            logger.warning("跳过预热：引擎 %s 当前不可用（路径/依赖缺失）", eid)
            _safe_print(f"   [!] 引擎 {eid} 不可用，跳过预热", flush=True)
            continue
        _safe_print(f"   [*] 预热本地引擎: {eid} ...", flush=True)
        _status(stage="预热", engine=eid)
        try:
            err = ensure()
            if err:
                logger.warning(
                    "预热失败 engine=%s error_type=%s error=%s",
                    eid,
                    err.get("error_type"),
                    err.get("error"),
                )
                _safe_print(
                    f"   [!] 预热失败 {eid}: {err.get('error_type')}: {err.get('error')}",
                    flush=True,
                )
            else:
                _safe_print(f"   [OK] 引擎就绪: {eid}", flush=True)
        except Exception as exc:
            logger.warning("预热异常 engine=%s: %s", eid, exc, exc_info=True)
            _safe_print(f"   [!] 预热异常 {eid}: {exc}", flush=True)


# fallback 顺序（卡片 id；可用 config ocr.engines.fallback_order 覆盖）。
# 2026-12-01 用户要求：SoMark 作为 Xiaomi 的云端替代，排在 Xiaomi 之前。
# 文档级引擎写进 fallback_order 时进入「前置文档替代链」（先整批救援失败页），
# 不进 router 的逐页链；逐页链仍按列表中的 xiaomi/rapid 顺序执行。
# GLM-OCR 于 2026-10-08 因额度耗尽退役（见 docs/xiaomi_ocr0_feasibility.md §5.1）。
_DEFAULT_FALLBACK_ORDER = ["somark-ocr", "xiaomi-ocr", "rapid-ocr"]


def _inject_card_precision(engine, card):
    """把卡片「OCR 精度」的 render_dpi 注入引擎实例（router.get_recommended_dpi 读取）。

    模型通用：任何引擎都能被卡片显式 DPI 覆盖；0 / 缺失 = 用引擎内置默认，
    保持 Xiaomi=120 / Paddle=150 / Rapid=150~200 的既有口径。
    图片质量/格式是引擎构造期参数（由各适配器解析卡片 extra），不走这里。
    """
    if engine is None or not isinstance(card, dict):
        return
    extra = card.get("extra") or {}
    try:
        dpi = int(extra.get("render_dpi") or 0)
    except (TypeError, ValueError):
        logger.warning("卡片 %s 的 render_dpi 非法（%r），回落引擎默认",
                       card.get("id"), extra.get("render_dpi"))
        return
    if dpi <= 0:
        return
    try:
        engine.render_dpi = dpi
    except Exception as exc:  # 引擎不可写属性（异常对象/代理）不应中断装配
        logger.warning("注入渲染 DPI 失败 card=%s dpi=%s: %s", card.get("id"), dpi, exc)


# 本次运行的「同一账号同时上传任务数」（--cloud-inflight）。
# 一次运行内所有 router（主卡 + 每条 lane 的卡）必须看到同一个值——否则
# 主卡按界面上限、lane 卡按 config 默认，用户就会看到「调了只对一部分书生效」。
_CLOUD_INFLIGHT = None


def _create_ocr_router(ocr_eng_cfg, cards, requested_card_id=None, circuit_breaker_cfg=None,
                       document_fallback_wait_seconds=None, quality_gate_enabled=None,
                       shared_engines=None, cloud_inflight=None):
    """Create the selected OCR primary with a full fallback chain.

    档位：
      高 = MinerU（云端文档级，可选卡 mineru-ocr）
      本 = Xiaomi-OCR-0（llama.cpp 本地，09-30 接入；10-08 GLM-OCR 退役后为本地首选）
      中 = （空档）经典 PaddleOCR 已于 2026-12-01 下线
      低 = RapidOCR 兜底
    本地 MinerU / VLM-OCR 已退役；HunyuanOCR-1.5 已被 Xiaomi-OCR-0 取代；
    GLM-OCR 因额度耗尽于 2026-10-08 退役（适配器与卡片已删，回滚见 git 历史）。
    PaddleOCR-VL / SoMark 是 2026-12-01 新增的文档级云卡，可手动选，也可经
    `auto_dispatch.lane_order` 进自动池（`document_order` 仅旧配置兼容）。
    Fallback 顺序：SoMark 前置文档替代 → Xiaomi-OCR-0 → Rapid → MinerU 后置，
    顺序可用 config ocr.engines.fallback_order 覆盖；熔断参数见 config ocr.circuit_breaker。
    """
    card, config_source = _resolve_ocr_card(cards, requested_card_id)
    card_id = card["id"]
    # 按书选模型时多张卡各建一个 router：本地引擎（xiaomi/paddleocr/文档级）
    # 必须全进程共享，否则每张卡各起一份 worker 进程/模型实例。
    shared = shared_engines if shared_engines is not None else {}

    rapid_cfg = (ocr_eng_cfg.get("rapid", {}) or {})
    paddle_cfg = (ocr_eng_cfg.get("paddleocr", {}) or {})
    mineru_cfg = (ocr_eng_cfg.get("mineru", {}) or {})
    rapid_enabled = rapid_cfg.get("enabled", True)
    paddle_enabled = paddle_cfg.get("enabled", True)
    mineru_enabled = mineru_cfg.get("enabled", True)  # 无 MINERU_API_KEY 时构造自动跳过
    # 同一账号同时上传任务数（账号级在飞上限）：默认 2（用户 2026-11-26 确认）。
    # 语义是「同一账号最多 N 个任务在飞」；块并发/线程数都受它约束
    # （见 core/account_gate.py）。界面 knob 与这里一一对应。
    _raw_inflight = cloud_inflight if cloud_inflight is not None else _CLOUD_INFLIGHT
    cloud_inflight_val = max(1, int(_raw_inflight or 2))
    mineru_max_inflight = cloud_inflight_val
    mineru_fallback = mineru_cfg.get("fallback", True)  # 默认 true：主引擎失败页先 MinerU 补漏，再 paddle/rapid
    xiaomi_cfg = (ocr_eng_cfg.get("xiaomi", {}) or {})
    xiaomi_enabled = xiaomi_cfg.get("enabled", True)  # 本地 llama.cpp；二进制/权重缺失时 available=False 自动跳过

    # --- Build all engines by card id ---
    engine_map: dict[str, tuple[str, Any]] = {}  # id -> (engine_id, engine_obj)

    # Rapid（低档兜底，进程内，带 md_raw）
    # ★不跨 router 共享：RapidOCR 不保证线程安全，多 lane 并行时各 lane 一份
    #   （_thread_local_ocr_router 还会再按 worker 线程克隆）。
    rapid = None
    if rapid_enabled:
        try:
            rapid = RapidOCREngine(
                confidence_threshold=float(rapid_cfg.get("confidence_threshold", 0.0) or 0.0),
                lazy=True,
            )
        except Exception as exc:
            logger.error("RapidOCR engine construction failed: %s", exc, exc_info=True)
    if rapid is not None:
        engine_map["rapid-ocr"] = ("rapid", rapid)

    # MinerU 云（文档级）：整 PDF 上传解析，按页回填 markdown（T11）
    mineru_engine = shared.get("mineru")
    if mineru_engine is None and mineru_enabled:
        mineru_card = next(
            (c for c in (cards or {}).get("visual_cards", []) if c.get("id") == "mineru-ocr"),
            None,
        ) or {}
        mineru_key = (mineru_card.get("api_key") or "").strip() or os.getenv("MINERU_API_KEY") or ""
        if mineru_key:
            try:
                mineru_extra = mineru_card.get("extra") or {}
                mineru_engine = MinerUCloudEngine(
                    api_key=mineru_key,
                    model_version=mineru_extra.get("model_version", "vlm"),
                    chunk_pages=mineru_extra.get("chunk_pages", 190),
                    qpm=mineru_extra.get("qpm", 30),
                    max_concurrent=mineru_extra.get("max_concurrent", 2),
                    # 账号级在飞上限（默认 1）：即使卡片写了 2，实际也只有一个
                    # 任务在云端跑，其余排队等前一个返回
                    max_inflight=mineru_max_inflight,
                    task_timeout=mineru_extra.get("task_timeout", 1200),
                    # pending 硬放弃（秒）：排队不会因多等而变快，等满 20 分钟
                    # 是把整个批次钉死在同步阻塞上（2026-11-25 实测进程被拖死）
                    pending_abort_sec=float(
                        (mineru_cfg or {}).get("pending_abort_seconds", 300.0) or 300.0),
                    # 瞬时故障冷却：config 的 circuit_breaker 三键只管逐页主引擎的
                    # 熔断器，文档级主引擎全程不经过它，故单独给 MinerU 一个口
                    transient_cooldown_sec=float(
                        (mineru_cfg or {}).get("transient_cooldown_seconds", 30.0) or 30.0),
                    # 连续任务超时的指数冷却封顶与探测模式轮询上限：
                    # 2026-11-24 云端卡死 3+ 小时，固定 30s 冷却让每本书白等满
                    # 20 分钟轮询才降级，额度与墙钟双输（见 adapter 注释）
                    timeout_cooldown_cap_sec=float(
                        (mineru_cfg or {}).get("timeout_cooldown_cap_seconds", 1800.0) or 1800.0),
                    probe_task_timeout_sec=float(
                        (mineru_cfg or {}).get("probe_task_timeout_seconds", 600.0) or 600.0),
                    # 文档级调用是一段长阻塞（正常几十分钟），逐页循环里的
                    # 跳过检查够不着：接上「跳过/停止」探针，用户点了才能真中断。
                    cancel_check=_skip_requested,
                )
                engine_map["mineru-ocr"] = ("mineru", mineru_engine)
                shared["mineru"] = mineru_engine
            except Exception as exc:
                logger.error("MinerU OCR engine construction failed: %s", exc, exc_info=True)
        else:
            logger.info("MinerU-OCR 未配置 API Key（卡片与环境变量均为空），跳过")
    elif mineru_engine is not None:
        engine_map["mineru-ocr"] = ("mineru", mineru_engine)

    # 讯飞星辰 MaaS 逐页 OCR（xoppaddleocrv16，限免至 2026-12-31 10:00）：
    # 纯文本、无版面/无图，定位「逐页兜底」；不进默认 fallback_order，需显式指定。
    xf_engine = shared.get("xf")
    xf_cfg = (ocr_eng_cfg.get("xf_ocr", {}) or {})
    if xf_engine is None and xf_cfg.get("enabled", True):
        xf_card = next(
            (c for c in (cards or {}).get("visual_cards", [])
             if c.get("id") == "xf-ocr"), None,
        ) or (card if card_id == "xf-ocr" else {})
        xf_key = ((xf_card.get("api_key") or "").strip()
                  or os.getenv("XF_MAAS_API_KEY") or "")
        if xf_key:
            try:
                xf_extra = xf_card.get("extra") or {}
                xf_engine = XFOCREngine(
                    api_key=xf_key,
                    base_url=xf_extra.get("base_url")
                    or "https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions",
                    model=xf_extra.get("model", "xoppaddleocrv16"),
                    prompt=xf_extra.get("prompt", "") or "",
                    # 单页超时默认 60s：逐页正常 3~10s，等满即服务端不回包
                    request_timeout=float(xf_extra.get("request_timeout", 60) or 60),
                    # 同一账号在飞页数（= 界面「同时上传」）：由账号闸门保证
                    max_inflight=cloud_inflight_val,
                    cancel_check=_skip_requested,
                )
                engine_map["xf-ocr"] = ("xf-ocr", xf_engine)
                shared["xf"] = xf_engine
            except Exception as exc:
                logger.error("XF MaaS OCR engine construction failed: %s",
                             exc, exc_info=True)
        else:
            logger.info("讯飞 MaaS OCR 未配置 Key（卡片与环境变量均为空），跳过")
    elif xf_engine is not None:
        engine_map["xf-ocr"] = ("xf-ocr", xf_engine)

    # Xiaomi-OCR-0 本地（llama.cpp 常驻服务，无需 key）：paddle 之前的本地兜底（09-30）
    xiaomi_engine = shared.get("xiaomi")
    if xiaomi_engine is None and xiaomi_enabled:
        try:
            xiaomi_card = next(
                (c for c in (cards or {}).get("visual_cards", []) if c.get("id") == "xiaomi-ocr"),
                None,
            ) or {}
            xiaomi_engine = XiaomiOCREngine(card=xiaomi_card)
            shared["xiaomi"] = xiaomi_engine
        except Exception as exc:
            logger.error("XiaomiOCR engine construction failed: %s", exc, exc_info=True)
    if xiaomi_engine is not None:
        engine_map["xiaomi-ocr"] = ("xiaomi", xiaomi_engine)

    # 经典 PaddleOCR（中档默认）
    paddle_engine = shared.get("paddleocr")
    if paddle_engine is None and paddle_enabled:
        paddle_card = next(
            (c for c in (cards or {}).get("visual_cards", []) if c.get("id") == "paddleocr"),
            None,
        )
        if paddle_card is None and card_id == "paddleocr":
            paddle_card = card
        if paddle_card is None:
            # 即使卡片未写进 json，也构建默认中层，保证 fallback 可用
            paddle_card = {
                "id": "paddleocr",
                "name": "PaddleOCR（中层 / Markdown）",
                "model_id": "PP-OCRv5_mobile",
                "is_local": True,
                "extra": {
                    # 项目内专用 worker 解释器（重建：vendor/scripts/setup_paddle_venv.ps1）
                    "client_python": str(
                        writable_root()
                        / "vendor" / "runtime" / "paddle-venv" / "Scripts" / "python.exe"
                    ),
                    "det_model": "PP-OCRv5_mobile_det",
                    "rec_model": "PP-OCRv5_mobile_rec",
                    "auto_start": True,
                },
            }
        try:
            paddle_engine = PaddleOCREngine(paddle_card)
            shared["paddleocr"] = paddle_engine
        except Exception as exc:
            logger.error("PaddleOCR classic engine construction failed: %s", exc, exc_info=True)
    if paddle_engine is not None:
        engine_map["paddleocr"] = ("paddleocr", paddle_engine)

    # --- 可插拔云引擎（Agent B 工厂）：config 开关 + 环境变量决定是否构建 ---
    # 未安装/未配置时静默跳过，不阻断内置链（ImportError 兜住 B 尚未交付的情况）。
    try:
        from core.extra_engines import build_extra_engines
        # 卡片 id 带 -ocr 后缀，engine_id 不带：落库统计用 engine_id，
        # 主引擎解析用 card_id，两个键都注册到 engine_map。
        _extra_card_keys = {
            "modelbest": "modelbest-ocr",
            "deepseek": "deepseek-ocr",
            "paddleocr-vl": "paddleocr-vl-1.8",
            "somark": "somark-ocr",
            "unisound": "u2-ocr",
            "teleocr-parse": "teleocr-parse",  # engine_id 与卡片 id 同名
        }
        from core.extra_engines import build_failures as _build_failures
        _extra_engines = build_extra_engines(
            ocr_eng_cfg, cancel_check=_skip_requested,
            cloud_inflight=cloud_inflight_val,
            cards=cards) or {}
        for _f in _build_failures():
            logger.warning("可插拔云引擎构造失败（本次不参与引擎池）: %s: %s",
                           _f["engine"], _f["error"])
        for _eid, _eng in _extra_engines.items():
            _cached = shared.get(f"extra:{_eid}")
            if _cached is not None:
                _eng = _cached
            else:
                shared[f"extra:{_eid}"] = _eng
            engine_map[_eid] = (_eid, _eng)
            _card_key = _extra_card_keys.get(_eid)
            if _card_key:
                engine_map[_card_key] = (_eid, _eng)
                for _old_id, _new_id in LEGACY_CARD_IDS.items():
                    if _new_id == _card_key:
                        engine_map[_old_id] = (_eid, _eng)
        # 自建卡（custom_<ts>）靠 extra.engine 或云知声端点推断绑定：卡片 id 是本机生成的，
        # 没法写进静态映射表，按实际引擎把该卡注册进 engine_map。
        _bound = {}
        for _c in (cards or {}).get("visual_cards", []) or []:
            _eng = card_engine_id(_c)
            if _eng and _eng in engine_map and _c.get("id"):
                engine_map[str(_c["id"])] = engine_map[_eng]
                _bound[str(_c["id"])] = _eng
        if _bound:
            logger.info("卡片绑定引擎: %s", ", ".join(f"{k}->{v}" for k, v in _bound.items()))
    except ImportError:
        logger.info("core.extra_engines 不存在，跳过可插拔云引擎")
    except Exception as exc:
        logger.error("可插拔云引擎构建失败: %s", exc, exc_info=True)

    # --- Resolve primary ---
    primary = None
    primary_id = "none"
    _card_problem, _card_reason = primary_card_problem(card_id, engine_map, card)
    if _card_problem == "no_adapter":
        # 指定了一张「只存在卡片、没有适配器」的卡（如自建 u2-ocr）：
        # 旧行为是静默退回本地 PaddleOCR，界面与统计还顶着那张卡的名字
        # （2026-11-29 实测：整批实际在跑本地，用户以为在用云端）。
        # 宁可启动即失败并点名，也不静默换引擎。
        raise ValueError(_card_reason)
    if _card_problem == "not_built":
        logger.warning("%s，本次识别退回本地兜底", _card_reason)
    if card_id in engine_map:
        primary_id, primary = engine_map[card_id]
    elif paddle_engine is not None:
        primary = paddle_engine
        primary_id = "paddleocr"
    elif rapid is not None:
        primary = rapid
        primary_id = "rapid"

    # --- 自动分发卡（auto-ocr）：不绑定具体引擎，按书在云端文档级引擎之间分派 ---
    # 这是**编排层**而不是某家引擎的自动模式：它同时看云端的可用性与额度冷却，
    # 逐页兜底仍交给下面的本地链（不在这里重写质量门/熔断，避免两套语义）。
    # 分发规则与依据见 core/auto_dispatch.py 顶部说明。
    auto_engine = None
    if card_id == "auto-ocr" or bool((card.get("extra") or {}).get("auto_dispatch")):
        # 链顺序与文档级过滤统一由 core.ocr_chains 解析（GUI 与 CLI 同一口径）。
        # dispatch 保留完整候选，不按 max_lanes 截断——AutoDispatchEngine 按序换家。
        _spec = chain_config_from_mapping(
            ocr_eng_cfg, circuit_breaker_cfg=circuit_breaker_cfg,
            document_fallback_wait_seconds=document_fallback_wait_seconds,
            quality_gate_enabled=quality_gate_enabled)
        _resolved = resolve_chains(
            _spec, primary_card_id=card_id, primary_engine=primary,
            engine_map=engine_map, cards=cards)
        _auto_docs: list[tuple[str, Any]] = [
            (entry.engine_id, entry.engine) for entry in _resolved.dispatch
            if entry.engine is not None
        ]
        for _item in _resolved.inert:
            logger.info("自动分发：忽略 %s（%s）", _item.card_id, _item.reason)
        auto_engine = AutoDispatchEngine(_auto_docs)
        if _auto_docs:
            primary = auto_engine
            primary_id = "auto"
            logger.info("自动分发：云端文档级顺序 %s",
                        " → ".join(eid for eid, _ in _auto_docs))
        else:
            # 一家云端都没配：不假装有云端，退回逐页链（与旧行为一致，不阻断批次）
            logger.warning("自动分发：没有任何可用的云端文档级引擎（缺 Key），"
                           "本次退回逐页链，主引擎=%s", primary_id)

    # --- Fallback: 前置文档替代（SoMark）→ 本地逐页（Xiaomi/Rapid）→ 后置文档 ---
    # 顺序、短名归一化、文档级分流统一走 spec；available=False 仍加入链路的
    # 既有语义保留在 router 里（engine 实例原样传入），这里不再复制一套判定。
    _spec = locals().get("_spec") or chain_config_from_mapping(
        ocr_eng_cfg, circuit_breaker_cfg=circuit_breaker_cfg,
        document_fallback_wait_seconds=document_fallback_wait_seconds,
        quality_gate_enabled=quality_gate_enabled)
    _resolved = resolve_chains(
        _spec, primary_card_id=card_id, primary_engine=primary,
        engine_map=engine_map, cards=cards)
    fallback_engines: list[tuple[str, Any]] = [
        (entry.engine_id, entry.engine) for entry in _resolved.local_page
        if entry.engine is not None
    ]
    early_doc_engines: list[tuple[str, Any]] = [
        (entry.engine_id, entry.engine) for entry in _resolved.early_document
        if entry.engine is not None
    ]
    for _entry in _resolved.early_document:
        if _entry.engine is not None:
            logger.info("Fallback 前置文档替代 %s 已就绪（排在 Xiaomi 之前）",
                        _entry.engine_id)
    for _entry in _resolved.local_page:
        if _entry.engine is not None:
            logger.info("Fallback 引擎 %s 已就绪", _entry.engine_id)
    for _item in _resolved.inert:
        logger.info("Fallback 忽略 %s（%s）", _item.card_id, _item.reason)

    # 卡片「OCR 精度」渲染 DPI 注入（模型通用）：主引擎由 router.get_recommended_dpi
    # 读取；兜底引擎一并注入，便于将来按引擎渲染时口径一致
    _cards_by_id = {
        c.get("id"): c for c in (cards or {}).get("visual_cards", []) if c.get("id")
    }
    for _cid, (_eid, _eng) in engine_map.items():
        _inject_card_precision(_eng, _cards_by_id.get(_cid))

    # ── 文档级兜底链：mineru ──
    # 主引擎本身是文档级（MinerU 作主）时不挂文档级兜底：
    # 整本已经交给云端了，再挂一条文档级链只会让失败页整本重传一次（双倍计费）。
    # 此时失败页走本地逐页链，链路终点由 main 的 2.7 收尾。
    _doc_chain: list[Any] = [
        entry.engine for entry in _resolved.post_document
        if entry.engine is not None and entry.engine is not primary
    ]

    return OCREngineRouter(
        rapid_engine=rapid,
        primary_engine=primary,
        primary_engine_id=primary_id,
        fallback_engines=fallback_engines,
        # 小米前文档替代（SoMark）：router 暂缓逐页链，main 先整批救援失败页。
        early_document_fallback=[eng for _, eng in early_doc_engines] or None,
        # 后置文档级兜底链：本地链仍救不回时才轮到 MinerU（按列表顺序）。
        document_fallback=_doc_chain or None,
        # 本地常驻服务引擎：preheat_local_servers() 批次开始前预热（冷启动 ~3~12s）
        local_server_engines=(
            [("xiaomi", xiaomi_engine)] if xiaomi_engine is not None else []
        ),
        # 熔断参数（config ocr.circuit_breaker，默认 5 次 / 30s，退避封顶 300s）
        cb_failure_threshold=int(
            (circuit_breaker_cfg or {}).get("failure_threshold", 5) or 5),
        cb_cooldown_sec=float(
            (circuit_breaker_cfg or {}).get("cooldown_seconds", 30.0) or 30.0),
        cb_cooldown_cap=float(
            (circuit_breaker_cfg or {}).get("max_cooldown_seconds", 300.0) or 300.0),
        # 连续质检不过多少次才熔断（默认 20；单页复读只走兜底，不推引擎熔断）
        cb_quality_failure_limit=int(
            (circuit_breaker_cfg or {}).get("quality_failure_limit", 20) or 20),
        # 主引擎冷却/熔断时先等恢复的上限（config ocr.document_fallback_wait_seconds）
        document_fallback_wait_seconds=float(document_fallback_wait_seconds or 120.0),
        # OCR 质量门（config ocr.quality_gate.enabled，默认开）：乱码页视同失败走兜底
        quality_gate_enabled=bool(quality_gate_enabled) if quality_gate_enabled is not None else True,
    ), {
        "card": card,
        "config_source": config_source,
        "rapid_enabled": rapid_enabled,
        "paddle_enabled": paddle_enabled,
        "paddle": paddle_engine,
        # 自动分发卡的候选链（None = 非自动分发模式），诊断日志用
        "auto": auto_engine,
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
        _safe_print("  ── 资源消耗 ──（无数据）")
        return None
    run = summary["run"]
    by_engine = summary["by_engine"]
    calls_all = db.get_run_calls(run_id)

    # 历史运行仍可能查到已退役的 glm/hunyuan 记账行，未命中的排到末尾（99）
    engine_order = ["xiaomi", "paddleocr", "rapid", "mineru", "glm", "hunyuan"]
    by_engine_sorted = sorted(by_engine, key=lambda x: engine_order.index(x["engine"]) if x["engine"] in engine_order else 99)
    err_by_engine = {}
    for c in calls_all:
        if c.get("status") == "error":
            err_by_engine[c["engine"]] = err_by_engine.get(c["engine"], 0) + 1

    _safe_print(f"\n  ── 资源消耗（运行 {run_id}）──")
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
        _safe_print(f"  [{eng:>9}]  {calls:>4} 次调用  耗时 {_fmt_seconds(elapsed):>8}"
              f"  prompt {pt} / completion {ct} / total {tt}{token_note}{err_str}")
    # MinerU 额度单独示出：一条 usage = 一次文档级调用，但实际提交份数 = extra.chunks
    # （190 页/块，大书切多块），真正要回答的是「免费 5000 份/天还剩多少」
    mineru_files = None
    try:
        mineru_files = db.get_mineru_daily_files()
    except Exception as e:
        logger.warning("MinerU 当日用量聚合失败: %s", e)
    if any(e["engine"] == "mineru" for e in by_engine_sorted) and mineru_files is not None:
        _safe_print(f"  [今日 MinerU] 已用 {mineru_files} / 5000 份"
              f"（免费额度，按提交文件计费——190 页/块，每块 1 份）")
    if elapsed_str:
        _safe_print(f"  本次总计耗时: {elapsed_str}")
    _safe_print(f"  状态: {run.get('status', '?')}")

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
    if any(e["engine"] == "mineru" for e in by_engine_sorted) and mineru_files is not None:
        md_lines.append(f"今日 MinerU 已用 {mineru_files} / 5000 份"
                        f"（免费额度，按提交文件计费——190 页/块，每块 1 份）。")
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
        _safe_print(f"  资源报告: {report_path}")
    except Exception as e:
        _safe_print(f"  [!] 资源报告写入失败: {e}")
        return None
    return report_path


def _parse_formats(s: str) -> list[str]:
    """校验 --formats：md/txt/epub 的任意顺序子集，返回 list。"""
    parts = [x.strip() for x in s.split(",") if x.strip()]
    bad = [x for x in parts if x not in ("md", "txt", "epub")]
    if bad:
        raise argparse.ArgumentTypeError(
            f"未知输出格式: {', '.join(bad)}（可用 md/txt/epub）")
    return parts or ["md"]


def _derive_batch_id(input_path) -> str:
    """未显式给 --batch-id 时按输入目录名生成（文件输入取父目录名）。"""
    p = os.path.abspath(str(input_path or "."))
    if os.path.isfile(p):
        p = os.path.dirname(p)
    name = os.path.basename(p.rstrip("\\/"))
    return name or "default"


def _safe_batch_slug(batch_id: str, limit: int = 60) -> str:
    """批次标识 → 可用作日志文件名的 slug（保留中文/字母/数字/._-）。"""
    slug = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", str(batch_id or ""))
    slug = slug.strip("._-")[:limit]
    return slug or "default"


# ═══════════════════════════════════════════════════════════
#  命令行入口
# ═══════════════════════════════════════════════════════════
def main():
    p = argparse.ArgumentParser(description="批量OCR处理系统 v4.0")
    p.add_argument("--input", "-i", default=None, help="输入文件夹或文件")
    p.add_argument("--output", "-o", default=str(default_output_dir()), help="输出目录")
    p.add_argument("--workers", "-w", type=int, default=None, help="并发文件数（默认读 config.yaml batch.max_workers）")
    p.add_argument("--ocr-workers", type=int, default=None, help="页面级OCR并发（默认读 config.yaml batch.ocr_workers；0=自动：云端逐页→2，本地/文档级→1）")
    p.add_argument("--max-inflight", type=int, default=None, help="预渲染图片上限（0=自动=ocr_workers×2；调低省内存，调高减少等待）")
    p.add_argument("--cloud-inflight", type=int, default=None,
                   help="同一云端账号同时上传任务数（默认 2；0/不传=读 config "
                        "ocr.engines.mineru.max_inflight）")
    p.add_argument("--force", action="store_true", help="忽略缓存")
    p.add_argument("--force-ocr", action="store_true", help="强制硬识别，跳过可复制文本层（即使PDF有文字也走OCR）")
    p.add_argument("--ocr-card", help="本次运行使用的 OCR 模型卡 ID（默认读取 model_cards.json 的 slots.ocr）")
    p.add_argument("--primary", help="覆盖 slots.ocr 的 OCR 卡片 ID，仅影响本进程（等价 --ocr-card，优先级更高）")
    p.add_argument("--file-engines",
                   help="按书选模型清单 JSON（路径 → 卡片 id）；不传=整批同一张卡")
    p.add_argument("--auto-lanes", nargs="?", const=4, type=int, default=None,
                   metavar="N",
                   help="自动分发并发：按书把文件分给 N 个不同引擎并行（默认 4，"
                        "0/不传=关闭）。显式清单/行级选择仍然优先")
    p.add_argument("--pause-granularity", default="book", choices=["book"],
                   help="暂停粒度：book（一本书全部块落库后才停，目前仅支持）")
    p.add_argument("--batch-id", help="批次标识（默认按输入目录名生成）；落库 files.batch_id 并隔离日志文件")
    p.add_argument("--list-batches", action="store_true",
                   help="打印各批次进度后退出（不处理文件）")
    p.add_argument("--json", action="store_true",
                   help="配合 --list-batches 以 JSON 输出，便于 GUI 画进度")
    p.add_argument("--formats", default="md", type=_parse_formats,
                   help="输出格式: md/txt/epub 任意组合，逗号分隔（默认 md）")
    p.add_argument("--stages", default="recognize,output",
                   help="环节: recognize,output")
    p.add_argument("--repair-blank", action="store_true",
                   help="一次性维护：按 0.98 复判规则把历史「识别失败且无文本」页改判为空白页后退出")
    p.add_argument("--allow-concurrent", action="store_true",
                   help="允许同一输出目录并发跑多个批次（默认拒绝：会争抢额度、互相标成中断）")
    args = p.parse_args()

    if args.list_batches:
        db_path = os.path.join(args.output, "batch_ocr.db")
        if not os.path.exists(db_path):
            p.error(f"数据库不存在: {db_path}")
        db = Database(db_path)
        try:
            rows = db.list_batches()
        finally:
            db.close()
        if args.json:
            _safe_print(_json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            if not rows:
                _safe_print("（暂无批次记录）")
            else:
                _safe_print(f"{'批次':<24}{'文件':>6}{'完成':>6}{'失败':>6}  页进度        最近更新")
                for r in rows:
                    label = r.get("batch_id") or "(未标记)"
                    _safe_print(f"{label:<24}{r.get('files', 0):>6}{r.get('done_files', 0):>6}"
                          f"{r.get('error_files', 0):>6}  "
                          f"{r.get('processed_pages', 0):>6}/{r.get('total_pages', 0):<6}  "
                          f"{r.get('updated_at') or ''}")
        return

    if not args.input:
        p.error("--input/-i 必填（查看批次进度用 --list-batches）")

    if args.repair_blank:
        # 独立维护模式：不跑 recognize/output，修完即退
        db_path = os.path.join(args.output, "batch_ocr.db")
        if not os.path.exists(db_path):
            p.error(f"数据库不存在: {db_path}")
        db = Database(db_path)
        try:
            fixed = repair_blank_error_pages(db)
            _safe_print(f"[OK] repair-blank: 复判修复 {len(fixed)} 页"
                  + (f"（file_id/page: {fixed[:20]}）" if fixed else ""))
        finally:
            db.close()
        return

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

    batch_id = args.batch_id or _derive_batch_id(args.input)

    # 同输出目录只允许一个批次：2026-11-25 同一天起了 10 个 run，3 个同时未收尾，
    # 互相把对方标成 interrupted，同一本书 40 秒内被上传两次。互斥体随进程退出自动
    # 释放（崩溃/被杀也一样），不会留下需要人工清理的锁文件。
    # ★放在建日志/扫描/建引擎之前：重复启动要在 1 秒内退出，不能把「同一个日志
    # 文件」写成两个进程交错（2026-11-26 实测两个 GUI 同时点「开始」，输的那个
    # 卡在启动阶段空转，日志两边互相覆盖）。
    if not _BATCH_LOCK_READY and not _acquire_batch_mutex(args.output):
        if not args.allow_concurrent:
            _safe_print(f"[X] 已取消：{os.path.abspath(args.output)} 已有批次在运行。")
            _safe_print("    同时跑两个批次会争抢 MinerU 额度、互相把运行记录标成「中断」，")
            _safe_print("    还会重复上传同一本书。确需并行请显式加 --allow-concurrent。")
            sys.exit(2)
        _safe_print("[!] 检测到已有批次在跑，按 --allow-concurrent 继续并行（额度/运行记录可能互相干扰）")

    log_dir = ensure_dir(os.path.join(args.output, "logs"))
    # 多批次并行：每批独立日志文件，避免两个进程往同一个 batch_ocr.log 交错写。
    # 文件名沿用 --batch-id（未显式给时按输入目录名），保证同一批重启可续看历史。
    log_file = os.path.join(log_dir, f"batch_ocr_{_safe_batch_slug(batch_id)}.log")
    setup_logging(log_level, log_file)

    if args.allow_concurrent:
        logger.warning("批次互斥已放行：输出目录 %s 仍有另一个批次在跑", args.output)

    _safe_print("\n" + "=" * 60)
    _safe_print("  批量OCR处理系统 v4.0")
    _safe_print("=" * 60)

    _safe_print(f"\n[OK] 导入: {args.input}")
    rejected: list[tuple[str, float]] = []
    try:
        files = scan_directory(args.input,
                                extensions=file_filter_ext or None,
                                min_size=file_filter_min,
                                max_size=file_filter_max,
                                rejected=rejected)
    except FileNotFoundError as e: _safe_print(f"[X] {e}"); sys.exit(1)
    if rejected:
        # 静默丢过 >1GB 的书（用户只会看到"这批怎么少了一本"）——这里必须响
        _safe_print(f"   [!] {len(rejected)} 个文件因体积超限被跳过"
              f"（上限 {file_filter_max} KB ≈ {file_filter_max / 1024:.1f} GB）：")
        for p, kb in rejected[:5]:
            _safe_print(f"       - {Path(p).name}（{kb / 1024:.1f} GB）")
        if len(rejected) > 5:
            _safe_print(f"       …另有 {len(rejected) - 5} 个；调大 batch.file_filter.max_size 可纳入")
    if not files: _safe_print("[X] 未找到支持的文件"); sys.exit(1)
    _safe_print(f"   找到 {len(files)} 个文件")

    _safe_print(f"\n[*] 初始化引擎...")
    db = Database(os.path.join(args.output, "batch_ocr.db"))
    cards = _load_model_cards()
    ocr_cfg = cfg.get("ocr", {}) or {}
    _init_jev_run(cfg, cards)
    _init_page_review(cfg, cards)
    ocr_eng_cfg = ocr_cfg.get("engines", {}) or {}
    # 文档级主引擎失败后「换下一家云端」的页数阈值（0 = 关闭短路，直接逐页）
    global _DOC_FALLBACK_MIN_PAGES
    _DOC_FALLBACK_MIN_PAGES = max(
        0, int(ocr_cfg.get("document_fallback_min_pages", 50) or 0))
    # 按书选模型：先解析/校验 manifest。未知卡片/非法 JSON 一律不处理任何文件。
    # 自动分发（--auto-lanes N）：不写清单也能按书分给 N 个不同引擎并行——
    # 并发单位是**书**，同一账号仍由 DocumentWindow 保证一次一本。
    auto_lanes = 0
    if args.auto_lanes is not None:
        try:
            auto_lanes = max(0, int(args.auto_lanes))
        except (TypeError, ValueError):
            auto_lanes = 0
    # 裸 CLI 也要读 config 的 max_lanes，但只对 auto 主卡生效：
    # default_card 下面才算得出，所以这里先记「需要按配置补」，算完再决定。
    auto_lanes_from_config = args.auto_lanes is None
    # 本次运行的账号在飞上限：所有 router（主卡 + 各 lane 卡）共用同一个值。
    # 取值优先级：--cloud-inflight（界面「同时上传」）> config mineru.max_inflight > 2
    global _CLOUD_INFLIGHT
    _cf_raw = args.cloud_inflight
    if _cf_raw is None or int(_cf_raw) <= 0:
        _cf_raw = ((ocr_eng_cfg.get("mineru") or {}).get("max_inflight", 2) or 2)
    _CLOUD_INFLIGHT = max(1, int(_cf_raw))
    manifest_map: dict[str, str] = {}
    default_explicit = False       # 本批模型是否由用户显式选定（压过 files.ocr_card）
    shared_engines: dict = {}          # 多卡 router 共享本地引擎实例
    default_card = (args.primary or args.ocr_card
                    or ((cards or {}).get("slots") or {}).get("ocr"))
    if args.file_engines:
        try:
            m_default, manifest_map, default_explicit = read_engine_manifest_ex(
                args.file_engines)
        except ValueError as exc:
            _safe_print(f"[X] {exc}", flush=True)
            sys.exit(2)
        if m_default:
            default_card = m_default
        known_ids = {c.get("id") for c in (cards or {}).get("visual_cards", [])
                     if c.get("id")}
        unknown = {v for v in manifest_map.values() if v not in known_ids}
        if default_card and default_card not in known_ids:
            unknown.add(default_card)
        if unknown:
            _safe_print(f"[X] manifest 引用了未知 OCR 卡片: "
                  f"{', '.join(sorted(unknown))}", flush=True)
            sys.exit(2)
        _safe_print(f"   按书选模型: {len(manifest_map)} 条显式选择，"
              f"默认卡片 {default_card or '(槽位)'}", flush=True)
    if auto_lanes_from_config and default_card in ("auto", "auto-ocr"):
        auto_lanes = max(0, load_chain_config().max_lanes)
    lanes_mode = bool(args.file_engines) or auto_lanes > 0
    try:
        ocr, engine_meta = _create_ocr_router(
            ocr_eng_cfg, cards, requested_card_id=(args.primary or args.ocr_card),
            circuit_breaker_cfg=ocr_cfg.get("circuit_breaker", {}) or {},
            document_fallback_wait_seconds=ocr_cfg.get("document_fallback_wait_seconds", 120.0),
            quality_gate_enabled=bool((ocr_cfg.get("quality_gate", {}) or {}).get("enabled", True)),
            shared_engines=shared_engines,
            cloud_inflight=args.cloud_inflight,
        )
    except ValueError as exc:
        logger.error("Invalid OCR model configuration: %s", exc)
        p.error(str(exc))
        # 卡片没有适配器 / 卡 id 无效时不能再往下走：继续执行会带着
        # 未赋值的 ocr 崩溃（旧代码只打日志），也会让人误以为批次正常。
        sys.exit(2)
    # 主 router 复用给同卡片的 lane，避免重复构建本地引擎
    _ROUTER_CACHE[args.primary or args.ocr_card or "__default__"] = ocr

    # 批次开始前后台预热本地常驻服务（xiaomi llama-server，冷启动 ~3~12s 藏进
    # 主引擎前几页识别时间）；可配 ocr.engines.xiaomi.preheat=false 关闭
    if (ocr_eng_cfg.get("xiaomi", {}) or {}).get("preheat", True):
        ocr.preheat_local_servers()

    rapid = ocr.rapid
    rapid_ok = rapid is not None and getattr(rapid, "available", False)
    paddle = engine_meta.get("paddle")
    paddle_ok = paddle is not None and getattr(paddle, "available", False)
    primary_ok = ocr.primary_available
    if rapid is not None and not rapid_ok and getattr(rapid, "init_error", None):
        etype, emsg = rapid.init_error
        _safe_print(f"   [X] RapidOCR 不可用（{etype}）：{emsg}", flush=True)
    else:
        _safe_print(
            f"   RapidOCR(低档兜底): "
            f"{'就绪' if rapid_ok else ('未启用' if not engine_meta['rapid_enabled'] else '不可用')}",
            flush=True,
        )
    _safe_print(
        f"   PaddleOCR(中层经典): "
        f"{'就绪' if paddle_ok else ('未启用' if not engine_meta.get('paddle_enabled', True) else '不可用')}",
        flush=True,
    )
    _safe_print(f"   主引擎 {ocr.primary_engine_id}: {'就绪' if primary_ok else '配置不可用'}", flush=True)
    config_summary = _format_ocr_config_summary(
        engine_meta, ocr, rapid_ok, paddle_ok
    )
    _safe_print(f"   模型配置: {config_summary}", flush=True)
    logger.info("OCR runtime configuration: %s", config_summary)
    _safe_print(f"   环节: {' → '.join(stages)}", flush=True)
    _safe_print("   输出格式: Markdown (.md) 默认", flush=True)

    if not ocr.has_available_engine:
        _safe_print("\n[!] 没有可用的 OCR 引擎，无法继续处理：", flush=True)
        _safe_print("    · RapidOCR 未安装/初始化失败 → 运行：pip install rapidocr-onnxruntime", flush=True)
        _safe_print(f"    · 所选主引擎 {ocr.primary_engine_id} 配置或依赖不可用", flush=True)
        sys.exit(2)

    # 仅当主引擎要求单 worker 时限制文件级并发（Rapid 不需要）。
    # lanes 模式由 lane 自己限流（文档 lane 恒 1，逐页 lane 用 workers），不全局压回 1。
    if (not lanes_mode and getattr(ocr, "requires_single_worker", False)
            and args.workers != 1):
        logger.info(
            "Primary engine requires single worker; overriding workers=%s to 1",
            args.workers,
        )
        _safe_print(
            f"   主引擎 {ocr.primary_engine_id} 需要单 worker；使用 workers=1",
            flush=True,
        )
        args.workers = 1

    ensure_dir(args.output)

    # 新批次不继承上一批残留的跳过信号：信号文件只判存在、不看新鲜度，
    # 上一个进程若死在「写信号」与「读信号」之间（强杀/崩溃/托盘退出走
    # os._exit 不清理），文件就留在原地 → **下一批第一本书被静默跳过**，
    # 用户只会看到"这批怎么少了一本"。这里在开跑前无条件清一次。
    _clear_skip_signal()
    # 暂停信号同理：上一进程残留会让本批第一本书直接卡在「暂停」。
    _clear_pause_signal()
    pause_ctl = PauseController(PAUSE_SIGNAL_FILE, status_cb=_status)

    # 预唤醒本地服务（PaddleOCR）；Rapid 无需预热
    _warmup_local_engines(ocr)

    global _CURRENT_RUN_ID
    _CURRENT_RUN_ID = uuid.uuid4().hex[:12]
    # 上一批崩在半路的书/运行先收口：文件状态机只往 done/error 推，
    # 没人把 processing 推回去 → 那些书在任务清单里永远显示「剩余」，
    # 在缓存面板里又完全看不见（后者只认 done）。陈旧 pending 同理标
    # error(中断)（否则永远「剩余」且点不了重试），processed_pages 顺手
    # 按实际 done 页数校正（坑点 33 的历史脏计数）。GUI 也是走这个
    # main.py 子进程，所以这里收口两条入口一次覆盖。
    try:
        db.reconcile_stale_processing()
    except Exception as e:
        logger.warning("收口陈旧 processing 状态失败: %s", e)
    db.start_run(_CURRENT_RUN_ID,
                 cli_args={"input": args.input, "output": args.output,
                           "formats": args.formats,
                           "workers": args.workers, "force": args.force,
                           "batch_id": batch_id,
                           "primary": args.primary or args.ocr_card},
                 stages=stages, file_count=len(files))
    # 自动分发：把书分到不同引擎，4 本同时跑（并发单位是书）。
    # 分配结果是「本次运行」的：不写 files.ocr_card，否则下次重跑会把上一轮
    # 的自动分配当成用户手选、再也无法重新均衡；用户手选走 manifest 行级覆盖。
    auto_map: dict[str, str] = {}
    auto_counts: dict[str, int] = {}
    auto_pool: list[str] = []
    auto_dynamic = False
    if auto_lanes > 0:
        # 只按 Key 筛还不够：云端引擎可能正在冷却/熔断（如 Paddle 服务端
        # 持续 500）。分给冷却中的引擎，那本书会整本掉到本地逐页，几百页
        # 白等十几分钟。这里按速度序探测 primary_available（含冷却与熔断），
        # 跳过不可用的，多探一个备胎。router 会进缓存，lane 阶段直接复用。
        # 候选顺序可由 config ocr.engines.auto_dispatch.lane_order 覆盖：
        # 某家云端故障时把它从列表删掉即可止损，不用改代码。
        # 与 _create_ocr_router 同一份解析结果：GUI 保存 lane_order 后，
        # 主引擎候选与批次 lane 池顺序必须一致。
        _lane_spec = load_chain_config()
        _lane_order = list(_lane_spec.dispatch_order)
        _probe_cap = min(auto_lanes, max(1, len(files)))
        auto_pool = []
        for _cid in ready_auto_pool(order=_lane_order, max_lanes=_probe_cap + 1,
                                    cards=cards):
            try:
                _r = _create_router_for(_cid, ocr_eng_cfg, cards, ocr_cfg=ocr_cfg,
                                        shared_engines=shared_engines)
                _ok = bool(_r.primary_available)
            except Exception as e:  # noqa: BLE001 — 单卡探测失败不该中断批次
                logger.warning("自动分发：探测引擎 %s 失败，跳过（%s）", _cid, e)
                _ok = False
            if _ok:
                auto_pool.append(_cid)
            else:
                _safe_print(f"   自动分发: 跳过暂不可用引擎 {_cid}"
                      f"（缺 Key / 冷却中 / 熔断）", flush=True)
            if len(auto_pool) >= _probe_cap:
                break
        if not auto_pool:
            _safe_print("   [!] 自动分发：没有可用引擎，本批退回单卡模式", flush=True)
            auto_lanes = 0
            lanes_mode = bool(args.file_engines)
        elif len(auto_pool) <= 1:
            # 池里只有一家时「书级分派」没有意义：开 lane 只会让 --workers
            # （界面「同时跑几本书」）失效——文档级 lane 恒 1 本书，用户把
            # 并发调到 2 也看不到变化，正是「前端调了没用」的一种。
            # 退回单卡模式：书由 --workers 并行，云端上传由账号闸门限流。
            auto_lanes = 0
            lanes_mode = bool(args.file_engines)
            _safe_print("   自动分发: 池内只有 1 家引擎，改用单卡模式"
                  "（同时跑几本由「同时跑几本书」决定，上传仍按账号限流）",
                  flush=True)
        else:
            # 4 家云实质并行：开跑前不把书分死，各 lane 跑完一本领下一本
            # （AutoBookQueue）。静态分书会让快 lane 早早干完闲着、慢 lane
            # 压着长尾——整批时间被最慢那条钉住。
            _safe_print(f"   自动分发: 统计页数（{len(files)} 本）...", flush=True)
            auto_counts = _book_page_counts(files)
            auto_dynamic = True
            _print_auto_dynamic_plan(files, auto_counts, auto_pool, cards=cards)

    # 批次维度落库 + 按书选模型解析：识别开始前先把本批文件登记好（add_file 幂等），
    # 这样 --list-batches / GUI 批次面板在跑第一页前就能看到本批总量。
    # 每本书的卡片优先级：manifest 行级 > 显式本批模型 > files.ocr_card > 批默认。
    resolved: list[tuple[str, object]] = []
    try:
        for _fp in files:
            _fr = db.add_file(_fp) or {}
            _fid = _fr.get("id")
            if _fid:
                db.set_file_batch(_fid, batch_id)
            _manifest_card = (manifest_map or {}).get(norm_file_key(_fp))
            if auto_dynamic:
                # 动态取书：不预分配。行级手选的书固定给该卡片，其余留在
                # 清单里等某条 lane 空出来（resolved 的卡为 None）。
                _card = _manifest_card
            else:
                _db_card = db.get_file_engine(_fid) if _fid else None
                _card = (resolve_card_for(_fp, manifest_map, _db_card, default_card,
                                          default_wins=default_explicit)
                         if (lanes_mode or _db_card) else None)
            # 没有适配器的卡（自建卡 / 引擎已删）：不能静默让它落到本地兜底，
            # 否则这本书实际跑的是 PaddleOCR、账却记在那张卡上。
            # 点名告警后按本批默认引擎处理（行级选择在这一本上不生效）。
            _card_obj = next((c for c in (cards or {}).get("visual_cards", [])
                              if c.get("id") == _card), None) if _card else None
            if _card and not card_has_adapter(_card, _card_obj):
                _safe_print(f"   [!] 卡片 {_card} 没有 OCR 适配器，本书改按本批引擎处理",
                      flush=True)
                logger.warning("行级选卡 %s 无适配器，本书改按默认引擎", _card)
                _card = None
            if _card and _fid:
                db.set_file_engine(_fid, _card)
            resolved.append((_fp, _card))
    except Exception as e:
        logger.warning("写入批次标识/按书选模型失败（不影响处理）: %s", e)
        resolved = [(fp, None) for fp in files]
    logger.info("批次标识: %s（日志: %s）", batch_id, log_file)
    _safe_print(f"    批次: {batch_id}  ·  本次运行 ID: {_CURRENT_RUN_ID}")

    tm = Timer().start()
    err_cfg = (cfg.get("error_handling", {}) or {})
    denoise = bool(((cfg.get("ocr", {}) or {}).get("preprocess", {}) or {}).get("denoise", True))
    # 页面级 OCR 并发：CLI --ocr-workers > config.yaml batch.ocr_workers > 自动默认
    if args.ocr_workers is not None:
        effective_ocr_workers = max(1, args.ocr_workers)
    else:
        cfg_ocr_workers = int((cfg.get("batch", {}) or {}).get("ocr_workers", 0) or 0)
        if cfg_ocr_workers > 0:
            effective_ocr_workers = cfg_ocr_workers
        else:
            # 未配置时：云端逐页引擎 2 页并发（rpm=60，实测远未跑满）；
            # 本地引擎、文档级云与编排层保持 1（后者由 requires_single_worker 再兜一道）。
            effective_ocr_workers = default_ocr_workers_for_primary(
                ocr.primary_engine_id, getattr(ocr, "primary", None))

    # 预渲染上限：CLI > config.yaml > 自动(ocr_workers × 2)
    if args.max_inflight is not None:
        effective_max_inflight = max(0, args.max_inflight)
    else:
        effective_max_inflight = int((cfg.get("batch", {}) or {}).get("max_inflight", 0) or 0)

    # 解析输出格式：_parse_formats 已校验并返回 list
    out_formats = args.formats or ["md"]

    fmt_labels = {"md": "Markdown", "txt": "TXT", "epub": "EPUB"}
    _safe_print(f"\n[>] 输出: {' + '.join(fmt_labels.get(f, f) for f in out_formats)}")
    _safe_print(f"    目录: {os.path.abspath(args.output)}/")
    _safe_print(f"    环节: {' → '.join(stages)}")
    _safe_print(f"    文件级并发: {args.workers}  ·  页面级OCR并发: {effective_ocr_workers}  ·  预渲染上限: {effective_max_inflight if effective_max_inflight > 0 else effective_ocr_workers * 2}")
    _safe_print(f"    共 {len(files)} 个文件\n")

    results = []
    output_pool = None
    _run_kwargs = dict(
        force=args.force,
        max_retries=int(err_cfg.get("page_max_retries", 2) or 2),
        report_failed_pages=bool(err_cfg.get("report_failed_pages", True)),
        force_ocr=args.force_ocr,
        ocr_workers=effective_ocr_workers,
        denoise=denoise,
        max_inflight=effective_max_inflight,
        formats=out_formats,
    )
    if lanes_mode:
        # 单进程 lane：每个卡片一条 lane；文档 lane 一次一本书，逐页 lane 可并行。
        groups = group_files_by_card(resolved,
                                     None if auto_dynamic else default_card)
        auto_queue = None
        lane_cards: list[str] = []
        if auto_dynamic:
            # 「跟随默认」的书全部进动态队列；行级手选的书固定给对应卡片
            # （即使那张卡也在池里，用户显式选择优先，不被动态改派）。
            manual: dict = {}
            queue_files: list[str] = []
            for _fp, _card in resolved:
                if _card:
                    manual.setdefault(_card, []).append(_fp)
                else:
                    queue_files.append(_fp)
            groups = manual
            auto_queue = AutoBookQueue(queue_files, auto_counts)
            # 按实际待领书数量精确建 lane，避免跑 2 本书却空建 4 条 lane
            lane_cards = list(auto_pool[:len(queue_files)]) if queue_files else []
            logger.info("自动分发动态取书: lane=%s · 待领 %d 本 · 手选 %s",
                        auto_pool, len(auto_queue),
                        {k: len(v) for k, v in manual.items()})
        elif auto_map:
            # 每条 lane 内大书先跑：整批完成时间取决于最慢 lane 的尾部，先啃大的。
            groups = {card: sorted(paths, key=lambda p: auto_counts.get(p, 1),
                                  reverse=True)
                      for card, paths in groups.items()}
            logger.info("自动分发分组: %s",
                        {k: len(v) for k, v in groups.items()})
        routers = {
            _card: _create_router_for(_card, ocr_eng_cfg, cards, ocr_cfg=ocr_cfg,
                                      shared_engines=shared_engines)
            for _card in list(groups) + lane_cards
            if _card
        }
        if "output" in stages:
            output_pool = OutputPool(_output_workers(cfg))
        try:
            if auto_queue is not None:
                results = run_auto_lanes(
                    db, routers, groups, auto_queue, lane_cards, args.output,
                    default_router=ocr, stages=stages, workers=args.workers,
                    pause=pause_ctl, output_pool=output_pool, **_run_kwargs)
            else:
                results = run_workflow_lanes(
                    db, routers, groups, args.output, default_router=ocr,
                    stages=stages, workers=args.workers, pause=pause_ctl,
                    output_pool=output_pool, **_run_kwargs)
        finally:
            if output_pool is not None:
                output_pool.shutdown(wait=True)
            _drain_output_futures(results)
    else:
        # 文档级单卡：出书走独立输出池，识别立即取下一本（不等本地出书）。
        if (getattr(ocr, "document_level", False)
                and "recognize" in stages and "output" in stages):
            output_pool = OutputPool(_output_workers(cfg))
        try:
            results = run_workflow(db, ocr, files, args.output, stages=stages,
                                   workers=args.workers, pause=pause_ctl,
                                   output_pool=output_pool, **_run_kwargs)
        finally:
            if output_pool is not None:
                output_pool.shutdown(wait=True)
            _drain_output_futures(results)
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

    _safe_print(f"\n{'=' * 60}")
    _safe_print(f"  处理完成！")
    _safe_print(f"{'=' * 60}")
    _safe_print(f"  [*] 耗时: {elapsed}")
    # 收尾数字先给本批口径：跑 1 本时不该看到全库累计（用户实测以为是本批）。
    # 全库累计退到次行，仅作参考。
    _tally = _batch_tally(results)
    _safe_print(f"  [#] 本批文件: {_tally['total']}  成功: {_tally['ok']}  "
          f"失败: {_tally['failed']}  跳过: {_tally['skipped']}")
    if _tally["pages"]:
        _safe_print(f"  [=] 本批页面: {_tally['pages'] - _tally['page_fail']}"
              f"/{_tally['pages']}")
    _safe_print(f"  [库] 全库累计: 文件 {st['total_files']} · "
          f"页面 {st['done_pages']}/{st['total_pages']}")
    _safe_print(f"  [库] 全库累计: 文件 {st['total_files']} · "
          f"页面 {st['done_pages']}/{st['total_pages']}")
    _safe_print(f"  [>] 输出目录: {os.path.abspath(args.output)}/")

    usage_report_path = _print_usage_summary(db, _CURRENT_RUN_ID, args.output, elapsed_str=elapsed)

    _safe_print(f"\n  ── 输出文件 ──")
    for r in results:
        if r.get("error"): continue
        fn = Path(r.get("file", "")).stem
        if not fn: continue
        out = r.get("output", {})
        if isinstance(out, dict) and out.get("status") == "skipped":
            _safe_print(f"    ⏭ {fn}: 已跳过（之前已完成）")
            continue
        shown = False
        for key, label in [("md", "Markdown"), ("txt", "TXT")]:
            p = out.get(key) if isinstance(out, dict) else None
            if p:
                size_str = ""
                try: size_str = f" ({Path(p).stat().st_size / 1024 / 1024:.1f} MB)" if os.path.exists(p) else ""
                except: pass
                _safe_print(f"    📄 {label}: {p}{size_str}")
                shown = True
        if not shown:
            _safe_print(f"    ❌ {fn}: 无输出文件")
    _safe_print(f"{'=' * 60}\n")

    errs = [r for r in results if r.get("error")]
    if errs:
        _safe_print("[!] 失败文件:")
        for r in errs: _safe_print(f"   - {Path(r['file']).name}: {r['error']}")
    _drain_page_reviews()
    db.close()


if __name__ == "__main__":
    main()
