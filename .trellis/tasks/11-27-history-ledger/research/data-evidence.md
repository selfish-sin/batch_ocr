# 数据证据（2026-11-27 只读实测）

## 真实数据源

- 真实运行库：`output/batch_ocr.db`，**1,153,945,600 bytes（约 1.15 GB）**。
- 项目根 `batch_ocr.db`：0 行、缺 `batch_id` 列，是空壳；**不可用于统计或验收**。
- 另有 `_jobs/math_out/batch_ocr.db`，属于历史 jobs，非当前主线。

## `output/batch_ocr.db` 统计

| 项 | 值 |
|---|---|
| `files` 总行数 | 585 |
| 状态分布 | done 413 / error 170 / pending 2 |
| 有 `batch_id` 的行 | 109 |
| 批次数 | 6 |
| `usage_runs` | 468 |
| `usage_calls` | 88,200 |
| `logs` | 5,206 |
| 有 `error_msg` 的书 | 170 |

`files` 样本（最新几行）显示：`filename` 含真实书名+扩展名，`total_pages`/`processed_pages` 有值，`stage_status` 形如 `{"recognize":"done","output":"done"}`，`batch_id` 有的等于输入文件夹名、有的等于另一本书名（历史写入口径不统一，设计时要容错，不要假设 batch_id 是规范批次名）。

## 旧历史文件

`.gui_history.json`：12 条，最后一条为
`{time, input: 单个 PDF 路径, output: D:\projects\batch_ocr\output, stages:[recognize,output], pages:0, status:完成}`。
确认：批次级、置顶只有一条输入路径、`pages` 恒 0。

## 成品归属索引

`output/.output-ownership/index.json`：以规范化来源绝对路径为 key（几百条），每条含 `stem` 等 2 个字段；用于定位输出文件名，不需扫盘。

## 对设计的硬约束

1. UI 查询必须以 `files` 为主、分页/LIMIT；88,200 行 `usage_calls` 只能预聚合后展示。
2. 1.15 GB 库不要全表 join 到 Treeview，也不要在 UI 线程做重查询。
3. 必须区分「识别失败」与「生成失败」：`status`、`stage_status`、`error_msg` 三者组合判断。
4. 验收数据用 `output/batch_ocr.db`，但**不要修改它**；测试用临时库夹具。
