# 实施记录

## 完成情况

| 项 | 状态 | 说明 |
|---|---|---|
| A1 R4 标签正则收紧 | ✅ | `83c1f6d` 实测 `a<b 且 c>d` 不再被吃 |
| A2 R1 元数据行收窄 | ✅ | 中文标题保留，英文元数据行仍删 |
| A3 R10 LaTeX 命令加边界 | ✅ | `C:\Users\name` 保留 |
| A4 unisound.available → property | ✅ | 调度层可用性判断恢复 |
| A5 `_HEADING_ENGINES` 加 mineru/xiaomi | ✅ | 降级链中间级恢复 |
| A6 大书判空转 review + TTL 缓存 | ✅ | 阈值 30 页 |
| A7 outline key 纳入规则指纹 | ✅ | `OUTLINE_RULES_VERSION` + 提示词内容 |
| B1 SoMark/Paddle 补 sink，四家补 recover | ✅ | |
| B2 `submission_ids_this_call` 改 per-call | ✅ | 三家全部清除实例属性 |
| B3 `_document_ocr_pages` 包 try | ✅ | 异常降级为整本失败 |
| B4 轮询 failed 分类 | ✅ | `core/task_errors.py` |
| B5 不可用区分 cooldown/缺 Key | ✅ | 四家统一 |
| B6 `_tried_doc` 按实际引擎 | ✅ | |
| B7 恢复传完整块页序 | ✅ | |
| B8 悬挂提交盘点 | ✅ | `scripts/submission_recovery_report.py`，29 条全 recover |
| C1 mark_stage 单锁 | ✅ | |
| C2 暂停响应停止 | ✅ | `stop_probe` |
| C3 页级 worker 补 `_TLS.file` | ✅ | |
| C4 GUI 工作线程不直写 Tk 变量 | ✅ | 仅修写操作；读操作风险低，未动 |
| C5 数据异常盘点 | ✅ | `scripts/data_anomaly_report.py` |
| C6 退役引擎删除 | ⏸ 不执行 | 见下 |
| C7 脚手架收敛 | ⏸ 待用户决策 | 见下 |
| C8 CONTEXT.md ≤300 行 | ✅ | 327 → 270 |

## 额外发现并修复

- **2.7 救援链未拦「已提交」的书**：B6 只修了 `_tried_doc`，全量测试暴露
  `_rescue_with_document_fallback` 仍会向第二家云端提交，补了本本级短路
  （`46db512`）。这是审查 2.5 的真正漏洞点。

## 未执行项的理由

### C6 退役引擎删除 —— 不执行

- `core/paddleocr_adapter.py`：`config.yaml` 的 `ocr.engines.paddleocr` 仍存在，
  `main.py:3464` 仍会构建并注册进 `engine_map`。删除会破坏配置兼容。
- `core/hunyuan_ocr_adapter.py`：`gui.py:9434` 仍保留旧卡片 `hunyuan-ocr` 的
  构建分支（卡片已进 `removed_builtins`，但用户可能手工加回）。
- 历史数据：hunyuan 1 页、paddleocr 372 页，`--force-ocr` 重跑仍可能命中。

按 AGENTS.md「代码有引用的、git 已跟踪的一律不删」，保留并在
`docs/engine_retention_plan.md` 已有决策记录，不重复处理。

### C7 脚手架收敛 —— 待用户决策

现状：8 套 agent 目录并存，git 跟踪 275 个文件；
`session-start.py`（844 行）有 4 份完全相同的副本
（`.agents` / `.claude` / `.codebuddy` / `.codex`）。

删除涉及用户可能仍在使用的多个平台，需用户确认保留哪一套后再动。

## 验证

- 全量 `pytest tests`：**1222 passed, 3 skipped**。
- `scripts/verify.ps1 -Quick`：VERIFY OK（F821 0 阻断，F401 43 个仅提示）。
- `scripts/submission_recovery_report.py` 实跑：29 条未收口全部可恢复。
- `scripts/data_anomaly_report.py` 实跑：2731 孤儿页；1181 空正文页
  全为 `blank_skip`/`blank_inferred`（空白页正常标记）；10761 pending。

## 未验证

- 真实云端调用（SoMark/Paddle/Unisound 的 sink 与 recover 只在 mock 下验证，
  无 Key/额度）。
- GUI 人工走查（C4 只改了单点，未做真实点击验收）。
- 那 29 条悬挂提交的实际取回（需要网络与额度，脚本只做只读盘点）。
