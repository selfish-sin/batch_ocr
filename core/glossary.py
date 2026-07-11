"""
术语表管理
负责：加载 glossary/default.yaml，强制统一专业术语。
"""

from pathlib import Path
import yaml


class GlossaryManager:
    """术语表管理器"""

    def __init__(self, glossary_file=None):
        self.glossary_file = glossary_file
        self.terms = []
        if glossary_file and Path(glossary_file).exists():
            self.load(glossary_file)

    def load(self, glossary_file):
        """加载YAML术语表"""
        with open(glossary_file, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        self.terms = data.get("terms", [])

    def to_prompt_text(self, max_chars=2000) -> str:
        """转成适合放进AI提示词的文本（裁剪到max_chars，避免撑爆prompt）"""
        if not self.terms:
            return ""
        lines = []
        total = 0
        for item in self.terms:
            en = item.get("en") or item.get("source") or ""
            zh = item.get("zh") or item.get("target") or ""
            if en and zh:
                line = f"- {en} => {zh}"
                lines.append(line)
                total += len(line) + 1
                if total > max_chars:
                    lines.append(f"... (还有 {len(self.terms) - len(lines)} 条术语，已省略)")
                    break
        return "\n".join(lines)

    def to_prompt_text_for_text(self, source_text: str, max_terms=80) -> str:
        """只提取source_text中出现的术语，智能匹配。避免全量注入撑爆prompt"""
        if not self.terms or not source_text:
            return ""
        source_lower = source_text.lower()
        matched = []
        for item in self.terms:
            en = item.get("en") or item.get("source") or ""
            zh = item.get("zh") or item.get("target") or ""
            if not (en and zh):
                continue
            # 术语在原文中出现（不区分大小写精确匹配）
            if en.lower() in source_lower:
                matched.append((en, zh))
                if len(matched) >= max_terms:
                    break
        if not matched:
            return ""
        lines = [f"- {en} => {zh}" for en, zh in matched]
        return "\n".join(lines)

    def apply(self, text: str) -> str:
        """对AI结果做强制替换"""
        if not text:
            return text
        result = text
        for item in self.terms:
            target = item.get("zh") or item.get("target")
            if not target:
                continue
            for wrong in item.get("wrong_translations", []):
                result = result.replace(wrong, target)
        return result
