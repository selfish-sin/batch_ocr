# P1 结果 — API job 注册库与生命周期

- 命令：`python -m pytest tests/test_server_jobs.py tests/test_stale_state_reconcile.py -q`
- 结果：11 passed（两次定向全量为 149 passed）。
- 实现：
  - `core/database.py` 建 `api_jobs` / `api_idempotency` / `api_service_leases` 及迁移列；新增 registry 方法（条件更新带 generation + 预期 status）。
  - `server.py` 改为 `create_app()` 工厂 + lifespan：每实例独立 registry/executor/owner/心跳；租约冲突直接启动失败且不碰 active job；shutdown 顺序为停收→drain→停心跳→释放租约→关库。
  - 重启只把旧 generation 的 pending/running 收口 interrupted，不自动重跑 OCR；worker 单任务 `Database` 在 finally 关闭；书边界 `pause` 探针检测租约丢失。
  - POST 可选 `Idempotency-Key`：唯一键 INSERT 决定唯一执行者；同 key 不同 fingerprint 返回 409。
- 关键根因修复：跨线程共享的 SQLite 连接启用 CPython 语句缓存时会偶发读到旧 WAL 快照/InterfaceError，表现为「租约行刚提交却查不到」与 job 假不存在。连接改 `cached_statements=0` 后，API 定向测试连续 20 次稳定通过；并发读写探针 0 miss / 0 error。
- 未验证：多主机网络文件系统上的租约语义（设计明确只支持同机共享 SQLite）；真实长任务跨重启的远端 OCR 副作用无法在本地取消。
- 回滚点：P1 独立于 P0；`server.py` 与新增 `tests/test_server_jobs.py` 可整体回退，registry 新表保留不影响旧版读写。
