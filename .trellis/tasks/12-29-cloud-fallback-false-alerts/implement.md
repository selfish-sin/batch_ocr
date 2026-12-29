# Implement：执行清单

## 检查清单

- [ ] 1. SoMark `core/somark_cloud.py`：`SoMarkClient.usage()` + `_query_free_budget()` + 预算预切 + 1131 三类分支处理；更新 `tests/test_somark_cloud.py`（FakeClient 支持 usage 查询、替换 1131 锁全天旧用例、新增切片/1131预算>0/预算=0/usage失败 300s 用例）。定向跑 `pytest tests/test_somark_cloud.py tests/test_engine_ledger_coverage.py -q`。
- [ ] 2. `main.py` + `gui.py`：
  - `_ocr_worker` 对 `document_fallback_needed and not local_chain_failed` 做无重试短路（未试 early doc 则 break 交 2.7；已试则直接 `ocr_fallback_only`）；进度日志 `当前引擎` 用当页实际引擎。
  - `_document_ocr_pages` / `_apply_document_pages` 加 `notify_degrade`，三处兜底调用点传 `False`；`errors` 仅 `empty/empty_result/quota_partial_skip` 时打 INFO；续跑、改试兜底、兜底大页号列表日志降噪。
  - `gui.py` `ocr_degraded` 文案改准确口径。
  - 在 `tests/test_document_ocr.py` / `tests/test_somark_fallback.py` 新增离线端到端回归测试（SoMark 1131/quota_error 兜底失败 → 无 `ocr_degraded`、无 DB 降级 WARN、Xiaomi 全部补齐、`retry_count` 无假增、router 逐页空转调用次数受控）。定向跑 `pytest tests/test_document_ocr.py tests/test_somark_fallback.py tests/test_gui_*.py -q`（按实际存在文件筛选）。
- [ ] 3. `core/unisound_async_adapter.py` `wait()` 失败文案清洗；补一条单测（查现有 unisound 测试文件放对应位置）并跑定向测试。
- [ ] 4. 同步规范/文档：`.trellis/spec/backend/runtime-regression-contracts.md`（1131/前置文档替代后逐页短路/兜底不发降级事件契约）、`docs/CONTEXT_PITFALLS.md`（坑点 94 增补修正，或新增坑点条目指向 94 修正）、`CONTEXT.md`（顶部新增当前状态块、更新 SoMark/坑点相关描述并控制总长 ≤300 行；如超 300 按既有方式把旧状态块迁入 `docs/CONTEXT_STATUS_HISTORY.md`）。
- [ ] 5. 全量验证：`scripts/verify.ps1`（或项目等价 pytest 全量门禁）；`git diff` 检查无 Key 泄露（`model_cards.json` 用户改动不 add）；分逻辑单元 commit（不 push）；`trellis` 归档流程收尾。

## 验证命令

```powershell
venv\Scripts\python.exe -m pytest tests/test_somark_cloud.py tests/test_somark_fallback.py tests/test_document_ocr.py tests/test_unisound_async_adapter.py -q
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1
```

## 回滚点

- 每个逻辑单元验证绿后立即独立 commit，回滚按 commit revert。
- 不碰工作区既有 `model_cards.json` 修改与 `output/` 下外部精修产物；测试用临时 DB 与 tmp_path。
