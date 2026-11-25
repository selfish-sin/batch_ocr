"""讯飞星辰 MaaS 逐页 OCR（xoppaddleocrv16，OpenAI 兼容 chat/completions）。

定位：**逐页兜底/应急**，不是文档级主引擎。原因（2026-11-25 实测两页）：

- 输入是单页图片，输出是**纯文本**——没有标题层级、没有表格结构、没有图片抽取；
  交付到 EPUB 会丢图表，所以只适合「先把文字捞回来」的场合。
- 2 页实测 1.9s / 4.0s（151KB / 361KB，150dpi），比 Paddle 云（0.87s/页）慢，
  但可以多 worker 并行，且额度独立。
- 限时免费至 **2026-12-31 10:00**（用户口径），过期后按官方计费。

Key 只进 .env（`XF_MAAS_API_KEY`），绝不写进 model_cards.json。
"""

from __future__ import annotations

import base64
import io
import logging
import os
import threading
import time
from typing import Any, Dict, Optional

from PIL import Image

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions"
DEFAULT_MODEL = "xoppaddleocrv16"
DEFAULT_PROMPT = "识别图片中的全部文字，按阅读顺序输出纯文本，不要解释、不要总结。"
MAX_TOKENS = 8192


class XFOCREngine:
    """讯飞 MaaS 逐页 OCR（OpenAI 兼容）。"""

    engine_id = "xf-ocr"

    def __init__(self, api_key: Optional[str] = None,
                 base_url: str = DEFAULT_BASE_URL,
                 model: str = DEFAULT_MODEL,
                 prompt: str = DEFAULT_PROMPT,
                 request_timeout: float = 180.0,
                 max_image_side: int = 2200,
                 transient_cooldown_sec: float = 30.0,
                 cancel_check=None):
        self.api_key = (api_key or os.getenv("XF_MAAS_API_KEY") or "").strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).strip()
        self.model = model or DEFAULT_MODEL
        self.prompt = prompt or DEFAULT_PROMPT
        self.request_timeout = max(10.0, float(request_timeout))
        self.max_image_side = max(600, int(max_image_side or 2200))
        self.transient_cooldown_sec = max(0.0, float(transient_cooldown_sec))
        self._cancel_check = cancel_check
        self.per_page_supported = True
        self.document_level = False
        self.requires_single_worker = False
        self._fatal_error = None
        self._cooldown_until = 0.0
        self._lock = threading.Lock()   # 只护共享状态，不串行化请求
        self._usage_log: list[dict] = []

    # ---------- 记账 ----------

    def take_usage(self):
        with self._lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _push_usage(self, meta: dict):
        with self._lock:
            self._usage_log.append(dict(meta))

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
                "error_type": error_type, "error_code": error_code,
                "engine": self.engine_id}

    def ocr_document(self, filepath: str, page_nums: list[int],
                     assets_dir: Optional[str] = None) -> Dict:
        """文档级接口占位：逐页引擎不具备整本能力，快速失败让路由器降级。"""
        return {"ok": False, "pages": {}, "errors": {},
                "engine": self.engine_id,
                "error": "讯飞 MaaS 是逐页引擎，不提供整本 OCR"}

    def ocr_image(self, image: Any) -> Dict:
        if not self.available:
            return self._error_result("engine_unavailable", "xf_unavailable",
                                      "讯飞 OCR 不可用（缺 Key / 鉴权失败 / 冷却中）")
        if self._cancel_check is not None:
            try:
                if self._cancel_check():
                    return self._error_result("cancelled", "xf_cancelled",
                                              "用户请求跳过/停止")
            except Exception:
                pass

        t0 = time.time()
        try:
            b64, mime = self._encode(image)
        except Exception as e:
            logger.warning("讯飞 OCR 图片编码失败: %s", e)
            return self._error_result("bad_request", "xf_bad_image",
                                      f"图片编码失败: {e}")

        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": self.prompt},
                {"type": "image_url",
                 "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]}],
            "stream": False,
            "max_tokens": MAX_TOKENS,
            "temperature": 0,
        }
        try:
            import requests
            resp = requests.post(
                self.base_url,
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {self.api_key}"},
                json=body, timeout=self.request_timeout,
                proxies={"http": None, "https": None})
        except Exception as e:
            self._mark_failure("network_error")
            return self._error_result("network_error", "xf_network", f"请求失败: {e}")

        elapsed = time.time() - t0
        status = resp.status_code
        if status in (401, 403):
            self._mark_failure("auth_error")
            return self._error_result("auth_error", f"xf_http_{status}",
                                      f"鉴权失败 HTTP {status}: {resp.text[:160]}")
        if status == 429:
            self._mark_failure("rate_limited")
            return self._error_result("rate_limited", "xf_http_429",
                                      "触发限流/免费额度用尽（HTTP 429）")
        if status >= 500:
            self._mark_failure("server_error")
            return self._error_result("server_error", f"xf_http_{status}",
                                      f"服务端错误 HTTP {status}: {resp.text[:160]}")
        if status >= 300:
            return self._error_result("bad_request", f"xf_http_{status}",
                                      f"请求被拒 HTTP {status}: {resp.text[:160]}")
        try:
            payload = resp.json()
            choice = (payload.get("choices") or [{}])[0]
            text = ((choice.get("message") or {}).get("content") or "").strip()
            finish = choice.get("finish_reason")
            usage = payload.get("usage") or {}
        except Exception as e:
            return self._error_result("invalid_response", "xf_bad_json",
                                      f"响应解析失败: {e}")

        if not text:
            self._mark_failure("server_error")
            return self._error_result("empty_result", "xf_empty",
                                      "返回为空（模型未输出文字）")
        if finish == "length":
            # 输出被 max_tokens 截断：宁可在页面级失败让兜底接手，也不交付半页
            self._push_usage({"engine": self.engine_id, "model": self.model,
                              "stage": "recognize", "elapsed_sec": elapsed,
                              "prompt_tokens": usage.get("prompt_tokens"),
                              "completion_tokens": usage.get("completion_tokens"),
                              "total_tokens": usage.get("total_tokens"),
                              "status": "error", "error_type": "output_truncated",
                              "page_num": None, "extra": {"chars": len(text)}})
            return self._error_result("output_truncated", "xf_truncated",
                                      f"输出被 max_tokens={MAX_TOKENS} 截断（{len(text)} 字）")

        self._exit_cooldown()
        self._push_usage({"engine": self.engine_id, "model": self.model,
                          "stage": "recognize", "elapsed_sec": elapsed,
                          "prompt_tokens": usage.get("prompt_tokens"),
                          "completion_tokens": usage.get("completion_tokens"),
                          "total_tokens": usage.get("total_tokens"),
                          "status": "ok", "error_type": None, "page_num": None,
                          "extra": {"chars": len(text)}})
        return {"text": text, "md_raw": text, "confidence": 0.9, "words": [],
                "engine": self.engine_id, "elapsed_sec": round(elapsed, 3)}

    # ---------- 内部 ----------

    def _encode(self, image: Any):
        if isinstance(image, Image.Image):
            pil = image
        else:
            pil = Image.fromarray(image)
        if pil.mode not in ("RGB", "L"):
            pil = pil.convert("RGB")
        # 长边限制：MaaS 对超大图会变慢甚至失败；2200px 足够正文与表格
        w, h = pil.size
        long_side = max(w, h)
        if long_side > self.max_image_side:
            scale = self.max_image_side / float(long_side)
            pil = pil.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                             Image.LANCZOS)
        buf = io.BytesIO()
        pil.save(buf, format="PNG", optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii"), "image/png"

    def _exit_cooldown(self):
        self._cooldown_until = 0.0

    def _mark_failure(self, error_type: str):
        if error_type == "auth_error":
            self._fatal_error = error_type
            logger.error("讯飞 MaaS 鉴权失败（Key 无效或已过期），本进程停用该引擎")
        elif error_type in ("rate_limited", "server_error", "network_error"):
            self._cooldown_until = time.time() + self.transient_cooldown_sec
            logger.warning("讯飞 MaaS %s，冷却 %.0f 秒", error_type,
                           self.transient_cooldown_sec)
