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


class JevJudgeClient:
    """OpenAI 兼容 Jev 客户端（score / score_best）。"""

    def __init__(self, api_key: str = "", api_key_env: str = "MODELBEST_API_KEY",
                 base_url: str = DEFAULT_BASE_URL, model: str = DEFAULT_MODEL,
                 request_timeout: float = 60.0, threshold: float = 0.5):
        self.api_key = (api_key or os.getenv(api_key_env) or "").strip()
        self.api_key_env = api_key_env
        self.base_url = (base_url or DEFAULT_BASE_URL).strip()
        self.model = model or DEFAULT_MODEL
        self.request_timeout = max(10.0, float(request_timeout or 60.0))
        self.threshold = min(1.0, max(0.0, float(threshold or 0.5)))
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
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": _data_uri(blob, fmt)}},
                {"type": "text", "text": text},
            ]}],
            "minicpm_ocr_jev": {
                "mode": "score", "category": category,
                "threshold": float(threshold),
            },
            "stream": False,
        }
        parsed = self._post(body)
        results = parsed.get("results") or []
        first = results[0] if results and isinstance(results[0], dict) else {}
        prob = float(first.get("prob_yes") or 0.0)
        return {
            "prob_yes": prob,
            "verdict": first.get("verdict") or ("pass" if prob >= threshold else "reject"),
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
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": _data_uri(blob, fmt)}},
                {"type": "text", "text": "\n\n---\n\n".join(items)},
            ]}],
            "minicpm_ocr_jev": {
                "mode": "score_best", "category": category,
                "candidates": items,
            },
            "stream": False,
        }
        parsed = self._post(body)
        results = parsed.get("results") or []
        scores = [float((r or {}).get("prob_yes") or 0.0) for r in results]
        verdicts = parsed.get("verdicts") or [r.get("verdict") for r in results]
        best = max(range(len(scores)), key=scores.__getitem__) if scores else -1
        return {"best_index": best, "scores": scores, "verdicts": verdicts,
                "raw": parsed}


def judge_card(cards: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """取第一张启用的决策卡；没有则空 dict。"""
    for card in ((cards or {}).get("judge_cards") or []):
        if isinstance(card, dict) and card.get("enabled", True):
            return card
    return {}


def judge_settings(cards: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    card = judge_card(cards)
    extra = card.get("extra") or {}
    try:
        threshold = float(extra.get("threshold", card.get("threshold", 0.5)))
    except (TypeError, ValueError):
        threshold = 0.5
    return {
        "enabled": bool(card),
        "name": card.get("name") or "MiniCPM-OCR-Jev",
        "base_url": card.get("base_url") or DEFAULT_BASE_URL,
        "model": card.get("model_id") or card.get("model") or DEFAULT_MODEL,
        "api_key_env": (card.get("api_key_env")
                        or extra.get("api_key_env") or "MODELBEST_API_KEY"),
        "threshold": min(1.0, max(0.0, threshold)),
        "category": extra.get("category") or "text",
    }


def build_judge_client(cards: Optional[Dict[str, Any]] = None,
                       api_key_env: str | None = None) -> JevJudgeClient:
    """按 `model_cards.json -> judge_cards` 构建 Jev 客户端。"""
    settings = judge_settings(cards)
    return JevJudgeClient(
        api_key_env=api_key_env or settings["api_key_env"],
        base_url=settings["base_url"],
        model=settings["model"],
        threshold=settings["threshold"],
    )
