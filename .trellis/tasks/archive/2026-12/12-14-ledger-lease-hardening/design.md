# Design — 提交账本协议补全与租约收口加固

## 1. 结构

三个独立切片，按依赖顺序实现：

1. 账本收口语义（`main._finalize_submission_records` + `core/teleocr_cloud.py`）
2. 适配器预留门禁（`core/mineru_api.py`、`core/somark_cloud.py`、`core/paddleocr_vl_cloud.py`、`core/unisound_async_adapter.py`）
3. API 租约收口（`server.py`）

切片 1 先落地，因为它决定 2 里"失败后如何释放"的口径；切片 3 与 1/2 无代码依赖，可最后做。

## 2. 账本收口语义

### 2.1 记录必须在 POST 前进入 `records`

`_finalize_submission_records`（`main.py:925`）只能收口它拿到的 `res["submission_records"]`。当前 TeleOCR 在 `client.submit` 成功后才 append，失败路径永远收口不到。改为：`_parse_one` 一进入就 `records.append(rec)`（rec 来自 `_reserve_chunk`，已带 `ledger_key` / `pages`），`client.submit` 抛错时由调用方给同一条 rec 写 `error_type`。

### 2.2 lost / unknown 的判定

`_finalize_submission_records` 现有规则保持：有 ID → `submitted`；全部页返回 → `resolved`；无 ID 且页面未全回 → 看 `error_type`：

- `_PERMANENT_ERROR_TYPES` ∪ `{"bad_request", "invalid_response"}` → `lost`（远端确定没建任务，释放页预留）
- 其余（含空 error_type）→ `unknown`（响应可能丢包，保持抑制）

TeleOCR 的 `except TeleOCRError`（`core/teleocr_cloud.py:811`）补一行：`ledger_rec["error_type"] = exc.error_type`。`timeout` / `network_error` / `rate_limited` / `server_error` 不属于永久集合 → 仍是 `unknown`，与"响应可能已被接收"一致。

### 2.3 同步引擎的终局声明

SoMark 同步路径（`client.parse_sync`）没有 task_id，但结果本身就是最终结果：全部页返回 = 成功且没有远端任务可回取，缺页 = 远端不会再返回。这类记录需要在 `_finalize_submission_records` 里区分于"异步响应未知"。

新增可选字段 `rec["final"] = True`，由适配器在拿到同步终局结果后设置。收口规则扩展为：

```text
if cancelled:                         cancelled
elif final and 全部页返回:              resolved
elif final:                            lost
elif 全部页返回:                        resolved
elif sid:                              submitted
elif etype 属永久集合:                  lost
else:                                  unknown
```

没有 `final` 字段的记录行为完全不变，向后兼容。

## 3. 适配器预留门禁

### 3.1 统一形状

每个适配器补一个与 TeleOCR 同形的 `_reserve_chunk(chunk_pages)`：

- sink 未注入 → `(chunk_pages, "", rec, two_phase=False)`，保持旧行为（测试用替身 sink 仍兼容）。
- sink 返回非 dict（旧式回调）→ 同上，不限制。
- `ok=False` → 返回 `ledger_error`，调用方不得发请求，把该块所有页记为该错误。
- `ok=True` 且 `pages=[]` → 同家未决提交已覆盖该块，调用方跳过该块，页记为 `submission_pending: ...`。
- `ok=True` 且 `pages` 是块子集 → **整块跳过**（见 3.2）。

sink 的 stage-1 分支会把 `rec["pages"]` 改写为实际预留子集，并把 `ledger_key` 写回 rec；适配器拿到同一 rec 后，POST 成功时用同一 rec 再调一次 sink（stage-2 升级为 submitted）。

### 3.2 为什么子集也整块跳过

四个适配器都是"一个块 = 一份上传物"（MinerU 块、SoMark/Paddle/Unisound 单次任务），块内页号与上传顺序绑定。只传子集需要重切 PDF 并重算页序映射，容易把恢复逻辑（按块页序映射回原书页）打穿。整块跳过的代价只是这些页改走后续 provider 或本地逐页链，与"已缺页"的处理路径一致，风险最低。

### 3.3 MinerU

- `_notify_submission` 改为返回 sink 的返回值（异常仍返回 None，保持旁路记账不连坐识别）。
- `_begin_submission(chunk)` 调整顺序：先构造 rec → 调 sink 拿 gate → **只有通过门禁才 append 进 `records`**；返回 `(rec, gate)`。
  - `gate` 为 None（未注入 / 旧式 sink）→ 照旧 append，返回 `(rec, None)`。
  - `gate["ok"] is False` → 不 append（根本不会提交），返回 `(rec, gate)`。
  - `gate["pages"]` 与 `chunk` 不一致（含空集）→ 不 append，返回 `(rec, gate)`。理由：不写第二条抑制行（这条 rec 没有提交，写 unknown 只会多一层永久抑制）。
