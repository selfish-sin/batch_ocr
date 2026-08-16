"""OCR engine router with a selectable primary and ordered local fallbacks."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional


logger = logging.getLogger(__name__)


class OCREngineRouter:
    """Run the selected primary engine and ordered local fallbacks."""

    def __init__(
        self,
        rapid_engine: Any = None,
        glm_engine: Any = None,
        *,
        primary_engine: Any = None,
        primary_engine_id: Optional[str] = None,
        fallback_engines: Optional[list[tuple[str, Any]]] = None,
    ) -> None:
        # The first two positional arguments preserve the existing public contract.
        self.rapid = rapid_engine
        self.glm = glm_engine
        if primary_engine is None:
            if glm_engine is not None:
                primary_engine = glm_engine
                primary_engine_id = primary_engine_id or "glm"
            elif rapid_engine is not None:
                primary_engine = rapid_engine
                primary_engine_id = primary_engine_id or "rapid"
        self.primary = primary_engine
        self.primary_engine_id = primary_engine_id or self._infer_engine_id(primary_engine)
        if self.primary_engine_id == "glm" and self.glm is None:
            self.glm = primary_engine

        self._fallbacks: list[tuple[str, Any]] = []
        seen: set[int] = set()
        for engine_id, engine in fallback_engines or []:
            if engine is None or id(engine) in seen or engine is self.primary:
                continue
            seen.add(id(engine))
            self._fallbacks.append((engine_id, engine))
        if rapid_engine is not None and id(rapid_engine) not in seen and rapid_engine is not self.primary:
            self._fallbacks.append(("rapid", rapid_engine))

        self._fallback_usage: list[dict[str, Any]] = []
        self._fallback_lock = threading.Lock()
        self._usage_contexts: dict[int, Any] = {}

        # ── 熔断器：主引擎连续失败后暂停，直接走 fallback ──
        self._cb_fail_count = 0
        self._cb_threshold = 5          # 连续失败 N 次触发（原 3，调高减少误熔断）
        self._cb_cooldown_sec = 30.0    # 熔断冷却期（原 60s，缩短恢复时间）
        self._cb_open_until = 0.0       # 熔断恢复时间戳
        self._cb_half_open = False      # 半开状态标记：只放行一次试探
        self._cb_lock = threading.Lock()

    @staticmethod
    def _infer_engine_id(engine: Any) -> str:
        if engine is None:
            return "none"
        name = type(engine).__name__.lower()
        if "rapid" in name:
            return "rapid"
        if "glm" in name:
            return "glm"
        # 经典 PaddleOCR（中层）；旧 VL 类名也落到 paddleocr
        if "paddle" in name:
            return "paddleocr"
        return str(getattr(engine, "engine_id", "unknown"))

    @property
    def _rapid_ok(self) -> bool:
        return self.rapid is not None and getattr(self.rapid, "available", False)

    @property
    def _glm_ok(self) -> bool:
        return self.glm is not None and getattr(self.glm, "available", False)

    @property
    def primary_available(self) -> bool:
        return self.primary is not None and getattr(self.primary, "available", True)

    @property
    def has_available_engine(self) -> bool:
        return self.primary_available or any(
            getattr(engine, "available", True) for _, engine in self._fallbacks
        )

    @property
    def requires_single_worker(self) -> bool:
        """Return whether the PRIMARY engine must be serialized.
        
        Fallback engines are not considered — they only run when
        the primary fails, and in that path concurrency is already
        naturally limited by the primary's failure rate.
        """
        return bool(getattr(self.primary, "requires_single_worker", False))

    def get_recommended_dpi(self, total_pages: int) -> int:
        """Return the render DPI preferred by the selected primary engine."""
        if self.primary_engine_id == "glm":
            return 100
        if self.primary_engine_id in ("paddleocr", "paddleocr-vl"):
            # 中层：150 兼顾 CPU 速度与清晰度
            return 150
        if self.primary_engine_id in ("vlm", "vlm-ocr"):
            # 云端视觉 OCR：150 够用（模型端还会压到长边 ≤2000px）
            return 150
        if self.primary_engine_id == "rapid":
            return 150 if total_pages > 200 else 200
        return 150 if total_pages > 300 else (200 if total_pages > 100 else 300)

    def take_usage(self) -> list[dict[str, Any]]:
        """Return engine usage with file contexts attached."""
        items: list[dict[str, Any]] = []
        engines = [self.primary] + [engine for _, engine in self._fallbacks]
        seen: set[int] = set()
        for engine in engines:
            if engine is None or id(engine) in seen:
                continue
            seen.add(id(engine))
            if hasattr(engine, "take_usage"):
                items.extend(engine.take_usage())
        with self._fallback_lock:
            items.extend(self._fallback_usage)
            self._fallback_usage = []
            contexts = dict(self._usage_contexts)
        for item in items:
            thread_id = item.pop("_thread_id", None)
            if thread_id is not None:
                file_id = contexts.get(thread_id)
                if file_id is not None:
                    item.setdefault("file_id", file_id)
        return items

    def set_usage_context(self, file_id: Any) -> None:
        with self._fallback_lock:
            self._usage_contexts[threading.get_ident()] = file_id

    def _push_fallback_usage(self, meta: dict[str, Any]) -> None:
        with self._fallback_lock:
            item = dict(meta)
            item.setdefault("_thread_id", threading.get_ident())
            self._fallback_usage.append(item)

    @staticmethod
    def _call_engine(engine: Any, engine_id: str, image: Any) -> dict[str, Any]:
        try:
            result = engine.ocr_image(image)
        except Exception as exc:
            logger.error("OCR engine raised: engine=%s error=%s", engine_id, exc, exc_info=True)
            return {
                "text": "",
                "confidence": 0,
                "words": [],
                "engine": engine_id,
                "error": str(exc),
                "error_type": "internal_error",
            }
        if not isinstance(result, dict):
            return {
                "text": "",
                "confidence": 0,
                "words": [],
                "engine": engine_id,
                "error": "OCR engine returned a non-dict result",
                "error_type": "invalid_response",
            }
        result.setdefault("engine", engine_id)
        result.setdefault("confidence", 0)
        result.setdefault("words", [])
        return result

    def _record_fallback_usage(
        self,
        engine_id: str,
        result: dict[str, Any],
        elapsed_sec: float,
        *,
        fallback_from: Optional[str] = None,
        fallback_error_type: Optional[str] = None,
    ) -> None:
        success = bool(result.get("text")) and not result.get("error")
        extra: dict[str, Any] = {
            "no_token_info": True,
            "local_engine": True,
        }
        if fallback_from:
            extra.update(
                {
                    "fallback_from": fallback_from,
                    "fallback_reason": fallback_error_type or "unknown",
                }
            )
        else:
            extra["primary_engine"] = True
        self._push_fallback_usage(
            {
                "engine": engine_id,
                "model": result.get("model") or engine_id,
                "stage": "recognize",
                "elapsed_sec": elapsed_sec,
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "status": "ok" if success else "error",
                "error_type": None
                if success
                else result.get("error_type") or "rapid_empty",
                "extra": extra,
            }
        )

    def ocr_image(self, image: Any) -> dict[str, Any]:
        """Recognize one image using the primary and ordered fallback engines."""
        if self.primary is None:
            return {
                "text": "",
                "confidence": 0,
                "words": [],
                "engine": "none",
                "error": "No configured OCR primary engine",
                "error_type": "missing_dependency",
            }

        primary_id = self.primary_engine_id

        # ── 熔断器状态机 ──
        # closed: 正常运行，连续失败计数
        # open:   跳过主引擎，直接走 fallback，等待冷却
        # half_open: 冷却结束，只放行 1 个试探请求
        skip_primary = False
        half_open_probe = False
        with self._cb_lock:
            if self._cb_open_until > 0 and time.monotonic() < self._cb_open_until:
                skip_primary = True
            elif self._cb_open_until > 0 and time.monotonic() >= self._cb_open_until:
                # 冷却期结束 → 进入半开状态：允许一次试探
                self._cb_open_until = 0.0
                self._cb_half_open = True
                half_open_probe = True
                logger.info(
                    "OCR 熔断半开: engine=%s 冷却结束，放行一次试探", primary_id)

        if not skip_primary:
            primary_started = time.monotonic()
            primary_result = self._call_engine(self.primary, primary_id, image)
            primary_result.setdefault("elapsed_sec", time.monotonic() - primary_started)
            if primary_id == "rapid":
                self._record_fallback_usage(
                    "rapid", primary_result, float(primary_result.get("elapsed_sec") or 0.0)
                )
                return primary_result

            if primary_result.get("text") and not primary_result.get("error"):
                # 主引擎成功 → 重置熔断计数
                with self._cb_lock:
                    if self._cb_fail_count > 0 or self._cb_half_open:
                        logger.info(
                            "OCR 熔断恢复: engine=%s 试探成功，完全重置 (之前连续失败%d次)",
                            primary_id, self._cb_fail_count)
                    self._cb_fail_count = 0
                    self._cb_half_open = False
                return primary_result

            # 主引擎失败 → 更新熔断计数（敏感内容拦截不计入熔断）
            error_type = primary_result.get("error_type", "")
            with self._cb_lock:
                if error_type == "sensitive_content":
                    # 敏感内容是页面内容问题，不是引擎故障，不触发熔断
                    pass
                elif self._cb_half_open:
                    # 半开状态下试探失败 → 立即重新熔断，不再给多次机会
                    self._cb_half_open = False
                    self._cb_fail_count = self._cb_threshold
                    self._cb_open_until = time.monotonic() + self._cb_cooldown_sec
                    logger.warning(
                        "OCR 熔断重新触发(半开试探失败): engine=%s 暂停%.0fs",
                        primary_id, self._cb_cooldown_sec)
                else:
                    self._cb_fail_count += 1
                    if self._cb_fail_count >= self._cb_threshold:
                        self._cb_open_until = time.monotonic() + self._cb_cooldown_sec
                        logger.warning(
                            "OCR 熔断触发: engine=%s 连续失败%d次，暂停%.0fs 直接走fallback",
                            primary_id, self._cb_fail_count, self._cb_cooldown_sec)
        else:
            # 熔断中，构造一个跳过结果
            primary_result = {
                "text": "",
                "confidence": 0,
                "words": [],
                "engine": primary_id,
                "error": f"circuit_breaker_open (连续失败{self._cb_fail_count}次)",
                "error_type": "circuit_breaker",
                "elapsed_sec": 0.0,
            }

        last_result = primary_result
        failed_engine = primary_id
        for fallback_id, fallback_engine in self._fallbacks:
            if not getattr(fallback_engine, "available", True):
                continue
            error = last_result.get("error") or "empty_ocr_text"
            error_type = last_result.get("error_type") or "empty_response"
            logger.info(
                "OCR fallback: from=%s to=%s error_type=%s error=%s",
                failed_engine,
                fallback_id,
                error_type,
                (error[:120] if isinstance(error, str) else error),
            )
            fallback_started = time.monotonic()
            fallback_result = self._call_engine(fallback_engine, fallback_id, image)
            elapsed = float(
                fallback_result.get("elapsed_sec")
                or (time.monotonic() - fallback_started)
            )
            fallback_result["elapsed_sec"] = elapsed
            fallback_result["fallback_from"] = failed_engine
            fallback_result["fallback_reason"] = error
            fallback_result["fallback_error_type"] = error_type
            if fallback_id == "rapid":
                # Preserve legacy GLM-specific aliases for downstream compatibility.
                if primary_id == "glm":
                    fallback_result["glm_error"] = primary_result.get("error") or error
                    fallback_result["glm_error_type"] = primary_result.get("error_type") or error_type
                self._record_fallback_usage(
                    "rapid",
                    fallback_result,
                    elapsed,
                    fallback_from=failed_engine,
                    fallback_error_type=error_type,
                )
            if fallback_result.get("text") and not fallback_result.get("error"):
                return fallback_result
            # fallback 也失败了，记录错误详情
            fb_error = fallback_result.get("error") or "empty_ocr_text"
            logger.warning(
                "OCR fallback 失败: engine=%s error_type=%s error=%s",
                fallback_id,
                fallback_result.get("error_type") or "empty_response",
                (fb_error[:120] if isinstance(fb_error, str) else fb_error),
            )
            last_result = fallback_result
            failed_engine = fallback_id
        return last_result
