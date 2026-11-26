"""PaddleOCR 云 OCR 客户端（AI Studio PP-StructureV3）。

与 MinerU 同属「文档级」：上传 PDF，云端按页返回 markdown。差异（2026-11-25 实测）：

- **单文件 ≤100 页，超出部分云端静默忽略**（不报错、也不计费）——必须自己切块，
  否则后半本书会凭空消失，而且交付层看不出来（每页都"有内容"只是缺页）。
- 计费按**页**（免费档 20,000 页/天），不是 MinerU 那套「按提交块计份」。
- 轮询能拿到 `extractProgress`（extractedPages / totalPages），可以做真进度心跳；
  MinerU 只有 pending/running，没有页级进度。
- 结果 JSONL 每行一页，正文在 `result.layoutParsingResults[0].markdown.text`，
  图片是 **URL**（`markdown.images` 里 引用路径→url），落盘时按内容 sha256 重命名，
  与 MinerU 的 `<assets>/images/<hash>` 约定保持一致。

Key 只进 .env（`PADDLEOCR_API_TOKEN`），绝不写进 model_cards.json / 代码。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.engine_lanes import DocumentWindow, WindowStopped, ask_stop
from core.mineru_api import (PENDING_WARN_SEC, POLL_NOTE_SEC, _ProgressFile,
                             _build_chunk_pdf, _chunk_ranges, _looks_like_image,
                             _safe_remove)
from core.text_utils import _OWN_IMG_REF_RE

logger = logging.getLogger(__name__)

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
DEFAULT_MODEL = "PP-StructureV3"

# PP-StructureV3 的图片是 **HTML 标签**，不是 markdown 图片语法：
# `<div style="text-align: center;"><img src="imgs/xxx.jpg" alt="Image" width="33%" /></div>`
# （2026-11-25 实测人体解剖学 p100/p267）。不转换的后果和 xf 的 LOC 标记同类：
# ① 图片落盘后引用仍是 `<img>`，而 `MD_IMG_REF_RE` 只认 `![](images/<sha>)`
#    → own_image_names 收不到它 → 导出层不会复制/内嵌 → 成品一张图都没有；
# ② 清洗层 R4 的 `_HTML_BLOCK_TAG_RE` 含 img/div，会把整条标签删掉
#    （文件白落盘、正文只剩一行图注，静默无图）。
# 故在客户端就把自有图转成 markdown 语法，复用 MinerU 那条已打通的交付链。
_HTML_IMG_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*[\"']?([^\"'\s>]*)[\"']?[^>]*>", re.I)


def _rewrite_html_images(md: str) -> str:
    """把 `<img src="images/<sha>.<ext>">` 转成 `![](images/<sha>.<ext>)`；非自有一律删。"""
    if not md or "<img" not in md.lower():
        return md

    def _swap(m: re.Match) -> str:
        src = (m.group(1) or "").strip()
        return f"![]({src})" if _OWN_IMG_REF_RE.fullmatch(src) else ""

    return _HTML_IMG_RE.sub(_swap, md)
# 官方硬限制：单文件超 100 页的部分**不会被解析**（也不报错），所以切块上限就是 100。
MAX_PAGES_PER_JOB = 100
DAILY_PAGE_CAP = 20000

# 恢复「上次已提交」的任务时单独设轮询上限：这类任务多半早已结束（取一次就有）
# 或早已死掉，用正常 task_timeout 会把启动阶段钉住太久。
RECOVERY_POLL_TIMEOUT_SEC = 300.0

# 命中这些错误后不再提交本书剩余块（避免每块都去撞同一个账号问题）。
# timeout 也停：账号疑似拥堵，继续盲传只会把整条流水线钉在长阻塞上。
_STOP_ERROR_TYPES = ("auth_error", "missing_api_key", "quota_error", "timeout")

_OPTIONAL_PAYLOAD = {
    "useDocOrientationClassify": False,
    "useDocUnwarping": False,
    "useChartRecognition": False,
}


class PaddleApiError(Exception):
    """错误类型与项目约定一致（error_type 供路由器/适配器判定冷却）。"""

    def __init__(self, message: str, error_type: str = "unknown",
                 error_code: str | None = None):
        super().__init__(message)
        self.error_type = error_type
        self.error_code = error_code


def _status_error_type(status: int) -> str:
    if status in (401, 403):
        return "auth_error"
    if status == 429:
        # 官方说明：达到当日解析上限后返回 429（不是 QPS 限流）
        return "quota_error"
    if status >= 500:
        return "server_error"
    return "bad_request"


def _failed_state_error_type(error_msg) -> str:
    """state=failed 的归类：errorMsg 里带 5xx 是服务端故障，要触发冷却。

    2026-11-26 实测：两块 100 页任务同时被服务端以
    「OCR服务请求失败，状态码 500」判失败。若归 task_failed 会落进
    「结构性错误不冷却」，后面每本书都要白传一次再失败。
    """
    msg = str(error_msg or "")
    return ("server_error"
            if re.search(r"状态码\s*5\d\d|HTTP[^\d]*5\d\d", msg)
            else "task_failed")


class PaddleOCRClient:
    """单 Key（token）的文档级客户端。

    线程安全边界：同一本书的多个块可并发提交（``max_inflight_jobs``），
    但跨书仍由适配器的 ``DocumentWindow.book()`` 串行——不要在多本书之间
    共享同一个客户端实例并发调用。
    """

    def __init__(self, token: str = "", model: str = DEFAULT_MODEL,
                 chunk_pages: int = MAX_PAGES_PER_JOB,
                 poll_interval: float = 5.0, task_timeout: float = 1800.0,
                 pending_abort_sec: float = 600.0,
                 request_timeout: Tuple[float, float] = (15, 600),
                 cancel_check=None,
                 max_inflight_jobs: int = 2,
                 window_mode: str = "barrier",
                 stop_check=None):
        self.token = (token or os.getenv("PADDLEOCR_API_TOKEN") or "").strip()
        self.model = model or DEFAULT_MODEL
        # 超过 100 页云端直接忽略，故这里强制封顶（只下压、不上抬）
        self.chunk_pages = max(1, min(int(chunk_pages or MAX_PAGES_PER_JOB),
                                      MAX_PAGES_PER_JOB))
        self.poll_interval = max(1.0, float(poll_interval))
        self.task_timeout = max(30.0, float(task_timeout))
        # 排队硬放弃：与 MinerU 同口径。云端迟迟不给第一页进度说明任务没被调度，
        # 继续等只会把整条流水线钉在同步阻塞上（<=0 关闭该止损）。
        self.pending_abort_sec = (
            float(pending_abort_sec) if pending_abort_sec else 0.0)
        self.request_timeout = request_timeout
        self._cancel_check = cancel_check
        # 同一本书的块级窗口：默认 2 块一组，组内等齐再下一组（barrier）
        self.max_inflight_jobs = max(1, int(max_inflight_jobs or 1))
        self.window_mode = (window_mode or "barrier").strip().lower()
        if self.window_mode not in ("barrier", "sliding"):
            self.window_mode = "barrier"
        # 每块提交前询问账号是否仍可用（返回 False/错误类型字符串即停止）
        self.stop_check = stop_check
        self._submission_lock = threading.Lock()
        self._submission_local = threading.local()
        self._chunk_window = DocumentWindow(
            f"paddle-chunks-{id(self)}", self.max_inflight_jobs, self.window_mode)
        # 本次 parse_pdf 实际提交了几个文件块（每块 1 次 job）——按块记账用
        self.submissions_this_call = 0
        # 本次 parse_pdf 里「建任务请求发出」的次数（含没拿到 job_id 的失败）。
        # 计费边界是请求已发出，不是拿到 job_id——响应丢包/读超时同样会在云端
        # 建出任务并扣额度，上层据此判「已提交」，宁可少换一家也不重复上传。
        self.submit_attempts_this_call = 0
        # 上层账本回调：sink(record, heartbeat=False)。发请求**之前**就会回调一次，
        # 进程被杀也能留下「远端可能有任务」的记录（不依赖调用返回）
        self.submission_sink = None
        import requests  # 延迟导入：只读代码/跑单测的环境不该被网络库绑架
        self._session = requests.Session()

    @property
    def available(self) -> bool:
        return bool(self.token)

    # ---------- 对外 ----------

    @property
    def submission_ids_this_call(self) -> List[str]:
        return getattr(self._submission_local, "ids", [])

    @submission_ids_this_call.setter
    def submission_ids_this_call(self, ids: List[str]) -> None:
        self._submission_local.ids = ids

    @property
    def submission_records_this_call(self) -> List[Dict]:
        """本次 parse_pdf 的逐次提交记录（含没拿到 job_id 的尝试，带页码）。"""
        return getattr(self._submission_local, "records", [])

    @submission_records_this_call.setter
    def submission_records_this_call(self, records: List[Dict]) -> None:
        self._submission_local.records = records

    def _notify_submission(self, record: Dict, heartbeat: bool = False) -> None:
        """把提交记录/心跳交给上层（记账失败绝不影响识别）。"""
        sink = self.submission_sink
        if not callable(sink) or not record:
            return
        try:
            sink(record, heartbeat)
        except Exception as e:  # noqa: BLE001 — 旁路记账
            logger.warning("提交账本回调失败（不影响识别）: %s", e)

    def _begin_submission(self, chunk: List[int]) -> Dict:
        """登记一次「建任务请求即将发出」，返回该次提交记录。

        必须在发请求**之前**调用：响应丢包时云端任务已建出并扣了页数，
        本地却拿不到 job_id——先落记录，重跑时才知道先去远端取而不是重传。
        """
        rec = {
            "engine": "paddle-cloud",
            "submission_id": None,
            "pages": list(chunk),
            "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "error_type": None,
        }
        with self._submission_lock:
            self.submit_attempts_this_call += 1
            records = self.submission_records_this_call
            records.append(rec)
            self.submission_records_this_call = records
        self._notify_submission(rec)
        return rec

    def parse_pdf(self, pdf_path: str, page_nums: List[int],
                  assets_dir: Optional[str] = None) -> Tuple[Dict[int, str], Dict[int, str]]:
        """按需识别指定页，返回 ({原页码: md}, {原页码: 错误})。

        同一本书内按 ``max_inflight_jobs`` 分组并发：组内块全部返回后
        才提交下一组（barrier），保证同一账号在飞块数 ≤ 窗口宽度。
        单块失败只记 errors，不中断其他块；``quota/auth/timeout`` 命中后
        不再提交剩余块，避免每块都去撞同一个账号问题。
        """
        self.submission_ids_this_call = []
        # 与 submission_ids 同点复位：必须早于任何可能抛错的分支，
        # 否则上一次调用的尝试数会漏进这一次（适配器读它判「已提交」）
        self.submit_attempts_this_call = 0
        self.submission_records_this_call = []
        if not self.available:
            raise PaddleApiError("PaddleOCR API token 未配置", "missing_api_key")
        if not page_nums:
            return {}, {}
        with self._submission_lock:
            self.submissions_this_call = 0
        pages: Dict[int, str] = {}
        errors: Dict[int, str] = {}
        chunks = list(_chunk_ranges(sorted(page_nums), self.chunk_pages))
        if not chunks:
            return pages, errors

        if len(chunks) <= 1 or self.max_inflight_jobs <= 1:
            self._parse_serial(pdf_path, chunks, assets_dir, pages, errors)
            return pages, errors

        logger.info("PaddleOCR 多块并行: %d 块 × 并发 %d（%s）",
                    len(chunks), min(self.max_inflight_jobs, len(chunks)),
                    self.window_mode)
        submission_ids = self.submission_ids_this_call
        submission_records = self.submission_records_this_call

        def run_chunk(chunk):
            self.submission_ids_this_call = submission_ids
            self.submission_records_this_call = submission_records
            return self._parse_chunk(pdf_path, chunk, assets_dir)

        results, stopped = self._chunk_window.map(
            chunks,
            run_chunk,
            stop_check=self.stop_check,
            stop_types=_STOP_ERROR_TYPES,
            label=Path(pdf_path).name,
        )
        for chunk, (got, exc) in zip(chunks, results):
            if exc is None:
                pages.update(got or {})
            elif isinstance(exc, WindowStopped):
                et = exc.error_type or "unknown"
                for pn in chunk:
                    errors[pn] = f"{et}: 账号已停止提交（{exc}）"
            elif isinstance(exc, PaddleApiError):
                for pn in chunk:
                    errors[pn] = f"{exc.error_type}: {exc}"
            else:
                logger.error("PaddleOCR 块 %s 异常: %s", chunk[:1], exc,
                             exc_info=(type(exc), exc, exc.__traceback__))
                for pn in chunk:
                    errors[pn] = f"internal_error: {exc}"
        if stopped:
            logger.warning("PaddleOCR 账号级止损（%s），本书剩余块未提交", stopped)
        return pages, errors

    def _parse_serial(self, pdf_path: str, chunks: List[List[int]],
                      assets_dir: Optional[str], pages: Dict[int, str],
                      errors: Dict[int, str]):
        """单块/窗口=1：逐块串行，每块提交前询问账号是否仍可用。"""
        for idx, chunk in enumerate(chunks):
            blocked = ask_stop(self.stop_check)
            if blocked:
                for left in chunks[idx:]:
                    for pn in left:
                        errors[pn] = f"{blocked}: 账号已停止提交"
                logger.warning("PaddleOCR 账号级止损（%s），本书剩余块未提交", blocked)
                return
            try:
                pages.update(self._parse_chunk(pdf_path, chunk, assets_dir))
            except PaddleApiError as e:
                for pn in chunk:
                    errors[pn] = f"{e.error_type}: {e}"
                if e.error_type in _STOP_ERROR_TYPES:
                    for left in chunks[idx + 1:]:
                        for pn in left:
                            errors[pn] = f"{e.error_type}: 账号已停止提交（前块 {e}）"
                    logger.warning("PaddleOCR 块 %d-%d 报 %s，剩余块未提交",
                                   chunk[0], chunk[-1], e.error_type)
                    return
            except Exception as e:  # 未知异常也要带类型：上层靠前缀判冷却
                logger.exception("PaddleOCR 块 %s 异常", chunk[:1])
                for pn in chunk:
                    errors[pn] = f"internal_error: {e}"

    # ---------- 内部 ----------

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"bearer {self.token}"}

    def _parse_chunk(self, pdf_path: str, chunk: List[int],
                     assets_dir: Optional[str]) -> Dict[int, str]:
        # 只导出需要 OCR 的页：文本层页不传，省页数额度
        tmp = _build_chunk_pdf(pdf_path, chunk)
        try:
            name = f"{Path(pdf_path).stem}_{chunk[0]}-{chunk[-1]}.pdf"
            # 先记「尝试」再发请求：响应丢包时云端任务已经建出来了，只是
            # job_id 拿不到——那种情况也绝不能当作「没提交」（2026-11-26）
            rec = self._begin_submission(chunk)
            try:
                job_id = self._submit(tmp, name, len(chunk))
            except Exception as e:
                rec["error_type"] = getattr(e, "error_type", "internal_error")
                self._notify_submission(rec)
                raise
            rec["submission_id"] = job_id
            with self._submission_lock:
                self.submissions_this_call += 1
                self.submission_ids_this_call.append(job_id)
            self._notify_submission(rec)
            results = self._poll(job_id, rec)
            return self._to_pages(results, chunk, assets_dir)
        finally:
            _safe_remove(tmp)

    def fetch_submission(self, job_id: str, page_nums: List[int],
                         assets_dir: Optional[str] = None) -> Dict[int, str]:
        """取回**已提交**任务的页面（重启恢复用：不重新上传、不新增计费）。

        page_nums 必须是当初提交时的块内页序：云端结果按行序 = 页序返回，
        页序一变整块就会错位（_to_pages 还会因页数不符直接失败）。
        """
        chunk = list(page_nums)
        if not chunk:
            return {}
        return self._to_pages(self._poll(job_id, timeout_sec=RECOVERY_POLL_TIMEOUT_SEC),
                              chunk, assets_dir)

    def _submit(self, pdf_path: str, name: str, pages: int = 0) -> str:
        import requests
        size = max(1, os.path.getsize(pdf_path))
        data = {"model": self.model,
                "optionalPayload": json.dumps(_OPTIONAL_PAYLOAD)}
        try:
            with open(pdf_path, "rb") as fh:
                body = _ProgressFile(fh, size, name, tag="PaddleOCR 上传中")
                resp = self._session.post(
                    JOB_URL, headers=self._headers(), data=data,
                    files={"file": (name, body, "application/pdf")},
                    timeout=self.request_timeout,
                    proxies={"http": None, "https": None})
        except Exception as e:
            raise PaddleApiError(f"上传失败（{size / 1048576:.0f}MB）: {e}",
                                 "network_error")
        if resp.status_code >= 300:
            raise PaddleApiError(
                f"提交失败 HTTP {resp.status_code}: {resp.text[:200]}",
                _status_error_type(resp.status_code))
        try:
            payload = resp.json()
        except Exception:
            raise PaddleApiError("提交响应不是 JSON", "invalid_response")
        job_id = ((payload.get("data") or {}).get("jobId") or "").strip()
        if not job_id:
            raise PaddleApiError(f"响应缺少 jobId: {str(payload)[:200]}",
                                 "invalid_response")
        logger.info("PaddleOCR 任务已提交 %s（%d 页，%.1fMB）",
                    job_id, pages or 0, size / 1048576)
        return job_id

    def _poll(self, job_id: str, rec: Dict | None = None,
              timeout_sec: Optional[float] = None) -> List[Dict]:
        limit = float(timeout_sec or self.task_timeout)
        t0 = time.time()
        last_note = t0
        last_state = ""
        last_prog = ""
        calls = 0
        pending_since = None
        pending_warned = False
        while time.time() - t0 < limit:
            if self._cancel_check is not None:
                try:
                    if self._cancel_check():
                        raise PaddleApiError("用户请求跳过/停止，已中断云端解析",
                                             "cancelled")
                except PaddleApiError:
                    raise
                except Exception:
                    pass
            try:
                resp = self._session.get(f"{JOB_URL}/{job_id}",
                                         headers=self._headers(),
                                         timeout=self.request_timeout,
                                         proxies={"http": None, "https": None})
            except Exception as e:
                raise PaddleApiError(f"轮询失败: {e}", "network_error")
            if resp.status_code == 429:
                raise PaddleApiError("PaddleOCR 当日页数额度已用尽（HTTP 429）",
                                     "quota_error")
            if resp.status_code >= 500:
                time.sleep(self.poll_interval * 2)
                continue
            if resp.status_code >= 300:
                raise PaddleApiError(
                    f"轮询失败 HTTP {resp.status_code}: {resp.text[:200]}",
                    _status_error_type(resp.status_code))
            try:
                data = resp.json().get("data") or {}
            except Exception:
                data = {}
            state = (data.get("state") or "").lower()
            if state:
                last_state = state
            prog = data.get("extractProgress") or {}
            done, total = prog.get("extractedPages"), prog.get("totalPages")
            calls += 1
            now = time.time()
            # 页级进度心跳：这是它比 MinerU 强的地方，别只写 state
            if now - last_note >= POLL_NOTE_SEC:
                last_note = now
                logger.info("PaddleOCR 解析中 %s: state=%s %s/%s 页，已等 %.1f 分钟",
                            job_id, state or "unknown",
                            done if done is not None else "?",
                            total if total is not None else "?",
                            (now - t0) / 60.0)
                # 同频心跳到提交账本：证明本地还在盯这个任务，别的进程不抢租约
                self._notify_submission(rec, heartbeat=True)
            if state == "done":
                url = ((data.get("resultUrl") or {}).get("jsonUrl") or "").strip()
                if not url:
                    raise PaddleApiError("任务完成但缺少 jsonUrl", "invalid_response")
                return self._download_jsonl(url)
            if state == "failed":
                err_msg = str(data.get("errorMsg") or "unknown")
                raise PaddleApiError(f"PaddleOCR 任务失败: {err_msg}",
                                     _failed_state_error_type(err_msg))
            # 排队判定：没有进度（extractedPages 缺失/为 0）且状态非 running/done。
            # 一旦吐出第一页进度就退出排队计时——那说明确实在被调度，慢是另一回事。
            queued = (done in (None, 0)) and state not in ("done", "failed", "running")
            if queued:
                if pending_since is None:
                    pending_since = now
                if (not pending_warned
                        and now - pending_since >= PENDING_WARN_SEC):
                    pending_warned = True
                    logger.warning(
                        "PaddleOCR 连续排队 %.0f 分钟未出第一页（job %s，state=%s）："
                        "疑似任务未被调度", (now - pending_since) / 60.0,
                        job_id, state or "unknown")
                if (self.pending_abort_sec > 0
                        and now - pending_since >= self.pending_abort_sec):
                    raise PaddleApiError(
                        f"连续排队 {int(now - pending_since)}s 未出第一页"
                        f"（上限 {int(self.pending_abort_sec)}s，job {job_id}）："
                        "放弃本次云端解析交下一次兜底", "timeout")
            else:
                pending_since = None
                pending_warned = False
            prog_key = f"{done}/{total}"
            if prog_key != last_prog:
                last_prog = prog_key
                logger.debug("PaddleOCR 进度 %s: %s", job_id, prog_key)
            time.sleep(self.poll_interval)
        raise PaddleApiError(
            f"PaddleOCR 轮询超时（{int(limit)}s，job {job_id}，"
            f"最后 state={last_state or 'unknown'}，已轮询 {calls} 次）", "timeout")

    def _download_jsonl(self, url: str) -> List[Dict]:
        try:
            resp = self._session.get(url, timeout=(10, 300),
                                     proxies={"http": None, "https": None})
        except Exception as e:
            raise PaddleApiError(f"结果下载失败: {e}", "network_error")
        if resp.status_code >= 300:
            raise PaddleApiError(f"结果下载失败 HTTP {resp.status_code}",
                                 "invalid_response")
        results: List[Dict] = []
        for line in resp.text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                results.append(json.loads(line).get("result") or {})
            except Exception as e:
                raise PaddleApiError(f"结果 JSONL 解析失败: {e}", "invalid_response")
        return results

    def _to_pages(self, results: List[Dict], chunk: List[int],
                  assets_dir: Optional[str]) -> Dict[int, str]:
        # 页号靠「行序 = 上传页序」对齐：数量不符就整块失败，
        # 绝不按错位的位置关系交付（比照 MinerU 的 content_list_v2 页数校验）。
        if len(results) != len(chunk):
            raise PaddleApiError(
                f"返回 {len(results)} 页，与上传 {len(chunk)} 页不符，页码无法确定",
                "invalid_response")
        return {pn: self._page_markdown(res, assets_dir)
                for pn, res in zip(chunk, results)}

    def _page_markdown(self, res: Dict, assets_dir: Optional[str]) -> str:
        items = res.get("layoutParsingResults") or []
        if not items:
            return ""
        first = items[0] or {}
        md_block = first.get("markdown") or {}
        md = md_block.get("text") or ""
        images = md_block.get("images") or {}
        if not images:
            return _rewrite_html_images(md)
        if not assets_dir:
            # 不落盘就别留外链：EPUB 里指向 http 的图片是坏引用
            for ref in images:
                md = md.replace(f"![]({ref})", "").replace(ref, "")
            return _rewrite_html_images(md)
        out_dir = Path(assets_dir) / "images"
        out_dir.mkdir(parents=True, exist_ok=True)
        kept = 0
        for ref, img_url in images.items():
            if not img_url:
                continue
            try:
                blob = self._session.get(img_url, timeout=(10, 60),
                                         proxies={"http": None, "https": None}).content
            except Exception as e:
                logger.warning("PaddleOCR 图片下载失败 %s: %s", ref, e)
                continue
            if not _looks_like_image(blob):
                logger.warning("PaddleOCR 图片 %s 内容不是图片，已丢弃", ref)
                continue
            ext = ".png" if blob.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg"
            name = hashlib.sha256(blob).hexdigest()[:32] + ext
            target = out_dir / name
            if not target.is_file() or target.stat().st_size != len(blob):
                tmp = target.with_suffix(target.suffix + ".part")
                tmp.write_bytes(blob)
                os.replace(tmp, target)
            md = md.replace(ref, f"images/{name}")
            kept += 1
        if kept:
            logger.info("PaddleOCR 图片落盘 %d 张 → %s", kept, assets_dir)
        return _rewrite_html_images(md)
