# TeleOCR-Parse 官方文档要点（星辰文档解析，算法编码 8000400022）

来源：天翼AI 开放平台 teleai.com.cn 官方文档（2026-12-01 更新），2026-12-13 经 Exa 抓取核实。
用途：确认接口能力/契约，判断能否承担 batch_ocr 的文档级整本 OCR。

## 结论

**能**做文档级整本 OCR：输出 Markdown + 版面结构化 JSON，多页无页数限制，与 batch_ocr 的 `doc_async` 引擎范式同构。用户最初说的 KIE(8000400029) 是字段抽取，能力不匹配，已排除。

## 接入点

- 主接口：`POST https://api-maas.teleai.com.cn/aipaas/ocr/v1/xingchenOcr/multimodal`（Content-Type: application/json）
- 结果查询（Pull）：`GET https://api-maas.teleai.com.cn/aipaas/lm/v1/asyncResult/query?requestId=<id>`
- 鉴权：请求头 `Authorization: Bearer <API-KEY>`（长效 API Key）

## 请求参数（主接口顶层）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| seqid | string | 是 | 1–32 字符，每次调用不同 |
| image | string | 是 | base64（image_type=1）或 URL（image_type=0） |
| image_type | int | 否 | 0=URL（默认），1=base64 |
| return_mode | int | 否 | 0=Push 回调（默认）；**1=Pull 拉取** |
| callback_url | string | 条件 | return_mode=0 时必填；本机无公网回调 → 用 1 |
| needed_pages | array | 否 | 指定页码，元素 int 或 [start,end]，**0 基**，默认全部 |
| html_escape | boolean | 否 | 默认 true |

**image 限制**：编码后 ≤10MB；最短边 ≥15px；分辨率 ≤3840×3840；支持 JPG/JPEG/PNG/BMP/WebP/PDF；多页无页数限制；URL 须 http(s):// 开头。

## 响应结构

- 顶层：`seqid` / `code`（10000 成功）/ `message` / `flag`（1 成功 0 失败）/ `data`
- `data.timeSecond`、`data.words_result`（array）
- `words_result[]`：`total_page_number`（int）、`markdown`（string，整篇 Markdown）、`pages`（array）
- `pages[]`：`page_id`（**0 基**）、`width`、`height`、`discarded_blocks`（页眉页脚）、`content`（array）
- `content[]` 通用：`type`（text/title/image/table/equation）、`angle`、`index`、`pos`（[x0,y0,x1,y1]）
  - text/title/equation：额外 `text`
  - image：`blocks`（image_body{image_url} / image_caption{content}）
  - table：`blocks`（table_body{html,image_url} / table_caption{content}）
- Pull 模式：主接口返回 `requestId`；查询接口响应结构同主接口。

## 状态码（均在 HTTP 200 响应体内，须按 code/flag 判成败）

- 10000 成功
- 10202 算法推理异常 → 可重试（server_error / task_failed）
- 10203 文件上传结果存储异常 → 可重试
- 10304 入参错误 → bad_request
- 10903 服务执行失败/入参校验失败 → 看 message 细分
- 网关公共状态码另见官方文档（鉴权失败/限流/服务异常）→ 401/403→auth_error，429→rate_limited，≥500→server_error

## 用户口径约束

- 免费 5000 页；**1 QPS 硬限流** → 提交与轮询都需 ≥1s 间隔，且实例 max_concurrent=1。
- Key 用户提供，规划阶段不落盘；实现阶段由用户放入 `.env`（拟定 `TELEOCR_API_KEY`），卡片只写 `api_key_env`。

## 与本机范式对照

- 协议归类 `doc_async`（提交→轮询→取结果），归入 `engine_lanes.PROTOCOLS`。
- 页号 0 基，与 SoMark 同型 → 必须 `orig = chunk_pages[page_id]` 映射回原书页号。
- 限额从 10MB→qps，SoMark 用 `RateLimiter(qpm=qps*60, max_concurrent=1)`，本引擎 qps=1 → qpm=60。
- 结果解析重点：`data.words_result` 是 array（不同于 KIE 的 object）；Markdown 在 `words_result[].markdown`，逐页结构化在 `words_result[].pages[]`。
