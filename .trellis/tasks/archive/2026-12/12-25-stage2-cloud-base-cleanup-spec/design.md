# Stage 2: Cloud Base Unification, Efficiency & Cleanup - Design

## 分单元切片（每单元 1 commit）

### Unit 1: 新增 OCR 引擎准入与基础规范
- 新增 `.trellis/spec/backend/ocr-engine-onboarding.md`
- 更新 `.trellis/spec/backend/index.md`、`AGENTS.md`（块外）加入强制入口

### Unit 2: `core/cloud_doc_base.py` 共享底座与 5 家云适配器迁移
- `seconds_until_next_local_midnight()` 单点定义（`mineru_cloud_adapter.py` 再导出兼容）
- `PendingAbortTracker(abort_sec=300.0, warn_sec=120.0)`：排队状态连续超时预警+硬放弃（仅在远端显式区分 pending/queued/waiting 时触发；TeleOCR 仅暴露 `flag=False`，不误杀正常长跑任务）
- `BaseCloudDocumentEngine(ThreadLocalSinkMixin)`：
  - 统一类标记 `document_level=True` / `per_page_supported=False` / `requires_single_worker=True` / `billing="pages"`
  - 统一 `_init_cloud_base(...)`、`_push_usage`（附 `_thread_id`）、`take_usage`、`available`、`_api_key_present`、`_unavailable_error_type`、`_mark_failure`（支持 `quota_cooldown_sec=None` 次日零点 vs `1800s` 限时配额）
  - 统一 `set_submission_sink` / `_reserve_chunk` / `_abandon_submission`
  - 统一 `_hold_account(label)`（调用 `core.account_gate.hold_account(engine_id, account, max_inflight)`）
  - 统一 `_chunks` / `_split_oversized_pdf`（`OSError` 安全退回不阻断测试替身）
  - 统一 `ocr_image` 占位、`close()`（调用 `client.close()`）
- 5 家迁移：
  - `mineru_cloud_adapter.py` 继承 `BaseCloudDocumentEngine`，`mineru_api.py` 复用 `PendingAbortTracker` 并保持既有测试/接口 100% 兼容
  - `unisound_async_adapter.py` 继承 `BaseCloudDocumentEngine`（`quota_cooldown_sec=1800.0` 保持 100110 语义），接 `hold_account`、`PendingAbortTracker`、`max_bytes` 二分切块、`close()`
  - `paddleocr_vl_cloud.py` 继承 `BaseCloudDocumentEngine`，补 `RateLimiter`、`hold_account`、`PendingAbortTracker`、`requests.Session(trust_env=False)` + `close()`、`max_bytes` 二分切块
  - `somark_cloud.py` 继承 `BaseCloudDocumentEngine`，接 `hold_account`、`PendingAbortTracker`、`requests.Session(trust_env=False)` + `close()`、`max_bytes` 二分切块
  - `teleocr_cloud.py` 继承 `BaseCloudDocumentEngine`，接 `hold_account`、`RateLimiter`（保持 1 QPS）、`requests.Session(trust_env=False)` + `close()`，保留双 Key 池 + `owner_key` + 10MB base64 二分切块
- `core/extra_engines.py`：把 `cloud_inflight`、`pending_abort_seconds`、`account` 透传到全部可插拔文档级云引擎。
- 更新 `tests/test_paddleocr_vl_cloud.py`、`tests/test_teleocr_cloud.py` 中对裸 `requests.get/post` 的 mock 为 `_session`，并新增 `tests/test_cloud_doc_base.py` 验证 5 家统一契约。

### Unit 3: 空白页前置过滤 + RapidOCR 懒加载 + 动态取书精确建 lane
1. `main.py` 新增 `_filter_blank_pages_before_cloud(...)`：在 2.5/2.7 把缺页交给**非首家**云端文档级救援（如 `early_document_fallbacks` / `document_fallbacks`）前，只对这批少量剩余页用 `pdf_to_images(filepath, dpi=100, only_pages=...)` 快速检查空白页（阈值 0.995，复用 `text_fallback` 短标题兜底）；空白页直接写 `blank_skip` / `pdf_text_fallback` 并剔出待云端集合。
2. `core/ocr_engine.py::RapidOCREngine`：增加 `lazy: bool = True`（默认懒加载，或保持构造无参兼容但 `main._create_ocr_router` 传 `lazy=True`；`available` 在未初始化时先检查 `find_spec("rapidocr_onnxruntime")` 判是否可路由，真正调 `ocr_image` 时加锁执行 `_init_engine()`）。
   - 为避免破坏直接测 `RapidOCREngine()` 构造即初始化的旧用例，默认 `lazy=False`，由 `main._create_ocr_router` / `_thread_local_ocr_router` 显式传 `lazy=True`！更安全零惊喜。
3. `main.py` `auto_dynamic`：只为 `auto_pool` 中真正可能领到书的 `min(len(queue_files), len(auto_pool))` 条 lane（plus 手选 `groups` 的卡）构建 router，不再空建多余 lane。

### Unit 4: 存量生产数据与垃圾文件安全清理（按 `cleanup-policy.md`）
1. 核验 `git ls-files output/logs/config.backup_*.yaml` 为空且无今日 mtime、无代码引用 → 用 `mavis-trash.cmd` 移入回收站。
2. 轮转 `output/logs/xiaomi_server.log`（58.8MB → `.1`）。
3. 备份 `output/batch_ocr.db` 到 `output/_custom/backup_stage2_cleanup_20261225/batch_ocr.db`，再在事务内把 `files.status='done'` 上残留的 143 条 `ocr_submissions.status='submitted'` 收口为 `resolved`，复查剩余数量。
4. 运行只读核查确认 6 本 `error` 且页全 done 的书与 1 条 `unknown` 记录，在汇报中给出明确状态与后续建议。
