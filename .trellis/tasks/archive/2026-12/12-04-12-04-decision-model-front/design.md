# 决策模型前台化 - Design（M1 一页版）

## 架构与数据流

```
model_cards.json
  ├─ judge_cards[]  → core.ocr_judge.judge_settings/build_judge_client → Jev 块级抽查
  └─ judge_cards[] (id=page-review) → core.page_review.review_settings → 完结后页级复核
                                       ↑
                              gui.py「决策」页签（管理/测试/拉模型）
```

单一事实源仍是 `model_cards.json`；`config.yaml -> ocr.page_review` 只在没有 `page-review` 卡时作为回落，GUI 永不写 `config.yaml`。Key 永远只进 `.env`（卡片 `api_key` 恒空，`_scrub_card_keys()` 负责搬迁）。

## 契约（本任务新增/变更）

1. `core.ocr_judge.models_url(base_url)`：把 OpenAI 兼容 chat 端点归一到 models 端点（`.../v1/chat/completions` → `.../v1/models`；已是 `.../v1` 时补 `/models`）。
2. `core.ocr_judge.list_models(base_url, api_key_env=None, api_key="", timeout=15) -> list[str]`：`GET`，`Authorization: Bearer`，解析 `{"object":"list","data":[{"id":"..."}]}`（已核对 OpenAI 官方 models/list 文档）；坏响应/非 2xx 抛 `JevError(error_type)`，空列表原样返回。复用 `_post` 的错误分类口径但不发图片。
3. `judge_card()` 仍取**第一张 enabled 卡**（契约不变）；GUI「设为当前」= 把目标卡移到列表首位并置 enabled=True，其余保持原序。
4. `judge_settings()` 新增 `mode = extra.mode or "jev"`，值域 `jev|generic`。`score()/score_best()`：
   - `jev`：保留现有 `minicpm_ocr_jev` 扩展请求体（ModelBest 专用行为，不动）；
   - `generic`：标准 messages（图片 + 文本），文本末尾要求返回严格 JSON `{"prob_yes":0~1,...}`；用现有 `_parse_content` + 字段读取，缺失 `prob_yes` 抛 `JevError("invalid_response")`，**不静默给 0 分**。
5. `core.page_review.review_settings(config, cards=None)`：先找 `judge_cards` 中 `id=="page-review"` 的卡，取 `model_id/base_url/api_key_env` 与 `extra.pages/threshold/enabled`；缺卡/字段时逐项回落 `config.yaml` 与现有默认值。函数签名向后兼容（旧调用只传 config）。
6. `main._init_page_review(config, cards=None)`：把 `_load_cards()` 的结果传入；CLI 无 cards 时行为与今天完全一致。
7. `model_cards.json` 新增卡：`{"id":"page-review","type":"page_review","enabled":true,"model_id":"mimo-v2.6-flash","base_url":"https://tokenrhythm.studio/v1/chat/completions","api_key":"","api_key_env":"TOKENRHYTHM_API_KEY","extra":{"pages":10,"threshold":0.3,"dpi":150,"max_side":1600}}`。不含明文 Key。

## 数据模型

无 DB schema 变更；`judge_cards` 是已有数组，新增一张逻辑卡 + 每个 `extra` 里的可选键，读侧全部有默认值，旧文件直接可用。

## UI 形态（桌面 Tkinter，无 Web 四态）

- 「决策」页签分两块：`Jev 块级判分`（卡片列表、当前标记、启停、阈值、编辑/删除/设为当前/新增、测试）与 `页级复核（整页 VLM）`（启用、模型、端点、Key 环境变量、抽页数、阈值、编辑）。
- 编辑弹窗的模型 ID 用 `ttk.Combobox`（`state="normal"`，允许手输）；旁边「拉取模型」按钮在后台线程请求，成功回填 `values`，失败 `messagebox.showerror` 且**不写 cards**。
- 「判分协议」下拉 `jev/generic`，仅 Jev 卡显示；页级复核卡不显示该字段。
- 所有保存走 `_scrub_card_keys()` + `_save_cards()`，与现有卡片保存口径一致。

## 回滚形态

`git revert` 三个逻辑提交即可；新字段均有默认值，回退代码后旧 `model_cards.json` 仍可读。若用户误配端点，把卡改回默认 `api.modelbest.cn / MiniCPM-OCR-Jev` 即可，无需重跑已出的书。

## 协作模式

单 Agent 垂直改动（后端契约先行 → GUI 接入 → 真实联调）。桌面项目，不涉及多页/多 API 切片编排。
