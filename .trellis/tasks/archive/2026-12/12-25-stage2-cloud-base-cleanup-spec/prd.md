# Stage 2: Cloud Base Unification, Efficiency & Cleanup - PRD

## 需求
1. **统一云端文档级底座**：抽取 `core/cloud_doc_base.py`（`BaseCloudDocumentEngine`、`PendingAbortTracker`、`seconds_until_next_local_midnight`），迁移 5 家云端文档级引擎（MinerU / 云知声 / PaddleOCR-VL / SoMark / TeleOCR-Parse），让 `account_gate` 账号在飞闸门、`pending_abort` 排队硬止损、`RateLimiter`、HTTP `Session` 复用与 `close()`、超体积自适应二分切块、`ThreadLocalSinkMixin` + 账本预留、午夜/限时冷却全部收敛到单点实现。
2. **识别链路提效**：
   - 在把少量未返回页交给第二家云端（如 SoMark）前做快速本地空白页预判，真空白页直接落 `blank_skip`（或短文本层兜底 `pdf_text_fallback`），不再浪费云端调用也不再制造虚假 `submitted_result_unknown` 降级告警。
   - `RapidOCREngine` 改为懒加载（首次真正调用 `ocr_image` 或显式初始化时才加载 ONNX），启动与未触发兜底时零初始化耗时。
   - `main.py` 动态取书（`auto_dynamic`）只按 `min(len(queue_files), len(auto_pool))` 建需要的 lane / router，不再跑 2 本书初始化 5 套引擎。
3. **存量生产数据与垃圾文件安全清理**：
   - 遵循 `.trellis/spec/backend/cleanup-policy.md`（先备份、四道闸门、只走回收站）。
   - 用回收站清理测试历史泄漏的 122 个 `output/logs/config.backup_*.yaml`。
   - 备份 `output/batch_ocr.db` 后，收口已完工书上的 143 条假悬挂 `submitted` 记录（并盘点汇报 6 本全页已 done 但标 `error` 的书与 1 条 `unknown` 记录，不做破坏性改写）。
   - 对 58.8MB 的 `output/logs/xiaomi_server.log` 做单份滚动轮转（不永久删）。
4. **补充「新增 OCR 引擎」权威规范**：
   - 新增 `.trellis/spec/backend/ocr-engine-onboarding.md`，系统规定准入条件、强制接口与 9 大基础规范、10 处注册清单、验收必测项与反模式，并在 `.trellis/spec/backend/index.md`、`AGENTS.md` 挂载入口。

## 验收标准
- [ ] `core/cloud_doc_base.py` 上线，5 家云端文档级引擎统一继承/复用底座能力（`account_gate`、`RateLimiter`、`pending_abort`、`Session` + `close()`、`_split_oversized_pdf`、`_reserve_chunk`、`_mark_failure`）
- [ ] `ocr-engine-onboarding.md` 已落盘并在 `index.md`、`AGENTS.md` 链接
- [ ] 空白页在二道云端文档级救援前被快速预判跳过，不上传云端、不弹虚假降级告警
- [ ] `RapidOCREngine` 懒加载生效，无兜底需求时启动零 `RapidOCR引擎初始化成功`；`auto_dynamic` 只建必要数量的 lane/router
- [ ] 122 个历史泄漏 `config.backup_*.yaml` 已通过 `mavis-trash.cmd` 移入回收站，`git diff --diff-filter=D HEAD` 为空；DB 已备份且 143 条已完成书 `submitted` 记录收口为 `resolved`
- [ ] `scripts/verify.ps1` 与 `scripts/health_report.py` 全绿，零新增备份泄漏

## 不做项
- 不改变外部 CLI 参数、API 契约、数据库 schema
- 不自动把 `error` 的 175 本书改判 `done`（仅对 6 本全页已完成的书输出核查结论供确认）
- 不拆解 `gui.py` / `main.py` 目录结构（留阶段 4）
- 不执行 `git push`
