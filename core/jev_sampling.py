"""Jev 块级质量抽查（旁路，不参与识别/质量门）。

逐页 OCR 返回带 bbox 的 words 时才可用：按 sampling rate 抽块、按 bbox 裁原图、
调 Jev 判分并把 prob_yes 落库。任何异常（缺 Key/网络/判分失败/裁块失败）都
只记 WARN、返回统计，绝不让一页识别因为抽查而变 error。

不接文档级云端页：那是纯 markdown、无 bbox，整页图喂 Jev 会被客户端拒绝。
"""

from __future__ import annotations

import io
import logging
import random
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

logger = logging.getLogger(__name__)

MIN_BLOCK_TEXT = 4          # 太短的块判分无意义（标点/单字）
MAX_BLOCK_TEXT = 6000       # 与 ocr_judge 的硬上限一致
LOW_SCORE = 0.5             # 低分=建议复核；不参与质量门、不改页状态


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _as_float(value: Any, default: float, low: float = 0.0,
              high: float = 1.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, parsed))


def judge_config(config: Any, cards: Any = None) -> Dict[str, Any]:
    """读开关：卡片 enabled 唯一生效；无卡片时回落 config.yaml 的 `ocr.judge`。

    2026-12-08：旧实现只读 config.yaml，GUI 的 Jev 卡「启用」写的是
    model_cards.json → 关了也照跑（与页级复核同一类假按钮）。
    """
    ocr_cfg = config.get("ocr") if isinstance(config, dict) else None
    judge = ocr_cfg.get("judge") if isinstance(ocr_cfg, dict) else None
    judge = judge if isinstance(judge, dict) else {}
    if cards is not None:
        from core.ocr_judge import judge_card
        enabled = bool(judge_card(cards))
    else:
        enabled = _as_bool(judge.get("enabled", False))
    try:
        cap = max(0, int(judge.get("max_blocks_per_book", 20) or 0))
    except (TypeError, ValueError):
        cap = 20
    return {
        "enabled": enabled,
        "sample_rate": _as_float(judge.get("sample_rate", 0.05), 0.05),
        "max_blocks_per_book": cap,
    }


def sample_blocks(words: List[dict], rate: float = 0.05,
                  cap: int = 20, rng: Any = None) -> List[dict]:
    """从 words 里抽样块。纯函数、无副作用，便于离线单测。

    rate: 每块被抽中的概率（默认 5%）；cap: 单次最多返回几块。
    过滤掉无 bbox / 文本过短的块；按原顺序返回，保证可预期。
    """
    if not words or rate <= 0 or cap <= 0:
        return []
    draw = (rng or random).random
    picked: List[dict] = []
    for w in words:
        if not isinstance(w, dict):
            continue
        text = str(w.get("text") or "").strip()
        bbox = w.get("bbox")
        if len(text) < MIN_BLOCK_TEXT or len(text) > MAX_BLOCK_TEXT:
            continue
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        if draw() >= rate:
            continue
        picked.append({"text": text, "bbox": bbox})
        if len(picked) >= cap:
            break
    return picked


def crop_block(img: Any, bbox: List[float]) -> bytes:
    """按 bbox（原图像素坐标）裁块，返回 PNG bytes。坐标越界时自动夹紧。"""
    if isinstance(img, Image.Image):
        base = img
    elif isinstance(img, (bytes, bytearray)):
        base = Image.open(io.BytesIO(img))
    elif hasattr(img, "shape"):  # numpy 数组：单张图片输入走这条
        base = Image.fromarray(img)
    else:
        base = Image.open(img)
    w, h = base.size
    x0, y0, x1, y1 = (int(float(v)) for v in bbox)
    x0, x1 = max(0, x0), min(w, x1)
    y0, y1 = max(0, y0), min(h, y1)
    if x1 <= x0 or y1 <= y0:
        raise ValueError(f"非法 bbox {bbox}（图 {w}x{h}）")
    crop = base.crop((x0, y0, x1, y1))
    buf = io.BytesIO()
    crop.save(buf, format="PNG")
    return buf.getvalue()


def judge_and_store(client: Any, db: Any, fid: int, pn: int,
                    words: List[dict], img: Any, rate: float = 0.05,
                    cap: int = 20, category: str = "text",
                    rng: Any = None) -> Dict[str, int]:
    """抽查 + 判分 + 落库。异常全吞，返回 {scored, low, errors, sampled}。

    sampled = 本次抽中的块数（含判分失败），调用方按它扣「每本上限」预算。
    """
    stat = {"scored": 0, "low": 0, "errors": 0, "sampled": 0}
    blocks = sample_blocks(words, rate=rate, cap=cap, rng=rng)
    stat["sampled"] = len(blocks)
    for block in blocks:
        try:
            blob = crop_block(img, block["bbox"])
            res = client.score(blob, block["text"], category=category)
            prob = float(res.get("prob_yes") or 0.0)
            db.add_judge_score(fid, pn, block["text"], prob,
                               verdict=str(res.get("verdict") or ""),
                               category=category,
                               model=getattr(client, "model", ""))
            stat["scored"] += 1
            if prob < LOW_SCORE:
                stat["low"] += 1
        except Exception as exc:  # noqa: BLE001 — 判分是旁路，绝不连坐识别
            stat["errors"] += 1
            logger.warning("Jev 抽查失败 file=%s page=%s: %s", fid, pn, exc)
    return stat
