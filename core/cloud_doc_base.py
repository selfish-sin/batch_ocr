"""云端文档级 OCR 引擎公共底座（BaseCloudDocumentEngine）。

将 MinerU 长期实战沉淀下来的可靠性约束下沉为单一实现，供全部云端文档级
适配器（MinerU / 云知声 / PaddleOCR-VL / SoMark / TeleOCR-Parse）统一继承复用，
杜绝「修好一家、其余四家照踩同类坑」：

- ``ThreadLocalSinkMixin``：``submission_sink`` 按线程隔离，防共享实例跨书串 ``file_id``；
- ``seconds_until_next_local_midnight``：日额度耗尽长冷却到次日零点；
- ``PendingAbortTracker``：排队状态（pending/queued/waiting）连续超阈值预警+硬放弃；
- ``make_cloud_session``：创建禁用环境代理的可复用 ``requests.Session``（附 ``close``）；
- ``BaseCloudDocumentEngine``：统一能力标记、记账、冷却、账本门禁、账号闸门、
  页数/体积双重二分切块与客户端会话释放。

本模块**不**在顶层 import 任何具体适配器（避免循环依赖）。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import requests

from core.account_gate import hold_account

logger = logging.getLogger(__name__)

DEFAULT_PENDING_WARN_SEC = 120.0
DEFAULT_PENDING_ABORT_SEC = 300.0
DEFAULT_MAX_INFLIGHT = 2
DEFAULT_TRANSIENT_COOLDOWN_SEC = 60.0
NO_PROXIES = {"http": None, "https": None}


class ThreadLocalSinkMixin:
    """submission_sink 按线程隔离，避免共享引擎实例跨书注入串 file_id。

    兼容直接赋值与 set_submission_sink；注入与 ocr_document 在同一线程内执行。
    """

    @property
    def _sink_local(self):
        local = self.__dict__.get("_sink_local_obj")
        if local is None:
            # 首次访问可能并发：setdefault 原子返回同一个 threading.local，
            # 避免两线程各建一份、后建者覆盖前者导致已注入的 sink 丢失。
            local = self.__dict__.setdefault("_sink_local_obj", threading.local())
        return local

    @property
    def submission_sink(self):
        return getattr(self._sink_local, "sink", None)

    @submission_sink.setter
    def submission_sink(self, value):
        self._sink_local.sink = value


def seconds_until_next_local_midnight() -> float:
    """到次日本地零点还有多少秒（用于自然日额度耗尽后的长冷却）。"""
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return (tomorrow - now).total_seconds()


def make_cloud_session() -> requests.Session:
    """创建不吃系统/环境代理的复用 HTTP Session（调用方在 close() 中释放）。"""
    session = requests.Session()
    session.trust_env = False
    return session


class PendingAbortTracker:
    """排队态（pending/queued/waiting）连续时长追踪器。

    排队不会因为多等而变快：连续处于排队态达到 ``warn_sec`` 发一次预警，
    达到 ``abort_sec``（``<=0`` 关闭）返回 ``should_abort=True`` 让轮询提前抛出
    ``timeout`` 交兜底。一旦进入 running 等非排队态立即清零。
    """

    def __init__(self, abort_sec: float = DEFAULT_PENDING_ABORT_SEC,
                 warn_sec: float = DEFAULT_PENDING_WARN_SEC):
        self.abort_sec = float(abort_sec) if abort_sec else 0.0
        self.warn_sec = float(warn_sec) if warn_sec else 0.0
        self._pending_since: Optional[float] = None
        self._warned = False

    def reset(self) -> None:
        self._pending_since = None
        self._warned = False

    def update(self, is_pending: bool,
               now: Optional[float] = None) -> Tuple[bool, bool, float]:
        """更新当前轮询态 → ``(should_warn, should_abort, pending_elapsed_sec)``。"""
        if not is_pending:
            self.reset()
            return False, False, 0.0
        ts = time.time() if now is None else float(now)
        if self._pending_since is None:
            self._pending_since = ts
        elapsed = max(0.0, ts - self._pending_since)
        should_warn = False
        if self.warn_sec > 0 and not self._warned and elapsed >= self.warn_sec:
            self._warned = True
            should_warn = True
        should_abort = self.abort_sec > 0 and elapsed >= self.abort_sec
        return should_warn, should_abort, elapsed


class BaseCloudDocumentEngine(ThreadLocalSinkMixin):
    """云端文档级 OCR 引擎公共基类。

    子类只需定义 ``engine_id``、实现 ``ocr_document`` 与 ``recover_document_submission``，
    并在 ``__init__`` 中调用 ``self._init_cloud_base(...)`` 即可自动具备全部底座能力。
    """

    engine_id: str = "cloud"
    document_level: bool = True
    per_page_supported: bool = False
    requires_single_worker: bool = True
    billing: str = "pages"

    def _init_cloud_base(
        self,
        *,
        chunk_pages: int = 100,
        account: Optional[str] = None,
        max_inflight: int = DEFAULT_MAX_INFLIGHT,
        pending_abort_sec: float = DEFAULT_PENDING_ABORT_SEC,
        transient_cooldown_sec: float = DEFAULT_TRANSIENT_COOLDOWN_SEC,
        quota_cooldown_sec: Optional[float] = None,
        max_upload_bytes: int = 0,
    ) -> None:
        self.chunk_pages = max(1, int(chunk_pages or 100))
        self.account = str(account or f"{self.engine_id}-main").strip() or f"{self.engine_id}-main"
        self.max_inflight = max(1, int(max_inflight or DEFAULT_MAX_INFLIGHT))
        self.pending_abort_sec = float(pending_abort_sec) if pending_abort_sec else 0.0
        self.transient_cooldown_sec = max(0.0, float(transient_cooldown_sec))
        # None = 按自然日重置（冷却到次日本地零点）；正数 = 限时配额冷却秒数（如云知声 1800s）
        self.quota_cooldown_sec = (
            None if quota_cooldown_sec is None else max(0.0, float(quota_cooldown_sec))
        )
        self.max_upload_bytes = max(0, int(max_upload_bytes or 0))
        self._usage_log: List[Dict[str, Any]] = []
        self._usage_lock = threading.Lock()
        self._fatal_error: Optional[str] = None
        self._cooldown_until: float = 0.0
        self.submission_sink = None

    def _now(self) -> float:
        """当前 epoch 秒（供子类或测试注入模块级假时钟）。"""
        return time.time()

    # ---------- 账号闸门 / 生命周期 ----------

    def _hold_account(self, label: str = ""):
        """占住本厂商+账号的一个在飞槽位（必须包住 提交 → 轮询 → 下载 全程）。"""
        return hold_account(self.engine_id, self.account, self.max_inflight, label=label)

    def close(self) -> None:
        """释放底层客户端的 HTTP Session / 连接池资源。"""
        client = getattr(self, "client", None)
        closer = getattr(client, "close", None)
        if callable(closer):
            closer()

    # ---------- 记账 ----------

    def take_usage(self) -> List[Dict[str, Any]]:
        """线程安全原子排空用量记录。"""
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _push_usage(self, meta: Dict[str, Any]) -> None:
        """记录一条用量并附 ``_thread_id``（供路由器按线程绑定 file_id）。"""
        with self._usage_lock:
            item = dict(meta)
            item.setdefault("_thread_id", threading.get_ident())
            self._usage_log.append(item)

    # ---------- 健康 / 冷却 ----------

    def _api_key_present(self) -> bool:
        return bool(getattr(self, "token", None) or getattr(self, "api_key", None))

    @property
    def available(self) -> bool:
        if not self._api_key_present():
            return False
        if self._fatal_error:
            return False
        return self._now() >= self._cooldown_until

    def _unavailable_error_type(self) -> str:
        """区分永久致命错误、缺 Key 与临时/额度冷却（避免把冷却误报成缺 Key）。"""
        if self._fatal_error:
            return self._fatal_error
        if not self._api_key_present():
            return "missing_api_key"
        return "cooldown"

    def _mark_failure(self, error_type: str) -> None:
        """统一失败冷却口径；子类如有更细策略（如超时指数退避/Key 池切换）可覆写。"""
        if error_type in ("auth_error", "missing_api_key", "model_permission"):
            self._fatal_error = error_type
        elif error_type == "quota_error":
            delay = (
                seconds_until_next_local_midnight()
                if self.quota_cooldown_sec is None
                else self.quota_cooldown_sec
            )
            self._cooldown_until = max(self._cooldown_until, self._now() + delay)
            mod_logger = logging.getLogger(self.__class__.__module__)
            if self.quota_cooldown_sec is None:
                mod_logger.warning("%s 今日额度已耗尽，今日不再调用，明日自动恢复", self.engine_id)
            else:
                mod_logger.warning("%s 触发额度/限流限制，冷却 %.0f 秒", self.engine_id, delay)
        elif error_type in ("rate_limited", "server_error", "network_error",
                            "timeout", "endpoint_error"):
            self._cooldown_until = self._now() + self.transient_cooldown_sec
        elif error_type == "cancelled":
            return
        else:
            logger.warning("%s 未预期的错误类型 %r，暂不冷却", self.engine_id, error_type)

    # ---------- 占位接口 ----------

    def _error_result(self, error_type: str, error_code: str, error: str) -> Dict[str, Any]:
        return {
            "text": "", "confidence": 0, "words": [], "error": error,
            "error_type": error_type, "error_code": error_code, "engine": self.engine_id,
        }

    def ocr_image(self, image: Any) -> Dict[str, Any]:
        """文档级引擎不走逐页 OCR，快速失败交路由器降级。"""
        return self._error_result(
            "internal_error",
            f"{self.engine_id}_document_level_only",
            f"{self.engine_id} 是文档级引擎，不走逐页 OCR",
        )

    # ---------- 提交账本门禁 ----------

    def set_submission_sink(self, sink: Optional[Callable]) -> None:
        """注入线程本地提交账本回调（发请求前预留，防进程被杀后重复上传）。"""
        self.submission_sink = sink

    def _reserve_chunk(
        self,
        chunk_pages: List[int],
        extra: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[int], str, Dict[str, Any], bool]:
        """发 POST 前向账本预留本块页 → ``(可提交页, ledger_error, rec, two_phase)``。"""
        rec: Dict[str, Any] = {"engine": self.engine_id, "pages": list(chunk_pages)}
        if extra:
            rec.update(extra)
        sink = self.submission_sink
        if sink is None:
            return list(chunk_pages), "", rec, False
        try:
            out = sink(rec)
        except Exception as exc:  # noqa: BLE001 — 账本故障转成受控错误阻断上传
            logger.warning("%s 提交账本预留失败，禁止上传: %s", self.engine_id, exc, exc_info=True)
            return [], "ledger_error", rec, False
        if not isinstance(out, dict):
            return list(chunk_pages), "", rec, False
        if not out.get("ok", True):
            return [], str(out.get("error_type") or "ledger_error"), rec, False
        return [int(p) for p in (out.get("pages") or [])], "", rec, True

    def _abandon_submission(self, rec: Dict[str, Any]) -> None:
        """整块放弃：把本次刚预留的行收口为 lost（该块不会上传）。"""
        sink = self.submission_sink
        if sink is None:
            return
        payload = dict(rec)
        payload["abandon"] = True
        try:
            sink(payload)
        except Exception:  # noqa: BLE001 — 旁路记账
            logger.warning("%s 提交账本放弃回写失败", self.engine_id, exc_info=True)

    # ---------- 页数 + 体积自适应切块 ----------

    def _chunks(self, page_nums: List[int]) -> Iterable[List[int]]:
        for i in range(0, len(page_nums), self.chunk_pages):
            yield page_nums[i:i + self.chunk_pages]

    def _split_oversized_pdf(
        self,
        filepath: str,
        pages: List[int],
        max_bytes: int,
        *,
        base64_encoded: bool = False,
        build_fn: Optional[Callable[[str, List[int]], str]] = None,
        remove_fn: Optional[Callable[[str], None]] = None,
    ) -> Iterable[List[int]]:
        """按导出体积上限递归二分重切；读文件失败或未超限直接放行不连坐。"""
        if max_bytes <= 0 or len(pages) <= 1:
            yield pages
            return
        if build_fn is None or remove_fn is None:
            from core.mineru_api import _build_chunk_pdf, _safe_remove
            maker = build_fn or _build_chunk_pdf
            cleaner = remove_fn or _safe_remove
        else:
            maker = build_fn
            cleaner = remove_fn
        path = maker(filepath, pages)
        over = False
        try:
            if isinstance(path, (str, bytes, os.PathLike)):
                try:
                    raw_size = os.path.getsize(path)
                    # Base64 编码膨胀系数为 ceil(raw_size / 3) * 4，无需把整份 PDF 读进内存
                    effective = ((raw_size + 2) // 3) * 4 if base64_encoded else raw_size
                    over = effective > max_bytes
                except OSError:
                    # 预检读不到文件（如测试替身返回虚构路径）时不做无谓二分
                    over = False
        finally:
            cleaner(path)
        if not over:
            yield pages
            return
        mid = len(pages) // 2
        yield from self._split_oversized_pdf(
            filepath, pages[:mid], max_bytes,
            base64_encoded=base64_encoded, build_fn=maker, remove_fn=cleaner,
        )
        yield from self._split_oversized_pdf(
            filepath, pages[mid:], max_bytes,
            base64_encoded=base64_encoded, build_fn=maker, remove_fn=cleaner,
        )

    def _chunk_fits_upload(self, path: Any, *, base64_encoded: bool = False) -> bool:
        """检查已导出的临时块文件是否未超 ``max_upload_bytes``（单次导出复用）。"""
        if self.max_upload_bytes <= 0 or not isinstance(path, (str, bytes, os.PathLike)):
            return True
        try:
            raw_size = os.path.getsize(path)
        except OSError:
            return True
        effective = ((raw_size + 2) // 3) * 4 if base64_encoded else raw_size
        return effective <= self.max_upload_bytes
