# Implement — TeleOCR 提交账本与 API 状态修复

## 0. Start 前检查

- [x] 用户同意建 Trellis 任务，并确认按 L 级设计。
- [x] 用户确认免费 OCR 的首家云端结果未知时允许切换下一家。
- [x] PRD、design、implement、ExecFlow、CodeGraph 影响面记录齐备。
- [x] CodeGraph status fresh；未运行测试；工作树仅含本任务 planning artifacts。
- [x] 用户审阅并确认补充后的方案后运行 task.py start。

## 1. P0 — TeleOCR 提交账本和云端兜底

- [x] 为 TeleOCR attempt 在提交前原子预留可用页并创建 unknown 账本记录，数据库写失败时禁止 POST。
- [x] POST 返回 requestId 后按同一 attempt key 升级为 submitted；明确拒绝和结果终态正确收口。
- [x] 无 ID 未知记录保留；unknown/submitted 页集合对同 engine + file 原子抑制重叠提交，非重叠页仍可提交。
- [x] 带 ID 未决任务按 ID 恢复；恢复未知时可切换后续已配置 provider 并保留原账本记录。无 ID unknown 只抑制重提，不进入恢复查询。
- [x] AutoDispatch、main 文档链和主流程逐层聚合 partial pages，只把尚缺页传给后续 provider；取消停止链路，已完成页不覆盖。
- [x] 调整恢复查询、终态不完整结果收口、轮询上限状态转换和 claim 状态条件。
- [x] 新增/调整 tests/test_teleocr_cloud.py、tests/test_submission_ledger.py、tests/test_auto_dispatch.py、tests/test_document_ocr.py。

验证：python -m pytest tests/test_teleocr_cloud.py tests/test_submission_ledger.py tests/test_auto_dispatch.py tests/test_document_ocr.py -q

复核：模拟“服务端收到 POST 后客户端超时”，断言 unknown 已写入、允许下一 provider、同 provider 重跑不会重复提交；使用两个 Database 连接并发预留相同页，只有一个取得重叠页预留，部分重叠请求只提交未预留页。

## 2. P1 — API 状态持久化与生命周期

- [x] 在 Database 中建立 API jobs、Idempotency-Key 与带 generation 的 service lease schema，补 migration 和线程安全快照方法。
- [x] 提供 app factory；每个 FastAPI lifespan 独立创建/回收中央数据库、服务租约、心跳和 executor。
- [x] 将 POST/GET/result 从内存 dict 转为 registry DB，支持可选 Idempotency-Key；同 key 同请求只入队一次，不同请求返回 409。
- [x] worker 状态写入按 owner/generation/expected status fencing；per-job Database 在 finally 关闭。
- [x] 启动时仅在取得新 generation 租约后将旧 generation 遗留 pending/running 收口为 interrupted。
- [x] 校验负数和越界 result index；统一 HTTP 错误增加 error_type，同时保留 status code 与 detail。
- [x] 新建 tests/test_server_jobs.py 覆盖持久化、重启恢复、两个 app 租约竞争、租约过期后旧 generation 迟到写入、shutdown 长时间 drain、Idempotency-Key 并发重试、executor 失败及 HTTP 行为。

验证：python -m pytest tests/test_server_jobs.py tests/test_stale_state_reconcile.py -q

复核：两个独立 app 同时打开同一 registry，只有一个取得 lease，失败方不改 active job；generation N+1 收口旧任务后，N 的迟到状态更新无效；TestClient 重启后 completed/failed 可查且 active job 为 interrupted。

## 3. P2 — 错误规范与项目上下文

- [x] 更新 .trellis/spec/backend/error-handling.md，按实际 engine dict、error_type、`{detail,error_type}` FastAPI 契约和稳定异常映射描述。
- [x] 更新 CONTEXT.md 的 API job DB、服务实例租约、状态迁移和关键函数索引/何时读列。
- [x] 确保 CONTEXT.md 总长不超过 300 行，源码行号与符号核实。
- [x] 在阶段结果文件记录实际实现与已知限制。

验证：检查错误规范中不再声称 ErrorInfo/job_events 是现存 API 行为；检查 CONTEXT 函数位置与代码匹配。

## 4. P3 — 全量验证与收尾

- [x] 运行两组定向 pytest。
- [x] 运行 powershell -NoProfile -ExecutionPolicy Bypass -File scripts/verify.ps1。
- [x] 独立复核提交账本状态转换、SQLite 并发/租约、API 兼容和错误处理。
- [x] 按项目提交纪律逐逻辑单元提交；不 push。
- [x] Archive 时同步 CONTEXT/spec 并记录验证结果。

## 5. 失败与回滚

- 新增表使用兼容性建表与正向列迁移，回滚代码不删除数据。
- 任一逻辑单元失败先修复；同根因连续失败两次后改变排查策略。
- 不自动重新提交重启前的 API OCR job。
- 未解决的云端提交继续留在账本，不改写成“确认未接单”。


## 完成记录

阶段结果见 `P0-result.md` / `P1-result.md` / `P2-result.md` / `P3-result.md`；全量 `scripts/verify.ps1` VERIFY OK（1389 passed）。不 push。
