"""MiniCPM-OCR-Jev 块级 OCR 判分客户端（实验性，不接热路径）。

Jev 的 ``ternary`` 模式要求「同一块原图 + 该块文本」；整页图 + 整页文本会把
``}}}`` 误选成更优（2026-12-01 实测）。因此这里对图片尺寸/文本长度做硬拒绝，
只允许调用方传 bbox 裁剪块。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence

import requests
from PIL import Image

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.modelbest.cn/v1/chat/completions"
DEFAULT_MODEL = "MiniCPM-OCR-Jev"
DEFAULT_MAX_ITEMS = 64
CATEGORIES = frozenset({"text", "formula", "table"})
MODES = frozenset({"jev", "generic"})

# 原生实现 ``minicpm_ocr_jev`` 扩展的模型：只有它们能直接吃 jev 协议。
# 其它模型（通用 VLM）收到该扩展会当普通字段忽略 → 回自由文本 → 解析失败。
JEV_NATIVE_MODELS = frozenset({"minicpm-ocr-jev"})


def resolve_judge_mode(model: str, declared: str | None = None) -> tuple[str, str]:
    """按模型能力决定判分协议，返回 ``(mode, source)``。

    ``source`` 取值：``explicit`` / ``native_default`` / ``auto`` /
    ``auto_downgrade``（卡片声明 jev 但模型不原生支持，已自动改成 generic）。

    ★2026-12-08：jev-judge 卡把模型换成 Hy4-flash 后仍保留 ``mode=jev``，
    每次调用都拿到自由文本、报 ``invalid_response``。协议属于模型能力，
    不属于卡片偏好，所以在构建时纠正而不是让调用方自己记得改。
    """
    model_key = str(model or "").strip().lower()
    native = model_key in JEV_NATIVE_MODELS
    declared = str(declared or "").strip().lower()
    if declared == "generic":
        return "generic", "explicit"
    if declared == "jev":
        return ("jev", "explicit") if native else ("generic", "auto_downgrade")
    return ("jev", "native_default") if native else ("generic", "auto")


# generic 模式要求的返回格式；Jev 专用扩展字段对别家端点会被直接忽略，
# 不给明确指令就会拿到自由文本 → prob_yes 恒 0（2026-12-04 事故面）。
GENERIC_SCORE_PROMPT = (
    "判断下面的 OCR 文本与原图是否一致。"
    "只输出严格 JSON：{\"prob_yes\": 0~1 的浮点数}，不要任何解释。"
    "\nOCR 文本：\n"
)
GENERIC_BEST_PROMPT = (
    "下面是同一块原图的多个 OCR 候选文本。逐条判断与原图是否一致。"
    "只输出严格 JSON：{\"scores\": [每个候选 0~1 的浮点数]}，顺序与候选一致。"
    "\n候选文本：\n"
)


def models_url(base_url: str) -> str:
    """OpenAI 兼容 chat 端点 → models 端点。

    已核对官方契约：GET {base}/v1/models，Bearer 鉴权，响应
    {"object":"list","data":[{"id":"..."}]}（2026-12-04）。
    """
    url = str(base_url or "").strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url[:-len("/chat/completions")] + "/models"
    if url.endswith("/v1"):
        return url + "/models"
    return url + "/v1/models"

# 块级硬边界（不是质量判据，只防「整页被误当块」）
MAX_BLOCK_LONG_SIDE = 2000
MAX_BLOCK_PIXELS = 2_000_000
MAX_BLOCK_TEXT = 6000


class JevError(Exception):
    def __init__(self, error_type: str, message: str, status_code: int | None = None):
        super().__init__(message or error_type)
        self.error_type = error_type or "unknown"
        self.status_code = status_code


class JevInputError(ValueError):
    """输入不是块级请求（整页图/文本过长）。"""


def _image_bytes(image: Any) -> tuple[bytes, str]:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image), "png"
    if isinstance(image, (str, os.PathLike)):
        path = str(image)
        with open(path, "rb") as fh:
            return fh.read(), "png"
    raise JevInputError("image 必须是 PNG/JPEG bytes 或本地路径")


def _validate_block(image: Any, text: str) -> tuple[bytes, str]:
    if not str(text or "").strip():
        raise JevInputError("OCR 文本为空，不能评分")
    if len(text) > MAX_BLOCK_TEXT:
        raise JevInputError(
            f"文本长度 {len(text)} 超过块级上限 {MAX_BLOCK_TEXT}；Jev 只接受块级文本")
    blob, _ = _image_bytes(image)
    try:
        with Image.open(io.BytesIO(blob)) as im:
            width, height = im.size
            fmt = (im.format or "PNG").lower()
    except Exception as exc:
        raise JevInputError(f"图片无法解析：{exc}") from exc
    if max(width, height) > MAX_BLOCK_LONG_SIDE or width * height > MAX_BLOCK_PIXELS:
        raise JevInputError(
            f"图片 {width}x{height} 接近整页；Jev 只能对 bbox 裁剪块评分，"
            "整页调用会误判")
    return blob, ("jpeg" if fmt in ("jpg", "jpeg") else "png")


def _data_uri(blob: bytes, fmt: str) -> str:
    return f"data:image/{fmt};base64,{base64.b64encode(blob).decode('ascii')}"


def _parse_content(payload: dict) -> dict:
    choices = payload.get("choices") or []
    content = ((choices[0] or {}).get("message") or {}).get("content") \
        if choices else ""
    if isinstance(content, list):
        content = "".join(str(part.get("text") or "") for part in content
                          if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        raise JevError("invalid_response", "Jev 响应没有 message.content")
    try:
        parsed = json.loads(content)
    except ValueError as exc:
        raise JevError("invalid_response", f"Jev 响应不是 JSON：{content[:160]}") from exc
    return parsed if isinstance(parsed, dict) else {"results": parsed}


def _raise_http_error(resp) -> None:
    """OpenAI 兼容端点的 HTTP 错误分类（判分与拉模型共用同一口径）。"""
    if resp.status_code in (401, 403):
        raise JevError("auth_error", f"鉴权失败 HTTP {resp.status_code}",
                       resp.status_code)
    if resp.status_code == 429:
        raise JevError("rate_limited", "触发限流 HTTP 429", resp.status_code)
    if resp.status_code >= 500:
        raise JevError("server_error", f"服务端错误 HTTP {resp.status_code}",
                       resp.status_code)
    if resp.status_code >= 300:
        raise JevError("bad_request",
                       f"请求被拒 HTTP {resp.status_code}: {(resp.text or '')[:200]}",
                       resp.status_code)


def list_models(base_url: str, api_key_env: str = "MODELBEST_API_KEY",
                api_key: str = "", timeout: float = 15.0) -> List[str]:
    """列出 OpenAI 兼容端点的可选模型 ID（供前台下拉选择）。

    失败一律抛带 error_type 的 JevError；调用方据此提示用户，且不得改动
    已有卡片配置。空列表是合法结果（返回 []）。
    """
    key = (api_key or os.getenv(api_key_env) or "").strip()
    if not key:
        raise JevError("missing_api_key", f"缺少 {api_key_env}，无法拉取模型列表")
    url = models_url(base_url)
    try:
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=max(5.0, float(timeout or 15.0)),
            proxies={"http": None, "https": None})
    except requests.RequestException as exc:
        raise JevError("network_error", f"拉取模型列表失败：{exc}") from exc
    _raise_http_error(resp)
    try:
        payload = resp.json()
    except ValueError as exc:
        raise JevError("invalid_response", "模型列表响应不是 JSON") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise JevError("invalid_response", "模型列表响应缺少 data 数组")
    ids = [str(item.get("id")).strip() for item in data
           if isinstance(item, dict) and item.get("id")]
    return sorted({i for i in ids if i})


def chat_completions_url(base_url: str) -> str:
    """卡片/配置里的 base_url 归一成完整 chat 端点。

    判分卡的下拉会把 `https://api.modelbest.cn/v1` 原样带进来，直接 POST
    根路径会被网关回「404 page not found」（2026-12-04 复核同因）。
    """
    url = str(base_url or "").strip().rstrip("/") or DEFAULT_BASE_URL
    if url.endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


class JevJudgeClient:
    """OpenAI 兼容 Jev 客户端（score / score_best）。"""

    def __init__(self, api_key: str = "", api_key_env: str = "MODELBEST_API_KEY",
                 base_url: str = DEFAULT_BASE_URL, model: str = DEFAULT_MODEL,
                 request_timeout: float = 60.0, threshold: float = 0.5,
                 mode: str = "jev"):
        self.api_key = (api_key or os.getenv(api_key_env) or "").strip()
        self.api_key_env = api_key_env
        self.base_url = chat_completions_url(base_url)
        self.model = model or DEFAULT_MODEL
        self.request_timeout = max(10.0, float(request_timeout or 60.0))
        self.threshold = min(1.0, max(0.0, float(threshold or 0.5)))
        self.mode = mode if mode in MODES else "jev"
        self._lock = threading.Lock()
        self._usage_log: list[dict] = []

    @property
    def available(self) -> bool:
        return bool(self.api_key and self.base_url)

    def take_usage(self):
        with self._lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _post(self, body: dict) -> dict:
        if not self.available:
            raise JevError("missing_api_key",
                           f"缺少 {self.api_key_env}，无法调用 Jev")
        if not self.api_key:
            raise JevError("missing_api_key", "缺少 Jev API Key")
        t0 = time.time()
        try:
            resp = requests.post(
                self.base_url,
                headers={"Authorization": f"Bearer {self.api_key}",
                         "Content-Type": "application/json"},
                json=body, timeout=self.request_timeout,
                proxies={"http": None, "https": None})
        except requests.RequestException as exc:
            raise JevError("network_error", f"Jev 请求失败：{exc}") from exc
        if resp.status_code in (401, 403):
            raise JevError("auth_error", f"Jev 鉴权失败 HTTP {resp.status_code}")
        if resp.status_code == 429:
            raise JevError("rate_limited", "Jev 触发限流 HTTP 429")
        if resp.status_code >= 500:
            raise JevError("server_error", f"Jev 服务端错误 HTTP {resp.status_code}")
        if resp.status_code >= 300:
            raise JevError("bad_request",
                           f"Jev 请求被拒 HTTP {resp.status_code}: {(resp.text or '')[:200]}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise JevError("invalid_response", "Jev 响应不是 JSON") from exc
        parsed = _parse_content(payload)
        with self._lock:
            usage = payload.get("usage") or {}
            self._usage_log.append({
                "engine": "modelbest-jev", "model": self.model,
                "stage": "judge", "elapsed_sec": round(time.time() - t0, 3),
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "total_tokens": usage.get("total_tokens"),
                "status": "ok", "error_type": None, "extra": {},
            })
        return parsed

    def score(self, image: Any, text: str, category: str = "text",
              threshold: float | None = None) -> Dict[str, Any]:
        if category not in CATEGORIES:
            raise JevInputError(f"category 必须是 {sorted(CATEGORIES)}")
        threshold = self.threshold if threshold is None else min(
            1.0, max(0.0, float(threshold)))
        blob, fmt = _validate_block(image, text)
        payload_text = text
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": _data_uri(blob, fmt)}},
                {"type": "text", "text": text},
            ]}],
            "stream": False,
        }
        if self.mode == "generic":
            payload_text = GENERIC_SCORE_PROMPT + text
            body["messages"][0]["content"][1]["text"] = payload_text
        else:
            body["minicpm_ocr_jev"] = {
                "mode": "score", "category": category,
                "threshold": float(threshold),
            }
        parsed = self._post(body)
        results = parsed.get("results") or []
        first = results[0] if results and isinstance(results[0], dict) else {}
        raw_prob = parsed.get("prob_yes") if self.mode == "generic" else None
        if raw_prob is None:
            raw_prob = first.get("prob_yes")
        if raw_prob is None:
            raise JevError("invalid_response",
                           "判分响应缺少 prob_yes（换用 generic 协议或在端点返回该字段）")
        prob = float(raw_prob)
        return {
            "prob_yes": prob,
            "verdict": first.get("verdict") or parsed.get("verdict") or (
                "pass" if prob >= threshold else "reject"),
            "raw": parsed,
        }

    def score_best(self, image: Any, candidates: Sequence[str],
                   category: str = "text") -> Dict[str, Any]:
        if category not in CATEGORIES:
            raise JevInputError(f"category 必须是 {sorted(CATEGORIES)}")
        items = [str(c or "") for c in candidates]
        if not items:
            raise JevInputError("候选文本不能为空")
        if len(items) > DEFAULT_MAX_ITEMS:
            raise JevInputError(f"候选最多 {DEFAULT_MAX_ITEMS} 个")
        blob, fmt = _validate_block(image, max(items, key=len))
        payload_text = "\n\n---\n\n".join(items)
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": _data_uri(blob, fmt)}},
                {"type": "text", "text": payload_text},
            ]}],
            "stream": False,
        }
        if self.mode == "generic":
            payload_text = GENERIC_BEST_PROMPT + payload_text
            body["messages"][0]["content"][1]["text"] = payload_text
        else:
            body["minicpm_ocr_jev"] = {
                "mode": "score_best", "category": category,
                "candidates": items,
            }
        parsed = self._post(body)
        results = parsed.get("results") or []
        raw_scores = parsed.get("scores") if self.mode == "generic" else None
        if raw_scores is None:
            raw_scores = [r.get("prob_yes") for r in results
                          if isinstance(r, dict)]
        if (not isinstance(raw_scores, list) or len(raw_scores) != len(items)
                or any(s is None for s in raw_scores)):
            raise JevError("invalid_response",
                           f"候选判分需返回 {len(items)} 个 scores，实际格式不符")
        scores = [float(s) for s in raw_scores]
        verdicts = parsed.get("verdicts") or [
            r.get("verdict") for r in results if isinstance(r, dict)]
        best = max(range(len(scores)), key=scores.__getitem__) if scores else -1
        return {"best_index": best, "scores": scores, "verdicts": verdicts,
                "raw": parsed}


def resolve_card_ref(card: Optional[Dict[str, Any]],
                     cards: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把判分/复核卡上的 ``ref`` 解析成连接三要素的合并视图。

    2026-12-04 决策模型并入模型页：结构层卡 ``struct_cards.layers[]`` 是端点/
    模型/Key 环境变量的单一来源，``judge_cards[]`` 只留用途参数与可选 ref。

    - 卡上已有的非空字段优先；缺的才从被引用的结构层卡补。
    - 只复制 base_url / model / api_key_env，**绝不复制 api_key**（Key 只进 .env）。
    - 引用失效（id 不存在、层 disabled、类型不对）静默回落，不抛异常。
    - 不修改传入的 card / cards。
    """
    original = dict(card) if isinstance(card, dict) else {}
    out = dict(original)
    ref = str(out.get("ref") or "").strip()
    if not ref or not isinstance(cards, dict):
        return out
    try:
        struct = cards.get("struct_cards") or {}
        layers = struct.get("layers") if isinstance(struct, dict) else None
        if not isinstance(layers, list):
            return out
        enabled = [l for l in layers if isinstance(l, dict) and l.get("enabled", True)]
        matched = next((l for l in enabled
                        if str(l.get("id") or "").strip() == ref), None)
        # 旧结构层卡没有 id：name 兜底，但必须唯一，避免含糊引用
        if matched is None:
            by_name = [l for l in enabled
                       if str(l.get("name") or "").strip() == ref]
            if len(by_name) == 1:
                matched = by_name[0]
        if matched is None:
            return out
        for key in ("base_url", "api_key_env"):
            if not str(out.get(key) or "").strip() and matched.get(key) is not None:
                out[key] = matched[key]
        model_id = str(out.get("model_id") or "").strip()
        if not model_id:
            model_id = str(matched.get("model") or matched.get("model_id") or "").strip()
        if model_id:
            # judge_settings 读 model_id 优先；review_settings 两者都读
            out["model_id"] = model_id
            out["model"] = model_id
    except Exception:  # noqa: BLE001 — 引用解析是旁路，配置损坏不能连坐判分/复核
        return original
    return out


