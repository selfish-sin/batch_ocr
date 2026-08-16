"""
T4 逐页规整 + outline 缓存
负责：① 逐页内容选优（ocr_md_text > words 重排 > ocr_text）+ 每页字符数（守恒基数）；
     ② 全书内容 hash 做 outline 缓存 key（re-OCR 后自动失效，纯重输出命中）。

设计约束（.zcode/plans/v2-refactor-final.md T4）：
- 缓存 key = sha256(file_path + 每页 (page_num, content_hash) 序列)
- 缓存损坏/写失败都不得阻断出书（向后兼容 C10）
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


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


def compute_cache_key(file_path: str, page_blocks: list[dict]) -> str:
    """全书内容 hash：文件路径 + 每页 (page_num, 内容 sha256) 序列。

    纯重输出（内容未变）命中；re-OCR 后任一页内容变化即失效。
    """
    h = hashlib.sha256()
    h.update(str(file_path).encode("utf-8"))
    h.update(b"\n")
    for pb in page_blocks:
        content = (pb.get("content") or "")
        page_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        h.update(f"{pb.get('page_num')}:{page_hash}\n".encode("utf-8"))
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


def save_outline_cache(cache_dir, key: str, data: dict) -> None:
    """写缓存；失败静默（缓存是加速手段，不是交付物）。"""
    try:
        p = _cache_path(cache_dir, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
