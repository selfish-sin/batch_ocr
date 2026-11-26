# 自动分发引擎（auto-ocr）— 需求

- 状态：Build 完成，待验证收尾
- 日期：2026-11-26
- 分级：**M1**（跨模块但方案清晰，无需切片）
- 形态：纯桌面/CLI 后端（无对外 API，SKIP 前端四态）

## 用户要什么

> "能不能写一个自动分发引擎啊？而不是弄一个引擎的自动分发模式啊，而不是自己选。
> 具体分发逻辑你结合实际啊。一般来说还是以云端引擎做主导。"

三句话拆开：

1. **要一个"自动分发引擎"**（一个可被选中的引擎身份），不是给某个具体引擎加 `mode=auto`。
2. **用户不想再逐本选模型**：默认就该由系统决定用谁。
3. **分发逻辑要结合本项目实际证据**，主路径是云端。

## 现状（改之前）

- 用户必须在"模型配置 → OCR 槽位"或"用户清单行级下拉"里选一张具体引擎卡；
  按书选模型（`--file-engines`）只是把"手选"从批次级降到行级，没有减少选择量。
- 已有能力足够拼出自动分发，只是没有编排层：
  - 文档级云端：`paddle-cloud`（按页计费 20,000 页/天）、`mineru`（按份 5,000 份/天）
  - 逐页本地链：`xiaomi-ocr → paddleocr → rapid-ocr`
  - 文档级失败页已有收尾救援（`_rescue_with_document_fallback`）

## 验收标准

1. `model_cards.json` 有 `auto-ocr` 卡，`slots.ocr` 默认指向它；GUI 槽位下拉、行级下拉都能选到。
2. 选 `auto-ocr` 时：`primary_engine_id == "auto"`、`document_level == True`、
   `per_page_supported == False`、`document_fallbacks == []`。
3. 书级分派按 `paddle-cloud → mineru`；某家不可用/冷却/额度耗尽自动跳过。
4. **只有 0 产出才换下一家**；部分成功不换（防整本双倍计费）。
5. 逐页路径不进编排层，仍由 router 本地链（xiaomi → paddleocr → rapid）接管。
6. 两家都 0 产出 → 返回空 pages，缺页交本地链，不静默丢页。
7. 落库引擎名、状态行、续跑提示、批次预览的计费口径都是**真实引擎**（不是 "auto"）。
8. 一家云端都没配 Key 时不假装可用：主引擎退回逐页链，批次照跑。

## 明确不做

- 不做"逐页级别"的引擎竞速/投票（成本翻倍，且交付拼版面无收益）。
- 不做按书内容（学科/表格占比）分类选引擎——现有证据不足以支撑可靠判据，
  容易变成"看着智能、实际拍脑袋"（参考坑点 50 的教训）。
- 不改各云适配器的内部止损（pending 放弃、额度冷却到次日零点）——沿用。
- 不动 GUI 卡片编辑对话框的表单结构（auto 卡没有 Key/端点，保持只读可用）。

## 影响范围

- `core/auto_dispatch.py`（新增）
- `main.py`（`_create_ocr_router` 装配、`_document_ocr_pages` 口径、`run_workflow` 预览、`_resolve_ocr_card` 短名）
- `model_cards.json`（新增卡 + 槽位默认）
- `gui.py`（默认卡片、`_card_has_key`、状态行引擎名、文档级判定、精度区）
- `tests/test_auto_dispatch.py`（新增）

## 风险与回滚

- 风险等级：M1。
- 不可逆操作：无（无 schema 变更、无数据迁移）。
- 回滚方式：
  1. 把 `model_cards.json` 的 `slots.ocr` 改回任一具体卡片（GUI 一步即可）；
  2. 删 `auto-ocr` 卡；
  3. 代码回滚 `core/auto_dispatch.py` + `main.py` 的 auto 分支即可，其余引擎行为不变。
