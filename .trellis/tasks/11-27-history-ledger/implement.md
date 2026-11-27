# 处理历史页台账化 — 实施计划

> 配套 `prd.md`（定稿）、`design.md`。M1，只读 DB，不改 schema。
> **进入 Build 前**：用户过目三份工件并确认 → `python .trellis/scripts/task.py start`。
> 编码前按项目规范：`codegraph explore "history" / "settlement_snapshot" / "output_identity"` 复核无重复实现；
> 读 `.trellis/spec/backend/database-guidelines.md`、`quality-guidelines.md`、`runtime-regression-contracts.md`。

## 0. 开始前门禁

- [ ] 工作树确认：`git status`；`model_cards.json` 的未提交改动（含明文 Key）**不 add、不 commit**。
- [ ] `codegraph status .`，stale 则 sync；`codegraph explore` 复核历史页/结算/重输出相关符号。
- [ ] 确认 `output/batch_ocr.db` 存在且可读（只读 URI 探测），不写、不改。
- [ ] `python .trellis/scripts/task.py current` 指向本任务且 status=in_progress（由 start 产生）。

## 1. 数据契约纯函数（先写，可离线单测）

- [ ] `gui.py` 模块级新增 `history_stage_states(row)`：按 design §2 的状态推导规则返回 `(识别, 生成)`；`stage_status` 非法 JSON 容错为 `{}`。
- [ ] 新增 `history_row_from_file(row)`：产出 8 列 + 隐藏 `file_id`/`source_path` 的 dict；`pages=0` 显示 `—`，`batch_id` 空显示 `—`，`error_msg` 截断摘要。
- [ ] 新增 `history_filter(rows, query, status_filter)`：搜索书名/路径（小写化）、状态筛选（全部/完成/失败/待处理/旧批次）；旧批次走单独函数。
- [ ] 新增 `history_page(rows, page, page_size=50)`：返回 `(页内行, 总页数)`。
- [ ] 新增 `history_legacy_rows(entries)`：复用 `_entry_stages`（`gui.py:5347-5355`）兼容旧 `mode`；8 列映射见 design §2。
- [ ] 新增 `history_output_info(index, source_path)`：只读 ownership 索引，返回 `{formats, output_name}`，缺失/损坏返回空 + 提示。
- [ ] 验证：`python -m pytest tests/test_history_ledger.py -q`（先建测试再实现，红灯→绿灯）。

## 2. 只读查询层（GUI 内，不实例化 Database）

- [ ] 新增只读连接助手（复用 `gui.py:624-643` `completed_db_paths` 的 `file:...?mode=ro` URI 先例，见 `gui.py:635`）：
      `sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True)`，`row_factory=sqlite3.Row`。
- [ ] 主查询：`SELECT id, path, filename, status, total_pages, processed_pages, error_msg, stage_status, batch_id, updated_at FROM files` + WHERE（搜索/筛选）+ `ORDER BY updated_at DESC LIMIT ? OFFSET ?`。
- [ ] 计数查询：同一 WHERE 的 `SELECT COUNT(*)`，供「命中 X / 共 Y」；两查询共用过滤条件构造器，避免口径漂移。
- [ ] 详情日志查询：按 `file_id` 读 `logs`（`core/database.py:122-128`），只在点开详情时执行。
- [ ] DB 路径取 `self.output_var.get()/batch_ocr.db`（与 `gui.py:5520` 一致）；文件不存在 → 读失败态，不抛裸异常。
- [ ] 不查 `usage_calls`、不 join、不 DDL、不写库。
- [ ] 验证：`python -m pytest tests/test_history_ledger.py -q`（临时库夹具覆盖主查询与计数）。

## 3. UI 改造（`_build_history_tab` 与历史辅助方法区）

- [ ] 保留标题区，副标题改为「共 N 本 · 命中 X / 共 Y」。
- [ ] 工具栏：搜索框（250ms 防抖）、状态下拉（全部/完成/失败/待处理/旧批次）、刷新、翻页（上一页/页码/下一页）。
- [ ] Treeview 8 列替换原 5 列（`time/input/mode/pages/status` → design §4 的 8 列）；列宽固定、长文本省略号 + tooltip。
- [ ] 行 tag：完成绿、失败红、待处理灰（文字 + tag 双通道，不只靠颜色）。
- [ ] 详情面板：选中行显示完整来源路径、输出路径/格式（ownership 索引）、最近日志（logs 表最后 20 条）。
- [ ] 三个只读按钮：打开输出目录 / 复制来源路径 / 查看日志；无输出索引时「打开输出目录」禁用并提示。
- [ ] 四态：无历史 / 筛选为空 / 加载中 / 读取失败，文案见 design §4。
- [ ] 后台加载走 `root.after` + 线程（与 `gui.py:5395+` 同风格），结果回主线程 insert，不阻塞界面。
- [ ] 移除旧页「清空」按钮（`gui.py:5390` 的调用点）；「重新处理」按钮不在新页出现（本期只读）。
- [ ] `.gui_history.json` 的 `_load_history`/`_save_history`/`_add_history`/`_prune_old_history`（`gui.py:5310-5345,5362`）**保持原样**，仅「旧批次」筛选视图读取。
- [ ] 验证：GUI 构造冒烟（构造界面不报错、列数=8、状态下拉 5 项、翻页按钮存在）——参照 `tests/test_gui_tier.py` 风格。

## 4. 回归与人工验收

- [ ] `python -m pytest tests/test_history_ledger.py tests/test_gui_tier.py tests/test_settlement_snapshot.py -q`
- [ ] `python -m pytest -q` 全量绿（上次基线 954 passed；以实跑为准）。
- [ ] `python scripts/regress_v2.py`（108 本口径；若无 OCR 额度变化需求可 `--skip-baseline`，按当日情况决定）。
- [ ] **用户人工验收（不可自动化）**：真实 GUI 用 `output/batch_ocr.db` 看到 50+ 本书；完成一次搜索/筛选 + 一次行内只读动作；确认四态文案。做不到如实标未验证。
- [ ] 提交前：`git diff --stat` 确认范围；`git diff model_cards.json | Select-String 'sk-[A-Za-z0-9_-]{10,}'` 复检 Key；一个逻辑单元一个 commit，格式 `<type>(<scope>): <desc>`。**不 push**。

## 5. 审查点与回滚点

- **审查点 1**（第 1 节末）：纯函数单测全绿再动 UI，避免把数据推导 bug 带进界面。
- **审查点 2**（第 3 节末）：GUI 冒烟 + 定向回归绿；人工看四态文案与列可读性。
- **审查点 3**（第 4 节末）：全量 pytest 绿 + 用户人工验收；任一失败不报 DONE。
- **回滚点**：每个逻辑单元后 `git diff --stat` + commit；出问题按 commit `git revert`。数据文件零改动，回滚即恢复。
- **禁止**：不静默吞错（`except: pass` 仅限旧 JSON 读取的既有代码，新代码异常要转态并提示）；不改 schema；不碰 `model_cards.json` 明文 Key；不 `git push`。
