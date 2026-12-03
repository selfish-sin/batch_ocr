# SoMark 今日额度耗尽当日熔断 - Implementation Plan

## 执行清单

1. [x] `core/somark_cloud.py`：`quota_error` 改复用 `_seconds_until_next_local_midnight()` 长冷却到次日零点 + warning 日志（与 MinerU 同口径，无需新增字段/改 `available`）。
   → 验证：`python -m py_compile core/somark_cloud.py` OK。
2. [x] `tests/test_somark_cloud.py`：新增 3 例——当日熔断、跨天恢复、非额度错误 60s 口径、auth 永久 fatal（共 4 例）。
   → 验证：`37 passed`（somark + fallback + auto_dispatch）。
3. [x] 相关回归：现有 `test_unavailable_engine_is_skipped` 已锁死 `available=False` 的引擎被自动分发跳过，无需重复加测试。
   → 验证：扩面 `102 passed`（+ cloud_engines/document_ocr/extra_engines）。
4. [x] commit：`77e54b3` fix(somark) + `69058b1` docs(task)。无明文 Key。