- `_extract_chunk` 在 `hold_account` 内先做门禁判定，再决定是否 `submit_and_fetch`：
  ```python
  rec, gate = self._begin_submission(chunk)
  if gate is not None and not gate.get("ok", True):
      raise MinerUApiError("提交账本不可用，未向云端提交", "ledger_error")
  if gate is not None and len(gate.get("pages") or ()) != len(chunk):
      raise MinerUApiError(
          "submission_pending: 同家未决提交已覆盖该块，跳过重复提交",
          "submission_pending")
  try:
      return self._submit_and_fetch(rec, chunk, ...)
  ```
- `ledger_error` / `submission_pending` 都是确定性阻断，必须加入 `except MinerUApiError` 的"不重试直接 raise"分支（与 auth_error/bad_request 同组），否则会重试三次、三次都被挡。
- 被跳过/被阻断的页由 `parse_pdf` 的 chunk 级 `except` 写进 `errors`（现有行为），交后续 provider 或逐页链。`submission_pending` 不进永久错误集合（避免把同家其他未决行误判 lost）。

### 3.4 SoMark / PaddleOCR-VL / Unisound

三家结构一致，按 TeleOCR 的 `_reserve_chunk` 复制一份（各适配器独立，不新增公共模块）：

1. 每块开始前 `allowed, ledger_error, rec, two_phase = self._reserve_chunk(chunk_pages)`。
2. `ledger_error` → 该块所有页记 `ledger_error: 提交账本不可用，未向云端发送`，`continue`。
3. `not allowed` 或 `len(allowed) != len(chunk_pages)` → 记 `submission_pending: 同家未决提交已覆盖，跳过重复提交`，`continue`。
4. 通过后 `records.append(rec)`，再 POST；拿到 ID 后 `rec["submission_id"]=...`，`two_phase` 时再调 sink 升级。
5. 异常分支给 rec 写 `error_type`，并把错误页照旧记进 `errors`（这些 rec 已在 records 里，`_finalize` 会收口）。

SoMark 同步路径特殊处理：预留后先 `records.append(rec)`，`parse_sync` 成功后设 `rec["final"]=True`（无 sid），失败时设 `error_type` 并同样 `final=True`？——不设 final 的失败应保持 unknown（可能是 timeout 后转 async，但转 async 会复用同一 rec 升级为 submitted）。因此只在同步**返回结果**后设 `final=True`；`parse_sync` 抛 timeout/network 时转为 async 分支，rec 复用同一 key 升级，不设 final。`parse_sync` 抛其他错误 → 记 error_type、不设 final（远端可能已计费并处理，但无 ID 可回取，按现有口径 unknown 最保守）。

## 4. API 租约收口

### 4.1 `_run_job` 的 `_LeaseLost` 分支

```python
except _LeaseLost:
    registry.api_update_job(
        job_id, "interrupted", generation=generation,
        expected_statuses=("pending", "running"),
        error="服务租约已丢失，任务中断", error_type="job_interrupted",
        finished_at=datetime.now(timezone.utc).isoformat())
    return
```

- 本世代仍是当前世代（仅租约过期/心跳失败）→ 写成功，job 不再停在 running。
- 后继世代已接管 → `lease_generation` 不匹配，影响零行；由后继 sweep 收口。
- 不写 `failed`：中断不是任务本身失败，与重启收口口径一致。

### 4.2 心跳线程

```python
def _heartbeat():
    while not stop_heartbeat.wait(_LEASE_HEARTBEAT_SEC):
        try:
            renewed = registry.api_renew_lease(...)
        except Exception as exc:
            logger.warning("服务租约续租异常（下个周期重试）: %s", exc)
            continue
        if not renewed:
            state.accepting = False
            break
```

线程不再因单次 sqlite 异常死亡；真丢失（owner/generation 不匹配或已过期）仍按原逻辑停止接单。

### 4.3 `_lease_ok` 过期口径

```python
return (owner 匹配 and generation 匹配 and float(expires_at or 0) > time.time())
```

与 `api_renew_lease` 的 `expires_at > now` 一致。副作用：租约过期但无后继时，worker 在书边界抛 `_LeaseLost`，按 4.1 收口为 interrupted——即"租约过期 = 本实例不再拥有执行权"，符合租约语义。

## 5. 兼容与回滚

- 账本与 API 表结构不变，无迁移。
- sink 协议对旧式回调（返回 None）保持兼容；`final` 字段缺省不改变既有收口结果。
- 四个适配器的 `_reserve_chunk` 在 sink 未注入/返回非 dict 时行为与当前一致，测试替身不受影响。
- 回滚：按切片 revert 即可；账本已写行无需迁移（lost/unknown 都是既有状态值）。

## 6. 风险

- MinerU 的"整块跳过"会让该块页直接进 errors，需要确认 `parse_pdf` 的调用方不会因此把整本判 fatal（现有 `errors` 分流是逐页兜底，不 fatal）。
- 三家适配器新增预留会改变 `submitted` 语义：跳过的块不计 `charged_any`，`submitted` 可能为 False —— 上层据此换下一家，符合预期。
- `_lease_ok` 加过期校验后，长时间 GC/休眠可能导致本机任务被中断；对单机自用可接受，且 job 状态可见（interrupted），下次可 `--force` 重跑。
- 同步 SoMark 的 `final=True` 只影响新记录；历史 unknown 行仍需人工处理（范围外）。
