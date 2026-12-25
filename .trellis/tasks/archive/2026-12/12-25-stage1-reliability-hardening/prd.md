# Stage 1 Reliability Hardening - PRD

## 需求
修复全项目审查定位到的阶段 1 高危与高频可靠性漏洞（SQLite 跨线程游标竞态、云端提交账本假悬挂、质量门误杀目录页、非原子写 `.env`/`model_cards.json`、裸 `print()` 导致 `[Errno 22]` 杀 lane、生成管线 `toc_pages` 含 dict 崩溃、配置备份污染生产目录、`xiaomi_server.log` 无轮转、TeleOCR 缺连接探针、健康自检 2 项现存告警）。

## 具体例子
1. 多线程并发调用 `Database` 查询与写入时，不发生跨线程游标竞态，所有查询在锁内完成 fetch 并关闭游标。
2. 云端文档级任务正常返回（有结果页、无未决轮询超时/取消），即使块内含少量空白页未返回，账本也不永久卡死在 `submitted`；已完工书籍上无缺页的残留 `submitted` 也能自动收敛。
3. 中文书籍目录页含大量点引线 `......` 时，不被 `assess_ocr_quality` 误判为 `repeated_char:'.'`。
4. GUI 写 `.env` / `model_cards.json` / `.gui_history.json` 全部走原子写（临时文件 + fsync + `os.replace`），`.env` 写入前保留单份滚动备份；`main.py` 全部 stdout 输出走线程锁 + `OSError` 安全封装，不再因管道 `[Errno 22]` 杀掉整条 lane。
5. `evidence.py` / `llm_structure.py` 遇到 LLM 返回的 `toc_pages` 混入 dict 时不抛 `TypeError: unhashable type: 'dict'`。
6. `save_chain_config` 传入非默认 `config_path` 时备份落目标同级目录，不再污染 `output/logs/`；`xiaomi_server.log` 超阈值自动轮转；GUI `card_probe_plan` 支持 `teleocr-parse`；`scripts/health_report.py` 0 警告 0 失败。

## 验收标准
- [ ] `core/database.py` 所有查询方法在 `self._lock` 内完成 execute + fetch + close，并发读写单测稳定通过
- [ ] `_finalize_submission_records` 对「已成功返回部分页且远端已完成（无未决错误）」的块正确收口，不永久滞留 `submitted`；新增单测覆盖
- [ ] `assess_ocr_quality` 放行含点引线的正常目录页，同时仍拦截真实单字符刷屏（如全页 `aaaaa` / `}}}}}`）
- [ ] `core/utils.py` 提供 `atomic_write_text`，`gui.py` 所有 `.env` / `model_cards.json` / `.gui_history.json` 写入点统一切换；`main.py` 所有裸 `print()` 切换为带锁 + `OSError` 防护的 `_safe_print()`
- [ ] `evidence.py` / `llm_structure.py` 对 `toc_pages` 统一通过整数页码归一化过滤非哈希元素
- [ ] `core/ocr_chains.py` 非默认路径测试零污染 `output/logs/`；`core/xiaomi_ocr_adapter.py` 日志超 10MB 轮转；`gui.py` `card_probe_plan` 支持 `teleocr-parse`；`scripts/health_report.py` 0 FAIL / 0 WARN
- [ ] `scripts/verify.ps1` 全绿（F821 + venv + eol + 全量 pytest）

## 不做项
- 不在本任务抽象 5 家云端公共基类（留阶段 2）
- 不在本任务重构 `gui.py` / `main.py` 目录结构（留阶段 4）
- 不在本任务直接修改生产 `output/batch_ocr.db` 或删除 `output/` 下已有文件（遵循删除/数据保护策略，需另行确认）

## 风险与回滚
- 风险等级：M1（跨模块但方案清晰、每项独立可验证、逐逻辑单元 commit）
- 回滚：每个逻辑单元独立 commit，任一单元可单独 `git revert`
