# P0-5 PaddleOCR-VL 重试账本多 job_id 收口 - Design

## 根因

`core/paddleocr_vl_cloud.py:407-452`：块级 `_reserve_chunk` 预留一行 `unknown`（`ledger_key=K`）；`while True` 重试中每次 `client.submit()` 得新 `job_id`，却反复把同一个 `K` 与 `rec` 交给 `submission_sink`。`main._sink`（`main.py:908`）在 `sid` 非空时调用 `Database.record_submission`（`core/database.py:1009-1016`），按 `idempotency_key` UPSERT 覆写 `submission_id`（实际只留最后一次提交 ID，且 `billing_units` 固定 1）。先前已提交、可能已扣费并完成的远端任务因此不在账本中，恢复链路 `_recover_cloud_submissions` 无从按 ID 取回。

## 修法（最小且复用现有语义）

在 `_parse_one` 内：

- `_reserve_chunk` 预留下的 `rec`（含 `ledger_key=K`、`pages`）作为**首份模板** `base_rec = dict(rec)`。
- 第 1 次 `submit()`：沿用 `K`，`rec["submission_id"] = job_id` 并写 sink，`rec` 已在 `records` 中（保持向后兼容）。
- 第 N>1 次 `submit()`：构造 `attempt_rec = dict(base_rec)`，给它新的 `ledger_key = f"{K}#r{N}"`（`K` 为空时用 `uuid.uuid4().hex` 生成前缀），设 `attempt_rec["submission_id"] = job_id`，写 sink 后追加到 `records`。
- `record_submission` 对新 key 执行 INSERT，不做 `_pending_submission_pages` 冲突检查，因此重试行不会被自身先前的 `unknown`/`submitted` 行拦截；同时原预留页仍被首行占用，别家与跨进程重叠仍受抑制。
- 终局收口：`main._finalize_submission_records` 遍历全部 `records`，每行按 `pages` 是否全部取回、是否有 `sid`、是否 `final` 判定 `resolved/lost/submitted/unknown`，与既有语义一致。
- 计费：`billing_units=1` 每行一次，与真实 submit 次数一致。

## 不改的部分

- `core/database.py`、`main.py`：现有 `_sink` / `record_submission` / `_finalize_submission_records` 已满足需求。
- 其它四家云适配器：本任务只修 P0-5 指定的 PaddleOCR-VL。
