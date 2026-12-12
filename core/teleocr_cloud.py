"""天翼星辰 TeleOCR-Parse（8000400022）文档级异步 OCR 适配器。

Pull 模式：POST ``{base_url}/ocr/v1/xingchenOcr/multimodal``（return_mode=1）
拿 ``requestId`` → GET ``{base_url}/lm/v1/asyncResult/query?requestId=`` 轮询。
默认 ``base_url`` 到 ``/aipaas`` 为止，两段路径在客户端拼。

★官方硬约束：1 QPS（提交与轮询共用同一把 RateLimiter、max_concurrent=1）、
图片编码后 ≤10MB。结果 ``data.words_result`` 是 **array**；``pages[].page_id``
是 **0 基**，必须按 ``orig = chunk_pages[page_id]`` 映射回原书页号——直接拿
page_id 当书页会让整本书静默错页。

错误一律以 :class:`TeleOCRError.error_type` 返回给 router 兜底，不裸抛。
"""

from __future__ import annotations

import base64
import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Tuple
from urllib.parse import urlsplit

import requests

from core.mineru_api import _build_chunk_pdf, _safe_remove
from core.mineru_cloud_adapter import _seconds_until_next_local_midnight
from core.rate_limiter import RateLimiter
from core.task_errors import classify_task_failure

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api-maas.teleai.com.cn/aipaas"
SUBMIT_PATH = "/ocr/v1/xingchenOcr/multimodal"
QUERY_PATH = "/lm/v1/asyncResult/query"
DEFAULT_CHUNK_PAGES = 100
DEFAULT_REQUEST_TIMEOUT = 120.0
DEFAULT_TASK_TIMEOUT = 1200.0
DEFAULT_POLL_INTERVAL = 1.0
DEFAULT_QPS = 1.0
SUCCESS_CODE = 10000
MAX_IMAGE_BYTES = 10 * 1024 * 1024
# PDF 必须走切块（只上传需 OCR 的页），不能当单张图片直接提交。
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".webp")

_ERROR_CODES = frozenset({10202, 10203, 10304, 10903})


class TeleOCRError(Exception):
    """带 ``error_type`` 的结构化异常；``code``/``status_code`` 供排障。"""

    def __init__(self, error_type: str, message: str, code: int | None = None,
                 status_code: int | None = None):
        super().__init__(message or error_type)
        self.error_type = error_type or "unknown"
        self.code = code
        self.status_code = status_code


def _classify(code: int | None, status: int, message: str) -> str:
    """把官方状态码 / HTTP 状态 / 服务端文本归到现有 error_type 白名单。

    10304 先判：入参错的文案里可能也有「超出限制」，不能被额度关键词抢走。
    其余文本经 ``classify_task_failure`` 单点分类（额度/鉴权/内容审核）。
    """
    if code == SUCCESS_CODE and status < 400:
        return "ok"
    if code == 10304:
        return "bad_request"
    text = str(message or "")
    if text:
        kind = classify_task_failure(text)
        if kind in ("quota_error", "auth_error", "sensitive_content"):
            return kind
    if status in (401, 403):
        return "auth_error"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "server_error"
    if code in (10202, 10203, 10903):
        return "server_error"
    return "bad_request"


def _code_of(payload: dict) -> int | None:
    try:
        return int(payload.get("code"))
    except (TypeError, ValueError):
        return None


def _json_of(resp) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _raise_payload(payload: dict, what: str, status: int) -> None:
    code = _code_of(payload)
    etype = _classify(code, status, str(payload.get("message") or ""))
    if etype == "ok":
        etype = "invalid_response"
    detail = str(payload.get("message") or "")
    raise TeleOCRError(
        etype, f"{what}失败（HTTP {status}，code={code}）：{detail[:300]}",
        code=code, status_code=status)


