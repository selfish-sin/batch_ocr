# P2 结果 — 错误规范与项目上下文

- 命令：`wc -l CONTEXT.md` + 符号存在性 grep + `python -m pytest tests/test_server_jobs.py -q`（错误响应用例）。
- 结果：CONTEXT.md 292 行（≤300）；引用的函数/表/测试均已核实存在；HTTP 错误契约测试通过。
- 实现：
  - `.trellis/spec/backend/error-handling.md` 删除不存在的 `ErrorInfo` / `job_events` / 嵌套 error envelope 描述，改为真实 dict+error_type、`{detail,error_type}`、账本状态语义和 API 状态表。
  - `CONTEXT.md` 顶部新增当前状态；更新自动分发/文档兜底/提交账本/API registry/函数索引与「何时读」口径。
- 未验证：无（文档与符号核对均为本地可验证项）。
- 回滚点：两个文档文件独立，回退不影响运行逻辑。
