# 实施计划

## 切片 1：提交状态保护

- [x] 先写 `tests/test_auto_dispatch.py` 失败回归。
- [x] 在 Paddle/MinerU 客户端记录任务 ID。
- [x] 在两个文档级适配器透传提交状态。
- [x] 在 `AutoDispatchEngine` 阻止已提交空结果换家。
- [x] 运行定向、近期、全量测试。
- [x] 更新 `CONTEXT.md` 的自动分发状态约定。
- [x] 单独提交 `fix(ocr): prevent duplicate cloud submissions after uncertain result`。

## 后续切片（2026-11-26 收尾已实现前两项）

- [x] 提交级用量持久化与幂等账目 → `ocr_submissions` 表 + `Database.record_submission` 等（幂等键 UPSERT、`billing_units` 取最大值）。
- [x] 运行实例 heartbeat/lease → `owner` + `lease_until`（900s 租约、`claim_submission` 抢占、两个云端 client 在 60s 轮询心跳点 `heartbeat_submission`）。
- [x] 识别前 2.4 步 `main._recover_cloud_submissions`：按任务 ID 只取结果不重传（`fetch_submission`，恢复轮询上限 300s）。
- [ ] GUI/CLI 对「首选估算」和「实际引擎计费」的差异做明确展示（P2，未实现）。
- [ ] `document_order`（单书内部顺序）与 `lane_order`（批次分派池）在配置/GUI 上明确区分（P2，未实现）。
- [ ] 分派速度权重改按近期实测动态调整（P2，未实现）。

### P1 验证（2026-11-26 收尾）

- 新增 `tests/test_submission_ledger.py` 22 例（账本幂等/租约/心跳/取回页序/主流程收口/run_recognize 不复传）。
- 定向 OCR 回归 `224 passed`；全量 pytest `955 passed`（6 条既有 DeprecationWarning）。
- `scripts\verify.ps1 -Quick` `VERIFY OK`；`git diff --check` 通过；未调用真实 OCR 服务、未上传文档。

## 验证命令

- `python -m pytest tests/test_auto_dispatch.py tests/test_cloud_engines.py tests/test_mineru_api.py`
- `python -m pytest tests/`
- `python scripts/regress_v2.py --sample 1 --skip-baseline`（未运行：会触及回归样本/产物路径，本轮以单元/集成测试和 verify 为门禁）
- 实际验证：定向 OCR 回归 `149 passed`；全量 `922 passed, 6 warnings`；`scripts\verify.ps1 -Quick` `VERIFY OK`；`git diff --check` 通过。
