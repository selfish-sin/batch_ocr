# 全项目深度清洁与代码架构漏洞审查 - Implementation Plan

## 执行清单

1. [x] 启动协议：AGENTS.md / AGENT_WORKFLOW.md / CONTEXT.md / cleanup-policy.md、git status/log、task.py current、cleanup_scan.py 只读扫描。
2. [x] 用户确认范围：创建 M2 任务、仅清 A 级 + B 级清单、还原 3 个配置改动到 HEAD、审查侧重代码漏洞与架构风险。
3. [x] 还原 `.codebuddy/settings.json`、`config.yaml`、`model_cards.json`，核验 `model_cards.json` diff 无明文 Key。
4. [x] 并行只读三域审查（安全边界 / 并发账本 / 错误语义与契约漂移），并逐条核验高危发现。
5. [x] 核验活跃闸（无 python 进程）与回收站通道，按收窄白名单清理 81 个字节码缓存文件（2.58 MB，exit 0）。
6. [x] 删后核验：`git diff --diff-filter=D HEAD` 为空、`main/gui/server/core.*` import OK、`model_cards.json` diff 无明文 Key。
7. [x] 输出 B 级四类分类清单与已核验漏洞/建议清单给用户，提交任务工件 commit。

## 执行结果摘要

- 41 个 `.log`（0.21 MB）因 `cleanup_scan.py` 按后缀一刀切存在误删风险，归入待确认清单未动。
- B 级 798 项 / 5103.8 MB 按正式资产 / 历史 DB 备份 / 可重建缓存 / 工作实验产物四类列给用户；大头是两份 DB 备份 2.29 GB 与 `output/batch_ocr.db` 1.38 GB、`output/.search/index.db` 1.35 GB。
- 三域审查共 35 条发现，主 agent 逐条核验高危项后筛出 10+ 条高置信问题，已在最终回复中按优先级给出建议。


## 验证命令

```bash
python scripts/cleanup_scan.py
git diff --diff-filter=D HEAD --stat
git diff model_cards.json | grep -E 'sk-[A-Za-z0-9_-]{10,}'
python -c "import main, gui, server; import core.database, core.ocr_router, core.auto_dispatch"
```

## 已核验的关键发现（供最终建议使用）

详见最终回复；核验基线：`core/paddleocr_vl_cloud.py:328`、`core/ocr_router.py:1009`、`core/ocr_chains.py:70-77`、`core/engine_lanes.py:817-854`、`main.py:1177-1195`、`start.ps1:75-94`、`server.py:63-70`。
