# 接入 DeepSeek-OCR 到识别引擎与自动分发池 — PRD

## 需求
把 11-28 评测选型的 `deepseek-ai/DeepSeek-OCR` 接入生产：作为**可选主引擎卡** + **进自动分发池**，默认 `free_ocr` prompt，Key 用新 `SILICONFLOW_EVAL_KEY`（尾号 zvps）。

## 已确认决策（用户 11-28）
- Key：`SILICONFLOW_EVAL_KEY`（新 Key，评测验证可用）；旧 `SILICONFLOW_API_KEY`（尾号 jxzj）保留不动。
- 定位：可选主引擎卡 + 进自动分发池（用户答「两个都要」）。
- prompt：`free_ocr`（`<image>\nFree OCR.`）。
- 明文 Key：用户自行脱敏 `model_cards.json` 的 u2-ocr 卡（3 处 sk- 串）；本次接入不碰该卡。

## 背景
- 坑点 80：2026-11-26 硅基流动旧引擎因 60s 读超时→冷却→熔断整条下线；`RETIRED_CARDS` 硬过滤 `siliconflow-ocr`。
- 坑点 81：11-28 复评证明 DeepSeek-OCR p50 3.3s / p95 7.3s、正文 0.992、0 复读，与旧引擎超时不同，可以恢复接入。
- 复用 `core/openai_compat_ocr.py`（OpenAI 兼容逐页适配器，已内建 RPM 令牌桶 + `strip_vl_marks` + 账号闸门），不新造适配器。
- `OpenAICompatOCREngine.DEFAULT_PROMPT = "OCR:"`，必须显式配置 `prompt = "<image>\nFree OCR."`，否则效果与评测不符。

## 验收标准
- [ ] `core/extra_engines.py` 新增 deepseek 分支，用 `OpenAICompatOCREngine`，Key 从 `SILICONFLOW_EVAL_KEY` 读，缺 Key 跳过不抛异常。
- [ ] `config.yaml` 加 `ocr.engines.deepseek` 段（enabled / api_key_env / base_url / model / prompt / rpm / request_timeout / max_image_side / strip_marks），并更新「siliconflow 已下线」注释口径。
- [ ] `main._create_ocr_router` 的 `_extra_card_keys` 加 `"deepseek": "deepseek-ocr"` 映射。
- [ ] `core/engine_lanes.py`：`AUTO_POOL_ORDER` 加 `deepseek-ocr`、`_AUTO_SPEED_WEIGHT` 加权重、`RETIRED_CARDS` 只退役旧 `siliconflow-ocr`、`_AUTO_CARD_KEY_ENV` 加 `deepseek-ocr` 的 Key 变量。
- [ ] `gui.py` retired 集合只保留旧 `siliconflow-ocr`，新卡不被过滤。
- [ ] `model_cards.json` 加 `deepseek-ocr` 视觉卡（`api_key=""`、`extra.api_key_env=SILICONFLOW_EVAL_KEY`），**不碰 u2-ocr 明文 Key**。
- [ ] 全量 pytest 通过；`verify.ps1 -Quick` OK。
- [ ] 真实冒烟：用新 Key 走 `main._create_ocr_router` 单页识别，确认引擎名落 `deepseek`、文本非空、无标记残留。
- [ ] 提交前 `git diff` 无明文 sk- 串；用户脱敏后再提交。

## 不做项
- 不新建 OCR 适配器文件；不加 grounding_md 卡（用户只要 free_ocr）。
- 不改本地兜底链 `fallback_order`（逐页云不进本地链）。
- 不动 `SILICONFLOW_API_KEY`（旧 Key）、不动 u2-ocr 卡内容。
- 不改 CONTEXT.md 的选型结论（已提交），只追加接入状态。

## 影响范围
- 代码：`core/extra_engines.py`、`main.py`、`core/engine_lanes.py`、`gui.py`。
- 配置：`config.yaml`、`model_cards.json`（用户脱敏后提交）。
- 文档：CONTEXT.md 当前状态 + 坑点 81 补「已接入」。

## 风险与回滚
- 等级：M1（跨 4 代码文件 + 2 配置 + GUI，无 schema 变更；Key 安全边界由用户脱敏把关）。
- 风险：逐页云进书级池有 11-26 踩坑史 → 用 `AUTO_LANE_PAGE_CAP=300` + 账号闸门 + 熔断控制；新引擎 p95 7.3s 远低于旧引擎 60s，风险可控。
- 风险：明文 Key 进 git → 用户脱敏前不提交 `model_cards.json`。
- 回滚：`git revert` 各提交；卡片可从 GUI 删除；`RETIRED_CARDS` 可重新加回 `deepseek-ocr`。