def normalize_base_url(base_url: str) -> str:
    """URL 归一：只补 ``/aipaas``（用户填主机根时），其余原样保留。"""
    text = str(base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    if not text:
        text = DEFAULT_BASE_URL
    if "://" not in text:
        text = "https://" + text
    try:
        path = urlsplit(text).path.rstrip("/")
    except ValueError:
        path = ""
    if path in ("", "/"):
        text = text.rstrip("/") + "/aipaas"
    return text


def _block_text(block: dict) -> str:
    """按 type 取文本：text/title/equation→text；table→html；image→caption。"""
    typ = str(block.get("type") or "").lower()
    blocks = [b for b in (block.get("blocks") or []) if isinstance(b, dict)]
    if typ == "table":
        parts: List[str] = []
        for item in blocks:
            body = item.get("table_body") or {}
            html = (body.get("html") if isinstance(body, dict) else None) or item.get("html")
            if html:
                parts.append(str(html).strip())
        return "\n".join(p for p in parts if p)
    if typ == "image":
        parts = []
        for item in blocks:
            cap = item.get("image_caption") or {}
            content = (cap.get("content") if isinstance(cap, dict) else None) or item.get("caption")
            if content:
                parts.append(str(content).strip())
        return "\n".join(p for p in parts if p)
    text = block.get("text")
    if text is None:
        text = block.get("content")
    if isinstance(text, (list, dict)):
        text = " ".join(str(x) for x in (text if isinstance(text, list) else text.values()))
    return str(text).strip() if text is not None else ""


def _block_order(block: dict) -> Tuple[int, int]:
    try:
        return (0, int(block.get("index")))
    except (TypeError, ValueError):
        return (1, 0)


def pages_from_result(result: dict, chunk_pages: List[int]) -> Tuple[Dict[int, str], Dict[int, str]]:
    """``data.words_result``（array）→ ``{原书页号: markdown}``。

    ``pages[].page_id`` 是块内 0 基，直接当书页用会整体错页；越界页显式记
    error 而不是静默丢弃。逐页无内容时才用整块 markdown 兜底到第 1 页并告警
    （整块 md 无法可靠按页拆，塞到每页会重复整本书）。
    """
    payload = result
    if (isinstance(payload, dict) and "words_result" not in payload
            and isinstance(payload.get("data"), dict)):
        payload = payload["data"]
    raw = payload.get("words_result") if isinstance(payload, dict) else None
    if isinstance(raw, dict):
        raw = [raw]  # 兼容个别网关把单元素包成 object
    pages: Dict[int, str] = {}
    errors: Dict[int, str] = {}
    first = chunk_pages[0] if chunk_pages else 1
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        for page in (item.get("pages") or []):
            if not isinstance(page, dict):
                continue
            try:
                idx = int(page.get("page_id"))
            except (TypeError, ValueError):
                errors.setdefault(first, "warning: TeleOCR 返回缺 page_id 的页，已忽略")
                continue
            if idx < 0 or idx >= len(chunk_pages):
                errors.setdefault(first, f"warning: TeleOCR 页号 {idx} 越界，已忽略")
                continue
            orig = chunk_pages[idx]
            blocks = sorted(
                (b for b in (page.get("content") or []) if isinstance(b, dict)),
                key=_block_order)
            text = "\n\n".join(p for p in (_block_text(b) for b in blocks) if p).strip()
            if text:
                pages[orig] = text
    if not pages:
        markdown = ""
        for item in raw or []:
            if isinstance(item, dict) and str(item.get("markdown") or "").strip():
                markdown = str(item["markdown"]).strip()
                break
        if markdown:
            pages[first] = markdown
            errors[first] = "warning: TeleOCR 未返回分页结果，整块 markdown 已写第 1 页"
    return pages, errors


class TeleOCRClient:
    """1 QPS 限流的 Pull 客户端：提交 + 轮询共用同一把 limiter。"""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL,
                 request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
                 task_timeout: float = DEFAULT_TASK_TIMEOUT,
                 poll_interval: float = DEFAULT_POLL_INTERVAL,
                 qps: float = DEFAULT_QPS, cancel_check=None):
        self.api_key = (api_key or "").strip()
        self.base_url = normalize_base_url(base_url)
        self.request_timeout = max(10.0, float(request_timeout or DEFAULT_REQUEST_TIMEOUT))
        self.task_timeout = max(30.0, float(task_timeout or DEFAULT_TASK_TIMEOUT))
        self.poll_interval = max(0.0, float(poll_interval or 0.0))
        self.cancel_check = cancel_check
        self.limiter = RateLimiter(qpm=max(1.0, float(qps or DEFAULT_QPS) * 60.0),
                                   max_concurrent=1)

    @property
    def submit_url(self) -> str:
        return f"{self.base_url}{SUBMIT_PATH}"

    @property
    def query_url(self) -> str:
        return f"{self.base_url}{QUERY_PATH}"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json"}

    def _check_cancel(self) -> None:
        if self.cancel_check is None:
            return
        try:
            if self.cancel_check():
                raise TeleOCRError("cancelled", "用户取消")
        except TeleOCRError:
            raise
        except Exception as exc:  # noqa: BLE001 — 探针异常记日志，不吞掉
            logger.warning("TeleOCR 取消探针异常：%s", exc)

    def _post(self, url: str, payload: dict, what: str) -> dict:
        self.limiter.acquire()
        try:
            try:
                resp = requests.post(
                    url, headers=self._headers(), json=payload,
                    timeout=self.request_timeout,
                    proxies={"http": None, "https": None})
            except requests.Timeout as exc:
                raise TeleOCRError("timeout", f"{what}请求超时：{exc}") from exc
            except requests.RequestException as exc:
                raise TeleOCRError("network_error", f"{what}请求失败：{exc}") from exc
        finally:
            self.limiter.release()
        data = _json_of(resp)
        if resp.status_code != 200 or _code_of(data) != SUCCESS_CODE:
            _raise_payload(data, what, resp.status_code)
        return data

    def _get(self, request_id: str, what: str) -> dict:
        self.limiter.acquire()
        try:
            try:
                resp = requests.get(
                    self.query_url, headers=self._headers(),
                    params={"requestId": request_id},
                    timeout=self.request_timeout,
                    proxies={"http": None, "https": None})
            except requests.Timeout as exc:
                raise TeleOCRError("timeout", f"{what}请求超时：{exc}") from exc
            except requests.RequestException as exc:
                raise TeleOCRError("network_error", f"{what}请求失败：{exc}") from exc
        finally:
            self.limiter.release()
        data = _json_of(resp)
        if resp.status_code != 200:
            _raise_payload(data, what, resp.status_code)
        code = _code_of(data)
        if code in _ERROR_CODES or (code not in (None, SUCCESS_CODE)
                                    and _classify(code, 200, str(data.get("message") or ""))
                                    in ("auth_error", "quota_error", "sensitive_content")):
            _raise_payload(data, what, 200)
        return data

    def submit(self, image_base64: str, needed_pages: List[int] | None = None,
               seqid: str | None = None) -> str:
        seq = str(seqid or uuid.uuid4().hex)[:32]
        payload: Dict[str, Any] = {
            "seqid": seq,
            "image": image_base64,
            "image_type": 1,
            "return_mode": 1,
            "html_escape": True,
        }
        if needed_pages is not None:
            payload["needed_pages"] = [int(p) for p in needed_pages]
        data = self._post(self.submit_url, payload, "提交 TeleOCR 任务")
        request_id = (data.get("requestId") or data.get("request_id")
                      or (data.get("data") or {}).get("requestId"))
        if not request_id:
            raise TeleOCRError("invalid_response", "提交成功但没有 requestId")
        return str(request_id)

    def query(self, request_id: str) -> dict:
        return self._get(request_id, "查询 TeleOCR 结果")

    @staticmethod
    def _is_done(payload: dict) -> bool:
        if _code_of(payload) != SUCCESS_CODE:
            return False
        flag = payload.get("flag")
        if flag is None:
            return True
        return flag is True or str(flag).strip().lower() in ("1", "true")

    def wait_async(self, request_id: str) -> dict:
        """Pull 轮询到完成；每次请求前检查取消探针。"""
        deadline = time.monotonic() + self.task_timeout
        while True:
            self._check_cancel()
            payload = self.query(request_id)
            if self._is_done(payload):
                return payload
            if time.monotonic() >= deadline:
                break
            time.sleep(self.poll_interval)
        raise TeleOCRError(
            "timeout", f"轮询 TeleOCR 任务 {request_id} 超时（{self.task_timeout:g}s）")


