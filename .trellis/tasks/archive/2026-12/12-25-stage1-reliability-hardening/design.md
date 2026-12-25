# Stage 1 Reliability Hardening - Design

## 1. 架构与改动清单（按逻辑单元拆分，每单元 1 commit）

### Unit 1: SQLite 锁内查询收口（`core/database.py`）
- 新增 `_query_one(sql, params=None)` / `_query_all(sql, params=None)`：在 `with self._lock:` 内执行 `execute` → `fetchone()`/`fetchall()` → `cursor.close()`，彻底消除 30 处锁外消费游标的跨线程竞态。
- 保留 `_exec()` 签名与行为兼容既有调用方及测试，并在纯写操作路径保证不留悬挂游标。
- 测试：`tests/test_database_concurrency.py`（多线程并发读写 `add_file`/`add_page`/`get_page`/`get_pending_pages`/`update_page_ocr`/`mark_stage` 压测，断言零异常、零丢失、零孤儿页）。

### Unit 2: 提交账本终态收口 + 质量门目录误杀 + `toc_pages` 归一
1. `main.py::_finalize_submission_records`：
   - 当 `rec` 对应远端任务已经正常完成取回（`rec.get("done")` 或本块在返回 `pages` 中已有有效产出且无该块未决错误），即便块内少数空白页未返回，也收口为 `resolved`，不再永久卡死在 `submitted`；
   - 若整块未返回任何页且有 `submission_id`（如轮询超时/网络断连），保持 `submitted` 供下次恢复取回（不破坏既有防双倍计费契约）。
   - 同时在 `run_recognize` 确认书已无 pending/error 页（或所有页完成）时，按文件收口残留 `submitted` 账本为 `resolved`。
2. `core/ocr_router.py::assess_ocr_quality`：
   - 计算 `repeated_char` 时先剥离常见排版引导/分隔符（`.` `·` `…` `．` `-` `—` `_`），若剥离后剩余内容字符 ≥6 则按剩余字符计算占比；若整页几乎全是同一标点/符号（无有效正文，例如 500 个 `.`）仍拦截 `repeated_char`。这样既放行真实目录页，也不放过纯符号乱码页。
3. `core/generation/evidence.py` & `core/generation/llm_structure.py`：
   - 统一使用 `evidence._as_page_number` 过滤 `toc_pages` / `skip_pages`，禁止裸 `set(toc_pages)`。

### Unit 3: 原子写与线程安全打印
1. `core/utils.py`：新增 `atomic_write_text(path, content, encoding="utf-8", newline=None, backup_path=None)`（同目录临时文件 + flush + fsync + `os.replace`，失败清理临时文件；可选先写单份滚动备份）。
2. `gui.py`：将 `.env`（L7734/L7901，写前滚动备份 `.env.bak`）、`model_cards.json`（全部 5 处写点统一收敛走原子写）、`.gui_history.json`（L6286）切换为 `atomic_write_text`。
3. `main.py`：新增 `_PRINT_LOCK = threading.Lock()` 与 `_safe_print(*args, **kwargs)`（锁内 `print(..., flush=True)` 并捕获 `OSError`），替换 `main.py` 中所有裸 `print(`（含 `_status` / `_emit_event` / `_v2_progress_cb` 走同一锁，避免多线程交错撕裂 `[STATUS]`/`[EVENT]` 行）。

### Unit 4: 备份隔离、日志轮转、TeleOCR 探针与配置健康修复
1. `core/ocr_chains.py::save_chain_config`：当调用方显式传入非默认 `config_path`（且不在默认项目根）时，备份目录改为 `path.parent`（或仅在目标就是项目根 `config.yaml` 时写 `output/logs/`），防止单测污染真实 `output/logs/`。
2. `core/xiaomi_ocr_adapter.py::_start_server`：打开 `xiaomi_server.log` 前检查大小，超过 10MB 时轮转至 `xiaomi_server.log.1`（覆盖旧 `.1`），防止日志无限增长。
3. `gui.py::card_probe_plan` + 连接测试：补齐 `teleocr-parse`（`doc_async` / `teleocr`）零额度探针分支（对齐既有 `doc_async` 探针规范，不消耗解析额度）。
4. 修复现存 2 项 `health_report.py` 告警：
   - `config.yaml`: 从 `lane_order` 移除无效逐页项 `xf-ocr`；
   - `model_cards.json`: `page-review` 卡（保持 `enabled: false`）从已删的 `STRUCT_LLM_KEY_AMD` 切换到其已选模型对应的现存结构层 `ModelVerse`（`model_id: hy4-flash` / `api_key_env: MODELVERSE_API_KEY`）。

## 2. 验证计划
- 每完成一个 Unit 运行对应定向 `pytest` 并当场 commit（COMMIT-DISCIPLINE）。
- 全部完成后运行 `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1` 与 `python scripts\health_report.py`。
- 验证结束后确认 `output/logs/config.backup_*.yaml` 数量在跑完整个测试集前后零增长。
