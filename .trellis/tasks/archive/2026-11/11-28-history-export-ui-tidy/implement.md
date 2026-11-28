# 历史台账导出与按钮整理 - Implementation Plan

## 前置

- 任务状态 `in_progress`（`python ./.trellis/scripts/task.py start`，在 PRD/design/implement 定稿并经用户确认后执行）。
- `codegraph status .` 为 `[OK]`（本轮已 sync）；编码前用 codegraph 复核 `history_read_ledger` / `_clear_task_list` / `_build_process_cmd` 无重复实现。
- 验证命令（项目约定）：
  - 定向：`python -m pytest tests/test_history_ledger.py -q`
  - 全量：`python -m pytest tests -q`
  - 快验：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick`
  - Tk 冒烟：无头构造 GUI（`python` 脚本 import `gui` 并调 `_build_main` 相关构建方法，不发真实 OCR/网络）；另人工开 `python gui.py` 点一次「导出 CSV」验真实文件。
  - 提交前：`git diff --cached --stat` + `git diff --cached -- config.yaml model_cards.json`（必须为空）。

## 执行清单

1. [ ] **导出纯函数与只读查询**：在 `gui.py` 抽 `_history_where`，加 `history_read_export_rows` / `HISTORY_EXPORT_HEADER` / `history_export_row` / `history_export_csv_text`；验证：`python -m pytest tests/test_history_ledger.py -q`（先加测试再跑，红→绿）。
2. [ ] **导出测试**：`tests/test_history_ledger.py` 补用例——表头与 BOM、逗号/引号/换行转义、完整失败原因（非 60 字截断）、产出路径解析与缺失留空、旧批次行、空结果、筛选口径与 `history_read_ledger` 一致、只读连接不建表；验证：定向 pytest 全绿。
3. [ ] **提交逻辑单元 1**（导出纯函数 + 测试）：`git add gui.py tests/test_history_ledger.py && git commit -m "feat(gui): 历史台账导出 CSV 工作清单"`；验证：`git diff --cached --stat` 只含这两文件。
4. [ ] **GUI 导出入口**：历史工具栏加「导出 CSV」按钮与 `_ledger_export` 线程/提示；验证：定向 pytest + 真实 Tk 冒烟（导出文件存在、BOM 正确、筛选一致）。
5. [ ] **提交逻辑单元 2**（导出 GUI）：`git add gui.py && git commit -m "feat(gui): 历史页一键导出筛选结果"`；验证：暂存区无配置/Key。
6. [ ] **按钮分区与文案**：处理流程只留两个环节勾；新增导入区「跳过库里已完成的书（开始前）」；产出格式拆区；并发与重跑区放「重新跑：不用缓存」+「强制 OCR」；删流程区第二个「清空清单」，导入栏「清空」改「清空导入」；更新 `_clear_task_btns` 注释与引用；验证：grep 无 `btn_clear_tasks_flow` / 旧文案残留；定向 pytest；Tk 冒烟（构建不报错、按钮启停、`--force` / `--force-ocr` 命令行仍由原变量生成）。
7. [ ] **提交逻辑单元 3**（UI 整理）：`git add gui.py && git commit -m "refactor(gui): 重排主界面按钮并澄清开关文案"`；验证：暂存区无配置/Key。
8. [ ] **全量验证**：`python -m pytest tests -q` + `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick`；读输出确认 0 失败（既有 flaky `test_output_identity` 单跑复核，不掩盖新失败）。
9. [ ] **理解层审查**：逐条对照 PRD 验收标准，指到具体代码行与测试；确认没有 UI 文案与行为不符；列出未验证项（真实人工 GUI 走查）。
10. [ ] **归档**：更新 `CONTEXT.md` 当前状态 + `gui.py` / `tests/test_history_ledger.py` 文件索引说明；`python ./.trellis/scripts/task.py archive`；`git add CONTEXT.md .trellis/tasks/... && git commit -m "docs(task): 归档历史导出与按钮整理"`。push 需用户显式批准，不自动执行。

## 回滚点

- 单元 1/2/3 各自独立 commit，可单独 revert；UI 改动不改变任何数据与子进程参数，回滚无数据风险。
- 若导出与页面筛选出现漂移：先查 `_history_where` 是否被两处共用，再跑测试锁定；不得在 UI 侧二次过滤掩盖。

## 明确不做

- 不改 `config.yaml` / `model_cards.json` / `.env`；不 stage 明文 Key。
- 不合并两个开关语义；不改 `--force` / `--force-ocr` / `--stages` 传参。
- 不自动重跑导出的 CSV；不做新 CLI 参数；不归档上一任务。
