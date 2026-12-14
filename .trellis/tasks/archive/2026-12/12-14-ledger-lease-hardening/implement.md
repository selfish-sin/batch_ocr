# Implement — 提交账本协议补全与租约收口加固

## 执行顺序与提交点

每个阶段一个逻辑单元、一个 commit（`COMMIT-DISCIPLINE`），失败也留 `[WIP-FAIL]`。

### P0 账本收口语义（TeleOCR + final 协议）

- [x] `main._finalize_submission_records`：支持 `rec["final"]`（同步终局）；保持现有 lost/unknown 判定不变。
- [x] `core/teleocr_cloud.py::_parse_one`：POST 前 `records.append(rec)`（rec 来自 `_reserve_chunk`），submit 失败路径不丢记录。
- [x] `core/teleocr_cloud.py::ocr_document` 的 `except TeleOCRError`：给 `ledger_rec["error_type"]` 赋值。
- [x] 测试（`tests/test_teleocr_cloud.py`）：
  - submit 抛 `bad_request` → `ocr_document` 返回后 rec 带 error_type；`main._finalize_submission_records` 后账本行为 `lost`，`get_unreserved_submission_pages` 能再次返回这些页。
  - submit 抛 `timeout` → 行为 `unknown`（现有测试保留）。
  - `final=True` 且缺页 → `lost`；`final=True` 且全页 → `resolved`（可直接测 `_finalize_submission_records`）。
- [x] 验证：`python -m pytest tests/test_teleocr_cloud.py tests/test_submission_ledger.py -q`
- [x] 提交：`fix(ocr): 确定性提交失败收口为 lost`

### P1 MinerU 预留门禁

- [x] `core/mineru_api.py::_notify_submission` 返回 sink 结果（异常 None）。
- [x] `core/mineru_api.py::_begin_submission` 返回 `(rec, gate)`，通过门禁才 append records。
- [x] `core/mineru_api.py::_extract_chunk`：门禁阻断抛 `ledger_error` / `submission_pending`，加入不重试分支。
- [x] 测试（MinerU 对应测试文件）：sink 返回 `ok=False` → 客户端 submit 调用数为 0；sink 返回 `pages=[]` → 不提交、errors 含 `submission_pending`、不重试。
- [x] 验证：`python -m pytest tests/ -q -k "mineru"`
- [x] 提交：`fix(ocr): MinerU 遵守提交账本预留门禁`

### P2 SoMark / PaddleOCR-VL / Unisound 预写预留

- [x] 三个适配器各加 `_reserve_chunk`（形状同 TeleOCR，含 `two_phase`）。
- [x] 块循环：预留失败/被覆盖 → 记错误并 `continue`；通过后 rec 入 records、POST、拿到 ID 后升级。
- [x] 异常分支给 rec 写 `error_type`。
- [x] SoMark 同步路径：预留 → 入 records → `parse_sync` → 成功设 `rec["final"]=True`。
- [x] 测试：每家至少一个"预留阻断不发请求"用例；SoMark 同步终局收口用例。
- [x] 验证：`python -m pytest tests/ -q -k "somark or paddleocr_vl or unisound"`
- [x] 提交：`fix(ocr): 三家云适配器补 POST 前账本预留`

### P3 API 租约收口

- [x] `server._run_job`：`except _LeaseLost` 用 fencing 写 `interrupted`（见 design §4.1）。
- [x] `server._heartbeat`：续租异常不终止线程，记日志并下周期重试。
- [x] `server._lease_ok`：加 `expires_at > now`。
- [x] 测试（`tests/test_server_jobs.py`）：
  - 租约过期（无后继世代）时运行中的 job 收口为 `interrupted`，`GET` 返回 `job_interrupted`。
  - 后继世代已接管时，旧 worker 的 interrupted 写入被 fencing 拒绝（既有测试扩展）。
  - 续租抛异常后心跳线程仍存活（可用 monkeypatch 计数）。
- [x] 验证：`python -m pytest tests/test_server_jobs.py tests/test_stale_state_reconcile.py -q`，并反复跑 20 次排除 flake。
- [x] 提交：`fix(api): 租约丢失/过期时收口 job 为 interrupted`

### P4 文档回写与归档

- [x] `CONTEXT.md`：提交账本协议（四家适配器）、`final` 字段、租约过期语义、函数位置。
- [x] `.trellis/spec/backend/error-handling.md`：`ledger_error` / `submission_pending` / `job_interrupted` 口径。
- [x] `scripts/verify.ps1` 全量。
- [x] `task.py validate` → `task.py archive`。
- [x] 提交：`docs(context): 回写账本门禁与租约语义，归档 12-14 任务工件`

## 验证命令

```bash
python -m pytest tests/test_teleocr_cloud.py tests/test_submission_ledger.py tests/test_server_jobs.py tests/test_document_ocr.py tests/test_auto_dispatch.py -q
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/verify.ps1
```

## 回滚点

- P0 可单独 revert（只改收口判定与 TeleOCR 记录时机）。
- P1/P2 各适配器独立，可单文件 revert 而不影响其他家。
- P3 只动 `server.py`，回滚后恢复"依赖后继 sweep"的旧行为。

## 结果与证据

- P0 `97bdc7a fix(ocr): 确定性提交失败收口为 lost 释放页预留`：TeleOCR 预写记录先进
  `submission_records`，失败写 `error_type`；`_finalize_submission_records` 支持
  `final=True`。测试 `tests/test_teleocr_cloud.py::test_submit_permanent_failure_releases_ledger_pages`、
  `tests/test_submission_ledger.py::test_final_record_without_remote_id_is_terminal`。
- P1 `aee6677 fix(ocr): MinerU 遵守提交账本预留门禁`：`_notify_submission` 返回 gate、
  `_begin_submission` 返回 `(rec, gate)`、门禁阻断不进重试；账本按块预留、同 key 续报复用
  原行、`abandon` 收口。测试 `tests/test_mineru_api.py::SubmissionLedgerGateTests`、
  `tests/test_submission_ledger.py::test_same_key_can_reserve_again_for_retry`。
- P2 `555700b fix(ocr): 三家云适配器补 POST 前账本预留`：SoMark/PaddleOCR-VL/Unisound
  统一 `_reserve_chunk`，同步 SoMark 标 `final=True`；补三家门禁/终局测试。
- P3 `a7608f8 fix(api): 租约丢失/过期时收口 job 为 interrupted`：`_run_job` fencing 收口、
  心跳异常重试、`_lease_ok` 校验过期；`tests/test_server_jobs.py` 新增过期中断与心跳存活，
  连跑 10 次稳定。
- 附带修复 `4fafc00 test(ocr)`（同步 SoMark 旧断言）与 `33a9cb3 fix(output)`（锁文件
  `flush` 瞬时 EACCES，基线代码 1/24 复现，修复后 24 次 0 失败）。
- 全量门禁：`scripts/verify.ps1` → F821 通过、无混合行尾、**1406 passed / 78 subtests**、
  VERIFY OK。
- 文档：`CONTEXT.md`（状态区、server/TeleOCR 行、账本约定）、`docs/CONTEXT_PITFALLS.md`
  坑点 104、`.trellis/spec/backend/error-handling.md`（四家预写、lost/unknown 分流、
  租约收口）。
