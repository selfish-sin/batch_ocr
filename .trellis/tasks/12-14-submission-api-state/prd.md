# TeleOCR 提交账本与 API 状态修复 — PRD

## 需求
修复云端 OCR 请求可能已被接收但本地没有任务记录的窗口。首家免费云端结果未知或部分返回时，允许后续已配置云端接手尚缺页，同时保留提交账本并阻止同一云端对重叠页重复提交。将 API 任务状态持久化，使服务重启后状态可查询，并收敛实际 API 错误与后端规范文档。为 API POST 增加可选幂等键，支持客户端响应丢失后的安全重试。

## 背景与问题
- TeleOCR 在 POST 返回 requestId 后才写 ocr_submissions。POST 超时或响应丢失时，本地没有提交记录。
- API 的任务元数据只存在 server.py::_jobs，服务重启后无法查询；worker 异常时单任务数据库可能没有关闭。
- .trellis/spec/backend/error-handling.md 描述的 ErrorInfo、job_events 和 API 错误 envelope 与现有实现不符。

## 范围
- TeleOCR 提交前账本、收到 ID 后回写、恢复/同家重提抑制以及文档级云端兜底边界。
- FastAPI job 元数据 SQLite 持久化、进程启动恢复、worker 生命周期和结果索引校验。
- 明确 API HTTP 错误状态、响应体、异步任务错误类型，并更新 CONTEXT.md 和后端错误规范。
- 新增并运行 TeleOCR“服务端已接单、客户端超时”和 API 重启恢复相关回归测试。

## 约束与已确认决策
- 用户同意按 L 级设计并创建 Trellis 任务。
- 用户确认本任务涉及的云 OCR 免费，允许首家云端提交结果未知时自动尝试下一家。切换范围限于现有解析链中已配置且可用的文档级 provider，不新增或隐式启用 provider。
- 账本必须保留首家提交的 unknown/submitted 记录，且不能把未知状态解释为远端未接单。后续 provider 可接手尚缺页，同一 provider 的 unknown/submitted 重叠页在跨线程、跨进程下均不可再次提交。
- 远端是否支持 idempotency key / seqid 去重尚未确认。实现不得声称本地账本 key 能阻止远端重复计费。
- API 服务重启后不自动重跑 OCR。旧的 pending/running 任务收口为 interrupted，原 job DB 和产物保留供查询。
- 保持现有 HTTP 状态码和 detail 内容，错误响应增加稳定的 error_type 字段；API 状态响应也提供 error_type。
- API 接受可选 `Idempotency-Key` 请求头。同 key 同请求重放返回原 job，同 key 不同请求返回 409。未提供 key 的旧客户端保持原行为，响应丢失后重试可能创建重复 job。
- 不 push。

## 验收标准
- [ ] TeleOCR POST 发出前写入同一 attempt key 的 unknown 账本记录，收到 requestId 后原记录升级为 submitted；正常完成后收口为 resolved。
- [ ] POST 发生超时/响应不完整时仍保留无 ID 的 unknown 记录；记录本次 engine 与页集合。重启或重跑不会把此记录标成“肯定未接单”，也不会向同一 engine 重提重叠页。
- [ ] 当首家云端结果未知或只有部分页时，AutoDispatch、文档级兜底链和 main 主流程均允许后续已配置云端接手尚缺页面；不因首家存在 submission ID、unknown 或部分成功而提前终止。任何层只传尚缺页，已完成页不重复提交或覆盖，取消请求停止后续云端尝试。
- [ ] 一个 provider 的 unknown 不改变其他 provider 既有的提交/切换规则，行为有明确测试覆盖。
- [ ] 对同一 file/provider/page 的未决提交，SQLite 原子预留阻止两个进程并发发出重叠 POST；账本预写失败时不发送请求。
- [ ] 同一家 provider 只有在原提交明确终态为 resolved/lost/cancelled，或对应页已由其他路径完成后，才可重新预留这些页；unknown 不自动过期解锁。
- [ ] API job 元数据写入 SQLite，服务重启后已完成/失败任务仍可查询；重启前遗留的 pending/running 状态变为 interrupted，不自动重新提交 OCR。
- [ ] API job 写入与状态查询使用线程安全数据库方法；worker 失败和 shutdown 路径关闭数据库。服务租约具有递增 generation，续租/释放/worker 状态写入均按 owner、generation 和预期状态 fencing。多实例中恰有一个可持有租约并恢复任务。
- [ ] POST 接单后 executor 提交失败时，任务持久化为 failed 并返回稳定 HTTP 错误；GET 未知任务、未完成结果、缺失结果、非法/负数索引有稳定状态码及 detail/error_type 响应。
- [ ] 带 `Idempotency-Key` 的 POST 在响应丢失后重试只创建和执行一个 job；相同 key 的不同请求体返回 409。
- [ ] `completed` 表示 workflow 已结束，文件级成功/失败数由 stats 表达；未分类 worker 异常映射到稳定的 `internal_error`。
- [ ] error-handling.md 和 CONTEXT.md 与真实 API / OCR 错误传播、数据库位置、重启语义及函数位置一致。
- [ ] 指定的 TeleOCR 和 API 定向回归测试通过，scripts/verify.ps1 全量门禁通过。

## 范围外
- 新增 API 任务取消、显式恢复/续跑端点或任务删除。
- 依赖 TeleOCR 供应方未确认的远端幂等能力。
- 自动清理 job 数据库或输出目录。
- 未提供 `Idempotency-Key` 的客户端 POST 去重。

