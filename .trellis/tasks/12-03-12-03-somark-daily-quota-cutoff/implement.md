# SoMark 今日额度耗尽当日熔断 - Implementation Plan

## 执行清单

1. [ ] `core/somark_cloud.py`：新增 `_quota_deadline` 字段；`_mark_failure("quota_error")` 改当日熔断 + warning 日志；`available` 按本地日期比较。
   → 验证：`python -m pytest tests/test_somark_cloud.py -q`
2. [ ] `tests/test_somark_cloud.py`：新增 3 例——当日熔断、跨天恢复、非额度错误口径不变。
   → 验证：`python -m pytest tests/test_somark_cloud.py tests/test_somark_fallback.py -q`
3. [ ] 相关回归：自动分发/救援链在熔断期不调用 SoMark（若有现成测试可扩，否则用 `_idle_reason(engine)` 单测验证）。
   → 验证：`python -m pytest tests/test_somark_cloud.py tests/test_somark_fallback.py tests/test_auto_dispatch.py -q`
4. [ ] commit（单一逻辑单元）。
   → 验证：`git diff --stat` 确认范围，commit message `fix(somark): 今日额度耗尽当日熔断，跨天自动恢复`。
