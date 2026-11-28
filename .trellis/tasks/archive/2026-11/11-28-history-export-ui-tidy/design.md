# 历史台账导出与按钮整理 - Design

## 架构

沿用 `11-27-history-ledger` 的分层：`gui.py` 模块级放纯函数 + 只读查询，Tk 方法只做控件、线程和提示；无新模块、无 schema/API 变化、无子 Agent 切片。

新增/改动的模块级函数（均在 `gui.py`）：

- `_history_where(query, status) -> (sql_clause, params)`：把 `history_read_ledger` 当前的搜索/状态 WHERE 构造抽成单一出口；导出与页面共用，保证筛选口径不漂移。
- `history_read_export_rows(db_path, query="", status="全部") -> list[dict]`：走 `_history_ro_connection`（`mode=ro`），按 `_history_where` 查 `files` 表全部命中行（不分页），保留完整 `error_msg`；`ORDER BY updated_at DESC`。
- `HISTORY_EXPORT_HEADER`：列清单常量（单点定义）：`书名 / 来源绝对路径 / 产出文件 / 识别状态 / 生成状态 / 页数 / 批次 / 更新时间 / 失败原因`。
- `history_export_row(row, output_root, index_path) -> list[str]`：状态用 `_history_state_label` / `history_stage_states`；页数用与台账一致的 `done/total` 或 `—`；产出路径用 `history_output_info` + `history_output_paths` 取第一个真实存在文件，找不到留空；失败原因用完整原文（不截断）；旧批次行走 `history_legacy_rows` 的字段兼容，产出列留空。
- `history_export_csv_text(records) -> str`：用 `csv.writer(io.StringIO, lineterminator="\r\n")` 转义逗号/引号/换行；文件写入用 `encoding="utf-8-sig", newline=""` 保证 Excel 中文不乱码。

GUI 侧：

- 历史页工具栏「刷新」右侧加「导出 CSV」按钮 → `_ledger_export`：`filedialog.asksaveasfilename`（默认 `books_export_<stamp>.csv`）在主线程取路径，快照当前搜索词/状态；后台线程读全量命中行并写文件，`root.after` 回主线程显示「已导出 N 行 → 路径」或错误。空结果写表头并提示；异常一律可见，不静默吞错。
- 只读路径：导出只打开 `mode=ro` 连接，不实例化 `Database`、不 DDL；不碰 `.security/`、不出网。

## 契约（CSV）

| 列 | 来源 | 空值约定 |
|---|---|---|
| 书名 | `files.filename` 或旧批次 `input` 的 basename | 不为空 |
| 来源绝对路径 | `files.path` 原样 | 旧批次用记录里的 input |
| 产出文件 | ownership 索引 → `books/{markdown|epub|txt}/` 或旧布局第一个存在的文件 | 未找到留空 |
| 识别状态 / 生成状态 | `history_stage_states` + `_history_state_label` | 未知值原样 |
| 页数 | `processed_pages/total_pages`，total=0 为 `—` | — |
| 批次 | `batch_id` | 空写 `—` |
| 更新时间 | `updated_at` | 原样 |
| 失败原因 | `error_msg` 完整原文 | 空写 `""` |

编码 UTF-8 BOM，行尾 `\r\n`；旧批次筛选下识别/生成列沿用台账的「识别 + 生成 / —」口径。

## 界面分区（最终形态）

| 区 | 内容 |
|---|---|
| 导入/选书 | 输入/输出路径、拖放与文件列表；导入栏「清空」改名「清空导入」（只清 `input_var`）；新增「跳过库里已完成的书（开始前）」+ 一行说明：只在点「开始处理」时挑书，结算页「重新处理」不受影响 |
| 处理流程 | 只保留「文本识别」「文档生成」两个环节勾与说明（决定跑哪几段） |
| 产出格式 | Markdown / EPUB / TXT / AI 封面背景（默认关） |
| 并发与重跑 | 「重新跑：不用缓存」（原「忽略缓存（重识别）」→ `--force`）与「强制 OCR（跳过可复制文本）」→ `--force-ocr` 两个勾 + 一行说明；原场景方案、三个真旋钮、`本次生效` 行保持不变 |
| 批次完成效果 | 用户清单标题行保留唯一「清空清单」；删除处理流程里的第二个入口；`_clear_task_btns` 只留一个按钮，运行中禁用逻辑照旧 |

`skip_done_var` / `force_var` / `force_ocr_var` 三个变量和 `_run_process` / `_build_process_cmd` 的读取点不改（行为零变化），只改控件所在分区、文案和说明。`self.custom_stage_frame` / `self.cb_force_ocr` 等只在本段构建代码内使用，移动时同步删掉旧 pack，不留悬空引用。

## 数据流

`界面搜索/筛选快照 → 后台线程只读查 files → 逐行补产出路径（ownership 索引只读）→ csv.writer → 用户选定文件 → 主线程提示结果`。

## 错误与边界

- 库不存在/读失败：弹错误框 + `ledger_hint_var` 提示，不生成半截 CSV；写文件失败：弹错误框（保留异常文本）。
- 空命中：表头照写，提示「没有匹配的书，已导出空清单」。
- 字段含逗号、引号、换行：`csv.writer` 转义；路径含中文：BOM 保证 Excel 识别。
- 导出进行中再点按钮：用 `_ledger_export_busy` 标志禁重复提交；不改分页/筛选状态。

## 回滚形态

全部改动集中在 `gui.py` 与 `tests/test_history_ledger.py`；逐逻辑单元提交，出问题 `git revert` 对应 commit 即恢复。`config.yaml` / `model_cards.json` 不 stage、不修改；若误入暂存区，`git restore --staged` 后重提。

## 协作模式

主 Agent 内联实现，不派子 Agent、不拆切片（单文件、契约清晰、可独立验证）。
