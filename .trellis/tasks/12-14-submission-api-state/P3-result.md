# P3 结果 — 全量验收

- 命令：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts/verify.ps1`
- 结果：**VERIFY OK**；F821 All checks passed；venv deps OK；无混合行尾；`1389 passed, 10 warnings, 78 subtests passed in 42.05s`。
- 定向：P0+P1 合并 149 passed；`tests/test_server_jobs.py` 连续 20 次无偶发失败。
- 已知限制：
  - 远端是否支持幂等未确认，本地账本 key 只抑制本机/同 SQLite 的重复提交，不承诺远端不重复计费。
  - provider 永久不给 requestId/终态时，同家页预留会持续抑制；需人工依据账本处置。
  - API 租约只适用于同机共享 SQLite 文件，不支持多主机网络文件系统；跨重启的 OCR 副作用无法强制撤销。
  - 未提供 `Idempotency-Key` 的旧客户端在响应丢失后仍可能创建重复 job。
- 提交纪律：按逻辑单元分 4 个 commit（注册表/云账本兜底/API 服务/文档与任务工件）；不 push。
