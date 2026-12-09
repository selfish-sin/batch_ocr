# 修正云知声 OCR 模型归一与限额错误分类 - PRD

## 需求

云知声卡片声明的 `U2-OCR` 现在已是官方异步解析 API 真正可用的 model id（`100002 data not found` 证明权限已开），但代码仍按 2026-12-01 的旧权限结论把它硬改写成 `u2-flash`。`u2-flash` 是通用快模型，有 5 小时使用上限，且该限额返回码 `100110` 被误判为永久鉴权错误，导致引擎被判死、从自动分发池移除；最近一批 754 页书因此连续 22 页无正文、靠本地逐页补漏。要按官方文档恢复 `u2-ocr` 用法，并让限额错误走正确的冷却语义。

## 具体例子

- 给卡片 `model_id=U2-OCR`，期望 `POST /v1/files/parser/tasks` 的请求体是 `{"model":"u2-ocr", ...}`，不再是 `u2-flash`。
- 给云知声返回 `base_resp.status_code=100110`（"已达到 5 小时的使用上限。您的限额将在 23:38 重置"），期望 `error_type=quota_error`、引擎进入限时冷却，而不是 `_fatal_error=auth_error` 永久判死。
- 给一页真实 PDF，期望用 `u2-ocr` 建任务成功、`status=Success`，`json_file_url` 与 `md_file_url` 都含该页正文。

## 验收标准

- [ ] `normalize_model("U2-OCR") == "u2-ocr"`，`u2_ocr`/`U2-OCR` 等大小写与下划线变体一致；显式 `u2-flash` 不被改写；空值默认 `u2-ocr`
- [ ] `100110` 映射为 `quota_error`；`_mark_failure("quota_error")` 只冷却不永久判死；HTTP 403 不再把限额错误吞成 `auth_error`
- [ ] 1 页真实 PDF 的 `u2-ocr` 端到端实测成功（任务 Success + JSON/MD 含正文）
- [ ] GUI 云知声错误文案不再宣称"u2-ocr 需单独开通"，并覆盖 `100110`
- [ ] 定向测试 + 全量 pytest 通过；`scripts/verify.ps1 -Quick` 通过
- [ ] `CONTEXT.md` / `.trellis/spec/backend/runtime-regression-contracts.md` 当前口径同步，坑点表追加新条目（不删历史）
- [ ] 提交前 `git diff model_cards.json` 无明文 Key

## 不做项

- 不改 `config.yaml` 里用户手工移除的 `lane_order`（是否恢复由用户决定）
- 不改 `pages_from_json()` 页映射（坑点 93 已修；本次缺页是云端结果本身无该页正文）
- 不删除或改写历史坑点条目（只追加新条目）
- 不调整 `chunk_pages` 切块策略，不引入 `md_file_url` 作为备用解析源
- 不执行 git push

## 影响范围

- `core/unisound_async_adapter.py`（默认模型、`normalize_model`、错误码表、模块注释）
- `core/extra_engines.py`（构建日志与注释）
- `gui.py`（`100001` / `100105` / `100110` 文案与探针注释）
- `tests/test_unisound_async.py`、`tests/test_extra_engines.py`
- `CONTEXT.md`、`.trellis/spec/backend/runtime-regression-contracts.md`、`docs/CONTEXT_PITFALLS.md`

## 风险与回滚

- 风险等级：M1（跨 4 个代码文件 + 测试 + 文档，方案清晰无需切片）
- 不可逆操作：无；1 页实测消耗约 1 页 U Plan 额度，不写库、不改卡片
- 回滚方式：`git revert` 对应逻辑单元的 commit；`config.yaml` 用户改动与 `.env` Key 均不触碰
