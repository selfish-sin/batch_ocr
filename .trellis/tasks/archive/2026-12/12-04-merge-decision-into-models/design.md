# 设计：合并决策模型到模型管理页

## 架构决策（一句话）

界面上取消独立决策页、把两块配置并入模型页靠前位置；数据上让判分卡/复核卡**显式引用**结构层卡的连接三要素，用途参数各自独立。默认不引用，避免文本模型被误用为 VLM。

## 边界

- **数据边界**：`struct_cards.layers[]` 是「连接配置」的单一来源；`judge_cards[]` 保留「用途配置」（阈值/协议/抽页）与可选 `ref`。
- **解析边界**：`resolve_card_ref(card, cards)` 是唯一的解引用入口，core 与 GUI 共用；返回一份合并后的 dict（不修改原卡）。
- **行为边界**：判分/复核客户端构建链路（`build_judge_client`、`_page_review_client`）与结构层 `load_struct_layers()` 互不侵入。

## 数据流

```
model_cards.json
  ├─ struct_cards.layers[]  ──base_url/model/api_key_env──┐
  └─ judge_cards[] (ref=层id + extra 用途参数)            │
                                                          ▼
                        resolve_card_ref(card, cards) → 合并视图
                           ├─ judge_settings() → JevJudgeClient（送块图）
                           ├─ review_settings() → PageReviewClient（送整页图）
                           └─ GUI 显示/编辑
```

## 契约细节

### `resolve_card_ref(card, cards) -> dict`

- 输入：单张卡 dict + 整个 cards dict。
- 步骤：
  1. 浅拷贝 `card`，读 `ref`；无 `ref` / `cards` 非 dict / `judge_cards` 以外结构异常 → 返回原拷贝。
  2. 在 `struct_cards.layers[]` 按 `id` 精确匹配（新增层时由 GUI 生成稳定 id；旧层缺 id 时用 `name` 兜底匹配，但仅当 name 非空且唯一）。
  3. 命中后，对 `base_url` / `model`（GUI 里是 `model_id`）/ `api_key_env` 逐个取值：**卡上已有非空值优先**，否则取被引用层的值。
  4. 组合键 `model_id` 与 `model` 统一：返回 dict 里两者都填成最终模型 ID，兼容 `judge_settings`（读 `model_id` 优先）与 `review_settings`（读 `model_id` 或 `model`）。
  5. 任何异常（缺字段、类型不对、引用失效）→ 静默回落，不抛异常、不记 WARNING 噪声。
- 幂等：对同一输入重复调用结果一致；不写回 `cards`。

### 数据格式

```jsonc
// struct_cards.layers[] 每一项新增可选稳定 id（GUI 新建时生成）
{ "id": "llm-a1b2", "name": "deepseek", "base_url": "...", "model": "...", "api_key_env": "..." }

// judge_cards[] 判分卡/复核卡新增可选 ref
{ "id": "jev-judge", "ref": "llm-a1b2", "extra": { "mode": "generic", "threshold": 0.7 }, ... }
{ "id": "page-review", "ref": "llm-c3d4", "extra": { "pages": 10, ... }, ... }
```

- 旧文件无 `id` / `ref` 时完全按现行为工作，无需一次性迁移脚本。

### GUI 变更点

- `gui.py:1990`：移除 `_add_tab("tab_decision", ...)`；`tab_decision` 属性保留指向 `tab_model`？→ 不保留，改为彻底删除；同步修 `test_judge_tab.py`。
- `gui.py:7816-7823`：删除「打开决策页」跳转块。
- `gui.py:7714 _build_model_tab()`：在 `_build_struct_section(tab)` **之前**插入 `_build_judge_section(tab)` 与 `_build_review_section(tab)`，保证第一屏可见；两方法内 `tab` 参数改为 `self.tab_model`。
- `_edit_judge_card()` / `_edit_review_card()`：新增「引用模型池卡」下拉，选项来自 `_struct_layers()` 的 `(id, name/model)`；选择后写入 `ref` 并清空本地三要素；提供「取消引用」回到手填。保留「拉取模型」按钮。
- `_render_judge_section()` / `_render_review_section()`：显示时调用 `resolve_card_ref`，info 行标注「来自模型池：<name>」或「本地配置」。

## 兼容性与迁移

- 无 schema 强制迁移：`ref` / `id` 均可选；旧卡、旧层照常工作。
- `judge_settings(cards)` / `review_settings(config, cards)` 签名不变，内部对拿到的 card 先过 `resolve_card_ref`。
- `scripts/jev_score.py`、`main.py:_init_page_review` 调用方式不变。
- `config.yaml` 的 `ocr.page_review` 回落与 enabled 优先级不动。

## 权衡与风险

| 决策 | 收益 | 代价 / 缓解 |
|---|---|---|
| 显式 ref、默认不引用 | 不会把文本模型误当 VLM；老行为零变化 | 用户需主动选一次；编辑器给出提示 |
| 界面合并回模型页 | 一个入口管所有模型 | 必须放靠前，否则 12-04「找不到」问题复现；验收需真实截图 |
| 单一 resolve 函数 | 避免三处解引用漂移 | core 与 GUI 都改为调用它，测试覆盖三入口 |
| 不自动探测 VLM | 不引入网络探测/误判 | GUI 提示 + 保留「测试」按钮由用户验证 |

## 回滚点

- 每一步独立 commit：① core 解引用 + 测试 → ② GUI 界面合并 → ③ GUI 编辑器引用下拉 → ④ CONTEXT.md 回写。
- 回滚按 commit 逆序，数据与旧版完全兼容（只是多出可选字段）。
