# Jev 块级质量抽查落库 - Design

## 架构

数据流（逐页 OCR 成功 → 抽样 → Jev → 落库）：

1. `main.py` 逐页循环，`r["ok"]` 写库成功后（`~1685-1694`），若 `judge.enabled` 且有 `r["words"]`：
   - 按 `sample_rate` 掷骰决定是否抽查本页（默认 5%）；
   - 从 words 里挑选文本长度 ≥4、≤6000 的块，按 `max_blocks_per_book` 全局上限截断；
   - 用当页已渲染的 `img`（`page_integrity`/worker 里已有）按 `bbox` 裁块 → PNG bytes；
   - 调 `JevJudgeClient.score(crop, text, category)` 得 `prob_yes`/`verdict`。
2. 结果写 `ocr_judge_scores`（新表）；异常只 WARN，不影响页状态。
3. 结算/结果面板读该表汇总显示。

## 模块划分

- `core/ocr_judge.py`（已存在）：客户端不改，复用 `score()` / `build_judge_client()`。
- **新增 `core/jev_sampling.py`**：纯函数 `sample_blocks(words, page_img, rate, cap)` + `judge_and_store(...)`，隔离主流程；依赖注入 `client`/`db`，便于离线测试。
- `main.py`：每批 `_init_jev_run(cfg, cards)` 读一次可选配置；逐页成功分支在 `_ocr_worker` 内挂调用点，用同一张送 OCR 的图裁块；按「每本上限」扣预算，发独立 `[EVENT] jev_summary`。
- `core/database.py`：新增 `ocr_judge_scores` 表（CREATE TABLE IF NOT EXISTS）+ 2 个方法 `add_judge_score` / `judge_summary(file_id)`。
- `gui.py`：结算页/结果面板加一行"Jev 抽查"摘要（复用现有事件/DB 读取）。
- `config.yaml`：不落盘修改；代码用 `_load_config()` 内置默认 `ocr.judge={enabled:false, sample_rate:0.05, max_blocks_per_book:20}`，用户日后可自行加 `ocr.judge` 段覆盖。

## 契约

- `judge_config(config) -> dict{enabled, sample_rate, max_blocks_per_book}`：缺键默认关，不写盘。
- `sample_blocks(words:list, rate:float, cap:int) -> list[{text,bbox}]`：无副作用、可单测。
- `judge_and_store(client, db, fid, pn, words, img, rate, cap, category) -> dict{scored, low, errors, sampled}`：吞异常、返回统计；`sampled` 用于扣每本预算。
- `[EVENT] jev_summary {file, scored, low, errors}`：GUI 按批累计；无样本不发。
- 新表字段：`id, file_id, page_num, block_text, prob_yes REAL, verdict, category, model, created_at`；索引 `(file_id)`。

## 数据模型

新表 `ocr_judge_scores`，只增不改；老库由 `_create_tables` 的 `CREATE TABLE IF NOT EXISTS` 自动建齐。

## 回滚形态

revert commit 即关掉可选键读取与热路径调用点；新表留空不碍事。用户从未改 config.yaml，回滚无需动它。

## 协作模式

后端单模块 + GUI 一处展示；无切片。
