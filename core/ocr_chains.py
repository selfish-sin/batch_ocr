"""OCR 引擎链配置的单一事实源（2026-12-09）。

把「写在 config.yaml 里的内容」与「按当前主引擎/引擎实例解析出来的链」拆成
两层：ChainConfig 是静态配置，ResolvedChains 是运行时结果。GUI 与 CLI 都通过
本模块读取，避免各自拼链导致前后漂移。

边界：
- 本模块只读写 config.yaml；不写 model_cards.json / .env / 按书 manifest。
- 不实现引擎行为，不改 router 的兜底语义；只负责把配置翻译成链。
- `xf-ocr` 这类「写在 lane_order 但 document_level=False」的项归入 inert，
  不静默丢弃（2026-12-09 代码复核发现的实际问题）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from core.engine_lanes import (
    AUTO_POOL_ORDER,
    LEGACY_CARD_IDS,
    RETIRED_CARDS,
    auto_is_document_level,
    canonical_card_id,
    card_engine_id,
)
from core.runtime_paths import writable_root

logger = logging.getLogger(__name__)

# ── 默认值（与 main.py:3334 / core/engine_lanes.py:505-510 同源）─────────────
DEFAULT_FALLBACK_ORDER: tuple[str, ...] = ("somark-ocr", "xiaomi-ocr", "rapid-ocr")
DEFAULT_DISPATCH_ORDER: tuple[str, ...] = tuple(AUTO_POOL_ORDER)
DEFAULT_MAX_LANES = 4
DEFAULT_MINERU_FALLBACK = True

# fallback_order 短名 → 卡片 id（main.py:3673-3679 的别名表集中到这里）
CARD_ALIASES: dict[str, str] = {
    "glm": "glm-ocr",
    "mineru": "mineru-ocr",
    "xiaomi": "xiaomi-ocr",
    "hunyuan": "hunyuan-ocr",
    "rapid": "rapid-ocr",
    "somark": "somark-ocr",
    "paddleocr-vl": "paddleocr-vl-1.8",
    **LEGACY_CARD_IDS,
}
# auto_dispatch 的别名多一个 u2-ocr → unisound（main.py:3634-3639）
AUTO_ALIASES: dict[str, str] = {**CARD_ALIASES, "u2-ocr": "unisound"}

# 卡片 id → 落库引擎 id（预览模式没有 engine_map 时用）
_CARD_ENGINE_IDS: dict[str, str] = {
    "mineru-ocr": "mineru",
    "paddleocr-vl-1.8": "paddleocr-vl",
    "paddleocr-vl-1.6": "paddleocr-vl",
    "somark-ocr": "somark",
    "teleocr-parse": "teleocr-parse",
    "unisound": "unisound",
    "xiaomi-ocr": "xiaomi",
    "rapid-ocr": "rapid",
    "xf-ocr": "xf-ocr",
    "modelbest-ocr": "modelbest",
    "deepseek-ocr": "deepseek",
    "paddleocr": "paddleocr",
}
# 有文档级提交恢复能力的引擎 id（与 main._submission_engines 的过滤口径一致）。
# 供体检/恢复脚本引用，避免各处硬编码一份集合后漂移。
RECOVERABLE_SUBMISSION_ENGINES: frozenset[str] = frozenset(
    {"mineru", "somark", "paddleocr-vl", "unisound", "teleocr-parse"})

# 允许写到 config.yaml 的 enabled 键（键名须与 main._create_ocr_router 读取的
# 引擎段名一致：讯飞段是 xf_ocr，不是 xf）
ENABLED_ENGINE_KEYS: tuple[str, ...] = (
    "paddleocr", "rapid", "mineru", "deepseek", "modelbest",
    "paddleocr_vl", "somark", "xiaomi", "teleocr", "unisound", "xf_ocr",
)

# 字段 → config.yaml 里的点分路径
KEY_MAP: dict[str, tuple[str, ...]] = {
    "fallback_order": ("ocr", "engines", "fallback_order"),
    "dispatch_order": ("ocr", "engines", "auto_dispatch", "lane_order"),
    "max_lanes": ("ocr", "engines", "auto_dispatch", "max_lanes"),
    "mineru_fallback": ("ocr", "engines", "mineru", "fallback"),
    "failure_threshold": ("ocr", "circuit_breaker", "failure_threshold"),
    "cooldown_seconds": ("ocr", "circuit_breaker", "cooldown_seconds"),
    "max_cooldown_seconds": ("ocr", "circuit_breaker", "max_cooldown_seconds"),
    "quality_failure_limit": ("ocr", "circuit_breaker", "quality_failure_limit"),
    "document_fallback_wait_seconds": ("ocr", "document_fallback_wait_seconds"),
    "document_fallback_min_pages": ("ocr", "document_fallback_min_pages"),
    "quality_gate_enabled": ("ocr", "quality_gate", "enabled"),
}


# ── 数据结构 ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Diagnostic:
    """配置问题：不阻塞启动，但 GUI/体检必须显示。"""
    code: str
    message: str
    card_id: str = ""


@dataclass(frozen=True)
class InertEntry:
    """写在配置里但运行时不会用到的项。"""
    card_id: str
    reason: str


@dataclass(frozen=True)
class ChainPolicy:
    failure_threshold: int = 5
    cooldown_seconds: float = 30.0
    max_cooldown_seconds: float = 300.0
    quality_failure_limit: int = 20
    document_fallback_wait_seconds: float = 120.0
    document_fallback_min_pages: int = 50
    quality_gate_enabled: bool = True


@dataclass(frozen=True)
class ChainConfig:
    """config.yaml 里写了什么——不含任何运行时派生结果。"""
    fallback_order: tuple[str, ...] = DEFAULT_FALLBACK_ORDER
    dispatch_order: tuple[str, ...] = DEFAULT_DISPATCH_ORDER
    max_lanes: int = DEFAULT_MAX_LANES
    enabled: Mapping[str, bool] = field(default_factory=dict)
    mineru_fallback: bool = DEFAULT_MINERU_FALLBACK
    policy: ChainPolicy = field(default_factory=ChainPolicy)
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True)
class ChainEntry:
    """链上的一项；engine 为 None 表示 GUI 预览（未构建引擎实例）。"""
    card_id: str
    engine_id: str
    engine: Any = None
    role: str = ""


@dataclass(frozen=True)
class ResolvedChains:
    """按当前主引擎与引擎实例解析出的四段链。"""
    dispatch: tuple[ChainEntry, ...] = ()
    early_document: tuple[ChainEntry, ...] = ()
    local_page: tuple[ChainEntry, ...] = ()
    post_document: tuple[ChainEntry, ...] = ()
    inert: tuple[InertEntry, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()

    def ids(self, chain: str) -> tuple[str, ...]:
        return tuple(e.card_id for e in getattr(self, chain, ()))


@dataclass(frozen=True)
class SaveResult:
    ok: bool
    message: str = ""
    backup_path: str = ""


# ── 读取 ────────────────────────────────────────────────────────────────────

def _config_path(path: Optional[str | os.PathLike[str]] = None) -> Path:
    return Path(path) if path else Path(str(writable_root())) / "config.yaml"


def _as_id_list(value: Any) -> Optional[tuple[str, ...]]:
    if not isinstance(value, (list, tuple)):
        return None
    return tuple(str(v).strip() for v in value if str(v).strip())


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _get_path(cfg: Any, path: Iterable[str]) -> Any:
    cur = cfg
    for key in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(key)
    return cur


def chain_config_from_mapping(
    ocr_eng_cfg: Optional[Mapping[str, Any]],
    *,
    circuit_breaker_cfg: Optional[Mapping[str, Any]] = None,
    document_fallback_wait_seconds: Optional[float] = None,
    quality_gate_enabled: Optional[bool] = None,
) -> ChainConfig:
    """从已在内存里的配置字典构造 ChainConfig。

    main._create_ocr_router 的调用方（CLI、GUI 按书 router、单测）都传字典进来，
    不能强制它再读磁盘文件——否则测试/按书配置会被真实 config.yaml 覆盖。
    """
    engines = ocr_eng_cfg if isinstance(ocr_eng_cfg, Mapping) else {}
    ocr: dict[str, Any] = {
        "circuit_breaker": circuit_breaker_cfg if isinstance(circuit_breaker_cfg, Mapping) else {},
        "document_fallback_wait_seconds": document_fallback_wait_seconds,
        "document_fallback_min_pages": None,
        "quality_gate": {"enabled": quality_gate_enabled},
    }
    # 未传的参数用 ChainPolicy 默认，不让 None 污染策略解析。
    ocr = {k: v for k, v in ocr.items() if v is not None}
    ocr["quality_gate"] = {"enabled": quality_gate_enabled} if quality_gate_enabled is not None else {}
    return _chain_config_from_data(engines, ocr)


def _chain_config_from_data(
    engines: Mapping[str, Any],
    ocr: Mapping[str, Any],
    *,
    diagnostics: Optional[list[Diagnostic]] = None,
) -> ChainConfig:
    """把 ocr.engines / ocr 两个字典翻译成 ChainConfig（读取与写后校验共用）。"""
    diagnostics = list(diagnostics or [])

    raw_fallback = engines.get("fallback_order")
    fallback = _as_id_list(raw_fallback)
    if fallback is None:
        if raw_fallback is not None:
            diagnostics.append(Diagnostic("invalid_fallback_order",
                                          "fallback_order 不是列表，已回退默认值"))
        fallback = DEFAULT_FALLBACK_ORDER
    fallback = tuple(CARD_ALIASES.get(cid, cid) for cid in fallback)

    auto_dispatch = engines.get("auto_dispatch")
    auto_dispatch = auto_dispatch if isinstance(auto_dispatch, Mapping) else {}
    raw_dispatch = auto_dispatch.get("lane_order") or auto_dispatch.get("document_order")
    dispatch = _as_id_list(raw_dispatch)
    if dispatch is None:
        if raw_dispatch is not None:
            diagnostics.append(Diagnostic("invalid_lane_order",
                                          "lane_order 不是列表，已回退默认池"))
        dispatch = DEFAULT_DISPATCH_ORDER
    dispatch = tuple(AUTO_ALIASES.get(cid, cid) for cid in dispatch)

    for label, seq in (("fallback_order", fallback), ("lane_order", dispatch)):
        seen: set[str] = set()
        for cid in seq:
            if cid in seen:
                diagnostics.append(Diagnostic("duplicate_card", f"{label} 重复项：{cid}", cid))
            seen.add(cid)
            if cid in RETIRED_CARDS:
                diagnostics.append(Diagnostic("retired_card", f"{label} 含退役卡：{cid}", cid))

    enabled: dict[str, bool] = {}
    for key in ENABLED_ENGINE_KEYS:
        section = engines.get(key) if isinstance(engines, Mapping) else None
        if isinstance(section, Mapping) and "enabled" in section:
            enabled[key] = bool(section.get("enabled"))

    cb = ocr.get("circuit_breaker") or {}
    qg = ocr.get("quality_gate") or {}
    cb = cb if isinstance(cb, Mapping) else {}
    qg = qg if isinstance(qg, Mapping) else {}
    mineru = engines.get("mineru") if isinstance(engines, Mapping) else None
    mineru_fallback = bool((mineru or {}).get("fallback", DEFAULT_MINERU_FALLBACK)) \
        if isinstance(mineru, Mapping) else DEFAULT_MINERU_FALLBACK

    policy = ChainPolicy(
        failure_threshold=max(1, _as_int(cb.get("failure_threshold"), 5)),
        cooldown_seconds=max(0.0, _as_float(cb.get("cooldown_seconds"), 30.0)),
        max_cooldown_seconds=max(0.0, _as_float(cb.get("max_cooldown_seconds"), 300.0)),
        quality_failure_limit=max(1, _as_int(cb.get("quality_failure_limit"), 20)),
        document_fallback_wait_seconds=max(
            0.0, _as_float(ocr.get("document_fallback_wait_seconds"), 120.0)),
        document_fallback_min_pages=max(
            0, _as_int(ocr.get("document_fallback_min_pages"), 50)),
        quality_gate_enabled=bool(qg.get("enabled", True)),
    )

    return ChainConfig(
        fallback_order=fallback,
        dispatch_order=dispatch,
        max_lanes=max(0, _as_int(auto_dispatch.get("max_lanes"), DEFAULT_MAX_LANES)),
        enabled=enabled,
        mineru_fallback=mineru_fallback,
        policy=policy,
        diagnostics=tuple(diagnostics),
    )


def load_chain_config(config_path: Optional[str | os.PathLike[str]] = None) -> ChainConfig:
    """从 config.yaml 读取链配置；缺字段/非法值回落默认，不要求用户迁移。"""
    import yaml  # noqa: PLC0415 — 只在读取配置时用

    path = _config_path(config_path)
    diagnostics: list[Diagnostic] = []
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 — 配置损坏要回显，不能静默用空配置
        logger.warning("读取 OCR 链配置失败，使用默认值：%s", exc)
        diagnostics.append(Diagnostic("config_unreadable", f"config.yaml 读取失败：{exc}"))
        cfg = {}

    ocr = cfg.get("ocr") if isinstance(cfg, Mapping) else {}
    ocr = ocr if isinstance(ocr, Mapping) else {}
    engines = ocr.get("engines") if isinstance(ocr, Mapping) else {}
    engines = engines if isinstance(engines, Mapping) else {}
    return _chain_config_from_data(engines, ocr, diagnostics=diagnostics)


# ── 解析 ────────────────────────────────────────────────────────────────────

def _find_card(cards: Any, card_id: str) -> Optional[dict[str, Any]]:
    if not isinstance(cards, Mapping):
        return None
    cid = canonical_card_id(card_id)
    for card in cards.get("visual_cards") or []:
        if isinstance(card, Mapping) and canonical_card_id(card.get("id")) == cid:
            return dict(card)
    return None


def _engine_pair(engine_map: Optional[Mapping[str, Any]], card_id: str) -> tuple[str, Any]:
    if not engine_map:
        return "", None
    hit = engine_map.get(canonical_card_id(card_id))
    if isinstance(hit, (tuple, list)) and len(hit) >= 2:
        return str(hit[0]), hit[1]
    return "", None


def _preview_engine_id(card_id: str, card: Optional[dict[str, Any]]) -> str:
    bound = card_engine_id(card) if card else ""
    cid = canonical_card_id(card_id)
    return bound or _CARD_ENGINE_IDS.get(cid, cid)


def _is_document_level(card_id: str, card: Optional[dict[str, Any]], engine: Any) -> bool:
    return bool(auto_is_document_level(card_id, card, engine))


def _append_unique(entries: list[ChainEntry], entry: ChainEntry) -> None:
    if any(e.engine_id == entry.engine_id for e in entries):
        return
    entries.append(entry)


def resolve_chains(
    cfg: ChainConfig,
    *,
    primary_card_id: Optional[str] = None,
    primary_engine: Any = None,
    engine_map: Optional[Mapping[str, Any]] = None,
    cards: Optional[Mapping[str, Any]] = None,
) -> ResolvedChains:
    """按主引擎与引擎实例解析四段链。

    engine_map 为 None 时是 GUI 预览模式：用卡片能力提示判定文档级，
    没有引擎实例的结果必须标注「预览」，不能当成实际生效链。
    """
    diagnostics = list(cfg.diagnostics)
    inert: list[InertEntry] = []
    preview = engine_map is None
    primary_card_id = canonical_card_id(primary_card_id) if primary_card_id else None

    # 主引擎是否文档级：CLI 传实例最准；预览只能用卡片能力提示。
    if primary_engine is None and engine_map and primary_card_id:
        _, primary_engine = _engine_pair(engine_map, primary_card_id)
    if primary_engine is None and primary_card_id:
        primary_card = _find_card(cards, primary_card_id)
        if primary_card or primary_card_id in _CARD_ENGINE_IDS:
            primary_doc_level = _is_document_level(primary_card_id, primary_card, None)
        else:
            primary_doc_level = False
            diagnostics.append(Diagnostic(
                "primary_unknown", "主引擎未知，后置文档链按非文档级预览"))
    else:
        primary_doc_level = bool(getattr(primary_engine, "document_level", False))

    early: list[ChainEntry] = []
    local: list[ChainEntry] = []
    for cid in cfg.fallback_order:
        if cid in RETIRED_CARDS:
            inert.append(InertEntry(cid, "退役引擎"))
            continue
        if primary_card_id and cid == primary_card_id:
            inert.append(InertEntry(cid, "主引擎自身，不重复进兜底链"))
            continue
        card = _find_card(cards, cid)
        eid, engine = _engine_pair(engine_map, cid)
        if engine_map is not None and not eid:
            inert.append(InertEntry(cid, "未构建成功（缺 Key / 无适配器 / 已禁用）"))
            continue
        if not eid and preview:
            eid = _preview_engine_id(cid, card)
        entry = ChainEntry(cid, eid or cid, engine, role="")
        if _is_document_level(cid, card, engine):
            entry = ChainEntry(entry.card_id, entry.engine_id, engine, "early_document")
            _append_unique(early, entry)
        else:
            entry = ChainEntry(entry.card_id, entry.engine_id, engine, "local_page")
            _append_unique(local, entry)

    # router 末尾会自动补 Rapid（core/ocr_router.py:265-273）；这里保持同一口径。
    if not any(e.engine_id == "rapid" for e in local):
        rapid_eid, rapid_engine = _engine_pair(engine_map, "rapid-ocr")
        if rapid_eid or (preview and not cards):
            local.append(ChainEntry("rapid-ocr", rapid_eid or "rapid", rapid_engine, "local_page"))

    dispatch: list[ChainEntry] = []
    for cid in cfg.dispatch_order:
        if cid in RETIRED_CARDS:
            inert.append(InertEntry(cid, "退役引擎，不进自动分发池"))
            continue
        card = _find_card(cards, cid)
        eid, engine = _engine_pair(engine_map, cid)
        if engine_map is not None and not eid:
            inert.append(InertEntry(cid, "未构建成功（缺 Key / 无适配器 / 已禁用）"))
            continue
        if not _is_document_level(cid, card, engine):
            inert.append(InertEntry(cid, "逐页/本地引擎，不能进自动分发链"))
            continue
        if not eid and preview:
            eid = _preview_engine_id(cid, card)
        _append_unique(dispatch, ChainEntry(cid, eid or cid, engine, "dispatch"))

    post: list[ChainEntry] = []
    if cfg.mineru_fallback and not primary_doc_level:
        mineru_eid, mineru_engine = _engine_pair(engine_map, "mineru-ocr")
        if engine_map is not None and not mineru_eid:
            inert.append(InertEntry("mineru-ocr", "后置文档兜底未构建（缺 Key / 已禁用）"))
        else:
            post.append(ChainEntry(
                "mineru-ocr", mineru_eid or "mineru", mineru_engine, "post_document"))

    if preview:
        diagnostics.append(Diagnostic(
            "preview_mode", "GUI 预览：未构建引擎实例，实际批次以 CLI 解析为准"))

    return ResolvedChains(
        dispatch=tuple(dispatch),
        early_document=tuple(early),
        local_page=tuple(local),
        post_document=tuple(post),
        inert=tuple(inert),
        diagnostics=tuple(diagnostics),
    )


def local_page_card_ids(
    cfg: Optional[ChainConfig] = None,
    *,
    cards: Optional[Mapping[str, Any]] = None,
) -> tuple[str, ...]:
    """给 GUI 用的本地逐页链 id（替代 gui.py 的硬编码 _LOCAL_OCR_FALLBACK）。"""
    spec = cfg or load_chain_config()
    return resolve_chains(spec, cards=cards).ids("local_page")


# ── 写入 ────────────────────────────────────────────────────────────────────

def _literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, (list, tuple)):
        return json.dumps([str(v) for v in value], ensure_ascii=False)
    return json.dumps(str(value), ensure_ascii=False)


def _split_comment(rest: str) -> str:
    m = re.search(r"\s+#.*$", rest)
    return m.group(0) if m else ""


def _apply_patch(lines: list[str], path: tuple[str, ...], literal: str) -> bool:
    """行式替换一个点分路径的值；块状列表的旧续行一并删除。保留行尾注释。"""
    stack: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = re.match(r"^(\s*)([A-Za-z_][\w-]*)\s*:(.*)$", line)
        if not m:
            continue
        indent, key, rest = m.group(1), m.group(2), m.group(3)
        level = len(indent)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, key))
        if tuple(k for _, k in stack) != path:
            continue
        lines[idx] = f"{indent}{key}: {literal}{_split_comment(rest)}"
        j = idx + 1
        while j < len(lines) and re.match(r"^\s+-\s", lines[j]):
            lines.pop(j)
        return True
    return False


def save_chain_config(
    new: ChainConfig,
    config_path: Optional[str | os.PathLike[str]] = None,
) -> SaveResult:
    """只把变化的已知键写回 config.yaml；写前备份、写前自检、写后校验。

    失败时目标文件逐字节不变；成功返回备份路径。不写 model_cards.json / .env。
    """
    import yaml  # noqa: PLC0415 — 只在写配置时用

    path = _config_path(config_path)
    try:
        original = path.read_text(encoding="utf-8")
        current = load_chain_config(path)
        patches: list[tuple[tuple[str, ...], str]] = []

        values: dict[str, Any] = {
            "fallback_order": new.fallback_order,
            "dispatch_order": new.dispatch_order,
            "max_lanes": new.max_lanes,
            "mineru_fallback": new.mineru_fallback,
            "failure_threshold": new.policy.failure_threshold,
            "cooldown_seconds": new.policy.cooldown_seconds,
            "max_cooldown_seconds": new.policy.max_cooldown_seconds,
            "quality_failure_limit": new.policy.quality_failure_limit,
            "document_fallback_wait_seconds": new.policy.document_fallback_wait_seconds,
            "document_fallback_min_pages": new.policy.document_fallback_min_pages,
            "quality_gate_enabled": new.policy.quality_gate_enabled,
        }
        for field_name, key_path in KEY_MAP.items():
            old_value = getattr(current, field_name, None) \
                if field_name in ("fallback_order", "dispatch_order", "max_lanes", "mineru_fallback") \
                else getattr(current.policy, field_name, None)
            if old_value != values[field_name]:
                patches.append((key_path, _literal(values[field_name])))

        for key, value in new.enabled.items():
            if key not in ENABLED_ENGINE_KEYS or current.enabled.get(key) == value:
                continue
            patches.append((("ocr", "engines", key, "enabled"), _literal(value)))

        if not patches:
            return SaveResult(True, "无变更")

        lines = original.splitlines()
        for key_path, literal in patches:
            if not _apply_patch(lines, key_path, literal):
                return SaveResult(False, f"配置里未找到 {'.'.join(key_path)}，未写入")
        new_text = "\n".join(lines) + "\n"

        parsed = yaml.safe_load(new_text) or {}
        for key_path, literal in patches:
            expected = json.loads(literal) if literal.startswith("[") else None
            if expected is None:
                if literal in ("true", "false"):
                    expected = literal == "true"
                else:
                    try:
                        expected = int(literal) if re.fullmatch(r"-?\d+", literal) else float(literal)
                    except ValueError:
                        expected = literal.strip('"')
            actual = _get_path(parsed, key_path)
            if actual != expected:
                return SaveResult(False, f"写入后校验失败：{'.'.join(key_path)} 未生效，已放弃")

        # 只有改默认 config.yaml 才把备份放进 output/logs/；
        # 显式传入外部/临时 config_path（如单测 tmp_path）时落目标同级目录，
        # 避免每次跑 pytest 往真实 output/logs/ 堆积 config.backup_*.yaml。
        default_cfg = _config_path(None).resolve()
        if path.resolve() == default_cfg:
            backup_dir = Path(str(writable_root())) / "output" / "logs"
        else:
            backup_dir = path.parent
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = backup_dir / f"config.backup_{stamp}.yaml"
        shutil.copy2(path, backup)

        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".ocr_chains_", suffix=".yaml")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(new_text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, path)
        except Exception:  # noqa: BLE001 — 临时文件清理后回显错误
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return SaveResult(True, f"已写入 {len(patches)} 项", str(backup))
    except Exception as exc:  # noqa: BLE001 — 写配置失败应回显而不是崩界面
        logger.warning("保存 OCR 链配置失败：%s", exc)
        return SaveResult(False, str(exc))
