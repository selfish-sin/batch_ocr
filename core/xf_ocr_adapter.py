"""讯飞星辰 MaaS 逐页 OCR（xoppaddleocrv16，OpenAI 兼容 chat/completions）。

定位：**逐页兜底/应急**，不是文档级主引擎。原因（2026-11-25 实测两页）：

- 输入是单页图片，输出是**纯文本**——没有标题层级、没有表格结构、没有图片抽取；
  交付到 EPUB 会丢图表，所以只适合「先把文字捞回来」的场合。
- 2 页实测 1.9s / 4.0s（151KB / 361KB，150dpi），比文档级云端慢，
  但可以多 worker 并行，且额度独立。
- 限时免费至 **2026-12-31 10:00**（用户口径），过期后按官方计费。

Key 只进 .env（`XF_MAAS_API_KEY`），绝不写进 model_cards.json。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, Optional

from PIL import Image

from core.account_gate import hold_account

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions"
DEFAULT_MODEL = "xoppaddleocrv16"
DEFAULT_PROMPT = "识别图片中的全部文字，按阅读顺序输出纯文本，不要解释、不要总结。"
MAX_TOKENS = 8192

# xoppaddleocrv16 属 PaddleOCR-VL 系，会把内部定位标记（layout token）漏进正文：
# `书名<|LOC_193|><|LOC_169|><|LOC_640|>…`。2026-11-25 实测《人体解剖学》：
# p267 原始 16185 字符里 1376 个标记（剥掉后只剩 1057 字正常正文）、
# p269 原始 50161 字符里 3964 个标记。不清洗有两层后果：
# ① 95% 的文字量是坐标噪音，正文被淹没；
# ② 质量门的复读判据把 `<|LOC_nnn|>` 归一化后当正文，同一 12 字窗命中几百次
#    → 整页误判 repetition_loop → 好页被拒，还把主引擎一路推到熔断（20 分钟白跑）。
# 这类标记对纯文本交付没有任何版面价值，adapter 直接剥掉是唯一正确的落点。
_VL_MARK_RE = re.compile(r"<\|[A-Za-z0-9_]{1,24}\|>")

# 内容审核拒的稳定标识（2026-11-25 实测《倒叙的美术史》《为了多数人的现代化》）：
#   code=10040 图像/音视频违规；code=10014 文字不予显示。
# 这类 400 与「参数写错」是两种性质：审核拒是**页面属性**（换本地引擎就能识别），
# 归 bad_request 会把它算进逐页主引擎熔断——一本图集几十页连击直接把引擎打挂，
# 后面正常页全部 defer 给云端兜底（实测 5 次连击 → 99 页 pending）。
# 归 sensitive_content 后 router 不计熔断、不重试，直接换本地链。
_XF_REVIEW_CODES = frozenset({"10040", "10014"})
_XF_REVIEW_HINTS = ("根据相关法律法规", "不予显示", "无法提供关于以下相关内容的图像")


def strip_vl_marks(text: str) -> str:
    """剥掉 PaddleOCR-VL 方言的 `<|LOC_xxx|>` 结构标记，并收拢空白。"""
    if not text:
        return ""
    cleaned = _VL_MARK_RE.sub("", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


class XFOCREngine:
    """讯飞 MaaS 逐页 OCR（OpenAI 兼容）。"""

    engine_id = "xf-ocr"

    def __init__(self, api_key: Optional[str] = None,
                 base_url: str = DEFAULT_BASE_URL,
                 model: str = DEFAULT_MODEL,
                 prompt: str = DEFAULT_PROMPT,
                 # 单页超时：正常一页 3~10s；等满 60s 就是服务端不回包了。
                 # 180s 太长——一次超时要乘 page_max_retries、再乘熔断阈值才算
                 # 「这家不行」，一本千页书会按天算（2026-11-26 实测：两本大书
                 # 各卡在一个请求上，整批 40 分钟零产出）。
                 request_timeout: float = 60.0,
                 max_image_side: int = 2200,
                 transient_cooldown_sec: float = 30.0,
                 max_inflight: int = 2,
                 cancel_check=None):
        self.api_key = (api_key or os.getenv("XF_MAAS_API_KEY") or "").strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).strip()
        self.model = model or DEFAULT_MODEL
        self.prompt = prompt or DEFAULT_PROMPT
        self.request_timeout = max(10.0, float(request_timeout))
        self.max_image_side = max(600, int(max_image_side or 2200))
        self.transient_cooldown_sec = max(0.0, float(transient_cooldown_sec))
        # 同一账号在飞页数（界面「同时上传」）：真正的串行由账号闸门保证，
        # 这里的并发度受它封顶。多本书并行时共用同一把闸（按 engine_id 建键）。
        self.max_inflight = max(1, int(max_inflight or 1))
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
            # 账号闸门：同一账号最多 max_inflight 个页请求在飞——
            # 多本书并行（4 条 lane）时也不会叠加成 N×并发上传。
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
            code, msg = self._parse_error_body(resp.text)
            if code in _XF_REVIEW_CODES or any(h in msg for h in _XF_REVIEW_HINTS):
                # 页面被内容审核拦下：换本地引擎即可，别当引擎故障（不计熔断、不重试）
                logger.info("讯飞 OCR 内容审核拦截 page(HTTP %s, code=%s)，转下一引擎",
                            status, code or "-")
                return self._error_result(
                    "sensitive_content", f"xf_review_{code or status}",
                    f"内容审核拦截（HTTP {status}，code={code or '-'}）：{msg[:120]}")
            return self._error_result("bad_request", f"xf_http_{status}",
                                      f"请求被拒 HTTP {status}: {resp.text[:160]}")
        try:
            payload = resp.json()
            choice = (payload.get("choices") or [{}])[0]
            raw_text = ((choice.get("message") or {}).get("content") or "").strip()
            finish = choice.get("finish_reason")
            usage = payload.get("usage") or {}
        except Exception as e:
            return self._error_result("invalid_response", "xf_bad_json",
                                      f"响应解析失败: {e}")

        if not raw_text:
            # 模型没吐字是「这页没识别出东西」，不是服务端故障——不冷却。
            # 冷却会与路由器熔断叠加（30s 内每页都返回 engine_unavailable），
            # 把后面正常页一起拖住（2026-11-25 实测）。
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
                              "page_num": None, "extra": {"chars": len(raw_text)}})
            return self._error_result("output_truncated", "xf_truncated",
                                      f"输出被 max_tokens={MAX_TOKENS} 截断（{len(raw_text)} 字）")

        # 剥 PaddleOCR-VL 结构标记后再交质量门/落库（见 _VL_MARK_RE 注释）
        text = strip_vl_marks(raw_text)
        marks = len(_VL_MARK_RE.findall(raw_text))
        if not text:
            return self._error_result("empty_result", "xf_marks_only",
                                      f"输出只有结构标记（{marks} 个），没有正文")

        self._exit_cooldown()
        self._push_usage({"engine": self.engine_id, "model": self.model,
                          "stage": "recognize", "elapsed_sec": elapsed,
                          "prompt_tokens": usage.get("prompt_tokens"),
                          "completion_tokens": usage.get("completion_tokens"),
                          "total_tokens": usage.get("total_tokens"),
                          "status": "ok", "error_type": None, "page_num": None,
                          "extra": {"chars": len(text), "raw_chars": len(raw_text),
                                    "vl_marks": marks}})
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

    @staticmethod
    def _parse_error_body(body: str) -> tuple[str, str]:
        """从 {"error":{"code":10040,"message":"…"}} 里取出 (code, message)。

        非 JSON / 结构不符时返回 ("", 原文)，调用方按提示词兜底判断。
        """
        text = (body or "").strip()
        try:
            payload = json.loads(text)
        except Exception:
            return "", text
        err = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(err, dict):
            return "", text
        return str(err.get("code") or ""), str(err.get("message") or "")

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
