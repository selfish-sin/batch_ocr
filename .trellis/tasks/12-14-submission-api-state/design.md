# Design — TeleOCR 提交账本与 API 状态修复

## 1. 范围与结构

本任务有两个可独立实现、最后需要串联检查的切片。文档级云端 OCR 提交与兜底涉及 TeleOCR、AutoDispatch 和 main；API 任务状态切片涉及 Database 与 FastAPI server。错误规范更新覆盖这两个切片。

CLI/OCR 引擎内部继续返回现有 dict + error_type。FastAPI 同步错误保持既有 HTTP 状态码和 detail 内容，响应统一增加稳定的 error_type 字段；API job 状态也增加 error_type。不会引入当前代码中不存在的 ErrorInfo/job_events 层。

## 2. 云端提交账本与切换

### 2.1 状态与身份

每个 TeleOCR 文档块生成本地 attempt key。它只关联本地账本行，不是云服务端幂等键。发 POST 前以同一 attempt key 原子预留 file_id、engine 和页集合，并将其写为 unknown。只有预留成功且账本写入成功才允许发 POST。预留失败表示与该 provider 有重叠未决页，跳过该家并继续后续 provider；账本异常返回 `ledger_error` 并阻止该 POST。

收到 requestId 后，同一行升级为 submitted 并绑定 ID。无 ID 的 unknown 只抑制同 provider 重叠页，不调用远端查询。带 ID 的 submitted/unknown 可通过既有恢复接口按 ID 查询。网络超时、连接断开、成功响应缺少 requestId 或轮询暂时超时均保持未决状态，不推断为远端未接单。

远端任务明确终态且完整返回时标为 resolved。远端明确拒绝或任务终态失败/不完整时标为 lost。取消按 cancelled 收口。只有 resolved、lost、cancelled 会释放该 attempt 的页预留；unknown/submitted 不自动过期解锁。达到轮询上限时保留 unknown，并停止自动轮询。若 provider 永远没有给出 ID 或终态，同家页预留会持续抑制，直到有明确终态或页由其他路径完成。远端不支持幂等能力的前提下，不提供自动强制重提。

### 2.2 当前批次的云端兜底

切换候选限于当前解析链中已配置且可用的文档级 provider，保持原配置顺序。云 OCR 免费的用户决策允许首家提交结果未知或仅部分返回时继续尝试后续 provider。每一层都维护尚缺页集合：AutoDispatch 逐家只提交剩余页，main 的文档级兜底也只处理主链尚缺页；遇到部分结果或 submission ID 不再提前终止。取消是停止边界。已写入的页不被后续结果覆盖。

AutoDispatch 返回聚合后的 pages、errors、tried、submission IDs 和终态信息，不只返回首家 partial result。main 的主流程不得因为先前存在 submission ID / unknown 就跳过下家。已有配置的任何候选在同一批次至多处理它当前未完成且未被同 provider 未决 attempt 预留的页。不同 provider 的未知提交互不阻止切换。

跨运行时，main 先按 ID 恢复带 ID 的未决提交。无 ID 的 unknown 只作为同 provider 重叠页预留，不转成 lost。已知 ID 暂时无法取回时保留原状态并允许后续 provider 尝试尚缺页。其它 provider 或逐页兜底已完成的页会从后续集合移除。文档级云端兜底适用于任意非空缺页集合，不再按 50 页门槛因“节省云端额度”跳过免费 provider。

### 2.3 并发与数据库

继续使用 `ocr_submissions`。新增一个 Database 方法，以单条 `INSERT ... SELECT` 在 SQLite 中读取现有 unknown/submitted 的 pages_json，过滤 file_id + engine 的重叠页，并只为可用页创建一条新预留记录。TeleOCR 在构造上传块前取得预留页集合，并只渲染/提交这些页。全被阻止时跳过 provider。单条条件写语句作为跨进程原子预留点，页集合读取、JSON 解码和 claim 状态检查由 Database 方法封装，SELECT 的 execute/fetch 在连接锁区间完成。

`record_submission` 更新已预留的同 key 行，不得悄悄另建一条；写入失败须可见地返回失败或抛出分类异常。submission sink 在 POST 前检查预留结果和写入结果，失败时不发送请求。领取恢复任务时用状态、owner 和租约条件原子更新；只能领取仍未决且带远端 ID 的行，不能领取无 ID unknown 或 resolved/lost/cancelled。远端任务已终态但只返回部分页时停止轮询并标记 lost；成功返回页仍写入，缺页由本批后续 provider 或下一次运行处理。

## 3. API job 状态存储

### 3.1 持久化位置和记录

在 `OUTPUT_ROOT/api_jobs.db` 使用中央注册表。每个 job 继续在 `OUTPUT_ROOT/{job_id}/batch_ocr.db` 保存 OCR 业务数据。中央 job 字段包括 job_id、status、input_path、engine、运行选项 JSON、output_dir、创建/开始/更新时间、结束时间、error/error_type、result_files JSON、stats JSON、创建时 lease_generation、可选 idempotency_key 和请求 fingerprint。状态为 pending、running、completed、failed、interrupted。completed 表示 workflow 已结束，单个文件失败由 stats 表达。

