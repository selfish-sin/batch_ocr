# ExecFlow — TeleOCR 提交账本与 API 状态修复（L 级）

| 阶段 | 输入 | 输出 | 验证命令/检查 | 完成定义 |
|---|---|---|---|---|
| P0 TeleOCR 提交闭环 | PRD/design、现有 ocr_submissions、TeleOCR client | POST 前原子预留 unknown → 同 key submitted → resolved/明确终态收口；部分结果跨三层补缺页 | TeleOCR、submission ledger、AutoDispatch、document OCR 定向测试 | 模拟服务端接单而客户端超时；账本保留 unknown；下家只接缺页；并发重叠预留只允许一个 provider POST |
| P1 API 状态库 | Database schema 与 server API | 中央 api_jobs DB、线程安全读写和快照、generation fencing、可选 Idempotency-Key | 新增 server jobs 测试、旧库 migration 测试 | completed/failed 持久化；active job restart 后 interrupted；双 app 竞争和旧 generation 写入被拒 |
| P2 API worker 与契约 | P1 registry、FastAPI lifespan/app factory、executor | 资源生命周期收口、失败清理、稳定 error_type 与 HTTP 错误 | API endpoint 测试、异常注入、负索引、重复 POST 和 shutdown 测试 | 提交失败有持久状态；worker 所有路径关闭 job DB；detail 兼容；带 key 的响应丢失重试只执行一次 |
| P3 文档/全量验收 | 全部实现与独立复核 | CONTEXT/spec 同步、测试结果、提交记录 | 定向 pytest；scripts/verify.ps1；git diff/status | 验收项全部通过；不 push；任务归档记录完整 |

## 恢复说明

新会话从 design.md、exec-flow.md 和最近完成的 P<n>-result.md 接续。每阶段结束新增对应 result 文件，包含命令、退出码、关键结论、未验证项和回滚点。阶段失败记录已完成/未完成边界，并按项目规则提交 WIP-FAIL 痕迹。

