# P0 结果 — 提交账本与缺页兜底

- 命令：`python -m pytest tests/test_teleocr_cloud.py tests/test_submission_ledger.py tests/test_auto_dispatch.py tests/test_document_ocr.py -q`
- 结果：123 passed（起点 13 failed / 110 passed）。
- 实现：
  - `core/database.py` 新增 `reserve_submission_attempt`（BEGIN IMMEDIATE + 重叠检查 + unknown 预留）与 `get_unreserved_submission_pages`；`get_recoverable_submissions` 只认 submitted + 有远端 ID；轮询耗尽/收口保留 unknown。
  - `core/teleocr_cloud.py::_reserve_chunk` 在构造上传块与 POST **之前**预留；账本失败返回 `ledger_error` 并禁止 POST；全被同家未决页占用时跳过；拿到 requestId 后同 key 升级 submitted。
  - `core/auto_dispatch.py::ocr_document` 逐家只提交尚缺页，聚合 `pages/page_engines/errors/submission_ids/submitted/tried/tried_engines`；取消是唯一停止边界。
  - `main.py` 的 2.5/2.6/2.7 不再因为 submission ID 或 partial 停手；`page_engines` 按页落真实引擎；救援按 id + 实例双重跳过已试 provider。
- 取舍：`reserve_submission_attempt` 采用「全页可预留才写一行」而非「只截子集合」，与 design §2.3 的字面表述略有差异；调用方先过滤再预留，语义更安全且与既有回归测试一致（部分重叠试两次时第二次应返回空）。
- 未验证：真实云端「服务端接单后客户端超时」需线上响应丢包复现；本地用账本行快照 + 假客户端断言覆盖。
- 回滚点：本阶段改动集中在 4 个源码文件 + 4 个测试文件；按逻辑单元可整体回退到 a362b2d。
