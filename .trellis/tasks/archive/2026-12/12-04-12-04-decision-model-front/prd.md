# 决策模型前台化（Jev + 页级复核）- PRD

> 任务：12-04-12-04-decision-model-front
> 风险等级：M1（跨 GUI / core / 配置三个模块，方案清晰，无 DB schema 变更）
> 项目形态：桌面 Tkinter + CLI，无对外 API/IPC → 前端四态与契约一致性条款不适用

## 需求

用户要能自己决定「决策模型」用哪个 LLM，并在前台直接管理，而不是只能在 `config.yaml` / `model_cards.json` 里手改字符串。

当前状态（2026-12-04 核实）：

- Jev 块级判分卡在 `model_cards.json -> judge_cards[0]`，GUI「决策」页签已有启停/阈值/端点/模型 ID/Key 环境变量/真实测试，但模型 ID 只能手打、只能取第一张启用卡、标题写死 MiniCPM-OCR-Jev；
- 完结后页级复核（`core/page_review.py`，默认 `mimo-v2.6-flash` @ tokenrhythm）只读 `config.yaml -> ocr.page_review`，前台完全不可见；今天日志里两次「判分结果不是 JSON」就是它。

## 具体例子

1. 打开「决策」页签 → 点「拉取模型」→ 从当前 Base URL 列出可选模型 → 选一个 → 保存 → 下次批次的 Jev 抽查使用该模型。
2. 新增第二张决策卡（另一家 OpenAI 兼容端点），点「设为当前」→ 抽查改走新卡，无需改代码。
3. 同一页签里把页级复核模型从 TokenRhythm 换成另一家 VLM，填 Key 环境变量名（Key 本身只写 `.env`）→ 完结后的复核报告改用新模型。
4. 拉取模型失败（端点不支持 `/v1/models`、鉴权失败、网络不通）→ 弹明确原因，原有保存的配置不变。

## 验收标准

- [ ] 决策页签列出全部 `judge_cards`，并标出「当前生效」（= 第一张启用的卡，沿用现有 `judge_card()` 契约，不改 core 取值口径）；支持新增、编辑、删除、设为当前。
- [ ] 编辑弹窗含：显示名称、Base URL、**模型 ID（下拉可选 + 可手输自定义）**、Key 环境变量、阈值、类别、判分协议；`api_key` 字段恒空，Key 只从 `.env` 读。
- [ ] 「拉取模型」在后台线程调用 OpenAI 兼容 `GET {base_url}/v1/models`，解析 `data[].id` 填入下拉；失败显示具体错误且不覆盖已有配置。
- [ ] 判分协议可选 `jev`（现有 `minicpm_ocr_jev` 扩展字段）与 `generic`（标准 messages + 要求返回 `{"prob_yes":0~1}` 的 JSON）；换非 ModelBest 模型时可选 generic，避免原请求体被忽略导致全体 0 分。
- [ ] 页级复核作为第二张卡纳入同一页签：可编辑启用、模型、Base URL、Key 环境变量、抽页数、疑似阈值；配置落 `model_cards.json`，`core/page_review.review_settings(config, cards=None)` 优先读卡、缺卡回落 `config.yaml`，不写 `config.yaml`（保留用户本地 lane 改动）。
- [ ] `main._init_page_review(config, cards)` 传入已加载的 cards；CLI 直接运行不带 cards 时行为与今天完全一致。
- [ ] 测试覆盖：模型列表解析（正常/空/坏响应）、generic 判分解析、多卡切换重排、页级复核卡优先与回落、Key 不入库；`tests/test_judge_tab.py`、`tests/test_ocr_judge.py`、`tests/test_page_review.py` 全绿，新测试全绿。
- [ ] 真实 GUI 冒烟：决策页签可见两张卡、能打开编辑、下拉有值、测试按钮走真实调用；提交前 `git diff model_cards.json | grep 'sk-…'` 为空。

## 不做项

- 不接第三方 provider SDK，只走 OpenAI 兼容 HTTP。
- 不做自动鉴权探测 / Key 有效性预检（保留现有「测试」按钮）。
- 不修改 `pages` / `files` / 交付判定；页级复核继续只出报告。
- 不改 Jev 块级抽样率、抽样过滤与落库表结构。
- 不把明文 Key 写进 `model_cards.json`，不写 `config.yaml`。

## 影响范围

- `gui.py`：决策页签 UI、编辑弹窗、模型拉取、卡片重排。
- `core/ocr_judge.py`：`judge_settings` 增加协议字段，`score/score_best` 支持 generic 解析，新增 `list_models`。
- `core/page_review.py`：`review_settings` 接受 cards 参数并优先读卡。
- `main.py`：`_init_page_review` 传入 cards。
- `model_cards.json`：新增 `page-review` 卡（Key 为空串，`api_key_env` 指向 `.env`）。
- 测试：`tests/test_judge_tab.py`、`tests/test_ocr_judge.py`、`tests/test_page_review.py` + 新增模型列表测试。

## 风险与回滚

- 风险等级：M1。
- 不可逆操作：无（纯配置/代码，无 schema 迁移）。
- 风险点：① 非 ModelBest 端点返回格式不同 → 用 `extra.mode=generic` + 严格 JSON 解析，失败只 WARN；② `/v1/models` 不被支持 → 仍可手输模型 ID；③ 误把 Key 保存进 git 跟踪文件 → 复用 `_scrub_card_keys()` 口径，提交前 grep 复检。
- 回滚方式：`git revert` 对应提交；旧配置因新字段有默认值，回退后仍可读。
