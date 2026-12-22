# 全项目审查漏洞分批修复 - Design

## 关键设计决策

- **A4（submission_sink per-call）**：五家云适配器均通过 `set_submission_sink` 注入实例属性 `self.submission_sink`。为兼顾现有测试与调用方，保留 `set_submission_sink` 但内部改为 `threading.local()` 存储；`main._document_ocr_pages` 在每本调用前后用上下文管理设置/恢复本线程 sink，避免跨书/跨 lane 覆盖；同时给 `_make_submission_sink` 增加 per-call 预留 key 集合，在 `ocr_document` 异常分支兜底收口所有未终态行。
- **B2（server.py 零破坏）**：`@app.middleware("http")` 校验 `Host` 头在 `127.0.0.1:8003` / `localhost:8003` / `127.0.0.1` / `localhost` 白名单内；Pydantic `Field(ge=..., le=...)` 限制 `workers`/`max_retries`；`input_path` 与结果文件路径用 `Path.is_relative_to` 限制在项目根/`OUTPUT_ROOT`；HTTP 500 与 `ApiError` 不回显 `str(exc)`，完整异常写日志。
- **C1（error_type 语义）**：`ocr_image` 不再覆写 `last_result["error_type"]`，改用独立布尔 `document_fallback_needed`；`auto_dispatch` 扫描 `errors` 中的永久错误前缀并提升到 `result["error_type"]`。
- **C3（job 悬挂）**：`running` 转换移入 `try`，终态更新失败记日志并本地重试；`create_job` 的 Future 挂 done-callback；同 generation 内对超过 TTL 仍 `running` 的 job 做看门狗收口。
- **C4（文档漂移）**：`CONTEXT.md` 以 `model_cards.json` 为唯一事实源，不列举会过期的层顺序。

## 验证策略

每批：定向 pytest + 关键路径 import/lint。终点：`pytest -q tests/` 全量 + `git status` + 密钥复检 + `git diff --diff-filter=D HEAD` 为空。失败即当场修或标记 `[WIP-FAIL]`，不静默半完成。
