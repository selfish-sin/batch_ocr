"""轮询阶段失败分类（2026-12-04 审查修复）。"""

from core.task_errors import classify_task_failure


class TestClassifyTaskFailure:
    def test_quota_words(self):
        for text in ("今日额度已用完", "insufficient balance", "quota exceeded",
                     "账户余额不足"):
            assert classify_task_failure(text) == "quota_error", text

    def test_auth_words(self):
        for text in ("invalid api key", "鉴权失败", "token 无效",
                     "permission denied"):
            assert classify_task_failure(text) == "auth_error", text

    def test_sensitive_words(self):
        for text in ("content policy violation", "内容审核未通过",
                     "根据相关法律法规不予显示"):
            assert classify_task_failure(text) == "sensitive_content", text

    def test_unknown_stays_task_failed(self):
        for text in ("", None, "unknown", "internal server error", {"foo": 1}):
            assert classify_task_failure(text) == "task_failed", text

    def test_dict_payload_is_scanned(self):
        assert classify_task_failure({"code": 402, "msg": "额度不足"}) == "quota_error"

    def test_rate_limit_beats_quota_words(self):
        """限流文案同时命中 exceed/quota 时按 rate_limited 短冷却，不误判次日零点耗尽。"""
        for text in ("request rate limit exceeded", "429 quota limit reached",
                     "请求过于频繁，超出限制"):
            assert classify_task_failure(text) == "rate_limited", text
