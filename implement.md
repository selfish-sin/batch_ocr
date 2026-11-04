# batch_ocr 重构 — 实施计划

> **【历史规划档案 · 未实施】** 本文的 Phase 1~4（含 Phase 2 Web Workbench）
> 从未执行；当前代码是 Windows Tkinter GUI + CLI + `core/` 平铺模块。
> 现行实现以 `CONTEXT.md` 为准，AI 助手勿把这里的阶段当作待办或现状。
>
> 版本：v1.0-draft | 2026-07-16
>
> 基于 `design.md` 架构设计和 `prd.md` 需求文档，本文件定义各阶段实施步骤、任务拆分、验证门禁和回滚策略。

---

## 0. 开发前准备

### 0.1 环境约定

```text
Python >= 3.11
SQLite 3 (WAL 模式)
依赖: httpx, PyMuPDF, rapidocr-onnxruntime, openai, tqdm (暂时保留)
Web: FastAPI, uvicorn
前端: Node 20+, Vite, React 18, shadcn/ui, React Query
```

### 0.2 分支策略

```
main                     ← 稳定主线，所有提交必须可运行
├── feat/core-pipeline   ← Phase 1
├── feat/web-workbench   ← Phase 2
├── feat/revision-ai     ← Phase 3
└── feat/polish          ← Phase 4
```

每阶段合并到 main 前必须：`trellis-check` 通过 + 阶段验收标准(AC)全部满足。

### 0.3 提交规范

```
<type>(<scope>): <desc>

type: feat / fix / refactor / docs / test / chore
scope: app / domain / adapters / store / web / frontend / scripts
desc: 中文描述，不超过 50 字符

示例:
  feat(store): 添加 artifact 不可变存储
  fix(adapters): GLM OCR 429 冷却恢复判断修复
```

---

## 1. Phase 1: Core Pipeline (MVP)

> 目标：CLI 可用的完整 OCR 处理管线，验收 AC-1.1 ~ AC-1.8

### 1.1 项目骨架与配置

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 1.1.1 | 创建 `pyproject.toml`，定义项目元数据、依赖、入口点 | `pyproject.toml` | `pip install -e .` 成功 |
| 1.1.2 | 搭建目录结构（`app/`, `domain/`, `adapters/`, `store/`, `web/`, `scripts/`, `tests/`） | 空模块文件 | `python -c "import batch_ocr"` 成功 |
| 1.1.3 | 迁移 `config.yaml` → 仅含运行时参数（去除假开关） | `config.yaml` | 配置项有代码读取验证 |
| 1.1.4 | 创建环境变量加载模块（`.env` 优先，环境变量兜底） | `adapters/env_loader.py` | `API_KEY` 测试 |

### 1.2 数据库层

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 1.2.1 | 实现 `store/database.py`：WAL+Lock、`_exec()`、建表（jobs/job_stages/files/pages/artifacts/job_events/provider_calls/project_settings） | `database.py` | 建表 SQL 测试 |
| 1.2.2 | 实现 `store/migrations.py`：schema 版本追踪 + 迁移函数注册 | `migrations.py` | 从空库升级测试 |
| 1.2.3 | 实现 `store/artifact.py`：SHA-256 hash 寻址、content 存取、provenance 元数据 | `artifact.py` | 存→取→hash 匹配测试 |
| 1.2.4 | 数据库连接池（单连接 + Lock，不引入连接池库） | database 复用 | 并发写测试 |

**门禁**：`pytest tests/test_store/` 全部通过 + `_exec` 写操作不允许裸 SQL 拼接。

### 1.3 Domain 层

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 1.3.1 | `domain/scanner.py`：文件扫描（递归、扩展名过滤、跳过输出目录） | `scanner.py` | 混合目录扫描测试 |
| 1.3.2 | `domain/pdf_utils.py`：`analyze_pdf_text_layer()`, `extract_pdf_text_pages()`, `pdf_to_images()`, `get_pdf_page_count()` | `pdf_utils.py` | 可复制/扫描 PDF 测试 |
| 1.3.3 | `domain/ocr.py`：OCR 结果模型（`OcrResult`, `PageBlock`, `ConfidenceScore`） | `ocr.py` | 模型序列化测试 |
| 1.3.4 | `domain/revision.py`：修订模型定义 | `revision.py` | 阶段 3 启用的空架子 |

**门禁**：领域模型不可序列化到数据库之外的格式；不引入 pydantic（纯 dataclass）。

### 1.4 Adapter 层

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 1.4.1 | `adapters/base.py`：`OcrAdapter` 抽象基类（`ocr_image`, `is_available`, `adapter_id`, `take_usage`） | `base.py` | 子类实现测试 |
| 1.4.2 | `adapters/registry.py`：适配器注册表（`register_adapter()`, `get_adapter()`, `list_adapters()`） | `registry.py` | 注册/查询测试 |
| 1.4.3 | `adapters/glm_ocr.py`：GLM-OCR 引擎（API 调用、错误分类、冷却管理、限流） | `glm_ocr.py` | 模拟 API 响应测试 |
| 1.4.4 | `adapters/rapid_ocr.py`：RapidOCR 引擎（本地 RIP） | `rapid_ocr.py` | 样本图片 OCR 测试 |
| 1.4.5 | `adapters/rate_limiter.py`：QPM 限流器（Semaphore + 间隔休眠） | `rate_limiter.py` | 并发限流测试 |
| 1.4.6 | `adapters/pdf_text.py`：PDF 文本层抽取适配器（优先级 0，无需 Key） | `pdf_text.py` | 可复制 PDF 测试 |

