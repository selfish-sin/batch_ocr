"""云知声（讯飞）MaaS 异步文档解析 OCR 引擎（文档级）。

链路（2026-11-29 真机实测，`_jobs/u2_ocr_probe/`）：

1. ``POST /v1/files/upload``（multipart，``purpose=ocr_async_input``）→ ``file.file_id``
2. ``POST /v1/files/parser/tasks`` ``{file_id, model}`` → ``task_id``
3. ``GET  /v1/files/parser/tasks/{task_id}`` 轮询 → ``status=Success`` +
   ``md_file_url`` / ``json_file_url``（对象存储签名链接，有效期 9h）
4. 取 ``json_file_url``：**块列表**，每块带 ``page_number``，块内 ``content`` 是
   段落/表格条目 → 按页聚合成 markdown

★模型 id 按官方文档用 ``u2-ocr``（订阅权益名 ``U2-OCR`` 的 API id）。
2026-12-09 实测：写 ``u2-ocr`` 建任务返回 ``100002 data not found``（模型
已开、只是探针 file_id 无效），``u2`` 仍是 ``100105 no model permission``。
旧的"统一归一到 u2-flash"结论已失效——u2-flash 是通用快模型，有 5 小时
使用上限（100110），不是文档解析的推荐模型；显式写它仍保留兼容。
★JSON 的 ``page_number`` 是**本次上传文件内**的页码（1 基），所以按页取子集
上传时要自己映射回原书页号（见 ``ocr_document``）。
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import threading
import time
from typing import Dict, FrozenSet, Iterable, List, Optional, Tuple

import requests

from core.mineru_api import ThreadLocalSinkMixin, _build_chunk_pdf, _safe_remove
from core.rate_limiter import RateLimiter
from core.task_errors import classify_task_failure

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://maas-api.unisound.com"
DEFAULT_MODEL = "u2-ocr"        # 官方文档异步解析 model id；2026-12-09 实测权限已开
UPLOAD_PATH = "/v1/files/upload"


def normalize_base_url(base_url: str) -> str:
    """把卡片里的 OpenAI 风格 `/v1` 收敛成适配器根地址。

    适配器自己拼 `/v1/files/...`；卡片若填 `https://maas-api.unisound.com/v1`
    会变成 `/v1/v1/...`（100301 path error），这里统一去掉尾段 `/v1`。
    """
    text = str(base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    if text.endswith("/v1"):
        text = text[:-3]
    return text or DEFAULT_BASE_URL


def normalize_model(model: str) -> str:
    """把订阅权益名/旧别名收敛成官方文档的异步解析 model id。

    2026-12-09 实测：卡片写 ``U2-OCR``，用 ``u2-ocr`` 建任务返回
    ``100002 data not found``（模型已开通、只是探针 file_id 无效），
    ``u2`` 仍是 ``100105 no model permission``。旧的"统一归一到
    u2-flash"结论已失效：u2-flash 有 5 小时上限（100110）。
    显式指定的其他 model（u2-flash / u2-med 等）原样保留。
    """
    text = str(model or DEFAULT_MODEL).strip()
    if not text:
        return DEFAULT_MODEL
    if text.lower() in {"u2-ocr", "u2_ocr", "u2", "u2ocr"}:
        return DEFAULT_MODEL
    return text

TASK_PATH = "/v1/files/parser/tasks"


def endpoint_urls(base_url: str) -> Tuple[str, str]:
    """``(上传, 建任务)`` 的绝对 URL。

    GUI「测试」探针必须走这个函数，不能自己拼 ``root + '/files/upload'``：
    适配器自己带 ``/v1``，探针少一段会得到 100301 path error，把一张正确的
    卡误判成「地址填错」。
    """
    root = normalize_base_url(base_url)
    return root + UPLOAD_PATH, root + TASK_PATH

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff")

# base_resp.status_code → 项目统一 error_type。
# 100105 = 账号没开通该模型：属永久错误，重试只会白等。
# 100110 = 5 小时使用上限（有明确重置时间）：限时配额，不是鉴权失败，
#          归 quota_error 走 1800s 冷却；否则 HTTP 403 会被当成 auth_error 永久判死。
_CODE_TO_TYPE = {
    100101: "auth_error",        # 未带 Key / Key 无效
    100104: "quota_error",       # 账户欠费/额度用尽（充值后可用，不是 Key 错）
    100105: "model_permission",  # 模型未开通（不是网络问题）
    100110: "quota_error",       # 5 小时使用上限，到点重置
    100301: "bad_request",       # 路径错误
    100501: "bad_request",       # 文件不合法
}

_SUCCESS_STATES = {"success", "succeeded", "completed", "done", "finished"}
_FAILED_STATES = {"failed", "error", "cancelled", "canceled"}


class UnisoundApiError(Exception):
    """带 error_type 的接口错误（与其它引擎一致，router 据此决定降级/冷却）。"""

    def __init__(self, error_type: str, message: str, status_code: int | None = None):
        super().__init__(message or error_type)
        self.error_type = error_type or "unknown"
        self.status_code = status_code


def _json_or_text(resp) -> Tuple[dict, str]:
    text = resp.text or ""
    try:
        return (resp.json() if text.strip() else {}), text
    except ValueError:
        return {}, text


def _base_resp(payload) -> Tuple[Optional[int], str]:
    if not isinstance(payload, dict):
        return None, ""
    base = payload.get("base_resp") or payload.get("baseResp") or {}
    if not isinstance(base, dict):
        return None, ""
    code = base.get("status_code")
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    return code, str(base.get("status_msg") or "")


def _classify(code: Optional[int], http_status: int, message: str) -> str:
    if code in _CODE_TO_TYPE:
        return _CODE_TO_TYPE[code]
    if http_status in (401, 403):
        return "auth_error"
    if http_status == 429:
        return "rate_limited"
    if http_status >= 500:
        return "server_error"
    low = (message or "").lower()
    if "permission" in low:
        return "model_permission"
    if "not found" in low and "model" in low:
        return "model_permission"
    return "bad_request"


def _raise_for(resp, payload: dict, text: str, what: str) -> None:
    code, msg = _base_resp(payload)
    if resp.status_code == 200 and (code in (None, 0)):
        return
    etype = _classify(code, resp.status_code, msg or text[:200])
    detail = msg or text.strip()[:300] or f"HTTP {resp.status_code}"
    raise UnisoundApiError(
        etype, f"{what}失败（HTTP {resp.status_code}，code={code}）：{detail}",
        resp.status_code)


class UnisoundAsyncClient:
    """异步解析三步走（上传 → 建任务 → 轮询 → 取 JSON）。"""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL,
                 model: str = DEFAULT_MODEL, request_timeout: float = 60.0,
                 task_timeout: float = 600.0, poll_interval: float = 3.0,
                 cancel_check=None):
        self.api_key = (api_key or "").strip()
        self.base_url = normalize_base_url(base_url)
        self.model = normalize_model(model)
        self.request_timeout = max(5.0, float(request_timeout or 60.0))
        self.task_timeout = max(30.0, float(task_timeout or 600.0))
        self.poll_interval = max(1.0, float(poll_interval or 3.0))
        self.cancel_check = cancel_check
        self.session = requests.Session()
        self.session.trust_env = False      # 不吃系统代理（与 GUI 测试按钮一致）

    # ---------- HTTP ----------

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def upload_file(self, path: str) -> str:
        name = os.path.basename(path)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        try:
            with open(path, "rb") as fh:
                resp = self.session.post(
                    self.base_url + UPLOAD_PATH,
                    headers=self._headers(),
                    data={"purpose": "ocr_async_input"},
                    files={"file": (name, fh, mime)},
                    timeout=self.request_timeout,
                )
        except requests.RequestException as exc:
            raise UnisoundApiError("network_error", f"上传请求失败：{exc}") from exc
        payload, text = _json_or_text(resp)
        _raise_for(resp, payload, text, "上传")
        fid = ((payload.get("file") or {}) or {}).get("file_id")
        if not fid:
            raise UnisoundApiError("invalid_response", f"上传成功但没拿到 file_id：{text[:200]}")
        return str(fid)

    def create_task(self, file_id: str) -> str:
        body = {"file_id": str(file_id), "model": self.model}
        try:
            resp = self.session.post(
                self.base_url + TASK_PATH, headers={**self._headers(),
                                                    "Content-Type": "application/json"},
                data=json.dumps(body).encode("utf-8"), timeout=self.request_timeout)
        except requests.RequestException as exc:
            raise UnisoundApiError("network_error", f"建任务请求失败：{exc}") from exc
        payload, text = _json_or_text(resp)
        _raise_for(resp, payload, text, "建任务")
        tid = payload.get("task_id") or payload.get("id") \
            or (payload.get("task") or {}).get("task_id")
        if not tid:
            raise UnisoundApiError("invalid_response", f"建任务成功但没拿到 task_id：{text[:200]}")
        return str(tid)

    def get_task(self, task_id: str) -> dict:
        try:
            resp = self.session.get(f"{self.base_url}{TASK_PATH}/{task_id}",
                                    headers=self._headers(), timeout=self.request_timeout)
        except requests.RequestException as exc:
            raise UnisoundApiError("network_error", f"查询任务失败：{exc}") from exc
        payload, text = _json_or_text(resp)
        _raise_for(resp, payload, text, "查询任务")
        return payload if isinstance(payload, dict) else {}

    def wait(self, task_id: str) -> dict:
        deadline = time.time() + self.task_timeout
        last: dict = {}
        while time.time() < deadline:
            if self.cancel_check is not None:
                try:
                    if self.cancel_check():
                        raise UnisoundApiError("cancelled", "用户取消")
                except UnisoundApiError:
                    raise
                except Exception:  # noqa: BLE001 — 探针异常不阻断轮询
                    pass
            last = self.get_task(task_id)
            status = str(last.get("status")
                         or (last.get("task") or {}).get("status") or "").strip().lower()
            if status in _SUCCESS_STATES:
                return last
            if status in _FAILED_STATES:
                _raw = json.dumps(last, ensure_ascii=False)[:300]
                raise UnisoundApiError(classify_task_failure(last),
                                       f"任务失败 status={status}：{_raw}")
            time.sleep(self.poll_interval)
        raise UnisoundApiError("timeout",
                               f"轮询超时（{int(self.task_timeout)}s，task={task_id}）")

    def fetch_json(self, url: str):
        try:
            resp = self.session.get(url, timeout=self.request_timeout)
        except requests.RequestException as exc:
            raise UnisoundApiError("network_error", f"下载结果失败：{exc}") from exc
        if resp.status_code != 200:
            raise UnisoundApiError("network_error",
                                   f"下载结果失败 HTTP {resp.status_code}")
        try:
            return json.loads(resp.text or "[]")
        except ValueError as exc:
            raise UnisoundApiError("invalid_response", "结果 JSON 无法解析") from exc


def pages_from_json(payload) -> Dict[int, str]:
    """把解析结果按页聚合成 markdown。

    真实 JSON（2026-12-03 抓包）是**版面元素树**，不是「每页一个块」：
    顶层只有少量章节块（如 100 页仅 7 个），绝大多数正文页的
    ``page_number`` 挂在 ``content[i]`` 等**内层节点**上（86 个页号藏在这里）。
    只遍历顶层会把整页正文静默丢掉——实测 526 页只捞回 82 页。

    因此这里递归遍历所有节点：每个带合法 ``page_number`` 的节点把它的文本
    归到该页；没带页码的节点继承祖先最近一次的页码。表格块的 ``content``
    可能是 HTML（``<table>``），交给清洗层处理即可，这里只做拼接。
    """
    pages: Dict[int, List[str]] = {}

    def _page_of(node) -> int:
        try:
            return int(node.get("page_number") or 0)
        except (TypeError, ValueError):
            return 0

    def _walk(node, inherited_pn: int, seen_in_branch: FrozenSet[str]) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item, inherited_pn, seen_in_branch)
            return
        if not isinstance(node, dict):
            return
        pn = _page_of(node) or inherited_pn
        node_id = str(node.get("id") or "").strip()
        branch = seen_in_branch
        raw_content = node.get("content")
        has_text = isinstance(raw_content, str) and bool(raw_content.strip())
        if has_text and pn > 0:
            text = raw_content.strip()
            if not node_id or node_id not in branch:
                pages.setdefault(pn, []).append(text)
                if node_id:
                    branch = branch | {node_id}
        # sentenceList 是同一段落的句子切分；已有整段 content 时不能再把分句当新段落
        # 追加，否则「整段 + 逐句副本」都进页文本（分句各不相同，fromkeys 去不掉）。
        keys = ("content", "children") if has_text else (
            "content", "children", "sentenceList")
        for key in keys:
            child = node.get(key)
            if child is not None:
                _walk(child, pn, branch)

    blocks = payload if isinstance(payload, list) else (
        (payload or {}).get("pages") or (payload or {}).get("blocks") or [])
    for block in blocks:
        _walk(block, 0, frozenset())
    return {pn: "\n\n".join(dict.fromkeys(parts)).strip()
            for pn, parts in pages.items()}


class UnisoundAsyncEngine(ThreadLocalSinkMixin):
    """文档级 OCR：整份（或按页子集）上传，返回按页 markdown。"""

    engine_id = "unisound"

    def __init__(self, api_key: str = "", api_key_env: str = "U2OCR_API_KEY",
                 base_url: str = DEFAULT_BASE_URL, model: str = DEFAULT_MODEL,
                 chunk_pages: int = 100, rpm: float = 20.0,
                 request_timeout: float = 60.0, task_timeout: float = 600.0,
                 poll_interval: float = 3.0, cancel_check=None):
        self.api_key = (api_key or os.getenv(api_key_env) or "").strip()
        self.api_key_env = api_key_env
        self.model = normalize_model(model)
        self.chunk_pages = max(1, int(chunk_pages or 100))
        self.client = UnisoundAsyncClient(
            api_key=self.api_key, base_url=base_url, model=self.model,
            request_timeout=request_timeout, task_timeout=task_timeout,
            poll_interval=poll_interval, cancel_check=cancel_check)
        self.limiter = RateLimiter(qpm=rpm, max_concurrent=1)
        self.requires_single_worker = True
        self.document_level = True
        self.per_page_supported = False
        self.billing = "pages"
        self._usage_log: list[dict] = []
        self._usage_lock = threading.Lock()
        self._fatal_error = None
        self._cooldown_until = 0.0
        self.submission_sink = None
        # 注意：不保留 submission_ids_this_call 实例属性——并发书会互相清空。

    # ---------- 记账 / 状态 ----------

    def take_usage(self):
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _push_usage(self, meta: dict):
        with self._usage_lock:
            self._usage_log.append(meta)

    @property
    def available(self) -> bool:
        if not self.api_key:
            return False
        if self._fatal_error:
            return False
        return time.time() >= self._cooldown_until

    def _error_result(self, error_type: str, error_code: str, error: str) -> Dict:
        return {"text": "", "confidence": 0, "words": [], "error": error,
                "error_type": error_type, "error_code": error_code, "engine": "unisound"}

    def ocr_image(self, image) -> Dict:
        return self._error_result("internal_error", "unisound_document_level_only",
                                  "Unisound 解析是文档级接口，不走逐页 OCR")

    def set_submission_sink(self, sink) -> None:
        self.submission_sink = sink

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
        # 只对「永久/账号级」错误做长期冷却；模型未开通、Key 无效重试没意义
        if error_type in ("model_permission", "auth_error", "missing_api_key"):
            self._fatal_error = error_type
        elif error_type == "quota_error":
            # 欠费/额度用尽：充值后才可能恢复，冷却久一点避免整批空跑
            self._cooldown_until = time.time() + 1800.0
        elif error_type in ("rate_limited", "server_error", "timeout"):
            self._cooldown_until = time.time() + 60.0

    # ---------- 文档级 ----------

    def _chunk_pages(self, page_nums: List[int]) -> Iterable[List[int]]:
        """按 ``chunk_pages`` 切页；真正导出子集 PDF 留到用的时候（失败不留垃圾文件）。"""
        for i in range(0, len(page_nums), self.chunk_pages):
            yield page_nums[i:i + self.chunk_pages]

    @staticmethod
    def _map_pages(chunk_pages: List[int], chunk_texts: Dict[int, str]) -> Dict[int, str]:
        """云端局部页号 → 原书页号（页号从 1 开始；>块大小视为已是原书页号）。"""
        out: Dict[int, str] = {}
        for local_pn, text in chunk_texts.items():
            orig = local_pn if local_pn > len(chunk_pages) else chunk_pages[local_pn - 1]
            if text:
                out[orig] = text
        return out

    def recover_document_submission(self, submission_id: str, page_nums: list[int],
                                    assets_dir: str | None = None) -> Dict:
        """按 task id 取回结果（重启恢复：不上传、不新增计费）。

        失败不改引擎健康状态（与 MinerU 同口径：恢复是旁路补偿）。此前本引擎
        只有 sink 没有 recover，续跑时账本里的 submitted 会被直接标 lost →
        原链路重传，白花一份额度。
        """
        if not submission_id:
            return {"ok": False, "pages": {}, "errors": {}, "engine": "unisound",
                    "error_type": "bad_request"}
        try:
            final = self.client.wait(submission_id)
            url = (final.get("json_file_url")
                   or (final.get("task") or {}).get("json_file_url"))
            if not url:
                raise UnisoundApiError("invalid_response",
                                       "任务成功但没有 json_file_url")
            payload = self.client.fetch_json(url)
            pages = self._map_pages(list(page_nums), pages_from_json(payload))
            return {"ok": bool(pages), "pages": pages, "errors": {},
                    "engine": "unisound", "submission_ids": [submission_id],
                    "submitted": True, "submission_records": []}
        except Exception as exc:  # noqa: BLE001 — 恢复失败只回报，不熔断
            logger.warning("Unisound 恢复任务 %s 失败：%s", submission_id, exc)
            return {"ok": False, "pages": {}, "errors": {}, "engine": "unisound",
                    "error": str(exc),
                    "error_type": getattr(exc, "error_type", "unknown")}

    def _reserve_chunk(self, chunk_pages: List[int]):
        """发请求前向账本预留本块页 → (可提交页, ledger_error, rec, 两阶段)。

        与 TeleOCR 同形：账本是提交边界，预留失败或同家未决页覆盖时绝不发请求。
        """
        rec = {"engine": "unisound", "model": self.model,
               "pages": list(chunk_pages)}
        sink = self.submission_sink
        if sink is None:
            return list(chunk_pages), "", rec, False
        try:
            out = sink(rec)
        except Exception as exc:  # noqa: BLE001 — 账本故障转成受控错误
            logger.warning("Unisound 提交账本预留失败，禁止上传: %s",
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
            logger.warning("Unisound 提交账本放弃回写失败", exc_info=True)

    def _parse_one(self, path: str, chunk_pages: List[int],
                   submission_ids: List[str] | None = None,
                   records: List[dict] | None = None
                   ) -> Tuple[Dict[int, str], dict, Dict[int, str] | None]:
        allowed, ledger_error, rec, two_phase = self._reserve_chunk(chunk_pages)
        wanted = sorted({int(p) for p in chunk_pages})
        if ledger_error or allowed != wanted:
            if allowed and not ledger_error:
                self._abandon_submission(rec)  # 只预留到部分页，本块不上传
            msg = (f"{ledger_error}: 提交账本不可用，未向云端发送"
                   if ledger_error
                   else "submission_pending: 同家未决提交已覆盖，跳过重复提交")
            return {}, {}, {int(p): msg for p in chunk_pages}
        if records is not None:
            records.append(rec)
        try:
            file_id = self.client.upload_file(path)
            task_id = self.client.create_task(file_id)
            # per-call 局部列表：旧写法用实例属性，并发书会互相清空
            if submission_ids is not None:
                submission_ids.append(task_id)
            rec["file_id"] = file_id
            rec["submission_id"] = task_id
            if two_phase and self.submission_sink is not None:
                try:
                    self.submission_sink(rec)  # 同一 attempt key 升级为 submitted
                except Exception:  # noqa: BLE001 — 远端已接单，不影响识别
                    logger.warning("提交账本写入失败（不影响识别）", exc_info=True)
            final = self.client.wait(task_id)
            url = final.get("json_file_url") or (final.get("task") or {}).get("json_file_url")
            if not url:
                raise UnisoundApiError("invalid_response", "任务成功但没有 json_file_url")
            payload = self.client.fetch_json(url)
            return pages_from_json(payload), final, None
        except Exception as exc:  # noqa: BLE001 — 类型供上层按 error_type 收口
            rec["error_type"] = getattr(exc, "error_type", "unknown")
            raise

    def ocr_document(self, filepath: str, page_nums: List[int],
                     assets_dir: str | None = None) -> Dict:
        """返回 {"ok", "pages": {原书页号: md}, "errors", "engine": "unisound", ...}。"""
        submission = {"submitted": False, "submission_ids": [],
                      "submission_records": []}
        # per-call 局部状态：不再用实例属性（并发书会互相清空）
        submission_ids: list[str] = []
        records: list[dict] = []
        if not self.available:
            self._push_usage({"engine": "unisound", "model": self.model,
                              "stage": "recognize", "elapsed_sec": 0.0,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": self._unavailable_error_type(),
                              "page_num": None,
                              "extra": {"reason": "engine_unavailable", "chunks": 0}})
            return {"ok": False, "pages": {}, "errors": {}, "engine": "unisound",
                    **submission}

        pages: Dict[int, str] = {}
        errors: Dict[int, str] = {}
        t0 = time.time()
        is_image = filepath.lower().endswith(IMAGE_EXTS)
        chunks = [([page_nums[0]] if is_image else c)
                  for c in self._chunk_pages(list(page_nums))]
        if not chunks:
            chunks = [[1]]
        self.limiter.acquire()
        try:
            for idx, chunk_pages in enumerate(chunks):
                path, is_temp = filepath, False
                if not is_image:
                    path, is_temp = _build_chunk_pdf(filepath, chunk_pages), True
                try:
                    chunk_texts, final, gate_errors = self._parse_one(
                        path, chunk_pages, submission_ids, records)
                    if gate_errors:
                        errors.update(gate_errors)
                        continue
                    mapped = self._map_pages(chunk_pages, chunk_texts)
                    pages.update(mapped)
                    got = len(mapped)
                    for pn in chunk_pages:
                        if pn not in pages:
                            errors.setdefault(pn, "empty: 云端未返回该页内容")
                    usage = (final.get("usage") or {}) if isinstance(final, dict) else {}
                    self._push_usage({
                        "engine": "unisound", "model": self.model,
                        "stage": "recognize", "elapsed_sec": time.time() - t0,
                        "prompt_tokens": usage.get("prompt_tokens"),
                        "completion_tokens": usage.get("completion_tokens"),
                        "total_tokens": usage.get("total_tokens"),
                        "status": "ok" if got else "error",
                        "error_type": None if got else "empty_result",
                        "page_num": None,
                        "extra": {"batch_pages": len(chunk_pages), "chunks": 1,
                                  "ok_pages": got, "error_pages": len(chunk_pages) - got},
                    })
                except UnisoundApiError as exc:
                    for pn in chunk_pages:
                        errors[pn] = f"{exc.error_type}: {exc}"
                    self._mark_failure(exc.error_type)
                    self._push_usage({
                        "engine": "unisound", "model": self.model,
                        "stage": "recognize", "elapsed_sec": time.time() - t0,
                        "prompt_tokens": None, "completion_tokens": None,
                        "total_tokens": None, "status": "error",
                        "error_type": exc.error_type, "page_num": None,
                        "extra": {"batch_pages": len(chunk_pages), "ok_pages": 0},
                    })
                    if exc.error_type in ("model_permission", "auth_error",
                                          "missing_api_key", "cancelled"):
                        # 账号级/取消：后面的块必然同样失败，别再逐块重试白等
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
                    "engine": "unisound", **submission}
        finally:
            self.limiter.release()
