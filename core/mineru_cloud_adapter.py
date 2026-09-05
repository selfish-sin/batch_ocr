"""
MinerU 云 OCR 引擎（文档级）。

与 GLM/VLM 适配器不同，它不是逐页图片引擎：整 PDF 上传云端解析后按页回填
markdown（core/mineru_api.py）。在路由里只能当主引擎（document_level=True，
fallback 链自动跳过它）；run_recognize 检测到 document_level 走文档级分支，
失败页由路由器逐页降级到 paddle/rapid。

接口对齐项目约定：available / take_usage / _push_usage / requires_single_worker
（上传轮询必须串行）。用量按文档记一条（page_num=None, extra.batch_pages=N）。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Dict

from core.mineru_api import MinerUApiError, MinerUClient
from core.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)


class MinerUCloudEngine:
    """MinerU 云端文档级 OCR。document_level=True → 主引擎只走文档分支。"""

    engine_id = "mineru"

    def __init__(self, api_key=None, model_version="vlm", chunk_pages=190,
                 qpm=30, max_concurrent=2, task_timeout=1200):
        self.api_key = api_key or os.getenv("MINERU_API_KEY") or ""
        self.model_version = model_version or "vlm"
        self.client = MinerUClient(
            api_key=self.api_key,
            model_version=self.model_version,
            chunk_pages=chunk_pages,
            task_timeout=task_timeout,
            max_concurrent=max_concurrent,
        )
        self.limiter = RateLimiter(qpm=qpm, max_concurrent=max_concurrent)
        self.requires_single_worker = True  # 上传/轮询/下载全程串行
        self.document_level = True          # run_recognize 走文档级分支
        # 连续非重试失败后的冷却（照 GLM 429 冷却模式，避免硬刷无意义重试）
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
        if not self.api_key:
            return False
        if self._fatal_error:
            return False
        return time.time() >= self._cooldown_until

    def _error_result(self, error_type: str, error_code: str, error: str) -> Dict:
        return {"text": "", "confidence": 0, "words": [], "error": error,
                "error_type": error_type, "error_code": error_code, "engine": "mineru"}

    def ocr_image(self, image) -> Dict:
        """逐页接口占位：文档级引擎不逐页识别，快速失败让路由器降级。"""
        return self._error_result("internal_error", "mineru_document_level_only",
                                  "MinerU 是文档级引擎，不走逐页 OCR")

    def ocr_document(self, filepath: str, page_nums: list[int]) -> Dict:
        """文档级 OCR：上传 PDF（只含需 OCR 的页，≤200/块）→ 按页 markdown。

        返回 {"ok": bool, "pages": {pn: md}, "errors": {pn: 错误}, "engine": "mineru"}。
        pages 里的 md 可能为空串（页无内容），调用方自行过滤。
        """
        if not self.available:
            self._push_usage({"engine": "mineru", "model": self.model_version,
                              "stage": "recognize", "elapsed_sec": 0.0,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": self._fatal_error or "missing_api_key",
                              "page_num": None,
                              "extra": {"reason": "engine_unavailable"}})
            return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru"}

        t0 = time.time()
        self.limiter.acquire()
        try:
            pages, errors = self.client.parse_pdf(filepath, page_nums)
            ok = bool(pages)
            elapsed = time.time() - t0
            if ok:
                self._push_usage({"engine": "mineru", "model": self.model_version,
                                  "stage": "recognize", "elapsed_sec": elapsed,
                                  "prompt_tokens": None, "completion_tokens": None,
                                  "total_tokens": None, "status": "ok",
                                  "error_type": None, "page_num": None,
                                  "extra": {"batch_pages": len(page_nums),
                                            "ok_pages": len(pages),
                                            "error_pages": len(errors)}})
            else:
                # 全失败：从第一条错误里取类型
                first = next(iter(errors.values()), "unknown")
                etype = (first.split(":")[0] if first else "unknown") or "unknown"
                self._mark_failure(etype)
                self._push_usage({"engine": "mineru", "model": self.model_version,
                                  "stage": "recognize", "elapsed_sec": elapsed,
                                  "prompt_tokens": None, "completion_tokens": None,
                                  "total_tokens": None, "status": "error",
                                  "error_type": etype, "page_num": None,
                                  "extra": {"batch_pages": len(page_nums),
                                            "ok_pages": 0,
                                            "error_pages": len(errors)}})
            return {"ok": ok, "pages": pages, "errors": errors, "engine": "mineru"}
        except MinerUApiError as e:
            elapsed = time.time() - t0
            self._mark_failure(e.error_type)
            self._push_usage({"engine": "mineru", "model": self.model_version,
                              "stage": "recognize", "elapsed_sec": elapsed,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": e.error_type, "page_num": None,
                              "extra": {"batch_pages": len(page_nums), "ok_pages": 0}})
            return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru",
                    "error": str(e), "error_type": e.error_type}
        except Exception as e:
            elapsed = time.time() - t0
            logger.exception("MinerU 文档 OCR 异常")
            self._push_usage({"engine": "mineru", "model": self.model_version,
                              "stage": "recognize", "elapsed_sec": elapsed,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": "internal_error", "page_num": None,
                              "extra": {"exception": type(e).__name__}})
            return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru",
                    "error": str(e), "error_type": "internal_error"}
        finally:
            self.limiter.release()

    def _mark_failure(self, error_type: str):
        if error_type in ("auth_error", "missing_api_key"):
            self._fatal_error = error_type
        elif error_type in ("rate_limited", "server_error", "network_error",
                            "timeout"):
            self._cooldown_until = time.time() + 30.0
