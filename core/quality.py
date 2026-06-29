"""
质量评估器
负责：给校对/翻译结果打分，发现明显异常。
"""

import re


class QualityAssessor:
    """质量评估器"""

    def assess(self, original: str, result: str, mode: str = "proofread") -> dict:
        scores = {}

        # 1. 长度合理性
        ratio = len(result) / max(len(original), 1)
        if mode == "translate":
            scores["length"] = 100 if 0.4 <= ratio <= 2.5 else max(0, 100 - abs(ratio - 1.2) * 60)
        else:
            scores["length"] = 100 if 0.7 <= ratio <= 1.5 else max(0, 100 - abs(ratio - 1.0) * 80)

        # 2. 语言检查
        chinese_ratio = len(re.findall(r"[一-鿿]", result)) / max(len(result), 1)
        if mode == "translate":
            scores["language"] = min(100, chinese_ratio * 180)
        else:
            scores["language"] = 100 if result.strip() else 0

        # 3. 空结果检查
        scores["non_empty"] = 100 if result.strip() else 0

        # 4. 格式保留：换行数量差异不要太大
        original_lines = len([l for l in original.splitlines() if l.strip()])
        result_lines = len([l for l in result.splitlines() if l.strip()])
        if original_lines == 0:
            scores["format"] = 100
        else:
            line_ratio = result_lines / original_lines
            scores["format"] = 100 if 0.4 <= line_ratio <= 2.5 else 60

        final = (
            scores["length"] * 0.3 +
            scores["language"] * 0.3 +
            scores["non_empty"] * 0.2 +
            scores["format"] * 0.2
        )

        issues = []
        for key, value in scores.items():
            if value < 70:
                issues.append(f"{key} 分数偏低: {value:.1f}")

        return {
            "score": round(final, 1),
            "details": {k: round(v, 1) for k, v in scores.items()},
            "issues": issues
        }
