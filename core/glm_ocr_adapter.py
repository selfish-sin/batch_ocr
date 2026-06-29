"""
GLM-OCR适配器
负责：调用智谱 GLM-OCR API (layout_parsing端点)。
作为主力OCR引擎，2亿token额度，最大并发2。
"""

import base64
import os
import time
import logging
import threading
from io import BytesIO
from typing import Dict

from PIL import Image

from core.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)


class GLMOCREngine:
    """GLM-OCR API封装 - 主力OCR引擎 (2亿token额度, 并发2)"""

    def __init__(self, api_key=None, base_url=None, qpm=60, max_concurrent=2):
        self.api_key = api_key or os.getenv("GLM_API_KEY")
        self.base_url = base_url or os.getenv(
            "GLM_OCR_URL",
            "https://open.bigmodel.cn/api/paas/v4/layout_parsing"
        )
        self.limiter = RateLimiter(qpm=qpm, max_concurrent=max_concurrent)
        self._429_count = 0
        self._429_lock = threading.Lock()
        self._cooldown_until = 0.0

    @property
    def available(self) -> bool:
        if not self.api_key:
            return False
        if time.time() < self._cooldown_until:
            return False
        return True

    def _record_429(self):
        with self._429_lock:
            self._429_count += 1
            wait = min(30 * (2 ** (self._429_count - 1)), 300)
            self._cooldown_until = time.time() + wait
            logger.warning(
                f"GLM-OCR 429限流，{wait}s冷静期 "
                f"(本批第{self._429_count}次)"
            )

    def _record_success(self):
        with self._429_lock:
            if self._429_count > 0:
                logger.info(f"GLM-OCR 恢复 (之前429了{self._429_count}次)")
            self._429_count = 0
            self._cooldown_until = 0.0

    def _classify_error(self, status_code=None, body="", exception=None) -> dict:
        """把GLM失败原因归类，方便日志/报告统计。"""
        text = (body or "")
        if exception is not None:
            text = f"{type(exception).__name__}: {exception}"
        low = text.lower()

        if not self.api_key:
            error_type = "missing_api_key"
        elif status_code == 429 or "429" in low or "rate" in low or "限流" in text:
            error_type = "rate_limited"
        elif status_code in (401, 403) or "unauthorized" in low or "forbidden" in low or "鉴权" in text or "权限" in text:
            error_type = "auth_error"
        elif status_code == 404:
            error_type = "endpoint_error"
        elif status_code and status_code >= 500:
            error_type = "server_error"
        elif any(k in low for k in ["sensitive", "violation", "illegal", "risk", "policy"] ) or any(k in text for k in ["敏感", "内容安全", "安全审核", "违规", "风险"]):
            error_type = "sensitive_content"
        elif any(k in low for k in ["timeout", "connection", "connectionreset", "ssl", "proxy"]):
            error_type = "network_error"
        elif any(k in low for k in ["quota", "balance", "insufficient"] ) or any(k in text for k in ["余额", "额度", "欠费"]):
            error_type = "quota_error"
        elif status_code and 400 <= status_code < 500:
            error_type = "bad_request"
        else:
            error_type = "unknown_glm_error"

        return {
            "error_type": error_type,
            "error_code": f"glm_{error_type}",
            "error": text[:200] if text else f"HTTP {status_code}" if status_code else error_type,
        }

    def _error_result(self, error_type, error_code, error):
        return {
            "text": "",
            "confidence": 0,
            "words": [],
            "error": error,
            "error_type": error_type,
            "error_code": error_code,
            "engine": "glm"
        }

    def ocr_image(self, image) -> Dict:
        """
        GLM-OCR识别 (layout_parsing端点)。

        Returns:
            成功: {"text": "...", "confidence": 0.95, "words": [...], "engine": "glm"}
            失败: {"text": "", ..., "error": "..."}
        """
        if not self.api_key:
            err = self._classify_error()
            return self._error_result(err["error_type"], err["error_code"], "missing GLM_API_KEY")

        if time.time() < self._cooldown_until:
            remaining = int(self._cooldown_until - time.time())
            return self._error_result("cooldown", "glm_cooldown", f"cooldown_{remaining}s")

        try:
            import requests
        except ImportError:
            return self._error_result("missing_dependency", "glm_missing_requests", "requests not installed")

        model = os.getenv("GLM_OCR_MODEL", "glm-ocr")
        image_b64 = self._image_to_base64(image)

        # 判断格式（JPEG小图更快，PNG保真）
        if isinstance(image, Image.Image):
            fmt = "jpeg" if image.mode == "RGB" else "png"
        else:
            fmt = "png"

        payload = {
            "model": model,
            "file": f"data:image/{fmt};base64,{image_b64}"
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        self.limiter.acquire()
        resp = None
        try:
            resp = requests.post(self.base_url, json=payload,
                                 headers=headers, timeout=60)

            if resp.status_code == 429:
                self._record_429()
                err = self._classify_error(resp.status_code, resp.text)
                return self._error_result(err["error_type"], err["error_code"], err["error"])

            if resp.status_code == 200:
                data = resp.json()
                text = data.get("md_results", "") or ""
                # 解析 layout_details 提取坐标 (兼容PDF嵌入)
                words = self._extract_words(data)
                self._record_success()
                return {
                    "text": text.strip(),
                    "confidence": 0.95,
                    "words": words,
                    "engine": "glm"
                }

            # 其他错误
            error_msg = resp.text[:200] if resp.text else f"HTTP {resp.status_code}"
            err = self._classify_error(resp.status_code, error_msg)
            logger.warning(f"GLM-OCR 调用失败 [{err['error_type']}]: {err['error']}")
            return self._error_result(err["error_type"], err["error_code"], err["error"])

        except Exception as e:
            if resp is not None and resp.status_code == 429:
                self._record_429()
            err = self._classify_error(getattr(resp, "status_code", None), getattr(resp, "text", ""), e)
            logger.warning(f"GLM-OCR 调用异常 [{err['error_type']}]: {err['error']}")
            return self._error_result(err["error_type"], err["error_code"], err["error"])
        finally:
            self.limiter.release()

    def _extract_words(self, data: dict) -> list:
        """从 layout_details 提取坐标信息"""
        words = []
        for page_items in data.get("layout_details", []):
            for item in page_items:
                bbox = item.get("bbox_2d", [])
                if len(bbox) == 4:
                    words.append({
                        "text": item.get("content", ""),
                        "bbox": bbox,
                        "confidence": 0.95,
                        "label": item.get("label", "")
                    })
        return words

    def _image_to_base64(self, image) -> str:
        """PIL Image / numpy数组 → base64字符串"""
        if isinstance(image, Image.Image):
            pil_img = image
        else:
            pil_img = Image.fromarray(image)

        # JPEG格式更小更快（对OCR够用），非RGB先转
        if pil_img.mode in ("RGBA", "LA", "P"):
            pil_img = pil_img.convert("RGB")

        buf = BytesIO()
        if pil_img.mode == "RGB":
            pil_img.save(buf, format="JPEG", quality=90)
        else:
            pil_img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("utf-8")
