# 影响面调查 — 2026-12-14

## 调查方式

CodeGraph 索引状态为 OK，索引覆盖 193 个 Python/YAML 文件。已运行 codegraph explore 检查提交账本、TeleOCR、AutoDispatch、main 恢复路径、Database schema 和 API routes，并用 rg 补查配置与测试文件。

## 云端 OCR

- core/teleocr_cloud.py::TeleOCRParseEngine._parse_one 当前先调用 client.submit，拿到 requestId 后才通知 submission_sink。POST 超时和缺 ID 成功响应没有事前账本记录。
- core/database.py 已有 ocr_submissions、record_submission、get_recoverable_submissions、claim_submission、finish_submission 等接口。record_submission 写失败会返回 False，但 main._make_submission_sink 当前把它当旁路错误，不会阻止 TeleOCR 发请求。
- main.py::_recover_cloud_submissions 只可通过有 ID 的恢复方法取回结果；无 ID 记录被标 lost。恢复失败会回到原云端提交路径。
- core/auto_dispatch.py::AutoDispatchEngine.ocr_document 在提交标志或 ID 存在且零页时停止换家。部分成功直接返回，不会将缺页传给下一个 document engine。
- main.py::_document_result_uncertain 只在零页 + submitted 时停止后续文档级尝试。主流程还存在文档 fallback 与逐页 fallback 的边界。
- tests/test_teleocr_cloud.py 覆盖成功拿到 ID 后记账，但没有“服务端接单、客户端超时”的集成断言。tests/test_submission_ledger.py 使用的模拟引擎事前写账。
- TeleOCR submit 生成随机 seqid。供应方幂等语义未经确认，不能用 seqid 承诺远端去重。

## API 与数据库

- server.py 使用模块级 _jobs dict 和 ThreadPoolExecutor(max_workers=2)。默认 uvicorn 入口是单 worker，但外部 ASGI server 可以启动多个 worker。
- POST 先造 job 目录和内存 pending，再 executor.submit；submit 失败没有持久化 failed 状态。
- _run_job 仅在成功路径关闭 per-job Database。API job 元数据不进入该 job DB。
- GET status/result 读取内存 dict；负数 result index 未拒绝。
- core/database.py 使用 SQLite WAL、busy_timeout、每实例 threading.Lock 和 _exec。_exec 返回 Cursor 后锁会释放，所以新 API snapshot 查询必须在持锁范围内 fetch 完成。
- server.py 没有 lifespan/startup recovery。两个独立进程若都在启动时把所有 active job 改为 interrupted，会误标仍存活实例的任务，因此设计加入中央 SQLite 服务实例租约。
- usage_calls.run_id 为 NOT NULL。main 的 usage drain 使用模块级 _CURRENT_RUN_ID，server 直接调用 run_workflow 不具备 CLI run 生命周期。本任务不共享或伪造该全局 run_id。

## 错误规范核对

- .trellis/spec/backend/error-handling.md 开头描述 ErrorInfo/job_events/统一 API error envelope；当前 adapter 多返回 dict + error_type，server 使用 FastAPI HTTPException，错误默认序列化为 {detail: ...}，Pydantic 请求错误为 422。
- 保持已有状态码与 detail 形状，异步 job 状态记录补稳定 error_type；更新 spec 解释现有行为。

## 覆盖入口

- tests/test_teleocr_cloud.py
- tests/test_submission_ledger.py
- tests/test_auto_dispatch.py
- tests/test_document_ocr.py
- 新增 tests/test_server_jobs.py
- scripts/verify.ps1（ruff F821、依赖冒烟、行尾检查和全量 pytest）

