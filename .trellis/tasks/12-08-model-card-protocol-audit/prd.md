# 统一模型卡接口协议并修复连接测试误报

## Goal

把「卡片用哪种接口协议」从 `gui.py` 里按卡片 id 硬编码的 if/else，变成卡片数据里的显式字段 + 一个单一判定函数；并修掉本轮审计出的 4 类协议不匹配。用户价值：连接测试不再误报（PaddleOCR-VL 405 / SoMark 404），换模型后协议自动自洽，配置错误在体检时暴露而不是跑批中途静默失效。

## Confirmed Facts（本轮查证，勿重复验证）

- 用户截图：`PaddleOCR-VL 1.6 连接测试（layout_parsing 接口）` → `HTTP 405 {"code":405,"msg":"Method Not Allowed"}`。已原样复现：`POST https://paddleocr.aistudio-app.com/api/v2/ocr/jobs/layout_parsing` → 405。
- 根因：`gui.py:10428-10445` 的 `_do_test_connection` 按卡片 id 特判（mineru / modelbest / xf / 云知声 / `/chat/completions`），其余全部落到 `_test_visual_card`，后者在 `gui.py:10520-10522` 无条件拼 `/layout_parsing`。
- `paddleocr-vl-1.6` 是「提交任务 → 轮询 → 下载」的异步文档接口，真实入口 `POST /api/v2/ocr/jobs`（`core/paddleocr_vl_cloud.py:179`），**引擎本身正常**：12-05 用该引擎成功解析 374 页（`output/logs/batch_ocr_马尔库塞文集第六卷….log:42,126`）。
- 同一缺陷波及 `somark-ocr`：`POST https://somark.cn/api/v1/layout_parsing` → `404 {"detail":"Not Found"}`（已实测）。
- `auto-ocr` 是编排层无端点，走兜底分支会误报「未配置 Base URL」。
- 免费鉴权端点已实测可用（不消耗解析额度）：
  - Paddle：`GET /api/v2/ocr/jobs/<fake-id>`，有效 Key → 404 `code=11001 jobId 不存在`；无 Key → 401 `Unauthorized`。
  - SoMark：`POST /api/v1/usage`（**表单** `api_key=…`，不是 JSON、不是 Bearer），有效 → 200 `code=0` + 剩余页数；无效 → 200 `code=1107 无效的API密钥`。当前实测 `remaining_paid_pages:4 / remaining_free_pages_today:500`。
- 判分卡 `jev-judge` 现为 `Hy4-flash` @ AMD + `extra.mode="jev"`。实测：mode=jev 时返回自由文本 `The image reads: …` → `_parse_content` 抛 `invalid_response`；同模型换 generic → `prob_yes=0.99`。`MiniCPM-OCR-Jev` + jev → `prob_yes=0.996`。
- 根因：`gui.py:8736 _set_card_model` 只写 `model_id/base_url/api_key_env`，明确不动 `extra.mode`；`core/ocr_judge.py:420` 的 `judge_settings` 对缺失 mode 直接兜底 `"jev"`。
- 整页复核卡 `page-review` 现为 `step-5` @ `api.stepfun.com` + `STRUCT_LLM_KEY_STEP`，用户已从结构层删除阶跃星辰 → 卡片成孤儿；实测 `HTTP 402 quota_exceeded`。对照：`https://tokenrhythm.studio/v1/chat/completions` + `mimo-v2.6-flash` + `TOKENRHYTHM_API_KEY` → HTTP 200 正常。
- 结构层 `ModelVerse` 的 `base_url` 写成 `https://api.modelverse.cn/v1/chat/completions`（其余层是根地址），`ocr_judge.models_url()` 会拼成 `.../chat/completions/models` → 体检里恒 404。
- `xf-ocr` 仍在 `config.yaml:117 auto_dispatch.lane_order`，但启动时被静默丢弃（`自动分发：xf-ocr 不是文档级引擎，忽略`）。

## Requirements

