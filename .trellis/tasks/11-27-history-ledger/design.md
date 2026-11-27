# 处理历史页台账化 — 技术设计

> 配套 `prd.md`（定稿）。本任务期别：M1，只读 DB，不改 schema。
> 行号基于 `research/local-code-map.md` 调研时的工作树；实现前用 `codegraph explore` 复核。

## 1. 架构与边界

```
output/batch_ocr.db (只读)  ─┐
output/.output-ownership/    ├─→ gui.py 纯函数层 → 台账 Treeview + 详情面板
  index.json (只读)          │        (模块级，可离线单测)
.gui_history.json (只读)    ─┘        └─ "旧批次" 筛选视图
```

- **数据层边界**：历史页只读，不实例化 `Database`（其 `__init__` 会跑 `_create_tables` + `_migrate_tables` 的 DDL）。
  复用 `gui.py:624-643` `completed_db_paths` 的只读 sqlite3 URI 模式（`gui.py:635` 现成 `mode=ro` 先例）：
  `sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, check_same_thread=False)`，
  `row_factory=sqlite3.Row`，失败/库缺失抛给上层转「读取失败」态，不静默吞错。
- **纯函数边界**（新增到 `gui.py` 模块级，与 `settlement_snapshot` `gui.py:567` 同风格）：
  - `history_row_from_file(row)` → 单本书行契约（dict），含 8 列字段 + `file_id` + 完整路径（详情用）。
  - `history_stage_states(row)` → `(识别状态, 生成状态)`，从 `status` + `stage_status` JSON + `error_msg` 推导。
  - `history_filter(rows, query, status_filter)` → 过滤后行列表（纯函数，供单测）。
  - `history_page(rows, page, page_size=50)` → `(当前页行, 总页数)`。
  - `history_legacy_rows(entries)` → `.gui_history.json` 条目 → 旧批次只读行契约。
  - `history_output_info(index, source_path)` → ownership 索引里该书的产出格式与输出文件名（只读）。
- **UI 边界**：只改 `gui.py` 历史页（`_build_history_tab` 及 `gui.py:5310-5392` 的历史辅助方法区）。
  不碰结算页组件、不碰重输出面板（`gui.py:5528-5656`）。

## 2. 数据契约

台账行（8 列 + 隐藏字段）：

| 字段 | 来源 | 说明 |
|---|---|---|
| `title` | `files.filename` | 显示书名（含扩展名可去）；完整名放详情 |
| `source_dir` | `files.path` 的父目录 basename | 只显示父目录名，完整路径放详情 |
| `recognize_state` | `history_stage_states` | `done`/`error`/`pending`/`—` |
| `output_state` | `history_stage_states` | 同上 |
| `pages` | `processed_pages/total_pages` | 显示 `230/234`；`total_pages=0` 显示 `—` |
| `batch` | `files.batch_id` | 口径不统一，原样展示；NULL/空显示 `—` |
| `time` | `files.updated_at` | 按它倒序；无值排末尾 |
| `reason` | `files.error_msg` | 失败摘要，截断 + tooltip/详情全文 |
| `file_id`（隐藏） | `files.id` | 详情查日志用 |
| `source_path`（隐藏） | `files.path` | 复制路径 / 在资源管理器显示 |

**状态推导规则**（`history_stage_states`，必须写测试）：
- `stage_status` 是 JSON 字符串，`json.loads` 失败 → 視为 `{}`，不抛。
- `recognize_state = stage_status["recognize"]` 若存在；否则当 `status='done'` 时给 `done`，其他给 `—`（未知，不冒充失败）。
- `output_state = stage_status["output"]` 若存在；否则当 `status='done'` 时给 `done`，`status='error'` 且识别已 done 时给 `error`，其他给 `—`。
- 总体 `status='error'` 但两阶段都无明细时：识别状态取 `error`、生成状态给 `—`（不把识别失败说成生成失败）。
- 筛选「完成/失败/待处理」按**总体** `status`（done/error/pending|processing）匹配，不用阶段状态，避免二义。

**输出信息**（`history_output_info`）：读 `output/.output-ownership/index.json`（`core/output_identity.py:150`），
key 为规范化来源绝对路径；返回已产出格式集合与输出文件名。索引缺失/JSON 损坏 → 返回空信息 + 提示「输出索引不可用」，不阻断台账主行。

**旧批次行**（`history_legacy_rows`）：复用 `gui.py:5347-5355` `_entry_stages` 的兼容口径
（旧记录只有 `mode` 时还原为全流程，绝不能还原成「一个都没勾」）。
8 列映射：书名=输入 basename，来源父目录=输入父目录，识别/生成=`_stages_label`，pages=`pages`（恒 0 显示 `—`），
batch=`旧批次`，time=`time`，reason=`status`；另带原始 entry 供详情。只读。

## 3. 查询策略与性能

