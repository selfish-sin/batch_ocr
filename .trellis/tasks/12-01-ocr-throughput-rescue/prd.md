# OCR 吞吐止损与提速：lane 止损、页级并发与文档级优先

## Goal

把「4 本 190~265 页的书」这类批次的墙钟时间从约 39 分钟压到 18 分钟以内，并且不再出现
「某条 lane 整本 0 页、最后在生成阶段才报错」的整本浪费。

## Background（2026-12-01 14:29 实测，4 本新康德主义）

| lane | 书 | 结果 | 折算 |
|---|---|---|---|
| mineru | 价值哲学研究 265p | 3.6 分钟完成 | 0.82s/页 |
| xf-ocr | 法学 254p | 10.5 分钟跑 120 页 | 5.2s/页 → 约 22 分钟 |
| deepseek | 犯罪论 190p | 10.2 分钟跑 50 页，23 次 `output_truncated` | 12.2s/页 → 约 39 分钟 |
| modelbest | 文化哲学转向 215p | 识别 0 页，2 秒后进生成 → `page_blocks 为空` 报错 | 整本报废 |

关键证据：

1. `pages` 表里 `ocr_engine='modelbest'` 历史累计 0 页；这次领走 215 页的书后
   `files.total_pages=0`、`pages=0`，但 `run_recognize` 未报错，直接进入 output。
2. DeepSeek 的截断不是长度问题：真实页面第 10 页 `prompt=909 / completion=426 / finish=stop`
   正常返回 739 字；第 30 页 `completion=4096 / finish=length`，16,384 字全是 `}}}` 复读。
   提高 `max_tokens` 只会让垃圾更长。
3. 硅基流动 DeepSeek-OCR 的 `max_seq_len=8192`：实测 `max_tokens=8192` 被
   `code 20015` 拒绝，7680 可用；现有 4096 是 `core/extra_engines.py:146` 的代码默认值，
   不是配置或界面设置。
4. `--ocr-workers 1` + 每 lane 一本，全批同时只有 4 页在飞；云端逐页引擎的 rpm=60 远未跑满。

## Requirements

### P0 止损（必须）

- R1 退化识别：`finish_reason=length` 时先判断输出是否为复读/退化（如 `}}}` 刷屏），
  退化归为页面级质量失败，不再当作「引擎故障」推熔断，也不再按 `output_truncated`
  误导用户。
- R2 整本降级：同一本书连续 3 页因退化失败后，该书的剩余页跳过主引擎，直接走兜底链；
  下一本书重置。日志各记一次「已整本降级」。
- R3 ModelBest 彻底下线（用户 12-01 决定：没法用就删掉）：
  - `model_cards.json` 删除 `modelbest-ocr` 视觉卡片（GUI 不再出现）；
  - `config.yaml` 的 `engines.modelbest.enabled` 改为 `false`（不构建）；
  - `config.yaml` 的 `lane_order`、`core/engine_lanes.py` 的 `AUTO_POOL_ORDER` 移除；
  - `RETIRED_CARDS` 加入 `modelbest-ocr`，旧配置也无法把它拉回池子；
  - `core/modelbest_ocr.py` 源码保留（git 跟踪属 C 级禁删），只是不可达。
- R3b DeepSeek 退出自动分发：`lane_order` 与 `AUTO_POOL_ORDER` 移除 `deepseek-ocr`，
  卡片保留供手动选择。实测它只在短页可用（历史成功 24 页、最大 935 字），
  自动分发给它等于把一本密页书变成最慢 lane。
- R4 0 页硬门禁：`run_recognize` 结束后若该文件没有任何 `done` 页，标 error 并跳过
  output，错误信息写明「识别 0 页」，不得把问题伪装成生成失败。
- R5 `max_tokens` 保持 4096，并在 `config.yaml` 显式写注释：截断多为模型复读，
  不要靠调大解决。

### P1 提速（必须）

- R6 云端逐页引擎的页级并发默认 2：`--ocr-workers` 未显式指定时，主引擎为
  xf/modelbest/deepseek 取 2，本地引擎仍取 1；GUI「自动分发（推荐）」预设同步为 2。
- R7 保留 `--ocr-workers` 显式覆盖与 GUI 自定义能力。

### P2（本任务只记录，不实现）

- R8 文档级 lane 多本并发：让 mineru lane 在 `cloud_inflight` 允许时同时跑 2 本，
  把 4 本批次压到 8 分钟左右。涉及队列语义与账号闸门，另开任务。

## Non-goals

- 不删除 git 跟踪的适配器源码（`core/modelbest_ocr.py` 等属清理策略 C 级），
  下线通过「卡片 + 配置 + 池 + 退役名单」完成。
- 不修 ModelBest 的接口本身。
- 不改数据库 schema。
- 不提高 DeepSeek 的 `max_tokens`，不靠加长输出解决复读。
- 不改变 mineru 的 `chunk_pages=190` 切块口径。

## Acceptance Criteria

- [ ] 同一批 4 本书重跑，总时长 ≤ 18 分钟（P0+P1）；日志中单本 DeepSeek 退化尝试 ≤ 3 页。
- [ ] 自动分发的「动态取书」只剩 mineru-ocr / xf-ocr；GUI 卡片列表不再出现 ModelBest，
      DeepSeek 卡片保留但不会被自动选中。
- [ ] 人为构造 0 页识别（或复现 215 页书）时，文件在 recognize 阶段标 error，
      不再出现 `assemble_blocks: page_blocks 为空`。
- [ ] 第 30 页这类 `}}}` 输出被判为退化并落到兜底，日志不再出现 23 条
      `输出被 max_tokens=4096 截断`。
- [ ] 新增单测覆盖：退化检测（正常页/复读页样本）、整本降级、0 页门禁、
      自动分发池不含 modelbest。
- [ ] 现有 `tests/` 全绿，不改变成功路径的行为。
