# Jev 块级质量抽查落库 - PRD

> 日期：2026-12-03　等级：M1　状态：Verified（用户选「质量抽查落库」路线）

## Goal

把一直闲置的 MiniCPM-OCR-Jev 决策模型接入真实批次：对**有 bbox 的逐页 OCR 结果**做块级抽样判分，prob_yes 落库、GUI 可见、低分给"建议复核"提示；不拦主流程、失败不影响识别。

## Background

Jev 模型可用（真实实测：正确文本 prob_yes≈0.997、乱码≈0.0001），但 `core/ocr_judge.py:1` 明写"实验性，不接热路径"，`main.py` 零引用、库里零痕迹。唯一入口是 GUI 手动测试按钮 + `scripts/jev_score.py`。用户要求"加进去，要不然摆着干嘛"。

关键约束：Jev 只接受 bbox 裁剪块（原图小块 + 该块文本）；文档级云端（主力）只回纯 markdown、无 bbox（main.py:804 `words=[]`），覆盖不了；只有逐页 OCR（xiaomi/paddle/xf）的 `words` 带 bbox。故选"逐页链 + 抽样"路线，不硬塞文档级。

## Requirements

1. 逐页 OCR 成功落库时（`main.py:1685-1694` 的 `r["ok"]` 分支），按配置概率抽样（默认每页 5%，上限每本若干块）对 `r["words"]` 里的块做 Jev 判分。
2. 判分结果落库：新增表 `ocr_judge_scores`（file_id/page_num/block_text/prob_yes/verdict/category/model/created_at），复用 `Database._exec`，不改 pages 表。
3. GUI 可见：结算页/结果面板显示"Jev 抽查 N 块，低分 M 块（建议复核）"；不替换现有"内容质量"档位。
4. 失败隔离：Jev 调用异常/缺 Key/限流 → 记一条 WARN 日志，识别照常完成，绝不因判分失败让页变 error。
5. 开关与参数：代码读取可选 `ocr.judge.enabled`（默认 false，显式开）、`sample_rate`（默认 0.05）、`max_blocks_per_book`（默认 20）；**不写 config.yaml**——该文件有用户本地 lane/card 改动，保持原样。卡片仍在 `model_cards.json -> judge_cards`，本任务也不改它。

## Non-Goals / 边界

- 不接文档级云端页（无 bbox，Jev 会拒绝整页图）。
- 不参与质量门：低分只提示复核，不判页失败、不触发兜底重跑。
- 不重渲染 PDF：用逐页 OCR 已有的 `img` 缓存裁块（`words[].bbox` 是原图像素坐标）。
- 不改 `OUTPUT_RULES_VERSION`（判分结果不影响成品内容）。
- 不改 model_cards.json（用户换卡改动保留）。
- 不改 config.yaml（用户换卡后的 lane_order 改动保留）；开关通过可选键生效，缺键即关闭。

## Acceptance Criteria

- [x] 开关默认关；打开后逐页 OCR 命中抽样才调用 Jev，未命中零调用（`test_main_jev_defaults_off_no_client`）。
- [x] 判分结果写入 `ocr_judge_scores`，可读出按书/按页统计（真实调用已落库 1 行）。
- [x] Jev 失败（缺 Key/网络/限流）不中断识别、页仍 done（`test_judge_and_store_persists_and_isolates_errors`）。
- [x] GUI 结算页与结果面板显示 Jev 抽查摘要（有数据时；`test_judge_summary_text_and_snapshot_copy`）。
- [x] 新增 schema 由 `CREATE TABLE IF NOT EXISTS` 兼容老库（数据库层随老库打开即建）。
- [x] 离线测试全绿（5 个抽样测试 + 7 个 GUI/Jev 测试 + 46 个定向回归），真实调用 1 次验证（file_id=484/page=252，`prob_yes=0.0074`，低分提示）。

## Risks & Rollback

- 风险等级：M1。
- 不可逆操作：无（新表 + 新配置键，不改既有数据）。回滚 = revert commit + 可留空表。
- 成本：Jev 按块调用，默认每页 5%/每本 20 块上限可控；开关默认关，不开零成本。