**门禁**：每个 adapter 有 mock 测试 + 错误分类测试（`missing_api_key`, `cooldown`, `network_error`, `sensitive_content`, `empty_result`）。

### 1.5 Application Service 层

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 1.5.1 | `app/schemas.py`：Pydantic 请求/响应模型（`JobParams`, `Job`, `JobEvent`, `UsageRecord`） | `schemas.py` | 序列化/验证测试 |
| 1.5.2 | `app/service.py`：`OcrService` 命令总线（`create_job`, `get_job`, `cancel_job`, `get_job_events`） | `service.py` | 全命令测试 |
| 1.5.3 | `app/orchestrator.py`：Job 状态机（accepted → running → stages → succeeded/failed, pause/resume/cancel 转换） | `orchestrator.py` | 状态转换合法测试 + 非法转换拒绝 |
| 1.5.4 | `worker.py`：后台 Worker（单线程事件循环、阶段逐级执行、cancelling 检测） | `worker.py` | 完整 job 生命周期测试 |

**门禁**：非法状态转换抛出明确错误；cancelling 在 3 秒内被 worker 检测。

### 1.6 CLI 入口

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 1.6.1 | `__main__.py` + argparse 入口（`--input`, `--output`, `--workers`, `--force`） | `__main__.py` | CLI 全参数测试 |
| 1.6.2 | CLI 输出：job 创建确认、实时进度（统一页面单位）、结束汇总 | 控制台输出 | 演示可用 |
| 1.6.3 | 退出信号处理（Ctrl+C → 设置 cancelling → 优雅停止） | 信号 handler | Ctrl+C 测试 |
| 1.6.4 | 输出目录结构（`texts/`, `markdown/`, `reports/`, `usage/`, `logs/`） | 目录创建 | 输出验证 |

**门禁**：`python -m batch_ocr --input tests/fixtures/pdfs --output /tmp/out` 完成全流程。

### 1.7 Phase 1 验收

检查清单：
- [ ] AC-1.1：混合输入 → job accepted
- [ ] AC-1.2：Worker 完整处理 → completed
- [ ] AC-1.3：可复制 PDF → 直接抽文本层
- [ ] AC-1.4：GLM 失败 → RapidOCR 降级 + event
- [ ] AC-1.5：artifact hash 存储，pages 表无文本
- [ ] AC-1.6：CLI 完整流程成功
- [ ] AC-1.7：取消 job → 优雅停止
- [ ] AC-1.8：取消后 artifact 保留

---

## 2. Phase 2: Web Workbench

> 目标：Web 工作台替代 Tkinter GUI，验收 AC-2.1 ~ AC-2.5

### 2.1 Web Server

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 2.1.1 | FastAPI 服务 + 静态文件挂载 | `web/server.py` | `uvicorn` 启动 |
| 2.1.2 | REST API 路由：`POST /api/jobs`, `GET /api/jobs/{id}`, `DELETE /api/jobs/{id}`, `GET /api/jobs/{id}/events` | `web/routes.py` | curl 测试 |
| 2.1.3 | SSE 事件推送：job 状态变更实时通知前端 | `web/routes.py` | EventSource 测试 |
| 2.1.4 | `start_web.bat` 启动脚本 | `start_web.bat` | 双击启动 |

### 2.2 Frontend 骨架

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 2.2.1 | Vite + React + TypeScript + shadcn/ui 初始化 | `frontend/` | `npm run dev` |
| 2.2.2 | `api/adapter.ts`：DemoAdapter + HttpAdapter 双模式 | `adapter.ts` | 两种模式可切换 |
| 2.2.3 | 四状态 UI 组件基础（`UIState<T>` loading/empty/error/content） | `components/ui/` | 每种状态展示 |
| 2.2.4 | 顶部导航：工作台 / 任务 / 文档 / 设置 / 用量 | `components/layout/` | 路由可用 |

### 2.3 工作台页面

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 2.3.1 | 首页：快速导入（文件选择/拖拽）+ 最近任务列表 + 服务状态 | `pages/Workbench.tsx` | 交互可用 |
| 2.3.2 | Job 详情页：阶段状态机可视化 + 事件时间线 + 进度条 | `pages/JobDetail.tsx` | 状态转换渲染 |
| 2.3.3 | 取消/重试按钮（cancel 走 API，非 kill 子进程） | JobDetail | 按钮验证 |

