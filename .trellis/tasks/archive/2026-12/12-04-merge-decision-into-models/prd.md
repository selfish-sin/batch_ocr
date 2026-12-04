# 合并决策模型到模型管理页

## Goal

用户只在「模型」页配一次 LLM 端点/模型/Key，块级判分与整页复核就能复用同一份连接配置；决策相关控件不再单独占一个页签。价值：消除两处重复填写，同时不丢掉今天刚做的多卡切换、拉模型列表、整页复核等能力。

## Background（已查证事实）

- 结构层卡：`model_cards.json → struct_cards.layers[]`，字段 `base_url / model / api_key_env / name / enabled / reasoning_effort`；消费者 `core/generation/providers.py:357 load_struct_layers()` → `LLMCascade.chat_json(system, user)`（`providers.py:187`）——**纯文本请求，要严格 JSON outline，不送图**。
- 判分/复核卡：`model_cards.json → judge_cards[]`，两类：
  - Jev 块级判分：`core/ocr_judge.py:344 judge_settings()` / `:364 build_judge_client()`，VLM，送「bbox 裁剪块图 + 文本」，返回 `prob_yes`（`jev` 专用扩展或 `generic` JSON）。
  - 整页复核：`core/page_review.py:88 review_settings()`，VLM，送「整页图 + OCR 文字」，返回 `verdict/errors`。
  - 两者字段 `model_id / base_url / api_key_env / extra{...}`；`judge_card()`（`ocr_judge.py:329`）与 `review_card()`（`page_review.py:78`）已按 `id=page-review` / `type=page_review` 区分。
- 连接三要素在两套配置里结构完全一致，Key 一律只放 `.env`，`model_cards.json` 是 git 跟踪文件、禁止明文 Key。
- 界面现状：`gui.py:1988-1990` 注册「模型」和「决策」两个页签；`gui.py:7714 _build_model_tab()` 里 `gui.py:7816-7823` 有一条「打开决策页」跳转；决策页 `gui.py:8376 _build_decision_tab()` 挂 `gui.py:8405 _build_judge_section()` 与 `gui.py:8748 _build_review_section()`。
- 历史约束：2026-12-04 才因「前台其实没见」把决策区从模型页深处提出来成为独立页签（测试 `tests/test_judge_tab.py:41` 锁定）。本次合回去必须放在模型页**靠前显眼**位置，不能重蹈「埋在底部找不到」覆辙。
- 外部消费者：`scripts/jev_score.py:135-144` 用整个 `model_cards.json` 调 `judge_settings(cards)` / `build_judge_client(cards)`；`main.py:622` 把 cards 存进 `_JEV_CARDS`，`main.py:664 _init_page_review(cfg, cards)` 同理。`judge_settings` / `review_settings` 必须继续接受整个 cards 字典并独立解析。
- codegraph 已确认：仓库内没有现成的「卡片引用/解引用」实现，需新增但只应有一处。

## Requirements

- **R1 界面合并**：取消独立「决策」页签（`gui.py:1990`），把 Jev 判分区与整页复核区搬进「模型」页，放在结构层卡池**上方**（进入模型页第一屏可见）。删除 `gui.py:7816-7823` 的跨页跳转提示。保留 `_judge_body` / `_review_body` 等控件属性名，减少测试与外部引用震荡。
- **R2 单一数据源（显式）**：判分卡与复核卡可新增可选字段 `ref`，指向 `struct_cards.layers[]` 中一张卡的 `id`。存在且命中时，`base_url / model / api_key_env` 以被引用卡为准；**卡上显式填写的同名非字段优先于引用值**。无 `ref` 或引用失效时完全走旧路径，行为与今天一致。
- **R3 一处解析**：新增唯一的 `resolve_card_ref(card, cards)` 辅助函数；`judge_settings()`、`review_settings()` 与 GUI 显示层都调用它，禁止三处各写一遍解引用逻辑。
- **R4 编辑器改造**：`_edit_judge_card()`（`gui.py:8576`）与 `_edit_review_card()`（`gui.py:8808`）增加「引用模型池卡」下拉（列出 `struct_cards.layers` 的 name/model），选中后三要素显示为「来自模型池」并清空本地值；保留手动填写与「拉取模型」按钮作为覆盖手段。
- **R5 显式选择、默认不变**：已内置的 Jev 卡与整页复核卡**默认不设 `ref`**，保持今天行为；是否复用由用户在编辑器里主动选。GUI 需提示「所选模型必须支持视觉输入，否则判分/复核会失败」。
- **R6 能力边界不合并**：只合并连接三要素；`mode / threshold / category`（判分）与 `pages / dpi / max_side / threshold`（复核）仍是各自 `extra` 字段；`load_struct_layers()` 读取逻辑不变。
- **R7 Key 红线**：任何写入路径不得把 `.env` 里的 Key 明文写进 `model_cards.json`（沿用 `_scrub_card_keys()`）。

## Technical Notes

- 风险点：结构层大多是文本模型（deepseek-flash、step-5、MiniMax 等），VLM 只有少数（如 MiniCPM-V-4.7-1B）。因此 R5 的「默认不引用」是必要保护，不能自动把判分/复核指向第一张结构层卡。
- `ref` 解析必须容忍：引用 id 不存在、被引用卡 `enabled=false`、被引用卡缺三要素——一律回落卡自身字段，不得抛异常、不得连坐交付。
- `config.yaml → ocr.page_review` 的旧回落（`page_review.py:100-128`）与「config 显式 enabled=false 优先」（`page_review.py:107-112`）必须保留。
- `judge_card()` 已排除 `page-review` 卡（`ocr_judge.py:335-340`），解引用后仍须保持该过滤不被绕过。

## Acceptance Criteria

- [ ] 打开 GUI 只有「模型」页签（无「决策」），进入模型页第一屏可见 Jev 判分区与整页复核区；`_judge_body` / `_review_body` 挂在 `tab_model` 下。
- [ ] 在结构层新增一张卡后，判分/复核编辑器下拉能选到它；保存后该卡带 `ref`，GUI 显示连接来源为「模型池」。
- [ ] 改被引用卡（如 base_url）后，判分/复核实际调用跟随变化；手动填写的三要素能覆盖引用值。
- [ ] 无 `ref` 的旧卡、引用失效、`config.yaml` 回落三条路径行为与改动前一致。
- [ ] `scripts/jev_score.py` 仍能通过 `judge_settings(cards)` 正常构建客户端。
- [ ] `python -m pytest tests/ -q` 全绿（当前基线 1184 passed），无 Key 明文写入 `model_cards.json`。

## Out of Scope

- 不改判分/复核的协议与算法（`jev/generic`、抽页、阈值、报告）。
- 不改 `load_struct_layers()` 与结构恢复 cascade 语义。
- 不做自动引用、不做模型能力探测（是否 VLM 由用户判断）。
- 不动 config.yaml 写入策略（GUI 永不写 config.yaml）。
