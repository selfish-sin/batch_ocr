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
        1. GLM可用 → 直接调GLM（layout_parsing自带坐标words）
        2. GLM失败/429 → RapidOCR顶上
        3. GLM不可用 → 纯RapidOCR
        """
        # 1. 优先GLM
        if self.glm and self.glm.available:
            glm_result = self.glm.ocr_image(image)
            if glm_result.get("text") and not glm_result.get("error"):
                # GLM成功 → 直接用（layout_parsing自带坐标，不再多调RapidOCR）
                return {
                    "text": glm_result["text"],
                    "confidence": glm_result.get("confidence", 0.95),
                    "words": glm_result.get("words", []),
                    "engine": "glm"
                }
            # GLM失败了 → 自动降级RapidOCR
            error = glm_result.get("error", "")
            if "429" in error or "cooldown" in error:
                logger.info(f"GLM限流中，本页用RapidOCR")
            else:
                logger.warning(f"GLM失败转RapidOCR: {error}")

        # 2. RapidOCR兜底
        rapid_result = self.rapid.ocr_image(image)
        rapid_result["engine"] = "rapid"
        return rapid_result
