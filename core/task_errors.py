"""云端异步任务的失败分类（轮询阶段，单一出口）。

四家文档级引擎在「任务状态 = failed」时原先一律抛 ``task_failed``，把额度
耗尽、鉴权失效、内容审核全部塌缩成同一个类型：上层据此不冷却、不换 Key、
不换家，用户只看到「整本失败」而不知道是哪种资源问题（2026-12-04 审查）。

这里按服务端错误文本做一次**保守**归类：只有命中已知关键词才升级为具体
类型，其余保持 ``task_failed``——宁可少分类，也不把网络抖动误判成额度耗尽。
"""

from __future__ import annotations

import json
import re
from typing import Any

# 短时限流：必须先于额度词判定，否则 "request rate limit exceeded"
# 会按 quota_error 冷却到次日零点，整日放弃云端（2026-12-23 审查）。
_RATE_LIMIT_MARKERS = (
    "rate limit", "rate-limit", "too many requests",
    "请求过于频繁", "限流",
)
# 状态码 429 必须独立成词：裸子串会把含 429 的任务号/页号误判成限流；
# \b 视 CJK 为词字符，中文紧邻的「429错误」不算命中，属保守取舍
_RATE_LIMIT_CODE_RE = re.compile(r"\b429\b")
# 额度/计费类：命中后走「到次日零点」或 30 分钟冷却，不再反复打
_QUOTA_MARKERS = (
    "quota", "insufficient", "balance", "exceed", "limit reached",
    "额度", "余额", "欠费", "配额", "超出限制", "次数已用完",
)
# 鉴权/权限类：命中后引擎标记 fatal，本批次不再尝试该引擎
_AUTH_MARKERS = (
    "unauthorized", "invalid api key", "api key invalid", "invalid token",
    "authentication", "permission denied", "forbidden",
    "鉴权", "未授权", "token 无效", "密钥无效", "无权限",
)
# 内容审核类：不计熔断、不重试（重试也不会过）
_SENSITIVE_MARKERS = (
    "sensitive", "content policy", "violat", "unsafe content",
    "审核", "不予显示", "法律法规", "违规内容", "内容不合规",
)


def _to_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def classify_task_failure(message: Any) -> str:
    """把轮询阶段的失败文本归类成引擎错误类型。

    返回 ``quota_error`` / ``rate_limited`` / ``auth_error`` /
    ``sensitive_content`` / ``task_failed``（默认）。调用方负责保持原有异常
    类型不变，只替换 error_type。
    """
    low = _to_text(message).lower()
    if not low:
        return "task_failed"
    if (any(m in low for m in _RATE_LIMIT_MARKERS)
            or _RATE_LIMIT_CODE_RE.search(low)):
        return "rate_limited"
    if any(m in low for m in _QUOTA_MARKERS):
        return "quota_error"
    if any(m in low for m in _AUTH_MARKERS):
        return "auth_error"
    if any(m in low for m in _SENSITIVE_MARKERS):
        return "sensitive_content"
    return "task_failed"
