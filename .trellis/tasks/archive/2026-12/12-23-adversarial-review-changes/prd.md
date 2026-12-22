# 改动对抗式深查 - PRD

## Goal

对 `4714f8d..HEAD`（深度清洁审查、P0-5 重试账本、全项目审查分批修复及其终审，共 7 个提交）做一轮多角度对抗式复查：逐行审视 diff，重点找并发/锁范围、异常路径、安全边界、错误语义契约回归与测试有效性漏洞；发现可修项当场修复并独立 commit，最终全量回归 + 独立复核后归档。

## Scope

不新增功能、不改需求口径。只读审查 + 可证实缺陷的定向修复。

## Requirements

- R1 逐提交、逐文件读 `git diff 4714f8d..HEAD`，核对"设计意图 → 实际代码 → 测试覆盖"三者一致，重点：
  1. **并发与锁**：`main.py` `_engine_sink_lock`/`_make_submission_sink`/`_document_ocr_pages` 的 sink 生命周期与异常收口、`ThreadLocalSinkMixin` 线程隔离、`extra_engines._BUILD_FAILURES_LOCK`、`output_identity._MIGRATED_ROOTS_LOCK`、`single_instance` 命名互斥体、`server.py` 看门狗与租约 generation fencing。
  2. **安全边界**：`server.py` Host 校验、`JobCreate` 参数边界、`input_path` 根约束、结果路径 symlink/ROOT 检查、500 不回显；`gui.py` `_write_env` 注入与 ACL、`taskkill` 前复核；`start.ps1` 进程清理是否只清自身启动的进程；`single_instance` fail-closed。
  3. **错误语义契约**：`ocr_router` `document_fallback_needed`/`upstream_error_type`、`task_errors` 限流优先、`paddleocr_vl_cloud._mark_failure` 冷却、`ocr_chains` 白名单与 `auto_card_ready`、`auto_dispatch` 撤回后的行为空白。
  4. **测试有效性**：新增/修改测试是否真覆盖修复点、是否存在永远通过的空断言、skip 条件是否合理；`ruff` 静态检查新增告警。
  5. **口径与文档**：`CONTEXT.md` 回写是否与代码一致；`scripts/cleanup_scan.py` 分类逻辑边界。
- R2 可证实的缺陷当场修复（含回归测试），每个逻辑单元一个 `<type>(<scope>): <desc>` commit；非缺陷或需产品决策的记录到 implement.md 的结论表，不擅自扩范围。
- R3 不 push（需用户显式批准）；不删除已跟踪文件；提交前复检 `git diff model_cards.json` 无明文 Key。

## Acceptance Criteria

- [ ] 覆盖 `4714f8d..HEAD` 全部代码与测试改动文件，逐文件结论写入 implement.md。
- [ ] 发现的可修缺陷已修 + 定向 pytest 覆盖 + 独立 commit；不可修/设计取舍项有明确记录。
- [ ] 全量 `pytest -q tests/` 通过、`python -m ruff check` 对改动文件无新增错误、核心模块 import 通过。
- [ ] 独立复核（trellis-check 子代理）给出可归档结论。
- [ ] `git status` 干净、无未提交改动、未 push。

## Notes

- 项目形态：纯后端/CLI/桌面工具，无 Web 前端，前端四态不适用；API 契约一致性适用于 `server.py`。
- 执行节奏：先做一轮全量 diff 审查列缺陷清单，再逐项修复提交，最后端到端复核。
