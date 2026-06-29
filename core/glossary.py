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

    def to_prompt_text(self) -> str:
        """转成适合放进AI提示词的文本"""
        if not self.terms:
            return ""
        lines = []
        for item in self.terms:
            en = item.get("en") or item.get("source") or ""
            zh = item.get("zh") or item.get("target") or ""
            if en and zh:
                lines.append(f"- {en} => {zh}")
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
