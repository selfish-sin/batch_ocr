# Design — MinerU key 归属与轮询健壮性

## 1. 问题模型

MinerU 的 batch 任务**属于创建它的那个账号/key**。本项目的 key 池
（`MINERU_API_KEYS`）实际是多账号混编，因此：

- 换 key 后继续轮询旧 batch = 用别人账号查任务 → `HTTP 200 + code=-60012`；
- 当前实现只看 `data.extract_result`，code 被忽略 → 空 `state` 被当成 "unknown" 一直等；
- 轮询里的 key 级错误会触发 `_mark_key_dead` + `_rotate_key`，把正在跑的任务甩掉。

## 2. 改动点

### 2.1 提交时锁定 key（`core/mineru_api.py`）

- `_request_upload_urls(name, data_id) -> (batch_id, upload_url, key_used)`：
  返回**实际成功建任务**的那把 key（内部换 key 重试后也能拿对）。
- `_submit_and_fetch` 把 `key_used` 传给 `_poll_batch(..., owner_key=key_used)`。
- 轮询循环内 `cur_key = owner_key`（固定），不再每轮读 `self.api_key`。

### 2.2 轮询期的 key 级错误：判死不换 key（`_poll_batch`）

- `owner_key` 存在且判定为 `_KEY_LEVEL_ERRORS`：
  - `_mark_key_dead(etype, owner_key)`：让后续新提交避开它；
  - **不**用新 key 继续本 batch，直接抛错，消息带 `batch_id` 与 key 指纹，并提示
    「该批次归属已判死的 key，本进程取不回；重跑可走恢复取回」。
- `owner_key` 为空（直接调用/兼容旧路径）：保持现状（判死并继续换 key）。

### 2.3 校验响应 `code`（`_poll_batch` / `_request_upload_urls`）

- 取 `code = data.get("code")`，缺省视为 0。
- `code != 0`：
  - `-60012`（task not found or expire）→ `MinerUApiError(..., "task_not_found")`；
  - 其它 → `MinerUApiError(f"code={code}: {msg}", "invalid_response")`。
- `_extract_chunk` 的「永久错误，不重试」元组加入 `task_not_found`。

### 2.4 恢复取回按 key 探测归属（`fetch_submission`）

- 新增 `_resolve_batch_key(batch_id)`：按 `api_keys` 顺序、跳过已判死的，
  逐个 GET 一次结果接口：
  - `code=0` 且 `extract_result` 非空 → 命中，返回该 key；
  - `code=-60012` / 401 / 403 / 其它 → 继续下一把（**不判死**：只是不属于它）；
  - 全部都不命中 → `MinerUApiError(..., "task_not_found")`。
- `fetch_submission` 先解析归属 key，再 `_poll_batch(..., owner_key=...)`。
  （重启后 `_dead_keys` 为空，本进程内被判死的 key 也能重新参与探测。）

### 2.5 空 body 403 归因（`core/generation/providers.py`）

`classify_llm_error` 在 `401/403 → auth_error` 分支之前插入：

```python
elif status_code == 403 and not text.strip():
    # 空 body 的 403 来自边缘/WAF 限流，不是鉴权失败：MinerU 的鉴权/额度错误
    # 会回带 code/msg 的 JSON。判死一把好 key 的代价远大于重试 3 次。
    error_type = "rate_limited"
```

`rate_limited` 不在 `_KEY_LEVEL_ERRORS` / `_PERMANENT_ERROR_TYPES` 里，
自动落到「瞬时错误 → 退避重试」路径。

### 2.6 降级原因兜底（`main.py:_doc_degrade_reason`）

「整本 0 成功且 errors 为空」时用「云端成功返回但文本为空（该页可能无文字/整页图）」
替代空串。

## 3. 兼容性

- `_poll_batch` 新增 `owner_key` 关键字参数，默认 `None` → 旧行为不变。
- `_request_upload_urls` 返回值从 2 元组变 3 元组，唯一调用方 `_submit_and_fetch`
  与 `tests/test_mineru_api.py::test_upload_urls_success` 同步更新。
- 错误类型新增 `task_not_found`：不在永久集合里不影响熔断；`_extract_chunk`
  显式列为不可重试。

## 4. 风险

- 若 MinerU 某天返回 `code` 字段但与成功无关（例如附加信息）→ 误判失败。
  缓解：只在 `code` 可转成 int 且非 0 时抛错；缺字段按成功处理。
- 探测归属会多打 `len(keys)` 次 GET（仅恢复取回时），可接受。
