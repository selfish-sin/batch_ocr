# Error Handling

> 本文件描述**当前代码里真实存在**的错误契约。引擎/编排层一律用 dict +
> `error_type`，API 统一用 `{detail, error_type}`；不存在 `ErrorInfo` dataclass、
> `job_events` 表或前端 `UIState<'error'>` 层。

---

## 1. 分层契约

| 层 | 返回/抛出 | 谁负责定性 |
|----|----------|-----------|
| OCR / AI 适配器（`core/*_cloud.py`、`core/*_api.py`） | `dict`，含 `ok` / `pages` / `errors` / `error_type`；或带 `error_type` 属性的异常 | 适配器按响应码/任务状态分类，`core/task_errors.py::classify_task_failure` 是轮询失败的单一归类出口 |
| 编排层（`core/auto_dispatch.py`、`main.py`） | 汇总 dict：新增 `page_engines`、`submission_ids`、`submitted`、`tried` | 不发明新类型；透传引擎类型，未分类异常映射 `internal_error` |
| 持久化 | `pages.error_msg`、`logs`、`usage_calls.error_type`、`ocr_submissions.status/meta_json`、`api_jobs.error/error_type` | 旁路记账失败不能吞掉识别结果；写失败必须让调用方看得见 |
| FastAPI（`server.py`） | HTTP 状态码 + `{"detail": ..., "error_type": ...}` | 保留原有 status/detail，只补稳定的 `error_type` |

常见引擎 `error_type`：`missing_api_key`、`cooldown`、`quota_error`、`auth_error`、
`network_error`、`timeout`、`server_error`、`sensitive_content`、`empty_result`、
`task_failed`、`cancelled`、`document_fallback_needed`、`ledger_error`、
`submission_pending`、`internal_error`。判断一律取 `split(":", 1)[0]`，因为历史
代码会把原因拼在冒号后面（如 `timeout: poll timed out`）。

## 2. 分层落地规则

- **不裸抛**：适配器把远端失败变成带 `error_type` 的 dict/异常，router 走兜底。
  唯一例外是Database 写失败：`core.database.Database.record_submission` 返回
  `False` 并记日志，上游 sink 必须检查返回值并阻止本次远端 POST。
- **不静默吞错**：`except: return []` 式的兜底禁止新增；记账旁路失败要落日志或
  稳定的 `ledger_error`，不能把「账本坏了」伪装成「云端没接单」。
- **取消优先**：`main._is_cancelled` 同时看顶层 `error_type` 和逐页 `errors`；
  取消一旦命中就停止后续云端/逐页尝试，`submission_state` 不得伪装成 unknown。
- **已写页不覆盖**：多家接手时只提交尚缺页，`page_engines` 记录按页真实引擎。

## 3. 云端提交账本（免费云端兜底）

`ocr_submissions` 的状态语义：

| status | 含义 | 可取回 | 抑制同家重叠页 |
|--------|------|--------|----------------|
| `unknown` | 发 POST 前预留，或结果未知/轮询耗尽 | 否（无 ID 更是无从取回） | 是 |
| `submitted` | 已拿到远端 ID，结果未回 | 是（有 ID、租约过期） | 是 |
| `resolved` / `lost` / `cancelled` | 终态 | 否 | 否（可重新预留） |

- **四家云适配器**（TeleOCR / MinerU / SoMark / PaddleOCR-VL / Unisound）都在
  POST **之前**通过 sink 原子预留页并写 unknown；拿到任务 ID 后同 key 升级
  submitted。POST 超时/响应丢包不把记录改写成 lost。
- 提交确定性失败（`bad_request` / `auth_error` / `quota_error` / `missing_api_key`
  / `invalid_response` / `task_not_found`）收口 `lost` 释放页预留；瞬时失败
  （`timeout` / `network_error` / `rate_limited` / `server_error`）保持 `unknown`。
  适配器必须在 POST 前把 attempt 记录放进 `submission_records` 并写入
  `error_type`，否则 `_finalize_submission_records` 收口不到。
