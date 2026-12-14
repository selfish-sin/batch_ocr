# 提交账本协议补全与租约收口加固 — PRD

## 需求

修复上一任务（`submission-api-state`）复查中确认的 4 项缺口，使"提交账本预写/同家不重提"与"租约丢失即收口"两条契约在所有已启用云端适配器和 API worker 上真正成立，而不是只对 TeleOCR 与正常路径成立。

## 背景与问题

复查结论（只读，未改代码）：

1. **账本预留只接了 TeleOCR**：`core/teleocr_cloud.py:_reserve_chunk` 是唯一使用 `get_unreserved_submission_pages` / `reserve_submission_attempt` 的地方。`core/mineru_api.py:_begin_submission` 在 POST 前调了 sink 但丢弃返回值（`_notify_submission` 不返回、`_extract_chunk` 不看结果），同家未决页仍会重复上传、账本写失败仍会发请求；`core/somark_cloud.py`、`core/paddleocr_vl_cloud.py`、`core/unisound_async_adapter.py` 只在拿到任务 ID 后才写账本，没有 POST 前预留。这四家都在 `config.yaml` 启用（mineru/somark/teleocr/paddleocr_vl）。
2. **TeleOCR 确定性提交失败会永久泄漏预留**：`_parse_one` 在 `client.submit` 成功后才 `records.append(rec)`，`bad_request` / `auth_error` / `quota_error` 等"远端确定没建任务"的失败不会进入 `_finalize_submission_records`，预写的 unknown 行永久抑制这些页（`_pending_submission_pages` 无租约过期，只有显式收口才释放）。用户修好 Key 后重跑，这些页也不会再走 TeleOCR。
3. **租约丢失后 job 可能永久停在 running**：`server._run_job` 的 `except _LeaseLost: return` 依赖"新世代已收口"，而 `api_interrupt_stale_jobs` 只在 lifespan 启动时跑一次。旧实例在新实例 sweep 之后才落库的 job（generation 已过期但错过了 sweep）无人收口；租约仅过期、无后继实例时同样无人收口。
4. **心跳线程无异常保护、`_lease_ok` 不校验过期**：`api_renew_lease` 抛一次 sqlite 异常即让心跳线程静默死亡，`state.accepting` 不翻转；`_lease_ok` 只查 owner/generation/`expires_at > 0`，与续租侧 `expires_at > now` 口径不一致，租约实际过期仍报 health ok、仍收新任务。

## 范围

- `core/teleocr_cloud.py` / `main.py`：预写记录的失败收口（确定性失败 → lost，瞬时失败 → unknown）。
- `core/mineru_api.py`：遵守 sink 返回的预留结果（ok=False 阻止 POST；pages 为空跳过该块）。
- `core/somark_cloud.py` / `core/paddleocr_vl_cloud.py` / `core/unisound_async_adapter.py`：补 POST 前预留（含同步路径），失败时把 error_type 写入同一条记录。
- `server.py`：`_run_job` 在 `_LeaseLost` 时用 fencing 条件收口为 interrupted；心跳异常不杀线程；`_lease_ok` 增加过期校验。
- `main.py:_finalize_submission_records`：支持适配器声明的"本次结果已终局"（同步引擎无 task_id）。
- 测试与文档：新增定向回归测试；同步 `CONTEXT.md` 与 `.trellis/spec/backend/error-handling.md`（M 级强制）。

## 约束与已确认决策

- 用户已同意按 M 级建 Trellis 任务并"尽量全修"四项。
- 不 push（沿用上一任务边界）。
- 账户口径不变：账本 attempt key 只是本地记录身份，不是远端幂等键；不声称能阻止远端重复计费。
- `unknown` 仍不自动过期解锁；只有 resolved/lost/cancelled 或显式终局才释放页预留。
- 同一 provider 的未决重叠页不得重复提交；不同 provider 的 unknown 互不阻止。
- 云端免费，缺页可继续尝试链中已配置且可用的 provider；取消是唯一停止边界；已写入页不得覆盖。
- 遵守 SQLite WAL + `threading.Lock()` + `Database._exec`；schema 不变更，不新增迁移。
- 不静默吞错：新增失败分支必须落地为可见的 error_type / 日志 / job 状态。

## 验收标准

- [ ] TeleOCR 在 POST 前把 attempt 记录放进 `submission_records`；`submit` 抛永久类错误（bad_request / auth_error / quota_error / missing_api_key / invalid_response / task_not_found）后，账本行收口为 `lost`，同家这些页可再次预留；瞬时类（timeout / network_error / rate_limited / server_error）保持 `unknown`。
- [ ] MinerU 在账本不可用（sink 返回 `ok=False`）时不发任何提交请求，且错误类型为 `ledger_error`；同家未决页覆盖该块时跳过上传并把这些页记为 `submission_pending`，不进入重试循环。
- [ ] SoMark / PaddleOCR-VL / Unisound 在 POST 前预留页（同步 SoMark 路径也预留），预留失败或页已被同家未决提交覆盖时不发请求；失败时同一条记录带 `error_type`，由 `_finalize_submission_records` 收口。
- [ ] 同步引擎（无 task_id）的结果由适配器显式声明终局：全部页返回 → `resolved`，缺页 → `lost`（不落成永不释放的 unknown）。
- [ ] `_run_job` 捕获 `_LeaseLost` 后，以 `job_id + generation + expected_statuses` fencing 写 `interrupted`；被后继世代接管时影响零行，本世代仍持有时 job 不再停在 `running`。
- [ ] 心跳续租异常不再终止心跳线程；失败会记录日志并按下一周期重试，租约真过期后 `_lease_ok` 返回 False，新任务 503、worker 在边界停止并按上条收口。
- [ ] `_lease_ok` 与 `api_renew_lease` 的过期口径一致（`expires_at > now`）。
- [ ] 定向测试：`tests/test_teleocr_cloud.py`、`tests/test_submission_ledger.py`、`tests/test_server_jobs.py`、MinerU / SoMark / PaddleOCR-VL / Unisound 对应测试、`tests/test_document_ocr.py`、`tests/test_auto_dispatch.py` 全绿；`scripts/verify.ps1` 全量通过。
- [ ] `CONTEXT.md` 与 `.trellis/spec/backend/error-handling.md` 描述与实际账本/租约行为一致。

## 范围外

- 新增远端强制重提接口或定时重提任务；不自动清理 `ocr_submissions` 旧行。
- 多主机网络文件系统下的租约语义。
- TeleOCR `seqid` 远端幂等能力。
- 改变逐页本地链与文档级链的既有排序/限流。
