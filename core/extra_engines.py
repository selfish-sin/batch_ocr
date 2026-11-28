"""可插拔云引擎工厂：从 config.yaml 构建逐页云适配器。

契约（与 Agent A 约定）：
    build_extra_engines(cfg) -> dict[str, Any]   # key = engine_id
- `cfg` 可传 `ocr.engines` 映射，也可传完整配置（自动下钻到 `ocr.engines`）。
- 缺 Key（环境变量为空）或 `enabled: false` 时不构建，返回空/跳过，**不抛异常**。
- engine_id 落库统计按这个名字聚合。

★旧 siliconflow 逐页引擎 2026-11-26 因 60s 读超时 → 冷却 → 熔断下线；
2026-11-28 复评后以同平台的 deepseek-ai/DeepSeek-OCR 重新接入（engine_id=`deepseek`，
p50 3.3s / p95 7.3s），复用 OpenAICompatOCREngine，不新造适配器。

Key 只从环境变量读，绝不写进 json/yaml。
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

from core.modelbest_ocr import ModelBestOCREngine
from core.unisound_async_adapter import DEFAULT_BASE_URL as _US_BASE
from core.unisound_async_adapter import DEFAULT_MODEL as _US_MODEL
from core.unisound_async_adapter import UnisoundAsyncEngine
from core.openai_compat_ocr import OpenAICompatOCREngine

logger = logging.getLogger(__name__)


def _engines_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """兼容「完整配置」与「ocr.engines 子映射」两种入参。"""
    if not isinstance(cfg, dict):
        return {}
    ocr = cfg.get("ocr")
    if isinstance(ocr, dict) and isinstance(ocr.get("engines"), dict):
        return ocr["engines"]
    return cfg


def _card_for_engine(cards: Optional[Dict[str, Any]], engine_id: str) -> Dict[str, Any]:
    """找``extra.engine == engine_id``的卡片（自建卡靠它绑定引擎）。"""
    if not isinstance(cards, dict):
        return {}
    for c in (cards.get("visual_cards") or []):
        if not isinstance(c, dict):
            continue
        extra = c.get("extra") or {}
        if str(extra.get("engine") or "").strip() == engine_id:
            return c
    return {}


def _card_override(cards: Optional[Dict[str, Any]], card_id: str) -> Dict[str, Any]:
    """取卡片上用户可编辑的运行时参数（模型/地址/提示词）。

    界面「编辑模型」里改的 model_id / base_url / extra.prompt 要能真正生效，
    所以卡片优先、config.yaml 只作缺省。只认非空值，空值不覆盖。
    """
    if not isinstance(cards, dict):
        return {}
    card = None
    for c in (cards.get("visual_cards") or []):
        if isinstance(c, dict) and (c.get("id") or "").strip() == card_id:
            card = c
            break
    if card is None:
        return {}
    extra = card.get("extra") or {}
    out: Dict[str, Any] = {}
    # 界面上的限速字段叫 QPM（每分钟请求数），适配器参数叫 rpm：
    # 同一单位，两种键名都认，否则界面上改限速对这张卡等于没改。
    rpm_val = extra.get("rpm")
    if rpm_val in (None, ""):
        rpm_val = extra.get("qpm")
    for key, val in (
        ("model", card.get("model_id")),
        ("base_url", card.get("base_url") or extra.get("base_url")),
        ("prompt", extra.get("prompt")),
        ("rpm", rpm_val),
        ("strip_marks", extra.get("strip_marks")),
        ("max_image_side", extra.get("max_image_side")),
        ("request_timeout", extra.get("request_timeout")),
    ):
        if val not in (None, ""):
            out[key] = val
    return out


def build_extra_engines(cfg: Dict[str, Any],
                       cancel_check=None,
                       cloud_inflight: Optional[int] = None,
                       cards: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """按开关 + 环境变量构建额外云引擎；缺 Key 自动跳过。

    ``cloud_inflight`` = 同一账号同时上传任务数（界面「同时上传」），
    透传给适配器的账号闸门；None 时用适配器默认（2）。
    ``cards`` = model_cards.json 内容；传了就让卡片上的 model/base_url/prompt
    等覆盖 config.yaml 缺省值，使「模型配置」页的修改真正生效。
    """
    engines_cfg = _engines_cfg(cfg)
    out: Dict[str, Any] = {}
    max_inflight = max(1, int(cloud_inflight or 2))

    # ── ModelBest MiniCPM-OCR（逐页，直接出 Markdown）──
    mb_cfg = engines_cfg.get("modelbest") or {}
    if isinstance(mb_cfg, dict) and mb_cfg and mb_cfg.get("enabled", True):
        env_name = mb_cfg.get("api_key_env") or "MODELBEST_API_KEY"
        api_key = (os.getenv(env_name) or "").strip()
        if not api_key:
            logger.info("ModelBest OCR 未配置 %s，跳过", env_name)
        else:
            try:
                out["modelbest"] = ModelBestOCREngine(
                    api_key=api_key,
                    api_key_env=env_name,
                    base_url=mb_cfg.get("base_url") or "",
                    model=mb_cfg.get("model") or "MiniCPM-OCR-1.0",
                    max_image_side=int(mb_cfg.get("max_image_side", 2200) or 2200),
                    rpm=float(mb_cfg.get("rpm", 60) or 60),
                    request_timeout=float(mb_cfg.get("request_timeout", 60) or 60),
                    max_inflight=max_inflight,
                    cancel_check=cancel_check,
                )
            except Exception as exc:
                logger.error("ModelBest OCR 构建失败: %s", exc, exc_info=True)

    # ── DeepSeek-OCR（硅基流动，逐页 OpenAI 兼容）──
    ds_cfg = engines_cfg.get("deepseek") or {}
    if isinstance(ds_cfg, dict) and ds_cfg and ds_cfg.get("enabled", True):
        env_name = ds_cfg.get("api_key_env") or "SILICONFLOW_EVAL_KEY"
        api_key = (os.getenv(env_name) or "").strip()
        if not api_key:
            logger.info("DeepSeek-OCR 未配置 %s，跳过", env_name)
        else:
            # 卡片优先（界面上能改的 model/base_url/prompt），config 兜底
            ov = _card_override(cards, "deepseek-ocr")
            try:
                out["deepseek"] = OpenAICompatOCREngine(
                    engine_id="deepseek",
                    api_key=api_key,
                    api_key_env=env_name,
                    base_url=ov.get("base_url") or ds_cfg.get("base_url") or "",
                    model=ov.get("model") or ds_cfg.get("model") or "deepseek-ai/DeepSeek-OCR",
                    prompt=ov.get("prompt") or ds_cfg.get("prompt") or "<image>\nFree OCR.",
                    max_tokens=int(ds_cfg.get("max_tokens", 4096) or 4096),
                    max_image_side=int(ov.get("max_image_side")
                                       or ds_cfg.get("max_image_side", 2200) or 2200),
                    rpm=float(ov.get("rpm") or ds_cfg.get("rpm", 60) or 60),
                    request_timeout=float(ov.get("request_timeout")
                                          or ds_cfg.get("request_timeout", 60) or 60),
                    strip_marks=bool(ov.get("strip_marks",
                                            ds_cfg.get("strip_marks", True))),
                    max_inflight=max_inflight,
                    cancel_check=cancel_check,
                )
            except Exception as exc:
                logger.error("DeepSeek-OCR 构建失败: %s", exc, exc_info=True)

    # ── 云知声异步文档解析（u2-flash，文档级）──
    # 链路：上传 → 建任务 → 轮询 → 取 json（按页回填）。模型 id 必须是账号
    # 开通的那个：本账号 u2-flash 可用，u2-ocr/u2 返回 100105（未开通）。
    us_cfg = engines_cfg.get("unisound") or {}
    if isinstance(us_cfg, dict) and us_cfg.get("enabled", True):
        env_name = us_cfg.get("api_key_env") or "U2OCR_API_KEY"
        api_key = (os.getenv(env_name) or "").strip()
        if not api_key:
            logger.info("Unisound 文档解析未配置 %s，跳过", env_name)
        else:
            card = _card_for_engine(cards, "unisound")
            try:
                out["unisound"] = UnisoundAsyncEngine(
                    api_key=api_key,
                    api_key_env=env_name,
                    base_url=(card.get("base_url") or us_cfg.get("base_url")
                              or _US_BASE),
                    model=(card.get("model_id") or (card.get("extra") or {}).get("model")
                           or us_cfg.get("model") or _US_MODEL),
                    chunk_pages=int(us_cfg.get("chunk_pages", 100) or 100),
                    rpm=float(us_cfg.get("rpm", 20) or 20),
                    request_timeout=float(us_cfg.get("request_timeout", 60) or 60),
                    task_timeout=float(us_cfg.get("task_timeout", 600) or 600),
                    poll_interval=float(us_cfg.get("poll_interval", 3) or 3),
                    cancel_check=cancel_check,
                )
            except Exception as exc:
                logger.error("Unisound 文档解析引擎构建失败: %s", exc, exc_info=True)

    return out
