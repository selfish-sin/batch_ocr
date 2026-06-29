"""
OCR智能路由器 - GLM优先策略
负责：优先用GLM-OCR（2亿token额度），RapidOCR兜底。
"""

import logging

logger = logging.getLogger(__name__)


class OCREngineRouter:
    """OCR智能路由 — GLM优先，RapidOCR兜底"""

    def __init__(self, rapid_engine, glm_engine=None):
        self.rapid = rapid_engine
        self.glm = glm_engine

    def ocr_image(self, image):
        """
        识别图片：GLM优先 → RapidOCR兜底。

        策略：
        1. GLM可用 → 直接调GLM（2亿token不用白不用）
        2. GLM失败/429 → RapidOCR顶上
        3. GLM不可用 → 纯RapidOCR
        """
        # 1. 优先GLM
        if self.glm and self.glm.available:
            glm_result = self.glm.ocr_image(image)
            if glm_result.get("text") and not glm_result.get("error"):
                # GLM成功：用GLM文本 + RapidOCR坐标（如果有的话需要坐标时）
                rapid_result = self.rapid.ocr_image(image)
                return {
                    "text": glm_result["text"],
                    "confidence": glm_result.get("confidence", 0.95),
                    "words": rapid_result.get("words", []),
                    "engine": "glm",
                    "rapid_text": rapid_result.get("text", "")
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
            rapid_result = self.rapid.ocr_image(image)
            rapid_result["engine"] = "rapid"
            rapid_result["fallback_from"] = "glm"
            rapid_result["fallback_reason"] = error
            rapid_result["fallback_error_type"] = error_type
            rapid_result["glm_error"] = error
            rapid_result["glm_error_type"] = error_type
            return rapid_result

        # 3. GLM不可用：纯RapidOCR
        rapid_result = self.rapid.ocr_image(image)
        rapid_result["engine"] = "rapid"
        return rapid_result