在 `Database._create_tables` 创建 jobs、API 幂等键和服务租约表，在 `_migrate_tables` 增加兼容列。所有读写走 Database 方法和 `_exec`。状态与 payload 通过单条 UPDATE 原子更新。查询的 execute + fetch 在连接锁区间完成。带 key 的 job 创建由唯一键 INSERT 决定唯一胜者，只有插入胜者提交 executor。

### 3.2 API 生命周期与 fencing

提供 `create_app` 工厂。FastAPI lifespan 为每个 app 创建中央 Database、executor、服务 owner UUID 和租约心跳，路由从 `request.app.state` 取资源，不共享已关闭的模块级 executor。启动时先取得服务租约，再恢复旧 job；租约冲突时关闭已创建资源并让第二实例启动失败，不改动任何 active job。租约依赖同一台主机/共享 SQLite 文件，不支持多主机网络文件系统部署。

服务租约有唯一资源名、owner_id、递增 generation 和 expires_at。新 owner 只能在 lease 空闲/过期时原子取得，并增加 generation。续租要求 owner、generation 匹配且租约尚未过期。释放也要求 owner 和 generation 匹配。取得新 generation 后，只将旧 generation 的 pending/running 更新为 interrupted。job 状态更新以 job_id、lease_generation、预期 status 做条件更新。旧 worker 的迟到 heartbeat/completed/failed 写入影响零行，不能覆盖新 generation 的 interrupted。

心跳在正常 shutdown drain executor 期间继续运行。顺序为停止接新任务、等待 executor 收尾、停止心跳、按 owner/generation 释放 lease、关闭 registry DB。租约丢失立即停止接收新任务并标记服务未就绪。worker 通过 lease probe 在文件/提交边界停止新的 OCR 工作，并对所有状态写入做 generation fencing。已发出的远端请求和正在运行的同步函数无法强制撤销，可能留下 provider 侧结果；job 保持 interrupted，不会在新实例自动重跑。

POST 先生成并持久化 pending，再创建输出目录和提交 executor。executor.submit 失败时写 failed + `executor_unavailable` 并返回 HTTP 503。worker 开始时条件更新 running；单任务 Database 在 `finally` 中关闭。成功结束时一次写入 completed、结果和 stats；未分类 worker 异常写 failed + `internal_error`。API 不自动重新运行重启前任务，job DB、输出和产物保留。

POST 可选接收 `Idempotency-Key`。相同 key 和 canonical request fingerprint 返回已有 job 当前状态且不再提交；相同 key 不同 fingerprint 返回 409 `idempotency_conflict`。不带 key 的客户端维持现有创建语义，丢失 POST 响应后无法凭服务端去重。

GET 状态从 SQLite 读取一致快照。结果路由限制 index >= 0，并用一次快照校验任务状态、结果列表和文件存在性。负索引作为 query validation error 返回 422；越界返回 404；未完成返回 409。

## 4. 错误契约

所有 HTTP 错误都保留当前 HTTP 状态码与 `detail` 的值和类型，并增加顶层 `error_type`。错误映射固定如下：400 `input_not_found`；422 `validation_error`；404 `job_not_found`、`result_not_found`、`result_file_missing`；409 `job_not_completed`、`job_interrupted`、`idempotency_conflict`；503 `executor_unavailable`、`registry_unavailable`、`service_lease_lost`；未分类服务端异常为 500 `internal_error`。租约启动冲突导致 app 启动失败，服务不可用时 health 返回 503。

worker 异常优先保留项目已知、规范化的异常 `error_type`；`FileNotFoundError` 映射为 `input_not_found`，`PermissionError` 映射为 `permission_denied`，`TimeoutError` 映射为 `timeout`，其余异常映射为 `internal_error`。HTTP 请求错误使用专用 HTTPException 子类携带稳定类型；FastAPI validation handler 保留原始 detail 列表。异步 job GET 返回 error 和 error_type。completed workflow 的文件级部分失败只看 stats，不伪造 job-level failure。

## 5. 回滚与兼容

新增数据库表采用 CREATE TABLE IF NOT EXISTS，列演进放进 _migrate_tables，保留旧表和既有数据。API 原有 job JSON 字段与成功结果 media type 保持不变，仅补充 error_type，并新增重启后可查询的 interrupted 状态。SQLite 文件和 job 产物不自动删除。回滚代码后，新增表留在数据库中但不影响旧版读写。

## 6. 主要风险

- TeleOCR 供应方未确认 seqid 幂等语义。本地预留只防止本机并发和跨运行重提，不能撤回已到达服务端的请求。provider 永久不给 requestId/终态时，同家重叠页会持续受抑制。
- 免费不代表没有额度和速率限制。只使用已配置 provider，保留其现有限流与冷却。
- SQLite lease 适用于同机共享文件部署。owner/generation fencing 阻止旧 worker 改写 job registry，但无法取消已在飞的同步 OCR 调用和远端任务。
- 可选 Idempotency-Key 兼容旧客户端。没有发送 key 的调用方仍承担丢失响应后重复创建 job 的风险。
- 多进程 OCR 用量仍走现有 run_id 生命周期。本任务只在 API registry 生命周期中记录状态，不改变 main 模块级 CLI usage run 语义，避免两个 API worker 共用全局 run id。

