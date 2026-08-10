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

# batch_ocr — 项目指引（供 AI 助手，块外内容 trellis 不会覆盖）

- **项目知识**：改动前先读 `CONTEXT.md`（架构 / 数据流 / 坑点表 / CLI 参考，精确到函数行号）。它是本项目的唯一权威说明。
- **共享 MCP**：本机所有 agent（CodeBuddy / Claude Code / Codex / WorkBuddy）已接入两个 MCP server：
  - `codegraph`：索引 `d:/projects`（跨项目通用），查符号、跨文件调用链、理解代码结构时用它，比盲目读文件高效。
  - `Exa`：联网搜索，需要查外部资料 / 文档 / 最新信息时调用。
  - （Chrome DevTools 可选，需先开 `chrome.exe --remote-debugging-port=9222`，日常 OCR 开发用不到。）
- **改动前习惯**：用 codegraph 或全局搜索确认没有重复实现，再动手。常量 / 配置单点定义，跨层改动先理清数据流（见 `CONTEXT.md` 第 4、6 节）。
- **数据库约定**：SQLite WAL + `threading.Lock()`，所有写操作走 `Database._exec`；改 schema 必须加 `_migrate_tables`。
- **错误处理**：OCR / AI 引擎返回带 `error_type`（如 `missing_api_key` / `cooldown` / `network_error` / `sensitive_content`），不要裸抛异常，让 router 走兜底。

## CONTEXT.md 维护（强制）

- 任务归档时必须同步 CONTEXT.md（M/L 级强制，S 级可跳过）
- 触发条件：新增/删除/重命名源码文件、API/路由/IPC 变化、数据模型变化、架构变化、新坑点、功能状态变化、启动方式变化
- 文件索引表必须有"何时读"列——标注"改什么功能时需要读它"
- 行号/函数名与实际代码一致，过时即更新
- 新文件加入索引，删除的文件移除
- 当前状态区块每次归档刷新
- 总长 ≤ 300 行，超出拆子文档

