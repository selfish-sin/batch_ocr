"""可插拔云引擎工厂：从 config.yaml 构建 ModelBest 适配器。

契约（与 Agent A 约定）：
    build_extra_engines(cfg) -> dict[str, Any]   # key = engine_id
- `cfg` 可传 `ocr.engines` 映射，也可传完整配置（自动下钻到 `ocr.engines`）。
- 缺 Key（环境变量为空）或 `enabled: false` 时不构建，返回空/跳过，**不抛异常**。
- engine_id 固定为 `modelbest`，落库统计按这个名字聚合。

★硅基流动（siliconflow）已于 2026-11-26 下线：单页请求 60s 读超时 → 冷却 →
熔断 → 整本被路由甩给本地逐页兜底，留着只会拖慢每一批。

Key 只从环境变量读，绝不写进 json/yaml。
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

from core.modelbest_ocr import ModelBestOCREngine

logger = logging.getLogger(__name__)


def _engines_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """兼容「完整配置」与「ocr.engines 子映射」两种入参。"""
    if not isinstance(cfg, dict):
        return {}
    ocr = cfg.get("ocr")
    if isinstance(ocr, dict) and isinstance(ocr.get("engines"), dict):
        return ocr["engines"]
    return cfg


def build_extra_engines(cfg: Dict[str, Any],
                       cancel_check=None,
                       cloud_inflight: Optional[int] = None) -> Dict[str, Any]:
    """按开关 + 环境变量构建额外云引擎；缺 Key 自动跳过。

    ``cloud_inflight`` = 同一账号同时上传任务数（界面「同时上传」），
    透传给适配器的账号闸门；None 时用适配器默认（2）。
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

    return out