- 主查询只扫 `files` 585 行：`SELECT id, path, filename, status, total_pages, processed_pages, error_msg, stage_status, batch_id, updated_at FROM files ORDER BY updated_at DESC LIMIT ? OFFSET ?`；
  「命中 X / 共 Y」的 Y 用同一 WHERE 的 `COUNT(*)`（两个轻量查询，不在 UI 线程做 1.15 GB 全表 join）。
- 搜索与筛选在已取回的当前页内存行上做，还是 SQL 层做？**选 SQL 层**：上限 585 行，SQL 过滤 + `LIMIT/OFFSET` 最简单，
  且 `COUNT(*)` 与分页天然一致。搜索用 `LIKE '%q%'` 对 `filename` 与 `path`（小写化双方，简单场景够用；无 FTS 需求）。
- 日志入口只在用户点开详情时按 `file_id` 查 `logs` 表（`core/database.py:122-128`，5,206 行，单次只读小查询）。
- `usage_calls` 88,200 行**不 join、不查**；本期台账不展示调用级用量。
- 加载走 `root.after` 后台线程（与 `_run_health_check` `gui.py:5395+` 同风格），结果回主线程 insert；加载中显示占位与进度。
- 防抖：搜索框 `StringVar.trace_add("write", ...)` + 250ms 定时器，避免逐字触发查询。

## 4. UI 结构（`_build_history_tab` 改造）

```
[标题] 处理历史                [副标题] 共 N 本 · 命中 X / 共 Y
[搜索框] [状态筛选: 全部|完成|失败|待处理|旧批次] [刷新] [翻页: 上一页 1/12 下一页]
┌──────────────────────── Treeview（8 列） ────────────────────────┐
│ 书名 | 来源目录 | 识别 | 生成 | 页数 | 批次 | 时间 | 失败原因摘要 │
└──────────────────────────────────────────────────────────────────┘
[详情面板（选中行后展开）：完整来源路径 / 输出路径+格式 / 最近日志 / 三个只读按钮]
```

- 状态展示用「文字 + tag 配色」，不只靠颜色（`research/history-ui-patterns.md:9`）：失败行红字 + 摘要，完成绿字，待处理灰字。
- `ttk.Treeview` 列固定宽度 + 省略号，完整值在详情/tooltip（`research/history-ui-patterns.md:10,16`）。
- 四态：无历史 → 「还没有处理记录」；筛选为空 → 「没有匹配的书，试试清空搜索/筛选」；加载中 → 「正在读取台账…」；读取失败 → 「读取台账失败：<原因>，请检查输出目录与文件权限」。
- 翻页只更新当前页行；筛选改变重置到第 1 页。
- 选中行变化只更新详情面板，不重查库（行契约已带隐藏字段）。

## 5. 行内动作与权限边界

| 动作 | 行为 | 权限 |
|---|---|---|
| 打开输出目录 | 由 ownership 索引定位输出文件父目录，`os.startfile`（Windows）；无索引/路径不存在 → 提示 | 只读文件系统 |
| 复制来源路径 | 把 `files.path` 写入剪贴板 | 只读 |
| 查看日志/详情 | 展开详情面板，按 `file_id` 只读查 `logs` | 只读 |

显式**不做**：重输出、重新处理、清空/删除记录（旧页「清空」按钮 `gui.py:5390` 在本任务移除，不再提供无粒度清历史）。
理由：本期行内只读，权限边界清晰；后续任务若要接重输出，复用 `gui.py:5636` `_reoutput_one` 并单独评审。

## 6. 兼容、迁移与回滚

- `.gui_history.json` **文件与写入路径不动**（`_add_history` `gui.py:5362` 照旧写），新页只是不再把它当主行来源；
  它作为「旧批次」只读视图可见。这样旧行为可退，不丢数据。
- 不改 schema、不建索引、不写库；无 `_migrate_tables` 变更。
- 回滚：按逻辑单元 `git revert`；因未改数据文件，回滚后界面与数据都回到原状。
- 用户人工验收不可自动化：真实 GUI 里用 `output/batch_ocr.db` 看到 50+ 本书 + 一次筛选 + 一次行内动作（`prd.md` AC9）。

## 7. 测试策略

- 新增 `tests/test_history_ledger.py`（纯函数 + 临时库夹具）：
  - `history_stage_states`：`stage_status` 合法/非法 JSON、缺字段、status=done/error/pending 各组合。
  - `history_filter` / `history_page`：搜索命中、状态筛选、分页边界、空结果。
  - `history_row_from_file` / `history_legacy_rows`：8 列契约、`pages=0` 显示 `—`、旧 `mode` 兼容。
  - `history_output_info`：索引存在/缺失/损坏。
  - 临时库用 `sqlite3.connect(tmp_path)` 建最小 `files`/`logs` 表，不碰 `output/batch_ocr.db`。
- 定向回归：`tests/test_gui_tier.py tests/test_settlement_snapshot.py tests/test_failure_reasons.py`；全量 `pytest -q`。