def judge_card(cards: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """取第一张启用的 Jev 判分卡；没有则空 dict。

    2026-12-04：judge_cards 里同时放页级复核卡（id=page-review），它只供
    core.page_review 读取，不能在这里被当成 Jev 块级判分卡生效。
    """
    for card in ((cards or {}).get("judge_cards") or []):
        if not isinstance(card, dict) or not card.get("enabled", True):
            continue
        if card.get("id") == "page-review" or card.get("type") == "page_review":
            continue
        return card
    return {}


def judge_settings(cards: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    card = resolve_card_ref(judge_card(cards), cards)
    extra = card.get("extra") or {}
    try:
        threshold = float(extra.get("threshold", card.get("threshold", 0.5)))
    except (TypeError, ValueError):
        threshold = 0.5
    model = card.get("model_id") or card.get("model") or DEFAULT_MODEL
    declared = extra.get("mode") if extra.get("mode") in MODES else None
    mode, mode_source = resolve_judge_mode(model, declared)
    return {
        "enabled": bool(card),
        "name": card.get("name") or "MiniCPM-OCR-Jev",
        "base_url": card.get("base_url") or DEFAULT_BASE_URL,
        "model": model,
        "api_key_env": (card.get("api_key_env")
                        or extra.get("api_key_env") or "MODELBEST_API_KEY"),
        "threshold": min(1.0, max(0.0, threshold)),
        "category": extra.get("category") or "text",
        "mode": mode,
        "mode_source": mode_source,
    }


def build_judge_client(cards: Optional[Dict[str, Any]] = None,
                       api_key_env: str | None = None) -> JevJudgeClient:
    """按 `model_cards.json -> judge_cards` 构建 Jev 客户端。"""
    settings = judge_settings(cards)
    if settings.get("mode_source") == "auto_downgrade":
        # 卡片写着 jev，但模型不实现 minicpm_ocr_jev 扩展：不降级就永远收不到 JSON
        logger.warning(
            "判分卡模型 %s 不支持 minicpm_ocr_jev 扩展，已自动改用 generic 协议"
            "（建议在卡片里把 mode 改成 generic）", settings["model"])
    return JevJudgeClient(
        api_key_env=api_key_env or settings["api_key_env"],
        base_url=settings["base_url"],
        model=settings["model"],
        threshold=settings["threshold"],
        mode=settings.get("mode") or "jev",
    )
