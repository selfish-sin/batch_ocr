# 引入天翼星辰 TeleOCR-Parse 云端文档级 OCR 引擎

## Goal

把天翼AI 星辰 MaaS 的 **TeleOCR-Parse（星辰文档解析，算法编码 8000400022）** 作为新的文档级云 OCR 引擎接入 batch_ocr，让用户可以像选 MinerU / PaddleOCR-VL / SoMark 一样选它做整本 PDF/图片的 OCR（输出 Markdown + 版面 JSON），并利用其免费 5000 页额度。

## Background / Confirmed Facts

- **接口不是 KIE**（用户 2026-12-13 纠正）：KIE(8000400029) 是自定义字段抽取，只返回 schema 字段-值，不能做整本 OCR，已排除。
- **TeleOCR-Parse 官方能力**（teleai.com.cn 文档，2026-12-01 更新）：
  - 接入点 `POST https://api-maas.teleai.com.cn/aipaas/ocr/v1/xingchenOcr/multimodal`；鉴权 `Authorization: Bearer <API-KEY>`。
  - 输出 Markdown + 结构化 JSON（版面块 text/title/image/table/equation、页坐标、表格 HTML、图片 URL），支持多页无页数限制。
  - 结果获取两模式：Push（回调 `callback_url`）/ **Pull（`return_mode=1` → `GET /aipaas/lm/v1/asyncResult/query?requestId=...`）**。本机无公网回调，采用 **Pull**。
  - 限制：编码后 ≤10MB，最短边 ≥15px，分辨率 ≤3840×3840；`seqid` 1–32 字符。
  - 状态码：`10000` 成功；`10202` 推理异常、`10203` 上传异常、`10304` 入参错、`10903` 执行失败。**均在 HTTP 200 响应体内**，须按 `code`/`flag` 判成败（与 SoMark 同型）。
  - 用户口径额度：**免费 5000 页，1 QPS**（限流是硬约束）。
- **本机接入范式**（已查证）：文档级云卡走 `extra_engines.py` 工厂 → `main.py:_create_ocr_router` 用 `build_extra_engines` 注册进 `engine_map`（engine_id + 卡片 id 双键）→ `engine_lanes.py` 的 `ADAPTER_CARDS`/`ADAPTER_ENGINES`/`_BUILTIN_PROTOCOLS`(doc_async)/`_AUTO_CARD_KEY_ENV` 登记 → GUI 卡片 + 测试。
- **Key 红线**：明文 Key 只进 `.env`，`model_cards.json` 卡片 `api_key` 留空 + `api_key_env` 指向 `.env` 键名。用户已提供 Key，规划阶段不写入任何文件，实现阶段由用户自行放入 `.env`（拟定键名 `TELEOCR_API_KEY`）。
- **工作树现状**：`model_cards.json` 有一处用户未提交改动（新增 struct 层「小红书」卡，无明文 Key），与本任务无关，不动、不纳入本任务提交。

## Requirements

- R1 新增 `core/teleocr_cloud.py` 适配器：文档级 `document_level=True`、`per_page_supported=False`，Pull 模式提交→轮询→取结果，支持取消探针。
- R2 页号映射：TeleOCR 页号需核对基零/基一（`pages[].page_id` 从 0 起），映射回原书页号，避免整本错页。
- R3 输出转换：`data.words_result[].markdown` 与 `pages[].content` → `{原书页号: markdown}`，表格取 HTML、公式、图片 URL 按现有引擎口径处理。
- R4 错误分类：按官方状态码 + HTTP 状态映射到现有 `error_type`（auth_error / quota_error / rate_limited / server_error / bad_request / sensitive_content），供 router 兜底；禁止裸抛。
- R5 限流：1 QPS 硬约束——提交/轮询调用走串行节流（复用 `RateLimiter`，qpm≤60；账号窗口 `max_inflight=1`），不得并发打爆。
- R6 注册与可选：卡片 + `extra_engines` 工厂分支 + `main` 双键注册 + `engine_lanes` 白名单/协议/env 键映射，使其能被选为主引擎、可被健康探针识别。
- R7 额度口径：免费 5000 页；额度耗尽归 `quota_error` 冷却，不静默吞错（具体本地计数是否实现见 Open Questions）。
- R8 测试：适配器单测（页映射、错误分类、QPS 节流、取消）+ 引擎覆盖/卡片协议/lane 注册相关测试保持绿。
- R9 定位（用户 2026-12-13 确认）：**手动可选文档级主引擎，不进默认自动分发池**。即卡片在 GUI 下拉可选、可设为主引擎；登记为自动分发候选（有适配器）但不写入默认 `AUTO_POOL_ORDER`。1 QPS + 5000 页撑不起默认 lane，用户需要时在 `lane_order` 显式启用。

## Acceptance Criteria

- [ ] AC1 单测通过：页映射正确（不整体错页）、`10000`/错误码/HTTP 错分类正确、1 QPS 节流生效、Pull 轮询与取消探针正确。
- [ ] AC2 全量 pytest 保持绿（当前基线 1320 passed）。
- [ ] AC3 用真实 Key + 一份小样本（1–数页 PDF）端到端跑通：返回 Markdown 非空、页号对齐、落库引擎名正确。
- [ ] AC4 `model_cards.json` 无明文 Key；新卡 `api_key=""` + `api_key_env` 指向 `.env`；提交前 `git diff` 明文 Key 扫描为空。
- [ ] AC5 GUI 下拉可选到该卡，主引擎启动不出现 `no_adapter`；健康探测走 `doc_async` 协议不误判。
- [ ] AC6 CONTEXT.md 同步（新文件入索引、当前状态刷新）。

## Out of Scope

- KIE 字段抽取接口（能力不匹配整本 OCR）。
- Push 回调模式（本机无公网回调地址）。
- 批量余额刷新 / 额度看板 UI（除非用户另行要求本地 5000 页计数可视化）。
- 修改用户未提交的 struct 层「小红书」卡改动。

## Technical Notes（已确认，非阻塞）

- 接口契约、状态码、页号 0 基、Pull 流程见 `research/teleocr-parse-api.md`。
- 定位决策见 R9；不改默认 `AUTO_POOL_ORDER`，但 `ADAPTER_CARDS`/`ADAPTER_ENGINES`/`_BUILTIN_PROTOCOLS`/`_AUTO_CARD_KEY_ENV` 要登记，保证可选、可探测、可绑卡。
- 1 QPS 落在适配器自身 `RateLimiter`（qpm=60, max_concurrent=1），与 SoMark 同款。