1. **R1 协议单一事实源**：新增 `card_api_protocol(card) -> str`（放 `core/engine_lanes.py`），返回 `orchestrator | local | doc_async | openai_chat | layout_parsing | unknown`。判定顺序：`extra.api_protocol` 显式值 → 内置卡 id → URL 主机/路径形态 → `unknown`。**不得再把未知协议默认成 `layout_parsing`**。
2. **R2 连接测试按协议分派**：`gui._do_test_connection` 改用 `card_api_protocol`；`doc_async` 再按卡片细分 mineru / paddleocr-vl / somark / 云知声，各自用已验证的免费鉴权探针；`orchestrator` 只列池内各卡协议、不发请求；`unknown` 明确提示「请在卡片里指定协议」。
3. **R3 判分协议自洽**：`core/ocr_judge.py` 新增纯函数 `resolve_judge_mode(model, declared)`——显式 `generic` 保留；声明 `jev`（或缺失）但模型不是 `MiniCPM-OCR-Jev` 时自动改用 `generic` 并 WARN 一次。`build_judge_client` 与 `judge_settings` 共用该函数。GUI `_set_card_model` 切换判分卡模型时同步写 `extra.mode`，卡片行显示当前协议。
4. **R4 数据修复**：`model_cards.json` 中 `jev-judge` 的 `extra.mode` 改为 `generic`（保留 Hy4-flash @ AMD）；`page-review` 切回 `tokenrhythm.studio` / `mimo-v2.6-flash` / `TOKENRHYTHM_API_KEY`；8 张视觉卡补 `extra.api_protocol`。~~ModelVerse 结构层 base_url 收敛~~ → 复核后不改：该层本来就不提供 `/models`，404 是探测器拼错地址造成的（`--probe` 已改用 `core.ocr_judge.models_url` 归一），改卡片属于无收益的数据扰动。
5. **R5 配置自检**：扩展 `scripts/health_report.py`，新增「卡片协议自洽」检查组——逐卡检查协议可判定、有适配器（`card_has_adapter`）、`api_key_env` 在 `.env`；判分卡检查 mode 与模型自洽、`base_url/api_key_env` 是否指向已删除的结构层；只读、默认零网络。
6. **R6 回归**：新增单测覆盖协议判定、判分 mode 推断、探针端点选择（纯函数，不联网）；既有 `tests/test_gui_unisound_probe.py`、`tests/test_ocr_judge.py`、`tests/test_page_review.py`、`tests/test_judge_tab.py` 全绿。

## Acceptance Criteria

- [ ] `card_api_protocol` 对现有 8 张视觉卡全部返回预期值，未知卡返回 `unknown` 而不是 `layout_parsing`。
- [ ] 对 `paddleocr-vl-1.6` 点「连接测试」不再发 `/layout_parsing`，改为 `GET /api/v2/ocr/jobs/<fake>`，有效 Key 显示「鉴权通过」。
- [ ] 对 `somark-ocr` 点「连接测试」打 `/api/v1/usage` 表单，显示剩余页数（无额度消耗）。
- [ ] `auto-ocr` 点「连接测试」不再报「未配置 Base URL」，改为列出池内引擎与各自状态。
- [ ] `jev-judge` 在 mode 与模型不匹配时自动走 generic，实测能拿到 `prob_yes`。
- [ ] `page-review` 卡不再引用已删除的 step-5；`review_settings` 解析出的 model 为 `mimo-v2.6-flash`。
- [ ] `scripts/health_report.py`（不带 `--probe`）能报出「判分卡协议不匹配」「复核卡引用已删除结构层」这类配置问题。
- [ ] `pytest` 全量通过，无新增失败。

## Non-goals

- 不改动 OCR 识别主链路（router / lane 调度 / 熔断）。
- 不实现上一轮报告里的「Paddle 块失败 2 次即换 lane」「402 熔断」——属另一任务，本文档只记录。
- 不改 `.env`，不新增 Key。

## Open Questions

- 无（三项决策已由用户确认：建任务 / 复核切回 TokenRhythm / JEV 保留 Hy4-flash 改 generic）。
