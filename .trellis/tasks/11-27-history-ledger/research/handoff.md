# 交接提示词（新会话直接复制使用）

---

你接手的是 `d:\projects\batch_ocr`（Trellis 管理）。**先按项目规范做启动协议**：读 `AGENTS.md` → `CONTEXT.md` → `git status` → `git log --oneline -10` → `python .trellis\scripts\task.py current`，只信仓库进度，不信口头描述。当前任务已建：`11-27-history-ledger`（status=planning，**未 start**）。另有遗留任务 `08-31-hunyuan-local-engine` 处于 implemented-pending-archive，与本次无关，**不要动它**（除非用户明确要求先归档）。

## 用户要什么

用户原话：「这个历史记录，你看能不能做得更好？就比如说我之前弄了 50 本书，它的前台显示得也很差，就专门记录做什么书，然后一些必要的信息等等，位置啊等等……一些状态啊，等等。我没说完，我不想讲啊。你可以稍微构思一下，也不用说得很多。但是必要的信息和有用的信息，尽量都做好。」随后明确：「肯定要建这个 task 啊，这个还是挺重要的……你先做个初期调研，一会儿我开新对话……注意写交接提示词，做一些前期准备工作。」

目标：把 GUI「历史」页做成**每本书一行**的可检索台账，精致、信息够用。用户还没把需求说完，所以**先问清再动手**。

## 本轮已完成（只调研，零业务代码改动）

- 建 task：`.trellis/tasks/11-27-history-ledger/`，当前 planning。
- 三份调研工件（务必先读）：
  - `research/local-code-map.md` —— 本地文件/函数/行号与现状缺口
  - `research/history-ui-patterns.md` —— 外部实践 + Tkinter 取舍 + 来源 URL
  - `research/data-evidence.md` —— 真实库统计与硬约束
- `prd.md` 已写**草稿**（含 9 条验收标准草稿、5 个待确认问题），未定稿。
- `codegraph sync .` 已执行（33 个文件变更同步）。
- 关键事实：真实库是 `output/batch_ocr.db`（1.15 GB，585 本书：413 done / 170 error / 2 pending，6 批次，88,200 条 usage_calls）；项目根 `batch_ocr.db` 是 0 行空壳，别用它。旧 `.gui_history.json` 只有 12 条批次级记录、`pages` 恒 0。

## 新会话第一步（按顺序）

1. 跑启动协议（见上），确认工作树；注意 `model_cards.json` 有用户未提交的明文 Key 改动，**绝不能 add/commit**。
2. 读上述四份工件；加载 `trellis-brainstorm` 技能。
3. **一次只问一个问题**，从 `prd.md` 末尾 5 个待确认问题里挑最高价值的问；用户可能还有没说完的需求，先让他补完。
4. 每得到答案就更新 `prd.md`；需求收齐后定稿。
5. 写 `design.md`（数据契约、只读查询策略、UI 结构、行内动作与权限边界、回滚）与 `implement.md`（有序清单 + 验证命令 + 审查点）。
6. curate `implement.jsonl` / `check.jsonl`（至少各 1 条真实条目，指向 `.trellis/spec/` 与 `research/`）。
7. 把 prd/design/implement 给用户过目，**经用户确认后**才 `python .trellis\scripts\task.py start`，进入 Build。现在不要 start。

## 技术硬约束（别踩）

- SQLite WAL + `threading.Lock()`；写操作必须走 `Database._exec`，改 schema 必须补 `_migrate_tables`。
- 本任务原则上只读 DB；`usage_calls` 88,200 行只能预聚合，UI 线程不做重查询。
- `core/output_identity.py:94` 的 `OUTPUT_RULES_VERSION` 用于规则版本；改清洗/渲染规则要 +1。
- 历史行不可变：重输出/重新处理产生新结果，不覆盖旧历史。
- GUI 验证需要在真实窗口里人工看（用户参与）；自动化测试不能冒充真实验收。
- 不要 `git push`，除非用户本轮明确批准。
- 提交格式 `<type>(<scope>): <desc>`，一个逻辑单元一个 commit，当场提交。

## 验证命令

```
python -m pytest -q                       # 全量（上次 954 passed）
python -m pytest tests/test_gui_tier.py tests/test_settlement_snapshot.py -q
python scripts/regress_v2.py              # 全量回归（108 本口径）
```

## 验收底线

- 用户亲自在 GUI 里看到 50+ 本书的台账，并完成一次筛选 + 一次行内动作；做不到就如实标未验证。
- 归档时同步 `CONTEXT.md`（M1 强制）：新增/改名文件、数据流变化、新坑点、历史页数据源与真实 DB 位置都要写进去。
