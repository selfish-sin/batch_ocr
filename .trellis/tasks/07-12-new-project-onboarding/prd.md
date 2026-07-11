# 新项目接入工作流（可复用模板）

> 类型：可复用参考模板（非待实现功能）。新会话读取本文件即可照做，不必每次口述。
> 适用：在 `d:/projects/` 下新建空仓库，想让它具备和 batch_ocr 一样的 AI 协作能力。
> 元方法论完整版见仓库根 `AI_AGENT_WORKFLOW.md`（第 8 节即本模板展开；第 2 节模型硬约束、第 3 节三道锁、第 4 节需求停车）。

---

## Goal（这是什么）

把 Trellis（外部记忆/流程编排）+ 各 Agent 应用（CodeBuddy / Claude Code / Codex / QClaw / WorkBuddy）串成一条可复用流程：

1. **一次性接入**：让新项目拥有 `.trellis/` 记忆体与五个前端的配置目录；
2. **日常每个需求**：所有前端读同一份上下文，按"规划 → 执行 → 收尾"走标准工作流。

---

## 触发条件（何时用本流程）

- 新建了一个空 git 仓库，想接入 Trellis + 多前端 AI 协作。
- 想让五个前端读**同一份** `.trellis/` 与 `CONTEXT.md`，不各说各话。
- 注意：本机**没有** `trellis init` 这类一键脚手架命令，按下方"复制骨架"方式接入。

---

## 一、新建项目接入（一次性 bootstrap · 真实命令）

```bash
# 1. 建目录 + git
mkdir my_project && cd my_project
git init

# 2. 复制已接好 Trellis 的项目骨架（batch_ocr 已验证可用）到新仓库根目录
cp -r /path/to/batch_ocr/.trellis ./
cp -r /path/to/batch_ocr/.claude   ./
cp -r /path/to/batch_ocr/.codebuddy ./
cp -r /path/to/batch_ocr/.codex    ./
cp -r /path/to/batch_ocr/.agents   ./
cp    /path/to/batch_ocr/AGENTS.md ./

# 3. 初始化开发者身份（真实命令；只接开发者，无 --codebuddy 等 flag）
python .trellis/scripts/init_developer.py dev

# 4. 写项目权威说明 CONTEXT.md（架构/数据流/坑点/CLI）—— 这是"规划锁"的载体，务必写
```

**要点**
- `init_developer.py <name>` 只做两件事：写 `.trellis/.developer`、建 `.trellis/workspace/<name>/` 日志目录。
- 接入后**必须重启各 Agent 应用**（关闭再打开），否则 `session-start.py` 等 hook 不生效。
- `AGENTS.md` 的 TRELLIS 块是**手动维护**的（注释写明可能被未来 trellis 更新覆盖），复制骨架时一并带来即可，不要假设有自动接管。

---

## 二、每个需求的标准工作流（Phase 0 → 6，详见 `AI_AGENT_WORKFLOW.md` 第 6 节）

> 整条链由 **PRD 标准** 贯穿：PRD（需求/约束/验收/边界/回归）是所有阶段的"合同"。每个阶段有前置前提，前提不满足不启动。

- **Phase 0 环境就绪**：读 CONTEXT.md + spec；确认开发者已 `init_developer.py`。
- **Phase 1 规划锁**：`trellis-brainstorm` 澄清 → 填需求卡 → 产出 `prd.md`（五字段齐全）才过。
- **Phase 2 设计（仅复杂）**：写 `design.md` + `implement.md`；轻量任务跳过。
- **Phase 3 范围锁·编码**：改动前必查 CodeGraph；GLM5.2 只走券端点（WorkBuddy/QClaw）；新想法写 `ideas.md` 不插入。
- **Phase 4 调试**：DevTools / CodeGraph 定位；反复 ≥2 次 → `trellis-break-loop`。
- **Phase 5 验收锁**：对照 PRD 验收标准逐条核验，**你亲自跑**；未达 → 回 Phase 4。
- **Phase 6 收尾**：回写 spec/CONTEXT → journal → 提交 → 归档 `task.py archive`。

---

## 三、"全都走通"验证清单

- [ ] 新项目根目录出现 `.trellis/`、`.claude/`、`.codebuddy/`、`.codex/`、`.agents/`
- [ ] `python .trellis/scripts/init_developer.py dev` 成功，生成 `.trellis/.developer` 与 `workspace/dev/`
- [ ] **重启各 Agent 应用后**，开新会话能注入 Trellis 上下文（可手动跑 `python .claude/hooks/session-start.py` 验证输出）
- [ ] 任意前端触发 `trellis-brainstorm` 能建任务、写 `prd.md`
- [ ] `task.py start` 后 `trellis-implement` / `trellis-check` 能跑通
- [ ] 五个前端读的是同一份 `.trellis/` 与 `CONTEXT.md`

---

## 四、各前端接入状态与注意点（务必自测）

| 前端 | 配置目录 | 状态 | 需确认 |
|------|---------|------|--------|
| Claude Code | `.claude/` | ✅ 已接（commands/skills/agents/hooks/settings 齐全） | — |
| CodeBuddy | `.codebuddy/` | ✅ 已接 | — |
| Codex | `.codex/` | ✅ 已接（agents/*.toml） | — |
| WorkBuddy | 可能读 `.codebuddy/` 或 `.agents/` | ⚠️ 需实测 | 确认读取路径 |
| QClaw（qcloud） | 疑似复用 `.claude/`（Claude 兼容） | ⚠️ 需实测 | 验证能否识别 `.claude/` |

**注意**
- GLM5.2 券只在 WorkBuddy / QClaw：即便五前端全接好，跑量编码也指定在这两个客户端用 GLM5.2，别在无券端直连烧钱。
- 若某前端读不到命令，先核对它读 `.claude/` 还是 `.codebuddy/`，必要时软链或复制对应目录。

---

## 已核实 / 未核实

**已核实（本机实测）**
- `init_developer.py <name>` 是唯一 init 入口，无 `--codebuddy/--claude` flag。
- `.claude/commands/trellis/`（含 `/trellis:brainstorm`）、`.claude/hooks/session-start.py`（注册于 `settings.json` 的 SessionStart）真实存在。
- `trellis-brainstorm` / `trellis-implement` / `trellis-check` 等 skill + subagent 已接好（`.claude/skills/`、`.codebuddy/skills/`、`.agents/skills/`、`.claude/agents/` 等）。

**未核实（需你实测，外部客户端）**
- QClaw / WorkBuddy 分别读取哪个配置目录（`.claude/` vs `.codebuddy/` vs `.agents/`）。
- 全局 `trellis` CLI 是否存在（若存在，`trellis init` 可替代"复制骨架"）。

---

## 关联文档

- `AI_AGENT_WORKFLOW.md`：完整元方法论（架构四件套、模型/Agent 调度、三道锁、需求停车、本接入流程展开版）。
- `CONTEXT.md`：单项目权威说明模板，新项目必写。
- `.trellis/workflow.md`：Trellis 三阶段（Plan/Execute/Finish）详细步骤。
