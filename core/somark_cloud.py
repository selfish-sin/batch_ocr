"""SoMark 文档级 OCR 引擎（手动选卡）。

同步接口优先；请求超时或文件较大时改走异步提交 + 轮询。
结果页号是 **0 基**（``pages[].page_num``），必须映射回原书页号：
``orig = chunk_pages[page_num]``，否则整本书会错一页。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

import requests

from core.mineru_api import ThreadLocalSinkMixin, _build_chunk_pdf, _safe_remove
from core.mineru_cloud_adapter import _seconds_until_next_local_midnight
from core.rate_limiter import RateLimiter
from core.task_errors import classify_task_failure

logger = logging.getLogger(__name__)

# 本机实测：同一个 Key 在 somark.ai 返回 1107，在 somark.cn 返回 code 0。
# 默认按本账号可用的 .cn 域名；换账号/换域名时改 config 或卡片，不要写死 Key。
DEFAULT_BASE_URL = "https://somark.cn/api/v1"
DEFAULT_CHUNK_PAGES = 300
DEFAULT_REQUEST_TIMEOUT = 120.0
DEFAULT_TASK_TIMEOUT = 900.0
DEFAULT_POLL_INTERVAL = 4.0
DEFAULT_ASYNC_OVER_BYTES = 100 * 1024 * 1024
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff")

_ELEMENT_FORMATS = json.dumps({
    "image": "url", "formula": "latex", "table": "html", "cs": "image"})
_FEATURE_CONFIG = json.dumps({
    "enable_text_cross_page": False,
    "enable_table_cross_page": False,
    "enable_title_level_recognition": False,
    "enable_inline_image": False,
    "enable_table_image": True,
    "enable_image_understanding": True,
    "keep_header_footer": False,
})


class SoMarkError(Exception):
    def __init__(self, error_type: str, message: str, code: int | None = None,
                 status_code: int | None = None):
        super().__init__(message or error_type)
        self.error_type = error_type or "unknown"
        self.code = code
        self.status_code = status_code


def _classify(code: int | None, status: int, message: str) -> str:
    if code == 1107:
        return "auth_error"          # 官方错误码：无效的 API Key
    if code in (1108, 1123, 1131) or "今日免费额度不足" in str(message or ""):
        return "quota_error"
    if code in (1101, 1124):
        return "rate_limited"
    if code in (1102, 1144):
        return "timeout"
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


def _raise_for(resp, what: str) -> dict:
    payload = _json_payload(resp)
    try:
        code = int(payload.get("code"))
    except (TypeError, ValueError):
        code = None
    if resp.status_code == 200 and code == 0:
        return payload
    etype = _classify(code, resp.status_code, str(payload.get("message") or ""))
    detail = str(payload.get("message") or resp.text or f"HTTP {resp.status_code}")
    raise SoMarkError(etype, f"{what}失败（HTTP {resp.status_code}，code={code}）：{detail[:300]}",
                      code=code, status_code=resp.status_code)


def _block_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, (list, dict)):
        parts: list[str] = []

        def _walk(node):
            if isinstance(node, str):
                if node.strip():
                    parts.append(node.strip())
            elif isinstance(node, list):
                for item in node:
                    _walk(item)
            elif isinstance(node, dict):
                _walk(node.get("content"))
                _walk(node.get("children"))

        _walk(content)
        text = "\n".join(parts).strip()
    else:
        text = ""
    if not text:
        return ""
    typ = str(block.get("type") or "").lower()
    fmt = str(block.get("format") or "").lower()
    if typ in ("formula", "equation") and fmt == "latex" and "$" not in text:
        return f"$${text}$$"
    return text


def pages_from_result(result: dict, chunk_pages: List[int]) -> Tuple[Dict[int, str], Dict[int, str]]:
    """把 SoMark ``data.result`` 转成 ``{原书页号: markdown}``（页号 0 基）。

    同步/异步接口的外层都是 ``data``，真正结果在 ``data.result``；这里兼容
    直接传 ``result`` 与传整层 ``data`` 两种形态，避免「code 0 但 0 页」。
    """
    if isinstance(result, dict) and "outputs" not in result \
            and isinstance(result.get("result"), dict):
        result = result["result"]
    outputs = (result or {}).get("outputs") or {}
    json_out = outputs.get("json") or {}
    raw_pages = json_out.get("pages") if isinstance(json_out, dict) else []
    pages: Dict[int, str] = {}
    errors: Dict[int, str] = {}
    for page in raw_pages or []:
        if not isinstance(page, dict):
            continue
        try:
            idx = int(page.get("page_num"))
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(chunk_pages):
            orig = chunk_pages[idx]
        elif 1 <= idx <= len(chunk_pages):
            # 容错：个别兼容网关会回 1 基
            orig = chunk_pages[idx - 1]
        else:
            continue
        blocks = sorted(
            (b for b in (page.get("blocks") or []) if isinstance(b, dict)),
            key=lambda b: (str(b.get("idx", "")).zfill(8)))
        parts = [_block_text(b) for b in blocks]
        text = "\n\n".join(p for p in parts if p).strip()
        if text:
            pages[orig] = text
    if not pages and isinstance(outputs.get("markdown"), str) and outputs["markdown"].strip():
        # 没有分页 JSON 时不能假装整本都识别成功：只把整本 md 放到第 1 页并显式告警。
        first = chunk_pages[0]
        pages[first] = outputs["markdown"].strip()
        errors[first] = "warning: SoMark 未返回分页结果，整本 markdown 已写第 1 页"
    return pages, errors


class SoMarkClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL,
                 request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
                 task_timeout: float = DEFAULT_TASK_TIMEOUT,
                 poll_interval: float = DEFAULT_POLL_INTERVAL,
                 cancel_check=None):
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.request_timeout = max(10.0, float(request_timeout or DEFAULT_REQUEST_TIMEOUT))
        self.task_timeout = max(30.0, float(task_timeout or DEFAULT_TASK_TIMEOUT))
        self.poll_interval = max(1.0, float(poll_interval or DEFAULT_POLL_INTERVAL))
        self.cancel_check = cancel_check

    def _form_data(self) -> list[tuple[str, str]]:
        return [
            ("api_key", self.api_key),
            ("output_formats", "json"),
            ("output_formats", "markdown"),
            ("element_formats", _ELEMENT_FORMATS),
            ("feature_config", _FEATURE_CONFIG),
        ]

    def _post_file(self, path: str, endpoint: str) -> dict:
        name = os.path.basename(path)
        try:
            with open(path, "rb") as fh:
                resp = requests.post(
                    f"{self.base_url}{endpoint}",
                    data=self._form_data(),
                    files={"file": (name, fh, "application/pdf")},
                    timeout=self.request_timeout,
                    proxies={"http": None, "https": None})
        except requests.RequestException as exc:
            raise SoMarkError("network_error", f"请求失败：{exc}") from exc
        return _raise_for(resp, "解析")

    def parse_sync(self, path: str) -> dict:
        payload = self._post_file(path, "/parse/sync")
        return payload.get("data") or {}

    def submit_async(self, path: str) -> str:
        payload = self._post_file(path, "/parse/async")
        task_id = ((payload.get("data") or {}).get("task_id")
                   or payload.get("task_id"))
        if not task_id:
            raise SoMarkError("invalid_response", "异步提交成功但没有 task_id")
        return str(task_id)

    def wait_async(self, task_id: str) -> dict:
        deadline = time.monotonic() + self.task_timeout
        while time.monotonic() < deadline:
            if self.cancel_check is not None:
                try:
                    if self.cancel_check():
                        raise SoMarkError("cancelled", "用户取消")
                except SoMarkError:
                    raise
                except Exception:  # noqa: BLE001 — 探针异常不阻断轮询
                    pass
            try:
                resp = requests.post(
                    f"{self.base_url}/parse/async_check",
                    data={"task_id": task_id, "api_key": self.api_key},
                    timeout=self.request_timeout,
                    proxies={"http": None, "https": None})
            except requests.RequestException as exc:
                raise SoMarkError("network_error", f"查询异步任务失败：{exc}") from exc
            payload = _raise_for(resp, "查询异步任务")
            data = payload.get("data") or {}
            status = str(data.get("status") or "").strip().lower()
            if status == "success":
                return data
            if status == "failed":
                _raw = data.get("error") or data
                raise SoMarkError(classify_task_failure(_raw),
                                  f"异步任务失败：{_raw}")
            time.sleep(self.poll_interval)
        raise SoMarkError("timeout", f"异步任务轮询超时（{int(self.task_timeout)}s）")


class SoMarkEngine(ThreadLocalSinkMixin):
    """文档级 OCR：同步优先，超时/大文件走异步；300 页/块。"""

    engine_id = "somark"

    def __init__(self, api_key: str = "", api_key_env: str = "SOMARK_API_KEY",
                 base_url: str = DEFAULT_BASE_URL,
                 chunk_pages: int = DEFAULT_CHUNK_PAGES,
                 request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
                 task_timeout: float = DEFAULT_TASK_TIMEOUT,
                 poll_interval: float = DEFAULT_POLL_INTERVAL,
                 async_over_bytes: int = DEFAULT_ASYNC_OVER_BYTES,
                 qps: float = 4.0, cancel_check=None):
        self.api_key = (api_key or os.getenv(api_key_env) or "").strip()
        self.api_key_env = api_key_env
        self.chunk_pages = max(1, int(chunk_pages or DEFAULT_CHUNK_PAGES))
        self.async_over_bytes = max(0, int(async_over_bytes or 0))
        self.client = SoMarkClient(
            api_key=self.api_key, base_url=base_url,
            request_timeout=request_timeout, task_timeout=task_timeout,
            poll_interval=poll_interval, cancel_check=cancel_check)
        self.limiter = RateLimiter(qpm=max(1.0, float(qps or 4.0)) * 60,
                                   max_concurrent=1)
        self.requires_single_worker = True
        self.document_level = True
        self.per_page_supported = False
        self.billing = "pages"
        self._usage_log: list[dict] = []
        self._usage_lock = threading.Lock()
        self._fatal_error = None
        self._cooldown_until = 0.0
        # 提交账本回调（主流程注入，发请求前落库）。**实例级单槽**，不要在并发
        # 调用里依赖它区分书——本类用 per-call 局部列表记 submission_ids。
        self.submission_sink = None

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
        if not self.api_key:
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
            # SoMark 免费额度按自然日重置：额度耗尽当日不再调用（自动分发/
            # 救援链按 available=False 自然跳过），次日零点后自动恢复。
            # 复用 MinerU 的同款「到次日零点」函数，口径一致；不能用永久
            # fatal（次日会一直停摆），也不能只冷却 30 分钟（当日反复白试）。
            self._cooldown_until = max(
                self._cooldown_until,
                time.time() + _seconds_until_next_local_midnight())
            logger.warning(
                "SoMark 今日额度已耗尽，今日不再调用 SoMark，明日自动恢复")
        elif error_type in ("rate_limited", "server_error", "network_error", "timeout"):
            self._cooldown_until = time.time() + 60.0

    def _chunks(self, page_nums: List[int]) -> Iterable[List[int]]:
        for i in range(0, len(page_nums), self.chunk_pages):
            yield page_nums[i:i + self.chunk_pages]

    def set_submission_sink(self, sink) -> None:
        """注入提交账本回调（主流程用：发请求前落库，进程被杀也不丢记录）。"""
        self.submission_sink = sink

    def recover_document_submission(self, submission_id: str, page_nums: list[int],
                                    assets_dir: str | None = None) -> Dict:
        """按任务 ID 取回异步结果（重启恢复：不上传、不新增计费）。

        失败不改引擎健康状态：恢复是旁路补偿，一条早就死掉的任务不该把引擎
        打进冷却，害得本书后面的页也走不了云端（与 MinerU 同口径）。
        """
        if not submission_id:
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    "error_type": "bad_request"}
        try:
            final = self.client.wait_async(submission_id)
            result = final.get("result") or {}
            pages, errors = pages_from_result(result, list(page_nums))
            return {"ok": bool(pages), "pages": pages, "errors": errors,
                    "engine": self.engine_id, "submission_ids": [submission_id],
                    "submitted": True, "submission_records": []}
        except Exception as exc:  # noqa: BLE001 — 恢复失败只回报，不熔断
            logger.warning("SoMark 恢复任务 %s 失败：%s", submission_id, exc)
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    "error": str(exc),
                    "error_type": getattr(exc, "error_type", "unknown")}

    def _reserve_chunk(self, chunk_pages: List[int]):
        """发请求前向账本预留本块页 → (可提交页, ledger_error, rec, 两阶段)。

        与 TeleOCR 同形：账本是提交边界，预留失败或同家未决页覆盖时绝不发请求。
        返回 None 的旧式回调没有预留协议，保持原来的「只事后上报」行为。
        """
        rec = {"engine": self.engine_id, "pages": list(chunk_pages)}
        sink = self.submission_sink
        if sink is None:
            return list(chunk_pages), "", rec, False
        try:
            out = sink(rec)
        except Exception as exc:  # noqa: BLE001 — 账本故障转成受控错误
            logger.warning("SoMark 提交账本预留失败，禁止上传: %s", exc, exc_info=True)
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
            logger.warning("SoMark 提交账本放弃回写失败", exc_info=True)

    def _parse_one(self, path: str, chunk_pages: List[int],
                   submission_ids: List[str] | None = None,
                   records: List[dict] | None = None) -> Tuple[Dict[int, str], Dict[int, str], bool]:
        """解析一个块。返回 (页文本, 页错误, 是否已向云端发出计费请求)。

        submission_ids / records 由调用方以 per-call 局部变量传入——旧写法用
        实例属性，两本书并发时会被互相清空/覆盖，导致「提交了但上层以为没提交」
        从而换第二家云端（双倍计费）。
        """
        allowed, ledger_error, rec, two_phase = self._reserve_chunk(chunk_pages)
        wanted = sorted({int(p) for p in chunk_pages})
        if ledger_error or allowed != wanted:
            if allowed and not ledger_error:
                self._abandon_submission(rec)  # 只预留到部分页，本块不上传
            msg = (f"{ledger_error}: 提交账本不可用，未向云端发送"
                   if ledger_error
                   else "submission_pending: 同家未决提交已覆盖，跳过重复提交")
            return {}, {int(p): msg for p in chunk_pages}, False
        if records is not None:
            records.append(rec)
        result = None
        charged = False
        use_async = bool(self.async_over_bytes
                         and os.path.getsize(path) > self.async_over_bytes)
        if not use_async:
            try:
                result = self.client.parse_sync(path)
                # 同步解析已经消耗一次按份计费；它没有 task_id 可恢复，但结果就是
                # 终局：全部页回来算 resolved，缺页释放预留（final=True）。
                charged = True
                rec["final"] = True
            except SoMarkError as exc:
                if exc.error_type not in ("timeout", "network_error"):
                    rec["error_type"] = exc.error_type
                    raise
                use_async = True
        if use_async:
            task_id = self.client.submit_async(path)
            charged = True
            if submission_ids is not None:
                submission_ids.append(task_id)
            rec["submission_id"] = task_id
            if two_phase and self.submission_sink is not None:
                try:
                    self.submission_sink(rec)  # 同一 attempt key 升级为 submitted
                except Exception:  # noqa: BLE001 — 远端已接单，账本故障不影响识别
                    logger.warning("提交账本写入失败（不影响识别）", exc_info=True)
            final = self.client.wait_async(task_id)
            result = final.get("result") or {}
        pages, errors = pages_from_result(result or {}, chunk_pages)
        return pages, errors, charged

    def ocr_document(self, filepath: str, page_nums: List[int],
                     assets_dir: str | None = None) -> Dict:
        submission = {"submitted": False, "submission_ids": [],
                      "submission_records": []}
        # per-call 局部状态：不再用实例属性（并发书会互相清空）
        submission_ids: list[str] = []
        records: list[dict] = []
        charged_any = False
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

        pages: Dict[int, str] = {}
        errors: Dict[int, str] = {}
        t0 = time.time()
        is_image = filepath.lower().endswith(IMAGE_EXTS)
        chunks = [([page_nums[0]] if is_image else c)
                  for c in self._chunks(list(page_nums))]
        if not chunks:
            chunks = [[1]]
        self.limiter.acquire()
        try:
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
                            errors.setdefault(pn, "empty: 云端未返回该页内容")
                    self._push_usage({
                        "engine": self.engine_id, "model": "document-parse",
                        "stage": "recognize", "elapsed_sec": time.time() - t0,
                        "prompt_tokens": None, "completion_tokens": None,
                        "total_tokens": None,
                        "status": "ok" if got else "error",
                        "error_type": None if got else "empty_result",
                        "page_num": None,
                        "extra": {"batch_pages": len(chunk_pages), "chunks": 1,
                                  "ok_pages": len(got),
                                  "error_pages": len(chunk_pages) - len(got)}})
                except SoMarkError as exc:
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
        finally:
            self.limiter.release()
