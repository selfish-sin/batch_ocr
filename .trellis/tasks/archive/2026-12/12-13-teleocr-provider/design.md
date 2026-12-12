# 设计：引入 TeleOCR-Parse 文档级 OCR 引擎

## 架构与边界

照搬本机既有的 `doc_async` 文档级云引擎范式（SoMark / PaddleOCR-VL），不发明新抽象。

- **新适配器** `core/teleocr_cloud.py`：
  - `TeleOCRError(Exception)`：带 `error_type` / `code` / `status_code`，禁止裸抛。
  - `TeleOCRClient`：封装 `POST .../xingchenOcr/multimodal`（return_mode=1）→ 拿 `requestId` → `GET .../asyncResult/query?requestId=` 轮询；`RateLimiter(qpm=60, max_concurrent=1)` 实现 1 QPS；取消探针在轮询循环检查。
  - `TeleOCRParseEngine`：`engine_id="teleocr-parse"`，`document_level=True`、`per_page_supported=False`、`billing="pages"`、`requires_single_worker=True`；对外暴露与 SoMark 一致的 `ocr_document` / `available` / `take_usage` / `set_submission_sink` / `recover_document_submission`。
- **工厂** `core/extra_engines.py`：新增 `teleocr` 分支，读 `config.yaml engines.teleocr`，env `TELEOCR_API_KEY`，卡片覆盖走 `_card_override(cards, "teleocr-parse")`，注册 `out["teleocr-parse"]`（卡片 id 与 engine_id 同名，简化双键）。
- **路由注册** `main.py:_create_ocr_router`：在 `_extra_card_keys` 加 `"teleocr-parse": "teleocr-parse"`（或按实际 engine_id 调整），使 `build_extra_engines` 产物进 `engine_map`，主引擎可选。
- **白名单/协议** `core/engine_lanes.py`：`ADAPTER_CARDS` + `ADAPTER_ENGINES` + `_BUILTIN_PROTOCOLS`(doc_async) + `_AUTO_CARD_KEY_ENV`(`TELEOCR_API_KEY`) + `_DOC_ASYNC_HOSTS` 加 `api-maas.teleai.com.cn`（保证 GUI 探测不误判成 layout_parsing）。**不改** `AUTO_POOL_ORDER`（R9 不进默认池）。
- **配置/卡片**：`config.yaml engines.teleocr`（enabled/base_url/qps=1/chunk 策略）；`model_cards.json` visual_cards 新增 `teleocr-parse` 卡（`api_key=""`，`extra.api_key_env=TELEOCR_API_KEY`，`extra.api_protocol=doc_async`）。
- **CONTEXT.md**：归档时（Phase 3.3）更新索引表与当前状态。

边界：不改逐页链、`error_type` 分类由本适配器返回给 router 兜底、不触碰用户未提交的 struct 层「小红书」卡。

## 数据流与契约

```
run_recognize(card="teleocr-parse")
  → engine_map["teleocr-parse"] = TeleOCRParseEngine
  → ocr_document(filepath, page_nums):
      chunks = 切块(page_nums)            # 按 needed_pages 0 基 + 10MB 字节约束
      for chunk:
        limiter.acquire()                 # 1 QPS
        requestId = POST multimodal(return_mode=1, image=base64, needed_pages=chunk)
        submission_sink(rec)              # 先落提交账本
        polls: limiter.acquire() → GET asyncResult/query → 10000/flag=1 取结果
        pages, errors = pages_from_result(result, chunk)   # page_id 0 基 → orig=chunk[page_id]
      return {ok, pages:{orig:markdown}, errors, engine, submission_ids, ...}
  → router 合并；失败页走 SoMark→本地链兜底
```

**结果解析契约**：`data.words_result` 是 **array**（不是 KIE 的 object）；`words_result[].markdown` 为整块 Markdown，`words_result[].pages[]` 为逐页结构化。页文本优先取 `pages[].content` 按 type 拼接（text/title/equation 取 `text`；table 取 `blocks[].html`；image 取 `image_caption.content` + `image_url`），兜底用整块 `markdown`。页号 0 基映射：若返回页覆盖不足则记 error，不静默漏页。

**错误契约**（对外 `error_type`，供 router）：
- 10000+flag=1 → 成功；10304/HTTP 400 → `bad_request`
- 10202/10203/10903（非入参）/HTTP≥500 → `server_error`；HTTP 429 → `rate_limited`
- HTTP 401/403、网关鉴权码 → `auth_error`（fatal）
- 额度类 message（耗尽/欠费/免费额度不足）→ `quota_error`（冷却到次日零点，复用 `_seconds_until_next_local_midnight`）
- 网络/超时 → `network_error`/`timeout`（cooldown 60s）
- 取消 → `MinerUCancelled` 同款自定义异常或复用现有取消信号，不熔断。

## 兼容性与迁移

- 纯新增：不动现有 MinerU/SoMark/PaddleOCR-VL/逐页链行为；`extra_engines` 构建失败静默跳过，不影响其它卡。
- 新卡默认 `enabled: true` 但无 `TELEOCR_API_KEY` 时不构建 → 不影响无 Key 用户。
- 页号 0 基与 SoMark 一致，`pages_from_result` 单测覆盖错位回归。
- 不改默认自动分发池顺序（R9），老配置的 `lane_order` 完全不受影响。

## 重要权衡

- **Pull vs Push**：本机无公网 `callback_url`，只能 Pull；代价是轮询请求也吃 1 QPS 预算，故轮询间隔取 ≥1s 且与提交共用 limiter。
- **整块 Markdown vs 逐页 content**：`words_result[].markdown` 是整块级、无法可靠按页拆；逐页文本从 `pages[].content` 构造更准，但实现略多。选逐页 content 为主、markdown 兜底，避免整本错页/漏页。
- **切块策略**：官方多页无页数限制但编码后 ≤10MB；按页数切块 + 超字节二次细分（扫描后的大 PDF 单页可能逼近上限）。默认 `chunk_pages` 保守值，超限单页返回明确 error 而非静默。
- **qps=1 的吞吐**：一本中等书 Polar lyn 分钟级，定位为手动补充引擎而非默认主力（R9 依据）。

## 运维 / 回滚

- Key 只在 `.env`（`TELEOCR_API_KEY`），卡片 `api_key=""` + `api_key_env`；提交前明文扫描。
- 回滚：删除新卡 + `config.yaml engines.teleocr` 置 `enabled:false` + `engine_lanes` 白名单条目移除；`extra_engines` 分支留着也因无 Key 不构建。改动均为新增，回滚不影响既有引擎。
- 额度耗尽：`quota_error` 冷却到次日零点；不伪造产出，诚实标 error。
