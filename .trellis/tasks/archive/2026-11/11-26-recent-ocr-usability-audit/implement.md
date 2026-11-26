# 实施计划

## 切片 1：提交状态保护

- [x] 先写 `tests/test_auto_dispatch.py` 失败回归。
- [x] 在 Paddle/MinerU 客户端记录任务 ID。
- [x] 在两个文档级适配器透传提交状态。
- [x] 在 `AutoDispatchEngine` 阻止已提交空结果换家。
- [x] 运行定向、近期、全量测试。
- [x] 更新 `CONTEXT.md` 的自动分发状态约定。
- [x] 单独提交 `fix(ocr): prevent duplicate cloud submissions after uncertain result`。

## 后续切片（本轮不实现）

- 提交级用量持久化与幂等账目。
- 运行实例 heartbeat/lease，减少 stale processing 误收口。
- GUI/CLI 对“首选估算”和“实际引擎计费”的差异做明确展示。

## 验证命令

- `python -m pytest tests/test_auto_dispatch.py tests/test_cloud_engines.py tests/test_mineru_api.py`
- `python -m pytest tests/`
- `python scripts/regress_v2.py --sample 1 --skip-baseline`（未运行：会触及回归样本/产物路径，本轮以单元/集成测试和 verify 为门禁）
- 实际验证：定向 OCR 回归 `149 passed`；全量 `922 passed, 6 warnings`；`scripts\verify.ps1 -Quick` `VERIFY OK`；`git diff --check` 通过。
