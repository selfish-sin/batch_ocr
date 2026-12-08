"""
T4 逐页规整 + outline 缓存
负责：① 逐页内容选优（ocr_md_text > words 重排 > ocr_text）+ 每页字符数（守恒基数）；
     ② 全书内容 hash 做 outline 缓存 key（re-OCR 后自动失效，纯重输出命中）。

设计约束（.zcode/plans/v2-refactor-final.md T4）：
- 缓存 key = sha256(file_path + 每页 (page_num, content_hash) 序列 + 结构层配置指纹)
- 缓存损坏/写失败都不得阻断出书（向后兼容 C10）
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

# 降级结果缓存的保留时长：LLM 瞬时故障（网络/额度/配错 key）导致的
# glm_headings/single_chapter 兜底不该被永久记住——当天重输出复用它省 LLM，
# 超时（服务多半已恢复）当 miss 重新尝试结构恢复。正常结果不过期。
DEGRADED_CACHE_TTL_SEC = 6 * 3600

# outline 规则指纹版本：**改提示词 / 证据模板 / 质检阈值后必须 +1**。
# 2026-12-04 审查发现：旧 key 只含「页内容 + 结构层连接指纹」，改
# prompts/structure_system.md 或 _MIN_HIT_RATE 之类规则后，页文本没变就命中
# 旧大纲，等于规则改了不生效（用户以为改了，出的还是旧书）。
OUTLINE_RULES_VERSION = 2


def _outline_rules_signature() -> str:
    """提示词内容 + 规则版本 → outline 缓存 key 的规则分量。

    提示词资产读不到时用固定串兜底（不能让缓存 key 计算阻断出书）。
    """
    h = hashlib.sha256()
    h.update(f"outline-rules-v{OUTLINE_RULES_VERSION}".encode("utf-8"))
    try:
        from core.prompts import get as _get_prompt
        h.update(_get_prompt("structure_system").encode("utf-8"))
    except Exception:
        h.update(b"prompt-unavailable")
    return h.hexdigest()


def polish_page_blocks(page_blocks: list[dict]) -> list[dict]:
    """逐页选优 + 补 char_count（守恒基数）。

    输入已是 _collect_page_blocks 归一化的 blocks（md>text 已保证）；
    这里补一层 words_json 重排兜底（md/text 都空但词框在的页面），
    并给每页标 char_count。
    """
    polished: list[dict] = []
    for pb in page_blocks:
        p = dict(pb)
        if not p.get("is_error"):
            content = (p.get("content") or "").strip()
            # PDF 附件/交换元数据页（Anna's Archive 末页那类）：英文说明 + JSON、
            # 中文极少。整页剔除，否则会原样进正文并被当公式（2026-12-08 实测）。
            if p.get("engine") == "pdf_text":
                from core.text_utils import is_source_meta_page
                if is_source_meta_page(content):
                    p["content"] = ""
                    p["char_count"] = 0
                    polished.append(p)
                    continue
            if not content:
                words = p.get("words_json")
                if words:
                    try:
                        from core.text_utils import words_to_markdown
                        content = (words_to_markdown(words) or "").strip()
                    except Exception:
                        content = ""
                p["content"] = content
        p["char_count"] = len(p.get("content") or "")
        polished.append(p)
    return polished


def compute_cache_key(file_path: str, page_blocks: list[dict],
                      structure_signature: str = "") -> str:
    """全书内容 hash：文件路径 + 每页 (page_num, 内容 sha256) 序列 + 结构层指纹。

    纯重输出（内容未变、结构层配置未变）命中；re-OCR 后任一页内容变化、
    或结构层模型/端点/参数变化（signature 变化）即失效。

    structure_signature 可选且默认空串——旧调用方（仅传内容）的 key 不变；
    指纹由 providers.struct_signature 计算，绝不含 api_key。
    """
    h = hashlib.sha256()
    h.update(str(file_path).encode("utf-8"))
    h.update(b"\n")
    for pb in page_blocks:
        content = (pb.get("content") or "")
        page_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        h.update(f"{pb.get('page_num')}:{page_hash}\n".encode("utf-8"))
    h.update(structure_signature.encode("utf-8"))
    # 规则分量：提示词/质检规则变化时让旧 outline 失效（见 OUTLINE_RULES_VERSION）
    h.update(_outline_rules_signature().encode("utf-8"))
    return h.hexdigest()


def _cache_path(cache_dir, key: str) -> Path:
    return Path(cache_dir) / f"{key}.json"


def load_outline_cache(cache_dir, key: str) -> dict | None:
    """读缓存；缺失/损坏都返回 None（损坏当 miss，重跑不阻断）。"""
    try:
        p = _cache_path(cache_dir, key)
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def outline_cache_usable(data, now=None) -> bool:
    """缓存条目是否可直接复用。

    正常结果永久有效；降级条目（degraded=true）只在 TTL 内有效——内容没变
    就不必每次重输出都烧 LLM（2026-08-27），但故障恢复后要给重试机会。
    缺时间戳的降级条目不可信（旧格式/被手改），当 miss 重跑。
    """
    if not isinstance(data, dict):
        return False
    if not data.get("degraded"):
        return True
    saved = data.get("saved_epoch")
    try:
        age = (now if now is not None else time.time()) - float(saved)
    except (TypeError, ValueError):
        return False
    return 0 <= age <= DEGRADED_CACHE_TTL_SEC


def save_outline_cache(cache_dir, key: str, data: dict) -> None:
    """写缓存；失败静默（缓存是加速手段，不是交付物）。"""
    try:
        p = _cache_path(cache_dir, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