class TeleOCRParseEngine:
    """文档级云 OCR：手动选卡；不进逐页链、不进默认自动分发池。"""

    engine_id = "teleocr-parse"
    document_level = True
    per_page_supported = False
    billing = "pages"
    requires_single_worker = True

    def __init__(self, api_key: str = "", api_key_env: str = "TELEOCR_API_KEY",
                 base_url: str = DEFAULT_BASE_URL,
                 chunk_pages: int = DEFAULT_CHUNK_PAGES,
                 request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
                 task_timeout: float = DEFAULT_TASK_TIMEOUT,
                 poll_interval: float = DEFAULT_POLL_INTERVAL,
                 qps: float = DEFAULT_QPS, cancel_check=None):
        self.api_key = (api_key or os.getenv(api_key_env) or "").strip()
        self.api_key_env = api_key_env
        self.chunk_pages = max(1, int(chunk_pages or DEFAULT_CHUNK_PAGES))
        self.client = TeleOCRClient(
            api_key=self.api_key, base_url=base_url,
            request_timeout=request_timeout, task_timeout=task_timeout,
            poll_interval=poll_interval, qps=qps, cancel_check=cancel_check)
        self._usage_log: list[dict] = []
        self._usage_lock = threading.Lock()
        self._fatal_error: str | None = None
        self._cooldown_until = 0.0
        self.submission_sink = None

    @property
    def available(self) -> bool:
        return bool(self.api_key) and not self._fatal_error \
            and time.time() >= self._cooldown_until

    def _api_key_present(self) -> bool:
        return bool(self.api_key)

    def _unavailable_error_type(self) -> str:
        if self._fatal_error:
            return self._fatal_error
        if not self._api_key_present():
            return "missing_api_key"
        return "cooldown"

    def _mark_failure(self, error_type: str) -> None:
        if error_type in ("auth_error", "missing_api_key"):
            self._fatal_error = error_type
        elif error_type == "quota_error":
            # 免费 5000 页按自然日重置：当日停手，次日零点自动恢复（同 SoMark）。
            self._cooldown_until = max(
                self._cooldown_until,
                time.time() + _seconds_until_next_local_midnight())
            logger.warning("TeleOCR 今日额度已耗尽，今日不再调用，明日自动恢复")
        elif error_type in ("rate_limited", "server_error", "network_error", "timeout"):
            self._cooldown_until = time.time() + 60.0
        # cancelled / bad_request 不冷却：前者是用户操作，后者是单块问题。

    def take_usage(self) -> list[dict]:
        with self._usage_lock:
            items = list(self._usage_log)
            self._usage_log.clear()
            return items

    def _push_usage(self, meta: dict) -> None:
        with self._usage_lock:
            self._usage_log.append(meta)

    def _chunks(self, page_nums: List[int]) -> Iterable[List[int]]:
        for i in range(0, len(page_nums), self.chunk_pages):
            yield page_nums[i:i + self.chunk_pages]

    def _bounded_chunks(self, filepath: str, page_nums: List[int],
                        is_image: bool) -> Iterable[List[int]]:
        """按编码后字节上限二次细分块（design.md 承诺）。

        官方多页无页数限制，但图片编码后 ≤10MB。默认 ``chunk_pages`` 块在
        高清扫描件上很可能整块超限——若不在提交前二分，整本会全灭在
        ``bad_request`` 上。这里在生成临时 PDF 后先量字节，超限就二分到
        合规或单页；两侧各自独立（一侧预检失败不连坐另一侧）。单页仍超
        10MB 时保留原样，交给 ``_parse_one`` 报明确 ``bad_request``（单页
        无法再分，诚实报错不静默）。

        预检多一次 ``_build_chunk_pdf`` + 读文件开销，相对云端 OCR 的
        网络轮询可忽略；只做一次，不重复计费。
        """
        if is_image:
            if page_nums:
                yield [page_nums[0]]
            else:
                yield [1]
            return
        for base in self._chunks(page_nums):
            yield from self._split_oversized(filepath, base)

    def _split_oversized(self, filepath: str, pages: List[int]) -> Iterable[List[int]]:
        if len(pages) <= 1:
            yield pages
            return
        path = _build_chunk_pdf(filepath, pages)
        try:
            try:
                with open(path, "rb") as fh:
                    over = len(base64.b64encode(fh.read())) > MAX_IMAGE_BYTES
            except OSError:
                # 预检读失败不阻断：交给 _parse_one 兜底，不能因此丢页。
                over = False
        finally:
            _safe_remove(path)
        if not over:
            yield pages
        else:
            mid = len(pages) // 2
            yield from self._split_oversized(filepath, pages[:mid])
            yield from self._split_oversized(filepath, pages[mid:])

    def set_submission_sink(self, sink) -> None:
        """注入提交账本回调（发请求前落账，进程被强杀也留记录）。"""
        self.submission_sink = sink

    def recover_document_submission(self, submission_id: str, page_nums: list[int],
                                    assets_dir: str | None = None) -> Dict:
        """按 requestId 取回结果（重启恢复：不重复上传、不重复计费）。"""
        if not submission_id:
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    "error_type": "bad_request"}
        try:
            final = self.client.wait_async(submission_id)
            pages, errors = pages_from_result(final, list(page_nums))
            return {"ok": bool(pages), "pages": pages, "errors": errors,
                    "engine": self.engine_id, "submission_ids": [submission_id],
                    "submitted": True, "submission_records": []}
        except Exception as exc:  # noqa: BLE001 — 恢复是旁路，失败不打死引擎
            logger.warning("TeleOCR 恢复任务 %s 失败：%s", submission_id, exc)
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    "error": str(exc),
                    "error_type": getattr(exc, "error_type", "unknown")}

    def _parse_one(self, path: str, chunk_pages: List[int],
                   submission_ids: List[str] | None = None,
                   records: List[dict] | None = None) -> Tuple[Dict[int, str], Dict[int, str], bool]:
        """提交一块并取回。返回 (页文本, 页错误, 是否已计费)。

        ids/records 由调用方按次传入：实例属性会被并发书互相清空，导致
        「提交了却被当成没提交」→ 上层换第二家云端，双倍计费。
        """
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            raise TeleOCRError("bad_request", f"读取待上传文件失败：{exc}") from exc
        image_b64 = base64.b64encode(raw).decode("ascii")
        if len(image_b64.encode("ascii")) > MAX_IMAGE_BYTES:
            raise TeleOCRError(
                "bad_request",
                f"编码后 {len(image_b64) / 1024 / 1024:.1f}MB 超过 TeleOCR 10MB 上限；"
                "请调小 chunk_pages 或降低扫描分辨率")
        # 每次提交的是「只含本块页」的临时 PDF，故页号从 0 起。
        request_id = self.client.submit(image_b64,
                                        needed_pages=list(range(len(chunk_pages))))
        if submission_ids is not None:
            submission_ids.append(request_id)
        rec = {"submission_id": request_id, "engine": self.engine_id,
               "pages": list(chunk_pages)}
        if self.submission_sink is not None:
            try:
                self.submission_sink(rec)
            except Exception:  # noqa: BLE001 — 账本失败不阻断识别
                logger.warning("TeleOCR 提交账本写入失败（不影响识别）", exc_info=True)
        if records is not None:
            records.append(rec)
        final = self.client.wait_async(request_id)
        pages, errors = pages_from_result(final, chunk_pages)
        return pages, errors, True

    def ocr_document(self, filepath: str, page_nums: List[int],
                     assets_dir: str | None = None) -> Dict:
        submission = {"submitted": False, "submission_ids": [],
                      "submission_records": []}
        if not self.available:
            self._push_usage({
                "engine": self.engine_id, "model": "document-parse",
                "stage": "recognize", "elapsed_sec": 0.0,
                "prompt_tokens": None, "completion_tokens": None,
                "total_tokens": None, "status": "error",
                "error_type": self._unavailable_error_type(),
                "page_num": None, "extra": {"reason": "engine_unavailable", "chunks": 0}})
            return {"ok": False, "pages": {}, "errors": {},
                    "engine": self.engine_id, **submission}

        submission_ids: list[str] = []
        records: list[dict] = []
        charged_any = False
        pages: Dict[int, str] = {}
        errors: Dict[int, str] = {}
        t0 = time.time()
        is_image = filepath.lower().endswith(IMAGE_EXTS)
        chunks = list(self._bounded_chunks(filepath, list(page_nums), is_image))
        if not chunks:
            chunks = [[1]]
        for idx, chunk_pages in enumerate(chunks):
            path, is_temp = filepath, False
            if not is_image:
                path, is_temp = _build_chunk_pdf(filepath, chunk_pages), True
            try:
                got, chunk_errors, charged = self._parse_one(
                    path, chunk_pages, submission_ids, records)
                charged_any = charged_any or charged
                pages.update(got)
                errors.update(chunk_errors)
                for pn in chunk_pages:
                    if pn not in pages:
                        errors.setdefault(pn, "empty: TeleOCR 未返回该页内容")
                self._push_usage({
                    "engine": self.engine_id, "model": "document-parse",
                    "stage": "recognize", "elapsed_sec": time.time() - t0,
                    "prompt_tokens": None, "completion_tokens": None,
                    "total_tokens": None, "status": "ok" if got else "error",
                    "error_type": None if got else "empty_result",
                    "page_num": None,
                    "extra": {"batch_pages": len(chunk_pages), "chunks": 1,
                              "ok_pages": len(got),
                              "error_pages": len(chunk_pages) - len(got)}})
            except TeleOCRError as exc:
                for pn in chunk_pages:
                    errors[pn] = f"{exc.error_type}: {exc}"
                self._mark_failure(exc.error_type)
                self._push_usage({
                    "engine": self.engine_id, "model": "document-parse",
                    "stage": "recognize", "elapsed_sec": time.time() - t0,
                    "prompt_tokens": None, "completion_tokens": None,
                    "total_tokens": None, "status": "error",
                    "error_type": exc.error_type, "page_num": None,
                    "extra": {"batch_pages": len(chunk_pages), "ok_pages": 0}})
                if exc.error_type in ("auth_error", "quota_error", "cancelled"):
                    for rest in chunks[idx + 1:]:
                        for pn in rest:
                            errors.setdefault(pn, f"{exc.error_type}: {exc}")
                    break
            finally:
                if is_temp:
                    _safe_remove(path)
        submission["submission_ids"] = list(submission_ids)
        submission["submission_records"] = records
        submission["submitted"] = bool(submission_ids) or charged_any
        return {"ok": bool(pages), "pages": pages, "errors": errors,
                "engine": self.engine_id, **submission}
