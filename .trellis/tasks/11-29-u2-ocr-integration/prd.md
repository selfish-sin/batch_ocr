# 修复「卡片存在但没适配器」的静默降级 + 修正 u2-ocr 连接测试

## Goal

别再让「选了某张卡、实际跑的是本地 PaddleOCR」这种静默换引擎发生；连接测试对
云知声 u2-ocr 这类异步接口给出真实原因，而不是一律「检查 Base URL」。

## 背景（2026-11-29 实测，不是推测）

- 用户自建卡 `custom_1795848732`（u2-ocr，Key 在 `.env` 的 `U2OCR_API_KEY`）是
  `slots.ocr`，界面能看到能选，但 `main._create_ocr_router` 的 `engine_map` 没有
  这个 id → 静默 `primary = paddle_engine`，批次实际跑本地 PaddleOCR。
  `output/usage/*.md` 里已有 `primary: custom_1795848732` 的历史批次。
- 该卡的「连接测试」套的是 MinerU 的同步 `/layout_parsing` 探针，
  `POST https://maas-api.unisound.com/v1/layout_parsing` 返回
  `HTTP 404 {"base_resp":{"status_code":100301,"status_msg":"path error: /v1/layout_parsing"}}`。
- 官方 U2-OCR 是**异步文档解析**：`POST /v1/files/upload`（purpose=`ocr_async_input`）
  → `POST /v1/files/parser/tasks{file_id, model:"u2-ocr"}` → `GET /v1/files/parser/tasks/{task_id}`
  （status=Waiting/Processing/Success/Failed，成功给 md_file_url / json_file_url）。
- 真实调用验证：`/v1/files/upload` 成功（file_id 正常返回），建任务返回
  **HTTP 404 + 100105 `model error: no model u2-ocr permission`**；
  `GET /v1/models` 的 30 个模型里**没有任何 OCR 模型**。
  → 该 Key 有效、接口正确，但账号**未开通 u2-ocr**，接入适配器暂时无法真实验收。

## Requirements

1. 主引擎解析：卡片没有适配器时必须**启动即失败并点名**，不得静默退回本地。
2. 有适配器但本次未构建成功（缺 Key/依赖）：保留降级，但必须留 warning。
3. 行级手选（manifest / `files.ocr_card`）到无适配器的卡：该本按本批默认引擎处理，
   日志/控制台点名，不得静默落到本地 PaddleOCR 记账。
4. GUI「启动新批次」前置校验：选中无适配器卡时弹窗拦下并说明原因。
5. 连接测试：云知声 MaaS 地址走「上传 → 建任务 → 查询」探针，错误码翻成人话
   （100105 模型未开通 / 100301 路径错 / 100101 鉴权 / 100501 限流）。
6. 非云知声的自定义视觉卡：404 提示不再只怪 Base URL，且标注「无适配器，测试通过也不能识别」。
7. 卡片「有没有适配器」只允许一个定义点（`core/engine_lanes.ADAPTER_CARDS`）。

## Acceptance Criteria

- [x] `card_has_adapter("custom_1795848732") is False`，池内 4 家全为 True。
- [x] `python main.py --ocr-card custom_1795848732 ...` 退出并打印
      「卡片 'custom_1795848732' 没有 OCR 适配器…（可用: deepseek-ocr, …）」。
- [x] GUI `_start_batch` 在该卡上被拦下（冒烟验证）。
- [x] 真实调用新探针 → 打印「② 建任务（HTTP 404）：❌ 模型未开通（100105）→ 去控制台开通」。
- [x] 全量 pytest 绿、`verify.ps1 -Quick` VERIFY OK。
- [ ] 适配器本体（上传→建任务→轮询→按页回填）：**阻塞**，需账号先开通 u2-ocr；
      未开通时拿不到一次成功响应，无法确定 md/json 是否含页码信息。

## Notes

- 用户明确要求「两个都做」；但模型权限是外部阻塞，按「不用自动化测试冒充真实验收」
  的规则，适配器留到开通后再做，不写未验证的按页回填代码。
- 任务结束前必须更新 `CONTEXT.md` 与坑点（新增坑点：卡片存在 ≠ 引擎可用）。

## 2026-11-29 深夜更新（解锁模型 id 后）

- 阻塞点其实不是「账号没开通」而是 **模型 id 用错**：`u2-ocr`/`u2` 返回
  `100105 no model … permission`，本账号真正可用的是 **`u2-flash`**
  （建任务 200、轮询即刻 Success、返回 `json_file_url`）。
- 适配器已按真实响应落地：`core/unisound_async_adapter.py`
  （上传 → 建任务 → 轮询 → 取 JSON，按块内 1 基页码映射回原书页号）。
  单元测试 9 例（页码映射/空页/图片单页/权限失败停块/欠费分类/冷却/缺 Key）。
- 新的外部阻塞：**账户欠费**，建任务返回 `100104 您的账户已欠费`（HTTP 403），
  上传仍 200。故「页级回填到成品」仍无成功样本，AC 最后一条保持未勾选。
- 充值后验收方式：`UnisoundAsyncEngine.ocr_document('<真实PDF>', [1,2,3])`
  或跑 `_jobs/u2_ocr_probe/`，确认页号对齐、成品正文完整，再归档任务。
- 提交：`e508b2f`（适配器+接线+测试）、`21b1bca`（GUI 拦截/错误码文案）。
