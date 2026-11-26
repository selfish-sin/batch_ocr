"""PaddleOCR 云引擎（AI Studio PP-StructureV3，文档级）。

与 MinerU 云同类：整 PDF 上传 → 按页回填 markdown，只能当主引擎
（document_level=True，逐页 fallback 链自动跳过它）。区别：

- 单文件 ≤100 页，超出部分云端**静默不解析** → 客户端强制按 100 页切块；
- 额度按**页**（20,000 页/天），耗尽返回 429 → 冷却到次日零点；
- 轮询有页级进度（extractedPages/totalPages），比 MinerU 状态心跳更细。

Key 只进 .env（`PADDLEOCR_API_TOKEN`），绝不写进 model_cards.json。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Dict, Optional

from core.engine_lanes import get_window
from core.mineru_cloud_adapter import _seconds_until_next_local_midnight
from core.paddleocr_api import (DAILY_PAGE_CAP, DEFAULT_MODEL, MAX_PAGES_PER_JOB,
                                PaddleApiError, PaddleOCRClient)

logger = logging.getLogger(__name__)

_KNOWN_ERROR_TYPES = frozenset({
    "auth_error", "bad_request", "cancelled", "endpoint_error", "internal_error",
    "invalid_response", "missing_api_key", "network_error", "quota_error",
    "rate_limited", "sensitive_content", "server_error", "task_failed",
    "timeout", "unknown",
})
_STOP_TYPES = ("auth_error", "missing_api_key", "quota_error", "timeout")


class PaddleCloudEngine:
    """PaddleOCR 云端文档级 OCR。"""

    engine_id = "paddle-cloud"

    def __init__(self, token: Optional[str] = None, model: str = DEFAULT_MODEL,
                 chunk_pages: int = MAX_PAGES_PER_JOB, task_timeout: float = 1800.0,
                 pending_abort_sec: float = 600.0,
                 poll_interval: float = 5.0,
                 transient_cooldown_sec: float = 30.0,
                 timeout_cooldown_cap_sec: float = 1800.0,
                 probe_task_timeout_sec: float = 600.0,
                 cancel_check=None,
                 account: str = "paddle-main",
                 max_inflight_jobs: int = 2,
                 window_mode: str = "barrier"):
        self.client = PaddleOCRClient(
            token=token or "",
            model=model,
            chunk_pages=chunk_pages,
            poll_interval=poll_interval,
            task_timeout=task_timeout,
            pending_abort_sec=pending_abort_sec,
            cancel_check=cancel_check,
            max_inflight_jobs=max_inflight_jobs,
            window_mode=window_mode,
        )
        # 账号级书锁 + 同书块窗口：同一 Paddle 账号一次只跑一本书，
        # 书内最多 max_inflight_jobs 个块在飞（barrier 等齐再下一组）。
        self.window = get_window(account, max_inflight_jobs, window_mode)
        # 每块提交前问一次账号是否仍可用（额度冷却 / Key 失效后立即停传）
        self.client.stop_check = lambda: self.available
        self.token = self.client.token
        self.model = self.client.model
        self.requires_single_worker = True   # 每本书内块串行；避免多书抢同一账号额度
        self.document_level = True
        self.per_page_supported = False
        self.transient_cooldown_sec = max(0.0, float(transient_cooldown_sec))
        self.timeout_cooldown_cap_sec = max(1.0, float(timeout_cooldown_cap_sec))
        self.probe_task_timeout_sec = max(60.0, float(probe_task_timeout_sec))
        self._timeout_streak = 0
        self._orig_task_timeout = None
        self._fatal_error = None
        self._cooldown_until = 0.0
        self._usage_log: list[dict] = []
        self._usage_lock = threading.Lock()

    # ---------- 记账 ----------

    def take_usage(self):
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _push_usage(self, meta: dict):
        with self._usage_lock:
            item = dict(meta)
            item.setdefault("_thread_id", threading.get_ident())
            self._usage_log.append(item)

    # ---------- 引擎接口 ----------

    @property
    def available(self) -> bool:
        if not self.token:
            return False
        if self._fatal_error:
            return False
        return time.time() >= self._cooldown_until

    def _error_result(self, error_type: str, error_code: str, error: str) -> Dict:
        return {"text": "", "confidence": 0, "words": [], "error": error,
                "error_type": error_type, "error_code": error_code,
                "engine": self.engine_id}

    def ocr_image(self, image) -> Dict:
        """逐页接口占位：文档级引擎不逐页识别，快速失败让路由器降级。"""
        return self._error_result("internal_error", "document_level_only",
                                  "PaddleOCR 云是文档级引擎，不走逐页 OCR")

    def ocr_document(self, filepath: str, page_nums: list[int],
                     assets_dir: Optional[str] = None) -> Dict:
        submission = {"submitted": False, "submission_ids": [],
                      "submission_records": []}
        if not self.available:
            self._push_usage({"engine": self.engine_id, "model": self.model,
                              "stage": "recognize", "elapsed_sec": 0.0,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": self._fatal_error or "missing_api_key",
                              "page_num": None,
                              "extra": {"reason": "engine_unavailable", "chunks": 0}})
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    **submission}

        t0 = time.time()
        try:
            # 同一账号一次只允许一本书提交：书全部块返回并落库后才放行下一本。
            with self.window.book():
                self.client.submission_ids_this_call = []
                try:
                    pages, errors = self.client.parse_pdf(
                        filepath, page_nums, assets_dir=assets_dir)
                finally:
                    ids = list(self.client.submission_ids_this_call)
                    # 建任务请求已发出（哪怕响应丢了、没拿到 job_id）也算提交：
                    # 云端此时可能已在解析并扣掉页数额度，再换第二家就是双倍计费
                    attempts = int(getattr(
                        self.client, "submit_attempts_this_call", 0) or 0)
                    records = [dict(r) for r in
                               (getattr(self.client, "submission_records_this_call", None) or [])]
                    submission.update(submitted=bool(ids) or attempts > 0,
                                      submission_ids=ids,
                                      submission_records=records)
            elapsed = time.time() - t0
            chunks = max(1, int(getattr(self.client, "submissions_this_call", 0) or 1))
            ok = bool(pages)
            if ok:
                for stop_type in self._stop_types_in(errors):
                    self._mark_failure(stop_type)
                if "timeout" not in self._stop_types_in(errors):
                    self._exit_probe_mode()
                self._push_usage({"engine": self.engine_id, "model": self.model,
                                  "stage": "recognize", "elapsed_sec": elapsed,
                                  "prompt_tokens": None, "completion_tokens": None,
                                  "total_tokens": None, "status": "ok",
                                  "error_type": None, "page_num": None,
                                  "extra": {"batch_pages": len(page_nums),
                                            "chunks": chunks,
                                            "ok_pages": len(pages),
                                            "error_pages": len(errors)}})
            else:
                first = next(iter(errors.values()), "") or ""
                etype = first.split(":", 1)[0].strip() if first else "unknown"
                if etype not in _KNOWN_ERROR_TYPES:
                    logger.warning("PaddleOCR 错误类型未识别 %r（原文: %s），按 unknown 处理",
                                   etype, first[:120])
                    etype = "unknown"
                self._mark_failure(etype)
                self._push_usage({"engine": self.engine_id, "model": self.model,
                                  "stage": "recognize", "elapsed_sec": elapsed,
                                  "prompt_tokens": None, "completion_tokens": None,
                                  "total_tokens": None, "status": "error",
                                  "error_type": etype, "page_num": None,
                                  "extra": {"batch_pages": len(page_nums),
                                            "chunks": chunks,
                                            "ok_pages": 0,
                                            "error_pages": len(page_nums)}})
            return {"ok": ok, "pages": pages, "errors": errors,
                    "engine": self.engine_id, **submission}
        except PaddleApiError as e:
            self._mark_failure(e.error_type)
            self._push_usage({"engine": self.engine_id, "model": self.model,
                              "stage": "recognize",
                              "elapsed_sec": time.time() - t0,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": e.error_type, "page_num": None,
                              "extra": {"batch_pages": len(page_nums), "ok_pages": 0}})
            return {"ok": False, "pages": {}, "errors": {},
                    "engine": self.engine_id, "error": str(e),
                    "error_type": e.error_type, **submission}
        except Exception as e:
            logger.exception("PaddleOCR 文档 OCR 异常")
            self._push_usage({"engine": self.engine_id, "model": self.model,
                              "stage": "recognize",
                              "elapsed_sec": time.time() - t0,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": "internal_error", "page_num": None,
                              "extra": {"exception": type(e).__name__}})
            return {"ok": False, "pages": {}, "errors": {},
                    "engine": self.engine_id, "error": str(e),
                    "error_type": "internal_error", **submission}

    def set_submission_sink(self, sink) -> None:
        """注入提交账本回调（主流程用：发请求前落库，进程被杀也不丢记录）。"""
        if self.client is not None:
            self.client.submission_sink = sink

    def recover_document_submission(self, submission_id: str, page_nums: list[int],
                                    assets_dir: Optional[str] = None) -> Dict:
        """取回已提交任务的结果（重启恢复：不上传、不新增计费）。

        失败不改变引擎健康状态：恢复是旁路补偿，不该让一条死任务把引擎打进冷却。
        """
        try:
            pages = self.client.fetch_submission(submission_id, list(page_nums),
                                                 assets_dir=assets_dir)
            return {"ok": bool(pages), "pages": pages, "errors": {},
                    "engine": self.engine_id}
        except PaddleApiError as e:
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    "error": str(e), "error_type": e.error_type}
        except Exception as e:  # noqa: BLE001 — 恢复失败只降级为「拿不到」
            logger.warning("PaddleOCR 恢复取回异常 %s: %s", submission_id, e)
            return {"ok": False, "pages": {}, "errors": {}, "engine": self.engine_id,
                    "error": str(e), "error_type": "internal_error"}

    # ---------- 止损 ----------

    @staticmethod
    def _stop_types_in(errors: Dict[int, str]):
        seen = []
        for raw in (errors or {}).values():
            etype = (raw or "").split(":", 1)[0].strip()
            if etype in _STOP_TYPES and etype not in seen:
                seen.append(etype)
        return seen

    def _enter_probe_mode(self):
        if self._timeout_streak < 2 or self.client is None:
            return
        if self._orig_task_timeout is None:
            self._orig_task_timeout = float(
                getattr(self.client, "task_timeout", 0) or 0)
        if (self._orig_task_timeout
                and self._orig_task_timeout > self.probe_task_timeout_sec):
            self.client.task_timeout = self.probe_task_timeout_sec

    def _exit_probe_mode(self):
        if self.client is not None and self._orig_task_timeout:
            self.client.task_timeout = self._orig_task_timeout
        self._orig_task_timeout = None
        self._timeout_streak = 0

    def _mark_failure(self, error_type: str):
        if error_type in ("auth_error", "missing_api_key"):
            self._fatal_error = error_type
        elif error_type == "quota_error":
            # 20,000 页/天按自然日重置：锁到次日零点，当天剩余书直接走本地
            self._cooldown_until = max(
                self._cooldown_until,
                time.time() + _seconds_until_next_local_midnight())
            logger.warning("PaddleOCR 当日 %d 页额度已用尽，暂停云端解析至次日零点",
                           DAILY_PAGE_CAP)
        elif error_type in ("rate_limited", "server_error", "network_error",
                            "timeout", "endpoint_error"):
            if error_type == "timeout":
                self._timeout_streak += 1
                base = max(self.transient_cooldown_sec, self.probe_task_timeout_sec)
                cooldown = min(base * (2 ** (self._timeout_streak - 1)),
                               self.timeout_cooldown_cap_sec)
                self._cooldown_until = time.time() + cooldown
                logger.warning("PaddleOCR 连续第 %d 次任务超时，冷却 %.0f 秒",
                               self._timeout_streak, cooldown)
                self._enter_probe_mode()
            else:
                self._cooldown_until = time.time() + self.transient_cooldown_sec
        elif error_type == "cancelled":
            pass
        else:
            logger.warning("PaddleOCR 未预期的错误类型 %r，暂不冷却", error_type)
