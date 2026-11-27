# 本地代码地图：历史 / 结算 / 重输出

> 调研日期 2026-11-27。行号基于本次会话两次提交（99a1865、248f283）后的工作树；
> codegraph 已 `sync`（同步 33 个文件），以 Read/Grep 实测行号为准。

## 1. 现状：历史页是批次级 JSON，不是书本级台账

| 位置 | 内容 | 问题 |
|---|---|---|
| `gui.py:98` | `HISTORY_FILE = <root>/.gui_history.json` | 只存批次级条目 |
| `gui.py:5310-5315` | `_load_history()` | JSON 全量读 |
| `gui.py:5317-5339` | `HISTORY_RETAIN_DAYS = 7`、`HISTORY_MAX_KEEP = 20`、`_prune_old_history()` | 只留 7 天 / 20 条，长期历史被丢弃 |
| `gui.py:5341-5345` | `_save_history()` | 覆盖写 JSON |
| `gui.py:5362-5368` | `_add_history()` 写 `{time, input, output, stages, pages:0, status}` | **`pages` 永远是 0**，没有书名清单/页数/失败原因 |
| `gui.py:5370-5377` | `_history_refresh()` 5 列：时间/输入 basename/环节/页数/状态 | 一列输入只显示一个文件夹或文件名，50 本看不出是什么书 |
| `gui.py:5379-5388` | `_history_rerun()` 回填 input/output/stages | 只有「重新处理」一个动作 |
| `gui.py:5390-5392` | `_history_clear()` 全清 | 无可恢复粒度 |
| `gui.py:5718-5751` | `_build_history_tab()`：`history_tree` 列 time/input/mode/pages/status，按钮「重新处理/刷新/清空」 | 无搜索、无筛选、无排序、无详情、无输出路径 |

## 2. 真正的数据在 `output/batch_ocr.db`（不在项目根）

根 `batch_ocr.db` 是 0 行空壳（且无 `batch_id` 列），**不要拿它做统计或验收**。

`core/database.py` 相关表与函数：

- `files` 表 `:51-63`：`id, path, filename, status, total_pages, processed_pages, error_msg, stage_status(JSON), batch_id, created_at, updated_at` —— **每行就是一本书，是台账主数据源**。
- `pages` 表 `:65-81`：`ocr_status, ocr_engine, quality_score, error_msg, retry_count`。
- `usage_runs` `:90-100`：`run_id, started_at, finished_at, elapsed_sec, cli_args, stages, file_count, total_pages, status`。
- `usage_calls` `:103-119`：88,200 行，**UI 禁止直接 join**；需要按 run/file 预聚合。
- `logs` `:122-128`：`file_id, level, message, created_at` —— 每本书的日志入口。
- `ocr_submissions` `:135+`：云端提交幂等账本，展示「是否有云提交」可避免重复计费。
- `_migrate_tables` `:161`、`_create_optional_indexes` `:208`、`_exec` `:38`（WAL + `threading.Lock()`，所有写走 `_exec`；加字段必须补迁移）。
- 可复用查询：`list_done_files` `:329`、`get_file_by_path` `:315`、`get_file_by_id` `:341`、`find_done_same_name` `:346`、`list_batches` `:393`、`get_batch_summary` `:413`、`list_runs` `:729`、`get_run_summary` `:745`、`add_log` `:1031`、`get_stats` `:1040`。

## 3. 成品落点：`core/output_identity.py`

- `OUTPUT_RULES_VERSION = 5` `:94` —— 改清洗/渲染规则必须 +1，否则旧书重输出被判「已跳过」。
- `OutputTarget` `:143`，`self.index_path = <output>/.output-ownership/index.json` `:150`，`output_target()` `:272`。
- 索引按规范化来源路径为 key，记录 `stem`、页指纹、各格式 SHA-256 —— 每本书的「输出在哪/哪些格式已产出」从这里取，不要扫磁盘。

## 4. 结算快照（与历史页相邻但不同）

- `settlement_snapshot()` `gui.py:567`：只读定格上批结果；`_last_settlement` `:926`；「完成记录」按钮 `:1727`；生成于 `:4799-4810`；重开 `:4843-4845`；批次面板复用 `:5053`。
- 测试锁定：`tests/test_settlement_snapshot.py`、`tests/test_failure_reasons.py`。
- 结论：结算页是**内存快照、重启即失**，历史页应长期化；两者可以共用行数据契约，但不要合并成一个组件。

## 5. 重输出 / 重新处理（行内动作复用点）

- `gui.py:5584-5656` `_reoutput_one()`：从 DB 页记录秒级重生成 md/txt/epub，已有护栏（未完成页、缺页、空壳拒绝）。
- `gui.py:5528-5561` 重输出面板与格式勾选。
- `main.py:1964` `GenerateOptions` 构造；`core/generation/pipeline.py:37-57`。
- 「重新处理」会起新批次（写 `files` 状态），权限与安全边界要在 PRD 里写清。

## 6. 测试与文档

- `tests/test_gui_tier.py`、`tests/test_settlement_snapshot.py`、`tests/test_failure_reasons.py`、`tests/test_output_identity.py`、`tests/test_health_report.py`。
- `CONTEXT.md`：文件索引表 `:190-204`、output 目录布局 `:175-179`、CLI `:251+`、坑点表 `:289+`。**归档时必须同步**，尤其「历史页数据源」与「真实 DB 位置」两条。

## 7. 改前必跑

```
python .trellis\scripts\task.py current
codegraph status .        # 已 sync；再改代码前重查
codegraph explore "history" / "settlement_snapshot"
```

## 8. 已完成度判断（供新会话接手）

本轮**只做调研**，没有改任何业务代码、没有 `task.py start`。待补：`prd.md` 定稿、`design.md`、`implement.jsonl`/`check.jsonl`、`implement.md`，用户确认后才进 Build。
