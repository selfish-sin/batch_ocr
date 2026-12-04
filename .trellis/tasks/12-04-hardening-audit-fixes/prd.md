# 硬化修复：静默错误成品与重复计费

## Goal

修掉 2026-12-04 全项目审查确认的行为缺陷，使系统不再出现「报告全绿但正文缺字 / 结构塌成一章 / 云端重复扣费 / 冷却被当成缺 Key」。不重构架构。

## Requirements

### A 批（止血）
- A1 `_HTML_BLOCK_TAG_RE` 收紧：标签名后必须是合法属性或闭合符，避免吃掉 `设 a<b 且 c>d`。
- A2 `_SOURCE_META_LEAD_RE` 收紧：只删「整行英文元数据」，不删含中文的正文标题（`## Metadata 管理`）。
- A3 `_LATEX_CMD_RE` 加边界：不删 `C:\Users\name` 与代码里的 `\n`/`\d`。
- A4 `UnisoundAsyncEngine.available` 改为 `@property`。
- A5 `_HEADING_ENGINES` 纳入 `mineru` / `xiaomi`。
- A6 空大纲 `no_chapters` 计入降级、缓存标 `degraded`、交付判定需复核。
- A7 `compute_cache_key` 纳入提示词/证据/质检版本指纹。

### B 批（计费闭环）
- B1 SoMark / PaddleOCR-VL 补 `set_submission_sink`；四家补 `recover_document_submission`。
- B2 `submission_ids_this_call` 改为 per-call 局部变量（三处）。
- B3 `_document_ocr_pages` 包 try，适配器异常降级不穿透。
- B4 轮询 failed 保留服务端原始错误分类。
- B5 `available == False` 区分 cooldown / quota / not_configured。
- B6 救援链加「本本已提交」短路；`skip_ids` 收进 early 链。
- B7 恢复任务传原始完整块页序。
- B8 29 条悬挂提交只读盘点 + 能捞则捞。

### C 批（稳定性/可维护性）
- C1 `mark_stage` 单次加锁。
- C2 `wait_if_paused` 响应停止；lane join 加停止检查。
- C3 `_TLS.file` 在页级 worker 设置。
- C4 GUI 跨线程 Tk 变量走主线程桥。
- C5 孤儿页/空正文页只读报告。
- C6 删除退役引擎死代码（先确认历史数据）。
- C7 hook 脚手架收敛。
- C8 CONTEXT.md 回落到 ≤300 行。

## Acceptance Criteria

- [ ] 清洗四例单测：`设 a<b 且 c>d`、`## Metadata 管理`、`C:\Users\name`、`latex` 词保持原意。
- [ ] 空大纲单测：进入 degradation、缓存 degraded=True、交付判定非 pass。
- [ ] 账本单测：四家引擎都能被 `_submission_engines()` 识别并完成 recover。
- [ ] `grep submission_ids_this_call` 不再出现在 `self.` 实例赋值。
- [ ] 全量 `pytest tests` 通过；`verify.ps1 -Quick` OK。
- [ ] 每批一个 commit。

## Constraints

- 开发版自用工具，不做安全加固、不引入新依赖、不重构 gui.py/main.py。
- 改动必须向后兼容：旧配置、旧缓存、旧数据库不崩。
- 真实云端调用不做（无额度），只用离线测试与真实 TUI 截图。

## Out of Scope

- 多人协作、权限、审计。
- 引擎协议本身的重新设计。
