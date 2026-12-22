"""PaddleOCR-VL AI Studio 文档级 OCR 引擎（手动选卡）。

接口（2026-12-01 实测）：
- ``POST https://paddleocr.aistudio-app.com/api/v2/ocr/jobs``（multipart）
  → ``data.jobId``
- ``GET  .../jobs/{jobId}`` → ``data.state`` / ``data.extractProgress`` /
  ``data.resultUrl.jsonUrl``
- 结果 JSONL 每行一个输入文件，``result.layoutParsingResults[]`` 按页返回 markdown。

服务端在高峰会随机返回 500/503/504；同块重提多数第 2~4 次成功，故按 25 页
切块并对可重试失败做指数退避。Token 只从环境变量读，绝不写进卡片/配置。
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests

from core.mineru_api import (
    ThreadLocalSinkMixin, _build_chunk_pdf, _looks_like_image, _safe_remove,
)
from core.mineru_cloud_adapter import _seconds_until_next_local_midnight
from core.task_errors import classify_task_failure

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
DEFAULT_MODEL = "PaddleOCR-VL-1.6"
DEFAULT_CHUNK_PAGES = 25
DEFAULT_TASK_TIMEOUT = 1800.0
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_MAX_RETRIES = 5
_RETRY_BACKOFF_SEC = (2, 4, 8, 16, 32)
_OPTIONAL_PAYLOAD = {
    "useDocOrientationClassify": False,
    "useDocUnwarping": False,
    "useChartRecognition": False,
}
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff")
_IMG_TAG_RE = re.compile(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\'][^>]*>', re.I)
_DIV_TAG_RE = re.compile(r'</?div\b[^>]*>', re.I)


def _normalize_image_markup(text: str) -> str:
    """Paddle 返回 HTML `<div><img>`；交付层只认标准 Markdown 图片语法。"""
    if not text:
        return ""
    text = _IMG_TAG_RE.sub(lambda m: f"![]({m.group(1)})", text)
    text = _DIV_TAG_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


class PaddleVLError(Exception):
    def __init__(self, error_type: str, message: str,
                 status_code: int | None = None, retryable: bool = False):
        super().__init__(message or error_type)
        self.error_type = error_type or "unknown"
        self.status_code = status_code
        self.retryable = bool(retryable)


def _error_type_for_status(status: int) -> str:
    if status in (401, 403):
        return "auth_error"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "server_error"
    return "bad_request"


def _json_payload(resp) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _safe_ext(ref: str, content_type: str = "") -> str:
    ext = Path(ref or "").suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        return ext
    guessed = mimetypes.guess_extension((content_type or "").split(";", 1)[0].strip())
    return guessed if guessed in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp") else ".jpg"


def _download_images(text: str, images: dict, assets_dir: str,
                     timeout: float = 60.0) -> str:
    """把 Paddle 返回的图片下载到内容寻址目录，并把正文引用改成相对路径。"""
    if not assets_dir or not images:
        return text
    out_dir = Path(assets_dir) / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    for ref, url in (images or {}).items():
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        try:
            resp = requests.get(url, timeout=timeout,
                                proxies={"http": None, "https": None})
        except requests.RequestException as exc:
            logger.warning("PaddleOCR-VL 图片下载失败 %s: %s", ref, exc)
            continue
        blob = resp.content or b""
        if resp.status_code != 200 or not _looks_like_image(blob):
            logger.warning("PaddleOCR-VL 图片无效（HTTP %s，%s）", resp.status_code, ref)
            continue
        target = out_dir / f"{hashlib.sha256(blob).hexdigest()}{_safe_ext(ref, resp.headers.get('Content-Type', ''))}"
        if not target.is_file() or target.stat().st_size != len(blob):
            tmp = target.with_suffix(target.suffix + ".part")
            tmp.write_bytes(blob)
            os.replace(tmp, target)
        new_ref = f"images/{target.name}"
        if ref in text:
            text = text.replace(ref, new_ref)
    return text


def pages_from_jsonl(jsonl_text: str, chunk_pages: List[int],
                     assets_dir: str | None = None,
                     timeout: float = 60.0) -> Dict[int, str]:
    """把结果 JSONL 按块内顺序映射回原书页号。"""
    pages: Dict[int, str] = {}
    offset = 0
    for line in (jsonl_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            logger.warning("PaddleOCR-VL 结果行不是合法 JSON，跳过")
            continue
        result = payload.get("result") if isinstance(payload, dict) else {}
        results = (result or {}).get("layoutParsingResults") or []
        for res in results:
            idx = offset
            offset += 1
            if idx >= len(chunk_pages):
                continue
            md = (res or {}).get("markdown") or {}
            text = str(md.get("text") or "").strip()
            if assets_dir and md.get("images"):
                text = _download_images(text, md.get("images") or {},
                                        assets_dir, timeout=timeout)
            text = _normalize_image_markup(text)
            if text:
                pages[chunk_pages[idx]] = text
    return pages


class PaddleVLClient:
    def __init__(self, token: str, base_url: str = DEFAULT_BASE_URL,
                 model: str = DEFAULT_MODEL, request_timeout: float = 60.0,
                 task_timeout: float = DEFAULT_TASK_TIMEOUT,
                 poll_interval: float = DEFAULT_POLL_INTERVAL,
                 max_retries: int = DEFAULT_MAX_RETRIES,
                 cancel_check=None):
        self.token = (token or "").strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or DEFAULT_MODEL
        self.request_timeout = max(5.0, float(request_timeout or 60.0))
        self.task_timeout = max(30.0, float(task_timeout or DEFAULT_TASK_TIMEOUT))
        self.poll_interval = max(1.0, float(poll_interval or DEFAULT_POLL_INTERVAL))
        self.max_retries = max(0, int(max_retries or 0))
        self.cancel_check = cancel_check

    def _headers(self) -> dict:
        return {"Authorization": f"bearer {self.token}"}

    def submit(self, path: str) -> str:
        data = {"model": self.model,
                "optionalPayload": json.dumps(_OPTIONAL_PAYLOAD)}
        name = os.path.basename(path)
        try:
            with open(path, "rb") as fh:
                resp = requests.post(
                    self.base_url, headers=self._headers(), data=data,
                    files={"file": (name, fh, "application/pdf")},
                    timeout=self.request_timeout,
                    proxies={"http": None, "https": None})
        except requests.RequestException as exc:
            raise PaddleVLError("network_error", f"提交任务失败：{exc}") from exc
        payload = _json_payload(resp)
        if resp.status_code != 200:
            etype = _error_type_for_status(resp.status_code)
            raise PaddleVLError(
                etype, f"提交任务失败 HTTP {resp.status_code}: {(resp.text or '')[:200]}",
                resp.status_code)
        job_id = ((payload.get("data") or {}).get("jobId")
                  or payload.get("jobId"))
        if not job_id:
            raise PaddleVLError("invalid_response",
                                f"提交成功但没拿到 jobId：{(resp.text or '')[:200]}")
        return str(job_id)

    def get_job(self, job_id: str) -> dict:
        try:
            resp = requests.get(f"{self.base_url}/{job_id}", headers=self._headers(),
                                timeout=self.request_timeout,
                                proxies={"http": None, "https": None})
        except requests.RequestException as exc:
            raise PaddleVLError("network_error", f"查询任务失败：{exc}") from exc
        payload = _json_payload(resp)
        if resp.status_code != 200:
            etype = _error_type_for_status(resp.status_code)
            raise PaddleVLError(
                etype, f"查询任务失败 HTTP {resp.status_code}: {(resp.text or '')[:200]}",
                resp.status_code)
        return payload

    def wait(self, job_id: str) -> dict:
        deadline = time.monotonic() + self.task_timeout
        while time.monotonic() < deadline:
            if self.cancel_check is not None:
                try:
                    if self.cancel_check():
                        raise PaddleVLError("cancelled", "用户取消")
                except PaddleVLError:
                    raise
                except Exception:  # noqa: BLE001 — 探针异常不阻断轮询
                    pass
            payload = self.get_job(job_id)
            data = payload.get("data") or {}
            state = str(data.get("state") or "").strip().lower()
            if state == "done":
                return data
            if state in ("failed", "error", "cancelled", "canceled"):
                msg = str(data.get("errorMsg") or data.get("message") or state)
                retryable = any(code in msg for code in ("500", "503", "504"))
                raise PaddleVLError(
                    classify_task_failure(msg), f"任务失败 state={state}: {msg[:300]}",
                    retryable=retryable)
            time.sleep(self.poll_interval)
        raise PaddleVLError("timeout", f"任务轮询超时（{int(self.task_timeout)}s）")

    def download_jsonl(self, url: str) -> str:
        try:
            resp = requests.get(url, timeout=self.request_timeout,
                                proxies={"http": None, "https": None})
        except requests.RequestException as exc:
            raise PaddleVLError("network_error", f"下载结果失败：{exc}") from exc
        if resp.status_code != 200:
            raise PaddleVLError("network_error",
                                f"下载结果失败 HTTP {resp.status_code}")
        return resp.text or ""


class PaddleVLEngine(ThreadLocalSinkMixin):
    """文档级 OCR：25 页切块 → 提交 → 轮询 → JSONL 按页回填。"""

    engine_id = "paddleocr-vl"

    def __init__(self, token: str = "", token_env: str = "PADDLE_AISTUDIO_TOKEN",
                 base_url: str = DEFAULT_BASE_URL, model: str = DEFAULT_MODEL,
                 chunk_pages: int = DEFAULT_CHUNK_PAGES,
                 request_timeout: float = 60.0,
                 task_timeout: float = DEFAULT_TASK_TIMEOUT,
                 poll_interval: float = DEFAULT_POLL_INTERVAL,
                 max_retries: int = DEFAULT_MAX_RETRIES,
                 cancel_check=None):
        self.token = (token or os.getenv(token_env) or "").strip()
        self.token_env = token_env
        self.model = model or DEFAULT_MODEL
        self.chunk_pages = max(1, int(chunk_pages or DEFAULT_CHUNK_PAGES))
        self.client = PaddleVLClient(
            token=self.token, base_url=base_url, model=self.model,
            request_timeout=request_timeout, task_timeout=task_timeout,
            poll_interval=poll_interval, max_retries=max_retries,
            cancel_check=cancel_check)
        self.requires_single_worker = True
        self.document_level = True
        self.per_page_supported = False
        self.billing = "pages"
        self._usage_log: list[dict] = []
        self._usage_lock = threading.Lock()
        self._fatal_error = None
        self._cooldown_until = 0.0
        # 提交账本回调（主流程注入，发请求前落库）。本类用 per-call 局部列表
        # 记 submission_ids，不依赖实例属性区分并发书。
        self.submission_sink = None

    # ---------- 状态 / 记账 ----------

    def take_usage(self):
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _push_usage(self, meta: dict):
        with self._usage_lock:
            self._usage_log.append(dict(meta))

    @property
    def available(self) -> bool:
        if not self.token:
            return False
        if self._fatal_error:
            return False
        return time.time() >= self._cooldown_until

    def _unavailable_error_type(self) -> str:
        """引擎不可用时的错误分类——别把「冷却/额度」说成「没配 Key」。

        旧口径 ``self._fatal_error or "missing_api_key"`` 会把 60s 冷却、额度
        冷却、临时不可用全报成缺 Key，上层据此标 permanent=True，用户按
        「Key 没配」排查方向完全错。cooldown 不在永久错误集合里，会按瞬时
        错误处理（等一会儿重试），这才是冷却的语义。
        """
        if self._fatal_error:
            return self._fatal_error
        if not self._api_key_present():
            return "missing_api_key"
        return "cooldown"

    def _api_key_present(self) -> bool:
        return bool(getattr(self, "token", None) or getattr(self, "api_key", None))

    def _mark_failure(self, error_type: str):
        if error_type in ("auth_error", "missing_api_key"):
            self._fatal_error = error_type
        elif error_type == "quota_error":
            # 与 TeleOCR / SoMark 同口径：额度按自然日重置，今日停手、明日零点恢复，
            # 不能只当 60s 瞬时错误反复上传撞同一额度。
            self._cooldown_until = max(
                self._cooldown_until,
                time.time() + _seconds_until_next_local_midnight())
            logger.warning("PaddleOCR-VL 今日额度已耗尽，今日不再调用，明日自动恢复")
        elif error_type in ("rate_limited", "server_error", "network_error", "timeout"):
            self._cooldown_until = time.time() + 60.0

    # ---------- 文档级 ----------

    def set_submission_sink(self, sink) -> None:
        """注入提交账本回调（主流程用：发请求前落库，进程被杀也不丢记录）。"""
        self.submission_sink = sink

    def recover_document_submission(self, submission_id: str, page_nums: list[int],
                                    assets_dir: str | None = None) -> Dict:
        """按 job id 取回结果（重启恢复：不上传、不新增计费）。

        失败不改引擎健康状态（与 MinerU 同口径：恢复是旁路补偿）。
        """
        if not submission_id:
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    "error_type": "bad_request"}
        try:
            final = self.client.wait(submission_id)
            url = ((final.get("resultUrl") or {}).get("jsonUrl")
                   or final.get("jsonUrl") or final.get("result_url"))
            if not url:
                raise PaddleVLError("invalid_response",
                                    "任务成功但没有 resultUrl.jsonUrl")
            text = self.client.download_jsonl(url)
            pages = pages_from_jsonl(
                text, list(page_nums), assets_dir=assets_dir,
                timeout=self.client.request_timeout)
            return {"ok": bool(pages), "pages": pages, "errors": {},
                    "engine": self.engine_id, "submission_ids": [submission_id],
                    "submitted": True, "submission_records": []}
        except Exception as exc:  # noqa: BLE001 — 恢复失败只回报，不熔断
            logger.warning("PaddleOCR-VL 恢复任务 %s 失败：%s", submission_id, exc)
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    "error": str(exc),
                    "error_type": getattr(exc, "error_type", "unknown")}

    def _chunks(self, page_nums: List[int]) -> Iterable[List[int]]:
        for i in range(0, len(page_nums), self.chunk_pages):
            yield page_nums[i:i + self.chunk_pages]

    def _reserve_chunk(self, chunk_pages: List[int]):
        """发请求前向账本预留本块页 → (可提交页, ledger_error, rec, 两阶段)。

        与 TeleOCR 同形：账本是提交边界，预留失败或同家未决页覆盖时绝不发请求。
        """
        rec = {"engine": self.engine_id, "pages": list(chunk_pages)}
        sink = self.submission_sink
        if sink is None:
            return list(chunk_pages), "", rec, False
        try:
            out = sink(rec)
        except Exception as exc:  # noqa: BLE001 — 账本故障转成受控错误
            logger.warning("PaddleOCR-VL 提交账本预留失败，禁止上传: %s",
                           exc, exc_info=True)
            return [], "ledger_error", rec, False
        if not isinstance(out, dict):
            return list(chunk_pages), "", rec, False
        if not out.get("ok", True):
            return [], str(out.get("error_type") or "ledger_error"), rec, False
        return [int(p) for p in (out.get("pages") or [])], "", rec, True

    def _abandon_submission(self, rec: dict) -> None:
        """整块放弃：把本次刚预留的行收口为 lost（该块不会上传）。"""
        payload = dict(rec)
        payload["abandon"] = True
        try:
            self.submission_sink(payload)  # type: ignore[misc]
        except Exception:  # noqa: BLE001 — 旁路记账
            logger.warning("PaddleOCR-VL 提交账本放弃回写失败", exc_info=True)

    def _parse_one(self, path: str, chunk_pages: List[int],
                   assets_dir: str | None,
                   submission_ids: List[str] | None = None,
                   records: List[dict] | None = None) -> Tuple[Dict[int, str], int, Dict[int, str] | None]:
        allowed, ledger_error, rec, two_phase = self._reserve_chunk(chunk_pages)
        wanted = sorted({int(p) for p in chunk_pages})
        if ledger_error or allowed != wanted:
            if allowed and not ledger_error:
                self._abandon_submission(rec)  # 只预留到部分页，本块不上传
            msg = (f"{ledger_error}: 提交账本不可用，未向云端发送"
                   if ledger_error
                   else "submission_pending: 同家未决提交已覆盖，跳过重复提交")
            return {}, 0, {int(p): msg for p in chunk_pages}
        if records is not None:
            records.append(rec)
        # 首次预留行模板：重提是新的远端任务与新计费，必须另起账本行，
        # 不能反复覆写同一个 ledger_key 的 submission_id（前次任务将无从恢复）。
        base_rec = dict(rec)
        attempts = 0
        while True:
            attempts += 1
            try:
                job_id = self.client.submit(path)
                # per-call 局部列表：旧写法用实例属性，并发书会互相清空
                if submission_ids is not None:
                    submission_ids.append(job_id)
                if attempts > 1 and two_phase and self.submission_sink is not None:
                    attempt_rec = dict(base_rec)
                    attempt_rec["ledger_key"] = (
                        f"{base_rec.get('ledger_key') or uuid.uuid4().hex}#r{attempts}")
                    attempt_rec["submission_id"] = job_id
                    if records is not None:
                        records.append(attempt_rec)
                else:
                    attempt_rec = rec
                    rec["submission_id"] = job_id
                if two_phase and self.submission_sink is not None:
                    try:
                        self.submission_sink(attempt_rec)  # 本行升级为 submitted
                    except Exception:  # noqa: BLE001 — 远端已接单，不影响识别
                        logger.warning("提交账本写入失败（不影响识别）", exc_info=True)
                final = self.client.wait(job_id)
                url = ((final.get("resultUrl") or {}).get("jsonUrl")
                       or final.get("jsonUrl") or final.get("result_url"))
                if not url:
                    raise PaddleVLError("invalid_response",
                                        "任务成功但没有 resultUrl.jsonUrl")
                text = self.client.download_jsonl(url)
                return pages_from_jsonl(
                    text, chunk_pages, assets_dir=assets_dir,
                    timeout=self.client.request_timeout), attempts, None
            except PaddleVLError as exc:
                rec["error_type"] = exc.error_type
                if (exc.retryable
                        and attempts <= self.client.max_retries):
                    delay = _RETRY_BACKOFF_SEC[
                        min(attempts - 1, len(_RETRY_BACKOFF_SEC) - 1)]
                    logger.warning(
                        "PaddleOCR-VL 块失败（%s），%ds 后重提（第 %d 次）：%s",
                        exc.error_type, delay, attempts, exc)
                    time.sleep(delay)
                    continue
                raise

    def ocr_document(self, filepath: str, page_nums: List[int],
                     assets_dir: str | None = None) -> Dict:
        submission = {"submitted": False, "submission_ids": [],
                      "submission_records": []}
        # per-call 局部状态：不再用实例属性（并发书会互相清空）
        submission_ids: list[str] = []
        records: list[dict] = []
        if not self.available:
            self._push_usage({
                "engine": self.engine_id, "model": self.model,
                "stage": "recognize", "elapsed_sec": 0.0,
                "prompt_tokens": None, "completion_tokens": None,
                "total_tokens": None, "status": "error",
                "error_type": self._unavailable_error_type(),
                "page_num": None, "extra": {"reason": "engine_unavailable", "chunks": 0}})
            return {"ok": False, "pages": {}, "errors": {},
                    "engine": self.engine_id, **submission}

        pages: Dict[int, str] = {}
        errors: Dict[int, str] = {}
        t0 = time.time()
        is_image = filepath.lower().endswith(IMAGE_EXTS)
        chunks = [([page_nums[0]] if is_image else c)
                  for c in self._chunks(list(page_nums))]
        if not chunks:
            chunks = [[1]]
        for idx, chunk_pages in enumerate(chunks):
            path, is_temp = filepath, False
            if not is_image:
                path, is_temp = _build_chunk_pdf(filepath, chunk_pages), True
            try:
                got, attempts, gate_errors = self._parse_one(
                    path, chunk_pages, assets_dir, submission_ids, records)
                if gate_errors:
                    errors.update(gate_errors)
                    continue
                for pn, text in got.items():
                    if text:
                        pages[pn] = text
                for pn in chunk_pages:
                    if pn not in pages:
                        errors.setdefault(pn, "empty: 云端未返回该页内容")
                self._push_usage({
                    "engine": self.engine_id, "model": self.model,
                    "stage": "recognize", "elapsed_sec": time.time() - t0,
                    "prompt_tokens": None, "completion_tokens": None,
                    "total_tokens": None,
                    "status": "ok" if got else "error",
                    "error_type": None if got else "empty_result",
                    "page_num": None,
                    "extra": {"batch_pages": len(chunk_pages), "chunks": 1,
                              "ok_pages": len(got),
                              "error_pages": len(chunk_pages) - len(got),
                              "attempts": attempts}})
            except PaddleVLError as exc:
                for pn in chunk_pages:
                    errors[pn] = f"{exc.error_type}: {exc}"
                self._mark_failure(exc.error_type)
                self._push_usage({
                    "engine": self.engine_id, "model": self.model,
                    "stage": "recognize", "elapsed_sec": time.time() - t0,
                    "prompt_tokens": None, "completion_tokens": None,
                    "total_tokens": None, "status": "error",
                    "error_type": exc.error_type, "page_num": None,
                    "extra": {"batch_pages": len(chunk_pages), "ok_pages": 0}})
                if exc.error_type in ("auth_error", "cancelled"):
                    for rest in chunks[idx + 1:]:
                        for pn in rest:
                            errors.setdefault(pn, f"{exc.error_type}: {exc}")
                    break
            finally:
                if is_temp:
                    _safe_remove(path)
        submission["submission_ids"] = list(submission_ids)
        submission["submission_records"] = records
        submission["submitted"] = bool(submission_ids)
        return {"ok": bool(pages), "pages": pages, "errors": errors,
                "engine": self.engine_id, **submission}
