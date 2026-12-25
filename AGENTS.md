<!-- TRELLIS:START -->
# Trellis Instructions

These instructions are for AI assistants working in this project.

This project is managed by Trellis. The working knowledge you need lives under `.trellis/`:

- `.trellis/workflow.md` — development phases, when to create tasks, skill routing
- `.trellis/spec/` — package- and layer-scoped coding guidelines (read before writing code in a given layer)
- `.trellis/workspace/` — per-developer journals and session traces
- `.trellis/tasks/` — active and archived tasks (PRDs, research, jsonl context)

If a Trellis command is available on your platform (e.g. `/trellis:finish-work`, `/trellis:continue`), prefer it over manual steps. Not every platform exposes every command.

If you're using Codex or another agent-capable tool, additional project-scoped helpers may live in:
- `.agents/skills/` — reusable Trellis skills
- `.codex/agents/` — optional custom subagents

Managed by Trellis. Edits outside this block are preserved; edits inside may be overwritten by a future `trellis update`.

<!-- TRELLIS:END -->

## AI Agent 工作流（强制，所有 Agent 通用）

**权威规范**：项目根目录 `AGENT_WORKFLOW.md`（全量副本，任何 Agent 会话开始时必读；不依赖任何外部文件）。Trellis 的 `.trellis/workflow.md` 是托管文件，与本规范并用：任务工件（prd/design/implement）按两者较严者执行。

启动协议（摘要，全文见 `AGENT_WORKFLOW.md` §0-§1）：

1. **会话启动**（改项目的任务）：读 AGENTS.md → CONTEXT.md → `git status`（未提交改动先收尾或标 [WIP-FAIL]）→ `git log --oneline -10` + `task.py current`（进度只信仓库）→ 按需读 .trellis/spec/ 相关章节 → codegraph status（stale 则 sync）。
2. **风险分级路由**：
   - **S 级**（明确根因的小 bug / 文案 / 配置 / 单点迭代）→ 不建 task 不写 prd，直接 定位→改→定向验证→commit。
   - **M0/M1/M2/L**：升级信号任一命中（public API、schema、跨模块、安全边界、不可回滚）至少升 M；Open(需求确认)→Design(按级裁剪)→Build→Verify→Archive。M0 可口头确认需求。
   - **等级变动必须问用户**，agent 不得自行升降级。
3. **提交纪律 COMMIT-DISCIPLINE**：一个逻辑单元 = 一个 commit，当场提交不许攒批；失败也要留 [WIP-FAIL] 标记 commit，绝不静默半完成；commit 格式 `<type>(<scope>): <desc>`。
4. **硬门禁**：编码前 `codegraph explore` 防重复实现；禁止静默吞错（except: return []）；verify 过了才算 DONE；**push 必须用户显式批准**。
5. **归档回写**：Archive 时同步 CONTEXT.md（M/L 强制）+ spec 增量收敛；同根因失败 2 次换策略，禁第 3 次盲重试。

# batch_ocr — 项目指引（供 AI 助手，块外内容 trellis 不会覆盖）

- **项目知识**：改动前先读 `CONTEXT.md`（架构 / 数据流 / 坑点表 / CLI 参考，精确到函数行号）。它是本项目的唯一权威说明。
- **共享 MCP**：本机所有 agent（CodeBuddy / Claude Code / Codex / WorkBuddy）已接入两个 MCP server：
  - `codegraph`：索引 `d:/projects`（跨项目通用），查符号、跨文件调用链、理解代码结构时用它，比盲目读文件高效。
  - `Exa`：联网搜索，需要查外部资料 / 文档 / 最新信息时调用。
  - （Chrome DevTools 可选，需先开 `chrome.exe --remote-debugging-port=9222`，日常 OCR 开发用不到。）
- **本机 CUDA / GPU**：位置、谁在用、装新模型走哪条路线 → 一律看 `docs/CUDA_ENV.md`，并先跑 `scripts\cuda_report.ps1`（一条命令打印 GPU/驱动、llama.cpp CUDA 后端位置、各解释器 torch 是否带 CUDA、显存预算）。**禁止全盘乱找 CUDA**。判据红线：`output/logs/hunyuan_server.log` 里搜不到 CUDA 行**不代表**没上 GPU（该 llama.cpp 构建不打印 device/load_tensors），只能用显存增量或进程模块表判断。
- **改动前习惯**：用 codegraph 或全局搜索确认没有重复实现，再动手。常量 / 配置单点定义，跨层改动先理清数据流（见 `CONTEXT.md` 第 4、6 节）。
- **数据库约定**：SQLite WAL + `threading.Lock()`，所有写操作走 `Database._exec`；改 schema 必须加 `_migrate_tables`。
- **错误处理**：OCR / AI 引擎返回带 `error_type`（如 `missing_api_key` / `cooldown` / `network_error` / `sensitive_content`），不要裸抛异常，让 router 走兜底。
- **新增 / 重构 OCR 引擎前**：必读 `.trellis/spec/backend/ocr-engine-onboarding.md`（准入条件、九大强制基础规范、`BaseCloudDocumentEngine`、10 处注册清单与必测矩阵）；云端文档级引擎一律继承 `core/cloud_doc_base.py::BaseCloudDocumentEngine`，禁止另起炉灶。
- **删除任何文件/目录前**：先跑 `scripts\cleanup_scan.py`（只读，不删），并读 `.trellis/spec/backend/cleanup-policy.md`。判定靠证据不靠命名——**git 已跟踪的、代码有引用的、mtime 是今天的，一律不删**；`vendor/`、`output/` 正式产物、`_jobs/`、`tools/` 是保护区。拿不准就问用户，不自决。只走可恢复删除。

## CONTEXT.md 维护（强制）

- 任务归档时必须同步 CONTEXT.md（M/L 级强制，S 级可跳过）
- 触发条件：新增/删除/重命名源码文件、API/路由/IPC 变化、数据模型变化、架构变化、新坑点、功能状态变化、启动方式变化
- 文件索引表必须有"何时读"列——标注"改什么功能时需要读它"
- 行号/函数名与实际代码一致，过时即更新
- 新文件加入索引，删除的文件移除
- 当前状态区块每次归档刷新
- 总长 ≤ 300 行，超出拆子文档

