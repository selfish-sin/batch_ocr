# P0-5 PaddleOCR-VL 重试账本多 job_id 收口 - PRD

## Goal

PaddleOCR-VL 块重试时每次 `submit()` 都产生独立远端任务与计费，但账本只保留一个 `ledger_key` 下的单个 `submission_id`，导致其它已提交任务无法按 ID 取回。修复为「一次实际 submit = 一行账本」，使所有远端任务都可恢复。

## Requirements

1. 每次成功的 `client.submit()` 都写入独立账本行（独立 `ledger_key`），记录该次 `submission_id` 与同一块 `pages`，`billing_units=1`。
2. 首次预留行升级为第一次 submit 的 `submitted`；后续重试不覆盖前次 ID，且不因同家未决页被自身挡住。
3. 适配器返回的 `submission_records` 覆盖所有实际 submit 的行，供 `main._finalize_submission_records` 按真实结果逐行收口；`submission_ids` 仍含全部 job_id。
4. 不破坏现有账本 API（`record_submission` / `finish_submission_by_key` / `_recover_cloud_submissions`），不改 schema。
5. 补回归测试，锁定重试场景下「N 次 submit → N 条不同 ledger_key 的 submitted 账本行」。

## Acceptance Criteria

- [ ] `pytest tests/test_paddleocr_vl_cloud.py tests/test_submission_ledger.py` 全绿。
- [ ] 新增测试同时覆盖「首次成功」「重试 2 次后成功」「重试耗尽仍可恢复」三种场景的账本行与 job_id 一一对应。
- [ ] `git diff model_cards.json` 无明文 Key；`git diff --diff-filter=D HEAD` 为空。

## Constraints & Notes

- 跨模块改动按规范升 M1；已获用户同意建任务。
- 记忆约束：所有 DB 写走 `Database._exec`；不新增 schema 字段，避免迁移风险。
- 既有 `record_submission` 的 `ON CONFLICT(idempotency_key)` UPSERT 天然支持「新 key 插新行」，无需改 `core/database.py` 与 `main.py`。