- sink 返回 `ok=False` → `ledger_error`，**不得发请求**；`pages` 与整块不一致
  （同家未决页覆盖）→ 整块跳过并记 `submission_pending`；只预留到部分页时用
  `abandon=True` 把刚写的行收口 lost，不留无主抑制行。
- 同步引擎（SoMark `parse_sync`）无 task_id，结果由适配器标 `final=True`：
  全页返回 → `resolved`，缺页 → `lost`。
- 一个 attempt key 贯穿适配器内层重试（MinerU 3 次重试同一 key）；同 key 续报
  复用原行（页取并集），换 key 的重叠仍整块拒绝。
- 轮询次数耗尽保留 unknown 并停止自动轮询；远端明确拒绝才收口 lost。
- 首家 unknown/partial 不阻止后续已配置云端接手缺页；同一 provider 的未决页
  由 `get_unreserved_submission_pages` + `reserve_submission_attempt` 跨进程抑制。
- 本地 attempt key 只关联本机账本行，**不是远端幂等键**；不要声称能阻止远端重复计费。

## 4. FastAPI 错误契约

`server.py` 的 `ApiError(HTTPException)` 携带 `error_type`；全局异常处理器保留
原 status 与 detail（类型不变），补顶层 `error_type`。

| HTTP | error_type | 触发 |
|------|------------|------|
| 400 | `input_not_found` | POST 输入路径不存在 |
| 422 | `validation_error` | FastAPI 请求校验（detail 是原始 errors 列表） |
| 404 | `job_not_found` / `result_not_found` / `result_file_missing` | 任务不存在 / 无产物 / 索引越界或文件丢失 |
| 409 | `job_not_completed` / `job_interrupted` / `idempotency_conflict` | 结果未就绪 / 重启遗留 / 同 key 不同请求 |
| 503 | `executor_unavailable` / `registry_unavailable` / `service_lease_lost` | 执行器/目录不可用 / 租约丢失 |
| 500 | `internal_error` | 未分类服务端异常 |

worker 异常优先保留已知 `error_type`；`FileNotFoundError → input_not_found`、
`PermissionError → permission_denied`、`TimeoutError → timeout`、其余
`internal_error`。`GET /api/jobs/{id}` 返回 `error` 与 `error_type`；
`completed` 只表示 workflow 结束，文件级成功/失败由 `stats` 表达。

租约判定要求 owner/generation 匹配且 `expires_at > now`（与 `api_renew_lease`
同口径）。租约丢失/过期时 worker 捕获 `_LeaseLost`，以 `generation` +
`expected_statuses` 条件把本世代 job 收口为 `interrupted`（被后继世代接管时
影响零行）；心跳续租异常只记日志并在下周期重试，不得让线程静默退出。

## 5. 文档级兜底链

逐页顺序由 `ocr.engines.fallback_order` 配置；文档级引擎不进逐页链。

```
PDF 文本层 → 主引擎（卡片选择）
  ├─ 成功 → 按页写库（page_engines 记真实引擎）
  └─ 缺页 → auto 内部后续候选 / document_fallbacks 只处理尚缺页
              └─ 仍缺 → 逐页本地链 → 空白终判 / 标记 error
```

云 OCR 免费后不再按 `_DOC_FALLBACK_MIN_PAGES` 门槛跳过文档级兜底；取消是停止
边界。主引擎冷却/熔断时 `document_fallback_needed` 让逐页循环 fail-fast。

## 6. 常见错误做法

| 错误 | 正确 |
|------|------|
| 把 `unknown` 当「远端未接单」并重传 | 保留账本、换其他 provider 接缺页 |
| 账本写失败仍发 POST | `ledger_error` 阻止请求 |
| 用 `res.engine` 给所有页落库 | 用 `page_engines` 按页归属 |
| 把 job 标 failed 来掩盖文件级失败 | job completed + stats 表达 |
| 旧世代 worker 覆盖新世代状态 | generation + 预期 status 条件更新 |
| 在错误消息里写 API Key | 只记指纹（`_fingerprint_key`） |
