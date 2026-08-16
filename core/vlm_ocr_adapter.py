"""
T7 云端视觉 OCR 适配器（VLM-OCR）
负责：图片 → OpenAI-compatible chat.completions（视觉模型）→ Markdown。

接口对齐 GLMOCREngine：ocr_image / available / take_usage / 错误分类
（classify_llm_error 单点共享）/ core/rate_limiter.py 限流，
让 OCREngineRouter 透明接入（main._create_ocr_router 的 engine_map["vlm-ocr"]）。
"""

from __future__ import annotations

import base64
import logging
import os
import threading
import time
from io import BytesIO
from typing import Dict

from PIL import Image

from core.generation.providers import build_retry_session, classify_llm_error
from core.rate_limiter import RateLimiter
from core.text_utils import clean_publish_markdown as _clean_ocr_markdown

logger = logging.getLogger(__name__)

# 内置 OCR 提示词：卡片 extra.prompt 可覆盖（措辞约束不得变）
DEFAULT_OCR_PROMPT = """你是专业的书籍 OCR 引擎。输入是书籍内页图片。请把页面上所有文字完整提取为 Markdown：
- 按视觉字号判断标题层级，用 # / ## / ### 标注；正文段落原样保留
- 不总结、不翻译、不改写、不添加任何解释或评论
- 表格输出 Markdown 表格；图片/公式位置用 [图] [公式] 占位
- 忽略页眉、页脚、页码
- 只输出 Markdown 本身，不要输出其他任何文字"""


