"""通用 OpenAI 兼容逐页 OCR 适配器（`/chat/completions` + `image_url`）。

定位：把「同一套 chat/completions 协议」的云厂商收进一个可参数化引擎，
新增一家（硅基流动 / 其他兼容网关）只改 config.yaml，不再复制适配器。

关键设计：
- **进程内按 engine_id 共享 RPM 令牌桶**：多线程/多实例领同一份配额，
  避免各自按 rpm 发车、合起来把账号打成 429（2026-11-25 实测硅基流动）。
- `strip_marks=True` 复用 xf 适配器的 `strip_vl_marks`：PaddleOCR-VL 系模型
  会把 `<|LOC_n|>` 结构标记漏进正文，不剥会把正文淹没、并让质量门误判复读。
- 错误语义严格按交接书 §1.3，不新造类型名。

Key 只从环境变量读，绝不写进任何 json/yaml。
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

from core.xf_ocr_adapter import _VL_MARK_RE, strip_vl_marks
from core.account_gate import hold_account

logger = logging.getLogger(__name__)

DEFAULT_PROMPT = "OCR:"
DEFAULT_MAX_TOKENS = 4096
DEFAULT_MAX_IMAGE_SIDE = 2200
DEFAULT_RPM = 60

# 内容审核拒的稳定提示（与 xf 适配器同口径）：属于页面属性，不计熔断、不重试。
_REVIEW_CODES = frozenset({"10040", "10014"})
_REVIEW_HINTS = ("根据相关法律法规", "不予显示", "无法提供关于以下相关内容的图像")

# DeepSeek-OCR 实测：部分密页会退化成 `}}}` 复读，直到 max_tokens 用尽。
# 判据保守，宁可漏判：短页不参与；只有「字符种类极少」或「同一行占半壁」
# 才判退化。正常正文/表格不会命中（2026-12-01 探针，见任务 research）。
_DEGENERATE_TAIL_CHARS = 2000
_DEGENERATE_MIN_CHARS = 200
_DEGENERATE_UNIQUE_RATIO = 0.05
_DEGENERATE_LINE_RATIO = 0.5
_DEGENERATE_MIN_LINES = 10


def is_degenerate_output(text: str) -> bool:
    """输出是否疑似模型复读（如满页 `}}}`）。只做保守判定。"""
    if len(text or "") < _DEGENERATE_MIN_CHARS:
        return False
    sample = text[-_DEGENERATE_TAIL_CHARS:]
    lines = [line.strip() for line in sample.splitlines() if line.strip()]
    counts: Dict[str, int] = {}
    for line in lines:
        counts[line] = counts.get(line, 0) + 1
    line_ratio = (max(counts.values()) / len(lines)) if lines else 1.0
    # 表格/目录的字符集也很小，但行内容各不相同：不能只凭 unique_ratio 定罪。
    if (len(set(sample)) / max(1, len(sample)) < _DEGENERATE_UNIQUE_RATIO
            and not (len(lines) >= _DEGENERATE_MIN_LINES
                     and line_ratio <= _DEGENERATE_LINE_RATIO)):
        return True
    return len(lines) >= _DEGENERATE_MIN_LINES and line_ratio > _DEGENERATE_LINE_RATIO


class _RpmGate:
    """进程内共享的匀速节流器（按 rpm 间隔排队，多线程共用一份配额）。"""

    def __init__(self, rpm: float):
        self._interval = 60.0 / max(1.0, float(rpm or DEFAULT_RPM))
        self._next = 0.0
        self._lock = threading.Lock()

    def acquire(self):
        with self._lock:
            now = time.time()
            wait = self._next - now
            if wait > 0:
                time.sleep(wait)
                now = time.time()
            self._next = max(now, self._next) + self._interval


_RPM_GATES: Dict[str, _RpmGate] = {}
_RPM_GATES_LOCK = threading.Lock()


def _shared_gate(engine_id: str, rpm: float) -> _RpmGate:
    with _RPM_GATES_LOCK:
        gate = _RPM_GATES.get(engine_id)
        if gate is None:
            gate = _RpmGate(rpm)
            _RPM_GATES[engine_id] = gate
        return gate


class OpenAICompatOCREngine:
    """OpenAI 兼容 chat/completions 逐页 OCR。"""

    def __init__(self, engine_id: str, api_key: Optional[str] = None,
                 api_key_env: str = "", base_url: str = "",
                 model: str = "", prompt: str = DEFAULT_PROMPT,
                 max_tokens: int = DEFAULT_MAX_TOKENS,
                 max_image_side: int = DEFAULT_MAX_IMAGE_SIDE,
                 rpm: float = DEFAULT_RPM, strip_marks: bool = True,
                 # 同 xf_ocr_adapter：逐页正常 3~10s，60s 等满即判服务端不回包。
                 # 180s 会让「超时×重试×熔断阈值」把一本书拖成按天算。
                 request_timeout: float = 60.0,
                 transient_cooldown_sec: float = 30.0,
                 max_inflight: int = 2,
                 cancel_check=None):
        self.engine_id = (engine_id or "openai-compat").strip()
        self._api_key_env = api_key_env or ""
        self.api_key = (api_key or os.getenv(self._api_key_env) or "").strip()
        self.base_url = (base_url or "").strip()
        self.model = model or self.engine_id
        self.prompt = prompt or DEFAULT_PROMPT
        self.max_tokens = max(256, int(max_tokens or DEFAULT_MAX_TOKENS))
        self.max_image_side = max(600, int(max_image_side or DEFAULT_MAX_IMAGE_SIDE))
        self.strip_marks = bool(strip_marks)
        self.request_timeout = max(10.0, float(request_timeout))
        self.transient_cooldown_sec = max(0.0, float(transient_cooldown_sec))
        self._cancel_check = cancel_check
        self._gate = _shared_gate(self.engine_id, rpm)
        # 同一账号在飞页数：多本书并行时共用一把按 engine_id 建的闸。
        self.max_inflight = max(1, int(max_inflight or 1))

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
        if not self.api_key or not self.base_url:
            return False
        if self._fatal_error:
            return False
        return time.time() >= self._cooldown_until

    def ocr_document(self, filepath: str, page_nums: list[int],
                     assets_dir: Optional[str] = None) -> Dict:
        return {"ok": False, "pages": {}, "errors": {},
                "engine": self.engine_id,
                "error": f"{self.engine_id} 是逐页引擎，不提供整本 OCR"}

    def _error_result(self, error_type: str, error_code: str, error: str) -> Dict:
        return {"text": "", "confidence": 0, "words": [], "error": error,
                "error_type": error_type, "error_code": error_code,
                "engine": self.engine_id}

    def ocr_image(self, image: Any) -> Dict:
        if not self.available:
            return self._error_result("engine_unavailable", f"{self.engine_id}_unavailable",
                                      f"{self.engine_id} 不可用（缺 Key / 鉴权失败 / 冷却中）")
        if self._cancel_check is not None:
            try:
                if self._cancel_check():
                    return self._error_result("cancelled", f"{self.engine_id}_cancelled",
                                              "用户请求跳过/停止")
            except Exception:
                pass

        t0 = time.time()
        try:
            b64, mime = self._encode(image)
        except Exception as e:
            logger.warning("%s 图片编码失败: %s", self.engine_id, e)
            return self._error_result("bad_request", f"{self.engine_id}_bad_image",
                                      f"图片编码失败: {e}")

        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": self.prompt},
                {"type": "image_url",
                 "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]}],
            "stream": False,
            "max_tokens": self.max_tokens,
            "temperature": 0,
        }

        # 进程内共享 RPM：多线程一起排队，避免合起来撞 429
        self._gate.acquire()
        try:
            import requests
            # 账号闸门：同一账号最多 max_inflight 个页请求在飞（界面「同时上传」）。
            # 多个 lane 各自读同一本书时，并发不会叠加成 N 倍。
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
            return self._error_result("network_error", f"{self.engine_id}_network",
                                      f"请求失败: {e}")

        elapsed = time.time() - t0
        status = resp.status_code
        if status in (401, 403):
            self._mark_failure("auth_error")
            return self._error_result("auth_error", f"{self.engine_id}_http_{status}",
                                      f"鉴权失败 HTTP {status}: {resp.text[:160]}")
        if status == 429:
            self._mark_failure("rate_limited")
            return self._error_result("rate_limited", f"{self.engine_id}_http_429",
                                      "触发限流/额度用尽（HTTP 429）")
        if status >= 500:
            self._mark_failure("server_error")
            return self._error_result("server_error", f"{self.engine_id}_http_{status}",
                                      f"服务端错误 HTTP {status}: {resp.text[:160]}")
        if status >= 300:
            code, msg = self._parse_error_body(resp.text)
            if code in _REVIEW_CODES or any(h in msg for h in _REVIEW_HINTS):
                logger.info("%s 内容审核拦截(HTTP %s, code=%s)，转下一引擎",
                            self.engine_id, status, code or "-")
                return self._error_result(
                    "sensitive_content", f"{self.engine_id}_review_{code or status}",
                    f"内容审核拦截（HTTP {status}，code={code or '-'}）：{msg[:120]}")
            return self._error_result("bad_request", f"{self.engine_id}_http_{status}",
                                      f"请求被拒 HTTP {status}: {resp.text[:160]}")

        try:
            payload = resp.json()
            choice = (payload.get("choices") or [{}])[0]
            raw_text = ((choice.get("message") or {}).get("content") or "").strip()
            finish = choice.get("finish_reason")
            usage = payload.get("usage") or {}
        except Exception as e:
            return self._error_result("invalid_response", f"{self.engine_id}_bad_json",
                                      f"响应解析失败: {e}")

        if not raw_text:
            return self._error_result("empty_result", f"{self.engine_id}_empty",
                                      "返回为空（模型未输出文字）")
        degenerate = is_degenerate_output(raw_text)
        if degenerate or finish == "length":
            # 先判复读再判截断：DeepSeek 的 `}}}` 复读会把 max_tokens 用尽，
            # 旧文案「输出被截断」会把排查方向引到「调大 max_tokens」（错误方向）。
            if degenerate:
                error_type = "degenerate_output"
                error_code = f"{self.engine_id}_degenerate"
                if finish == "length":
                    message = f"模型复读（{len(raw_text)} 字，最大 token 已用尽）"
                else:
                    message = f"模型复读（{len(raw_text)} 字，finish_reason={finish}）"
                logger.warning("%s 输出退化: %s", self.engine_id, message)
            else:
                error_type = "output_truncated"
                error_code = f"{self.engine_id}_truncated"
                message = (f"输出被 max_tokens={self.max_tokens} 截断"
                           f"（{len(raw_text)} 字）")
            self._push_usage({"engine": self.engine_id, "model": self.model,
                              "stage": "recognize", "elapsed_sec": elapsed,
                              "prompt_tokens": usage.get("prompt_tokens"),
                              "completion_tokens": usage.get("completion_tokens"),
                              "total_tokens": usage.get("total_tokens"),
                              "status": "error", "error_type": error_type,
                              "page_num": None, "extra": {"chars": len(raw_text)}})
            return self._error_result(error_type, error_code, message)

        marks = len(_VL_MARK_RE.findall(raw_text))
        text = strip_vl_marks(raw_text) if self.strip_marks else raw_text
        if not text:
            return self._error_result("empty_result", f"{self.engine_id}_marks_only",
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
            logger.error("%s 鉴权失败（Key 无效或已过期），本进程停用该引擎", self.engine_id)
        elif error_type in ("rate_limited", "server_error", "network_error"):
            self._cooldown_until = time.time() + self.transient_cooldown_sec
            logger.warning("%s %s，冷却 %.0f 秒", self.engine_id, error_type,
                           self.transient_cooldown_sec)
