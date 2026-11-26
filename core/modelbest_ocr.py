"""ModelBest MiniCPM-OCR 逐页适配器（`POST /v1/document-parse`）。

与 OpenAI 兼容 chat/completions 的区别：
- 请求体是 `{model, image: <dataURI>, upright, recognize_seal}`，不是 messages；
- 返回 `choices[0].message.content` 为**标准 Markdown + 版面**（实测 2.1s/页，
  360KB PNG @150dpi），比纯文本引擎更适合直接交付 EPUB。

文档级（`/v1/document-parse/jobs`，最多 500 页，有 DELETE 取消端点）留作二期，
本适配器只实现逐页，`ocr_document` 显式失败让路由器走逐页链。

Key 只从环境变量读（`MODELBEST_API_KEY`）。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import threading
import time
from typing import Any, Dict, Optional

from PIL import Image

from core.openai_compat_ocr import _shared_gate
from core.account_gate import hold_account

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.modelbest.cn/v1/document-parse"
DEFAULT_MODEL = "MiniCPM-OCR-1.0"
DEFAULT_MAX_IMAGE_SIDE = 2200
DEFAULT_RPM = 60

_REVIEW_HINTS = ("根据相关法律法规", "不予显示", "无法提供关于以下相关内容的图像")


class ModelBestOCREngine:
    """ModelBest MiniCPM-OCR 逐页 OCR（直接返回 Markdown）。"""

    engine_id = "modelbest"

    def __init__(self, api_key: Optional[str] = None,
                 api_key_env: str = "MODELBEST_API_KEY",
                 base_url: str = DEFAULT_BASE_URL,
                 model: str = DEFAULT_MODEL,
                 max_image_side: int = DEFAULT_MAX_IMAGE_SIDE,
                 rpm: float = DEFAULT_RPM,
                 # 同 xf_ocr_adapter：逐页正常 3~10s，60s 等满即判服务端不回包。
                 request_timeout: float = 60.0,
                 transient_cooldown_sec: float = 30.0,
                 max_inflight: int = 2,
                 cancel_check=None):
        self._api_key_env = api_key_env or "MODELBEST_API_KEY"
        self.api_key = (api_key or os.getenv(self._api_key_env) or "").strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).strip()
        self.model = model or DEFAULT_MODEL
        self.max_image_side = max(600, int(max_image_side or DEFAULT_MAX_IMAGE_SIDE))
        self.request_timeout = max(10.0, float(request_timeout))
        self.transient_cooldown_sec = max(0.0, float(transient_cooldown_sec))
        self._cancel_check = cancel_check
        self._gate = _shared_gate(self.engine_id, rpm)
        # 同一账号在飞页数（界面「同时上传」）。
        self.max_inflight = max(1, int(max_inflight or 1))

        self.per_page_supported = True
        self.document_level = False
        self.requires_single_worker = False
        self._fatal_error = None
        self._cooldown_until = 0.0
        self._lock = threading.Lock()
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
        if not self.api_key or not self.base_url:
            return False
        if self._fatal_error:
            return False
        return time.time() >= self._cooldown_until

    def ocr_document(self, filepath: str, page_nums: list[int],
                     assets_dir: Optional[str] = None) -> Dict:
        return {"ok": False, "pages": {}, "errors": {},
                "engine": self.engine_id,
                "error": "ModelBest 当前只接了逐页接口（文档级 jobs 为二期）"}

    def _error_result(self, error_type: str, error_code: str, error: str) -> Dict:
        return {"text": "", "confidence": 0, "words": [], "error": error,
                "error_type": error_type, "error_code": error_code,
                "engine": self.engine_id}

    def ocr_image(self, image: Any) -> Dict:
        if not self.available:
            return self._error_result("engine_unavailable", "modelbest_unavailable",
                                      "ModelBest 不可用（缺 Key / 鉴权失败 / 冷却中）")
        if self._cancel_check is not None:
            try:
                if self._cancel_check():
                    return self._error_result("cancelled", "modelbest_cancelled",
                                              "用户请求跳过/停止")
            except Exception:
                pass

        t0 = time.time()
        try:
            data_uri = self._encode(image)
        except Exception as e:
            logger.warning("ModelBest 图片编码失败: %s", e)
            return self._error_result("bad_request", "modelbest_bad_image",
                                      f"图片编码失败: {e}")

        body = {"model": self.model, "image": data_uri,
                "upright": True, "recognize_seal": False}

        self._gate.acquire()
        try:
            import requests
            # 账号闸门：同一账号最多 max_inflight 个页请求在飞。
            with hold_account(self.engine_id, "main", self.max_inflight,
                              label="单页"):
                resp = requests.post(
                    self.base_url,
                    headers={"Content-Type": "application/json",
                             "Authorization": f"Bearer {self.api_key}"},
                    json=body, timeout=self.request_timeout,
                    proxies={"http": None, "https": None})
        except Exception as e:
            self._mark_failure("network_error")
            return self._error_result("network_error", "modelbest_network",
                                      f"请求失败: {e}")

        elapsed = time.time() - t0
        status = resp.status_code
        if status in (401, 403):
            self._mark_failure("auth_error")
            return self._error_result("auth_error", f"modelbest_http_{status}",
                                      f"鉴权失败 HTTP {status}: {resp.text[:160]}")
        if status == 429:
            self._mark_failure("rate_limited")
            return self._error_result("rate_limited", "modelbest_http_429",
                                      "触发限流/额度用尽（HTTP 429）")
        if status >= 500:
            self._mark_failure("server_error")
            return self._error_result("server_error", f"modelbest_http_{status}",
                                      f"服务端错误 HTTP {status}: {resp.text[:160]}")
        if status >= 300:
            msg = (resp.text or "")[:200]
            if any(h in msg for h in _REVIEW_HINTS):
                return self._error_result(
                    "sensitive_content", f"modelbest_review_{status}",
                    f"内容审核拦截（HTTP {status}）：{msg[:120]}")
            return self._error_result("bad_request", f"modelbest_http_{status}",
                                      f"请求被拒 HTTP {status}: {msg[:160]}")

        try:
            payload = resp.json()
            choice = (payload.get("choices") or [{}])[0]
            text = ((choice.get("message") or {}).get("content") or "").strip()
            usage = payload.get("usage") or {}
        except Exception as e:
            return self._error_result("invalid_response", "modelbest_bad_json",
                                      f"响应解析失败: {e}")

        if not text:
            return self._error_result("empty_result", "modelbest_empty",
                                      "返回为空（模型未输出文字）")

        self._exit_cooldown()
        self._push_usage({"engine": self.engine_id, "model": self.model,
                          "stage": "recognize", "elapsed_sec": elapsed,
                          "prompt_tokens": usage.get("prompt_tokens"),
                          "completion_tokens": usage.get("completion_tokens"),
                          "total_tokens": usage.get("total_tokens"),
                          "status": "ok", "error_type": None, "page_num": None,
                          "extra": {"chars": len(text)}})
        # text 用作纯文本交付，md_raw 保留 Markdown 版面（标题/表格）
        return {"text": text, "md_raw": text, "confidence": 0.9, "words": [],
                "engine": self.engine_id, "elapsed_sec": round(elapsed, 3)}

    # ---------- 内部 ----------

    def _encode(self, image: Any) -> str:
        if isinstance(image, Image.Image):
            pil = image
        else:
            pil = Image.fromarray(image)
        if pil.mode not in ("RGB", "L"):
            pil = pil.convert("RGB")
        w, h = pil.size
        long_side = max(w, h)
        if long_side > self.max_image_side:
            scale = self.max_image_side / float(long_side)
            pil = pil.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                             Image.LANCZOS)
        buf = io.BytesIO()
        pil.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}"

    def _exit_cooldown(self):
        self._cooldown_until = 0.0

    def _mark_failure(self, error_type: str):
        if error_type == "auth_error":
            self._fatal_error = error_type
            logger.error("ModelBest 鉴权失败（Key 无效或已过期），本进程停用该引擎")
        elif error_type in ("rate_limited", "server_error", "network_error"):
            self._cooldown_until = time.time() + self.transient_cooldown_sec
            logger.warning("ModelBest %s，冷却 %.0f 秒", error_type,
                           self.transient_cooldown_sec)