### 2.4 文档编辑器

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 2.4.1 | 三栏布局：左侧页面缩略图 / 中间文本画布 / 右侧属性面板 | `pages/DocumentEditor.tsx` | 布局渲染 |
| 2.4.2 | 版本切换：显示当前在看 raw / working / published | 编辑器 badge | 版本标签 |

**门禁**：Demo 模式覆盖全部 4 种 UI 状态；空列表、加载中、错误状态都有设计。

---

## 3. Phase 3: Revision & AI

> 目标：修订版本管理和 AI 校订，验收 AC-3.1 ~ AC-3.5

### 3.1 修订引擎

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 3.1.1 | 后端 revision 版本链管理（create working, publish, rollback） | `domain/revision.py` 实现 | 版本链测试 |
| 3.1.2 | patch_data diff 生成/应用 | `domain/revision.py` | diff/apply 测试 |
| 3.1.3 | UI 文本编辑（working revision 可编辑，raw/published 只读） | 编辑器 | 编辑/还原测试 |
| 3.1.4 | 发布按钮 → 生成新 published artifact | 编辑器 publish | artifact 创建验证 |

### 3.2 AI 校订

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 3.2.1 | `adapters/ai_proofread.py`：批量校订 adapter | `ai_proofread.py` | mock API 测试 |
| 3.2.2 | suggestions 模型：AI 建议不改原文，用户审查后采纳 | 校订结果 | 原文不变验证 |
| 3.2.3 | 术语表整合：载入 glossary YAML → 注入校订 prompt | `domain/glossary.py` | 术语表生效测试 |
| 3.2.4 | 翻译记忆缓存：MD5 去重 | 集成测试 | 缓存命中验证 |

### 3.3 Demo 模式

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 3.3.1 | DemoAdapter 真实感 fixture（合成 OCR 数据、编辑、发布流程） | `adapter.ts` fixture | 全流程演示 |
| 3.3.2 | 服务状态指示（就绪 / Demo / 不可用） | 状态栏 | 三种状态切换 |

### 3.4 设置页面

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 3.4.1 | API Key 配置表单（环境变量设置，不入前端本地存储） | `pages/Settings.tsx` | 保存/读取测试 |
| 3.4.2 | 连接测试：reachable / authenticated / compatible / usable 四态 | 设置页 | mock 测试 |
| 3.4.3 | 模型槽位配置（slot → card 映射） | 设置页 | 配置生效测试 |

---

## 4. Phase 4: Polish

> 目标：输出、记账、数据导入，验收 AC-4.1 ~ AC-4.5

### 4.1 输出模块

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 4.1.1 | TXT 输出：基于 published 或 raw | `store/output.py` | 文件验证 |
| 4.1.2 | Markdown 输出：GLM 原始 MD 优先，有 published 替换 | `store/output.py` | 内容验证 |
| 4.1.3 | PDF 嵌入 OCR 文本层 | `store/output.py` | PDF 可搜索验证 |

### 4.2 资源记账

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 4.2.1 | provider_calls 采集（adapter 自动上报） | adapter 集成 | 数据正确性 |
| 4.2.2 | 📊 用量 tab：调用次数、耗时、token、错误分布、兜底明细 | 前端页面 | 可视化验证 |
| 4.2.3 | CLI 末尾汇总打印 | CLI | 输出验证 |

### 4.3 工具脚本

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 4.3.1 | `scripts/import_legacy.py`：旧数据库只读导入（dry-run 预览 + 实际执行） | import 脚本 | 干跑测试 |
| 4.3.2 | `scripts/verify.py`：验收检查脚本（逐项 AC 验证） | verify 脚本 | all green |

### 4.4 文档补全

| # | 任务 | 产出 | 验证方式 |
|---|------|------|---------|
| 4.4.1 | 更新 `CONTEXT.md`：新架构精确到函数行号 | CONTEXT.md | 行号可跳转 |
| 4.4.2 | 更新 spec：database-guidelines, error-handling 等全填满 | spec/*.md | 完整无 To fill |
| 4.4.3 | README：安装、配置、CLI/Web 用法 | README.md | 首次用户可操作 |

---

## 5. 风险与回滚

### 5.1 回滚策略

| 场景 | 动作 |
|------|------|
| Phase 1 验收失败 | 修复 bug → 重新验收，不跳阶段 |
| Phase 2 前端与后端不兼容 | API 版本化（`/api/v1/`），前后端独立迭代 |
| Phase 3 AI 校订质量不达标 | 默认关闭 AI，仅显示 raw 文本加手动编辑 |
| 数据库 schema 变更 | migration 脚本向前兼容，不支持降级（只进不退） |

### 5.2 已知决策点

| 问题 | 触发条件 | 决策方式 |
|------|---------|---------|
| asyncio vs threading | Worker 实现时 | 先 threading（简化，老系统已验证），后续可改 asyncio |
| FastAPI vs http.server | Web Server 实现时 | FastAPI（自动文档、类型校验、SSE 支持好） |
| React Query vs Redux | 前端状态管理 | React Query（服务端状态为主，本地状态少） |
| shadcn/ui vs Ant Design | 组件库选择 | shadcn/ui（轻量、可定制、与现代 React 习惯一致） |