class VLMOcrEngine:
    """云端视觉 OCR：豆包 / GPT / MiMo / OpenCode 等 OpenAI-compatible 模型。"""

    def __init__(self, api_key=None, base_url=None, model=None, prompt=None,
                 temperature=0.0, max_tokens=8192, detail="high",
                 qpm=30, max_concurrent=2,
                 max_image_edge=2000, jpeg_quality=85):
        self.api_key = api_key or os.getenv("VLM_API_KEY") or ""
        self.base_url = (base_url or os.getenv("VLM_BASE_URL") or "").rstrip("/")
        self.model = model or os.getenv("VLM_MODEL") or ""
        self.prompt = (prompt or "").strip() or DEFAULT_OCR_PROMPT
        self.temperature = float(temperature if temperature is not None else 0.0)
        self.max_tokens = int(max_tokens or 8192)
        self.detail = detail or "high"
        self.max_image_edge = int(max_image_edge or 2000)
        self.jpeg_quality = int(jpeg_quality or 85)
        self.limiter = RateLimiter(qpm=qpm, max_concurrent=max_concurrent)
        self._session = build_retry_session()
        # 资源记账（与 GLMOCREngine 同构）
        self._usage_log: list[dict] = []
        self._usage_lock = threading.Lock()

    # ---------- 记账 ----------

    def take_usage(self):
        """取出并清空 usage_log（调用方持锁调用）。"""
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
        return bool(self.api_key and self.base_url and self.model)

    def _error_result(self, error_type: str, error_code: str, error: str) -> Dict:
        return {"text": "", "confidence": 0, "words": [], "error": error,
                "error_type": error_type, "error_code": error_code, "engine": "vlm"}

    def ocr_image(self, image) -> Dict:
        """识别一页。成功 {"text": md, "md_raw": md, ...}；失败带 error_type 不抛。"""
        if not self.available:
            err = classify_llm_error(has_api_key=bool(self.api_key), code_prefix="vlm")
            self._push_usage({"engine": "vlm", "model": self.model, "stage": "recognize",
                              "elapsed_sec": 0.0, "prompt_tokens": None,
                              "completion_tokens": None, "total_tokens": None,
                              "status": "error", "error_type": err["error_type"],
                              "extra": {"reason": "missing_config"}})
            return self._error_result(err["error_type"], err["error_code"],
                                      "VLM 配置不全（key/base_url/model）")
        try:
            import requests  # noqa: F401  与 GLM 一致：缺库返回错误不抛
        except ImportError:
            return self._error_result("missing_dependency", "vlm_missing_requests",
                                      "requests not installed")

        url = self.base_url
        if not url.endswith("/chat/completions"):
            url = url + "/chat/completions"
        try:
            data_url = self._image_to_data_url(image)
        except Exception as e:
            err = classify_llm_error(exception=e, code_prefix="vlm")
            return self._error_result(err["error_type"], err["error_code"],
                                      f"图片编码失败: {e}")

        payload = {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url",
                     "image_url": {"url": data_url, "detail": self.detail}},
                    {"type": "text", "text": self.prompt},
                ],
            }],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        headers = {"Authorization": f"Bearer {self.api_key}",
                   "Content-Type": "application/json"}

        self.limiter.acquire()
        resp = None
        t0 = time.time()
        try:
            resp = self._session.post(url, json=payload, headers=headers,
                                      timeout=(10, 120),
                                      proxies={"http": None, "https": None})
            elapsed = time.time() - t0
            tokens = None
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except Exception:
                    data = None
                usage = (data or {}).get("usage") or {}
                tokens = {"prompt_tokens": usage.get("prompt_tokens"),
                          "completion_tokens": usage.get("completion_tokens"),
                          "total_tokens": usage.get("total_tokens")}
                content = ""
                choices = (data or {}).get("choices") or []
                if choices:
                    content = (choices[0].get("message") or {}).get("content") or ""
                content = (content or "").strip()
                if not content:
                    self._push_usage({"engine": "vlm", "model": self.model,
                                      "stage": "recognize", "elapsed_sec": elapsed,
                                      **tokens, "status": "error",
                                      "error_type": "empty_response",
                                      "extra": {"empty_response": True}})
                    return self._error_result("empty_response", "vlm_empty_response",
                                              "VLM 返回 200 但 content 为空")
                md_raw = _clean_ocr_markdown(content)  # 入库前清洗：与 GLM 同一出口
                self._push_usage({"engine": "vlm", "model": self.model,
                                  "stage": "recognize", "elapsed_sec": elapsed,
                                  **tokens, "status": "ok", "error_type": None,
                                  "extra": {"chars": len(md_raw)}})
                return {"text": md_raw, "md_raw": md_raw, "confidence": 0.95,
                        "words": [], "engine": "vlm"}

            err = classify_llm_error(resp.status_code, resp.text, code_prefix="vlm")
            logger.warning("VLM-OCR 调用失败 [%s]: %s", err["error_type"], err["error"])
            self._push_usage({"engine": "vlm", "model": self.model,
                              "stage": "recognize", "elapsed_sec": elapsed,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": err["error_type"],
                              "extra": {"http_status": resp.status_code}})
            return self._error_result(err["error_type"], err["error_code"], err["error"])
        except Exception as e:
            elapsed = time.time() - t0
            err = classify_llm_error(getattr(resp, "status_code", None),
                                     getattr(resp, "text", ""), e, code_prefix="vlm")
            logger.warning("VLM-OCR 调用异常 [%s]: %s", err["error_type"], err["error"])
            self._push_usage({"engine": "vlm", "model": self.model,
                              "stage": "recognize", "elapsed_sec": elapsed,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": err["error_type"],
                              "extra": {"exception": type(e).__name__}})
            return self._error_result(err["error_type"], err["error_code"], err["error"])
        finally:
            self.limiter.release()

    # ---------- 图片编码 ----------

    def _image_to_data_url(self, image) -> str:
        """PIL / numpy → 缩放到长边 ≤ max_image_edge 的 JPEG(q85) base64 data URL。

        为什么 JPEG：视觉 OCR 不需要无损，q85 体积小、上传快、token 省一半。
        """
        if isinstance(image, Image.Image):
            pil_img = image
        else:
            pil_img = Image.fromarray(image)
        if pil_img.mode != "RGB":
            pil_img = pil_img.convert("RGB")
        w, h = pil_img.size
        edge = max(w, h)
        if edge > self.max_image_edge:
            scale = self.max_image_edge / edge
            pil_img = pil_img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
        buf = BytesIO()
        pil_img.save(buf, format="JPEG", quality=self.jpeg_quality)
        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        return f"data:image/jpeg;base64,{b64}"
