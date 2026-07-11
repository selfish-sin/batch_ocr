"""
OCR智能路由器 - GLM优先策略
负责：优先用GLM-OCR（2亿token额度），RapidOCR兜底。
"""

import logging

logger = logging.getLogger(__name__)


class OCREngineRouter:
    """OCR智能路由 — GLM优先，RapidOCR兜底

    v4.2.2: self._rapid_usage 是 RapidOCR 调用产生的 usage 记录
    （RapidOCREngine 自身没有 usage_log，所以 router 这层补一份）。
    GLM 的 usage 由 GLMOCREngine 自带，take_usage 时合并两路。
    """

    def __init__(self, rapid_engine=None, glm_engine=None):
        """
        Args:
            rapid_engine: RapidOCR 引擎实例，None 表示禁用 RapidOCR
            glm_engine: GLM OCR 引擎实例，None 表示禁用 GLM
        """
        self.rapid = rapid_engine
        self.glm = glm_engine
        self._rapid_usage = []
        import threading as _t
        self._rapid_lock = _t.Lock()

    @property
    def _rapid_ok(self):
        """RapidOCR 是否真正可用（存在且初始化成功）。"""
        return self.rapid is not None and getattr(self.rapid, "available", False)

    @property
    def _glm_ok(self):
        """GLM 是否真正可用（存在且已配置 API Key、未在冷静期）。"""
        return self.glm is not None and getattr(self.glm, "available", False)

    def take_usage(self):
        """取出累积的 usage_log（GLM + Rapid 两路）。调用方持锁取出后写库。"""
        items = []
        if self.glm is not None and hasattr(self.glm, "take_usage"):
            items.extend(self.glm.take_usage())
        with self._rapid_lock:
            items.extend(self._rapid_usage)
            self._rapid_usage = []
        return items

    def _push_rapid_usage(self, meta):
        with self._rapid_lock:
            self._rapid_usage.append(meta)

    def ocr_image(self, image):
        """
        识别图片：GLM优先 → RapidOCR兜底。
        任一引擎被禁用（None）则跳过；两者都不可用返回空结果。

        策略：
        1. GLM可用 → 直接调GLM（2亿token不用白不用）
        2. GLM失败/429 → RapidOCR顶上，并记一条 rapid usage（status=ok, extra.fallback_from="glm"）
        3. GLM不可用 → 纯RapidOCR，记一条 rapid usage
        4. 都不可用 → 空结果（带 error 字段）
        """
        import time as _t
        # 1. 优先GLM
        if self._glm_ok:
            glm_result = self.glm.ocr_image(image)
            if glm_result.get("text") and not glm_result.get("error"):
                # GLM成功：直接用 GLM 的文本和坐标（layout_details 已解析）
                words = glm_result.get("words", [])
                return {
                    "text": glm_result["text"],
                    "md_raw": glm_result.get("md_raw", ""),  # GLM Markdown 原始格式
                    "confidence": glm_result.get("confidence", 0.95),
                    "words": words,
                    "engine": "glm",
                    "elapsed_sec": glm_result.get("elapsed_sec"),
                }
            # GLM失败了，记录一下
            error = glm_result.get("error", "")
            error_type = glm_result.get("error_type", "unknown_glm_error")
            if error_type in ("rate_limited", "cooldown") or "429" in error or "cooldown" in error:
                logger.info(f"GLM限流/冷却中，本页用RapidOCR")
            elif error_type == "sensitive_content":
                logger.warning(f"GLM疑似敏感内容拦截，转RapidOCR: {error}")
            else:
                logger.warning(f"GLM失败转RapidOCR [{error_type}]: {error}")

            # 2. RapidOCR兜底，并保留GLM失败上下文
            if not self._rapid_ok:
                return {"text": "", "confidence": 0, "words": [],
                        "engine": "none", "error": "GLM失败且 RapidOCR 未启用/不可用"}
            t0 = _t.time()
            rapid_result = self.rapid.ocr_image(image)
            rapid_result["engine"] = "rapid"
            rapid_result["fallback_from"] = "glm"
            rapid_result["fallback_reason"] = error
            rapid_result["fallback_error_type"] = error_type
            rapid_result["glm_error"] = error
            rapid_result["glm_error_type"] = error_type
            # 兜底调用：耗时优先用 Rapid 自报的字段，没有就从外部测时
            rapid_elapsed = rapid_result.get("elapsed_sec") or (_t.time() - t0)
            self._push_rapid_usage({
                "engine": "rapid", "model": "rapid-ocr", "stage": "recognize",
                "elapsed_sec": rapid_elapsed,
                "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                "status": "ok" if rapid_result.get("text") else "error",
                "error_type": None if rapid_result.get("text") else "rapid_empty",
                "extra": {"fallback_from": "glm", "fallback_reason": error_type,
                          "no_token_info": True, "local_engine": True},
            })
            return rapid_result

        # 3. GLM不可用：纯RapidOCR
        if not self._rapid_ok:
            return {"text": "", "confidence": 0, "words": [],
                    "engine": "none", "error": "无可用 OCR 引擎（GLM/Rapid 均未启用或不可用）"}
        t0 = _t.time()
        rapid_result = self.rapid.ocr_image(image)
        rapid_result["engine"] = "rapid"
        rapid_elapsed = rapid_result.get("elapsed_sec") or (_t.time() - t0)
        self._push_rapid_usage({
            "engine": "rapid", "model": "rapid-ocr", "stage": "recognize",
            "elapsed_sec": rapid_elapsed,
            "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
            "status": "ok" if rapid_result.get("text") else "error",
            "error_type": None if rapid_result.get("text") else "rapid_empty",
            "extra": {"no_token_info": True, "local_engine": True,
                      "primary_engine": True},  # primary 表示 Rapid 不是兜底，是主力
        })
        return rapid_result
