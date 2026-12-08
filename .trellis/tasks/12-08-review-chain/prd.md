# C5 决策复核链路

## Goal

让「启用/停用/完结复核」在界面上说的和后端做的保持一致，并让复核报告只报真实差异。父任务：`../12-08-doc-generation-quality-hardening/`。

## Confirmed Facts（2026-12-08 查证）

- 完结复核确实执行了：`output/books/review/形式逻辑和先验逻辑 逻辑理性批评研究.md`，13:40:11，Hy4-flash，抽 10 页。
- 用户在 13:33:33 已把两张卡设为 `enabled: false`，批次 13:34:38 启动，复核仍然执行。
- 三个机制缺陷：
  1. **双真相源**：`core/page_review.py:110` 的 `review_settings` 让 `config.yaml` 的 `ocr.page_review.enabled` 优先于卡片开关；GUI 只写卡片。
  2. **fail-open**：`main._load_model_cards()` 解析失败返回 `None`；`review_settings(cfg, None)` 默认 `enabled=True`。GUI 保存卡片是直接覆盖写（`gui.py:9391`，非原子），并发读可能拿到半截 JSON。
  3. **生效时机不可见**：子进程只在启动时读一次，界面没有"下次批次生效"提示，也没有运行期决策日志。
- 报告不可信：10 页全标疑似；`parse_verdict`（`core/page_review.py:174`）不校验 `ocr != correct`、不校验 reason 枚举、不去重，模型幻觉原样落盘（如「李幼蒸 译」→「李幼蒸 译」（串行）、reason="ok" 也计入）。

## Requirements

1. **单源开关**：卡片 `judge_cards[id=page-review].enabled` 是唯一开关；删除 config.yaml 优先级分支（或仅在卡片缺失时作为迁移兜底，且 GU 可见）。GUI 停止写该 config 键。
2. **fail-closed**：卡片缺失或 `model_cards.json` 读取失败 → 复核**关闭**并写 WARNING；不得默认开启。
3. **原子写**：GUI 保存 `model_cards.json` 改为临时文件 + `os.replace`，消除并发读到半截 JSON。
4. **决策可见**：批次启动时输出一条 `[EVENT] page_review`（enabled/source/reason/pages/model）；GUI 在决策区显示"改动下次批次生效"。批次运行中改开关不影响当前批，但必须明示。
5. **报告可信度**：`parse_verdict` 过滤 `ocr == correct`、过滤 reason 不在白名单（漏字/错字/多字/串行）、同页去重；`flagged` 只按有效差异计；`threshold_exceeded` 仍要求样本 ≥3。
6. **测试**：覆盖开关单源、fail-closed、原子写（写坏读不到不崩）、误报过滤（same-string、reason=ok）、真实 10 页样本不再 10/10 全标。

## Dependencies

无。与 C1/C2/C3 并行；C4 重出不受影响。

## Acceptance Criteria

- [ ] 卡片 `enabled=false` 时，批次启动日志明确 `page_review.enabled=False`，且不产生 review 文件。
- [ ] 卡片缺失或 JSON 损坏时，复核关闭并告警，不默认开。
- [ ] `parse_verdict` 对 same-string、reason=ok、重复项全部过滤；单测覆盖。
- [ ] 用现有 10 页样本重跑判定（不调模型，喂固定 JSON），有效差异数明显少于 20 且无 same-string。
- [ ] 定向 + 全量 pytest 通过；commit。
