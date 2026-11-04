# batch_ocr 重构 — 产品需求文档 (PRD)

> **【历史规划档案 · 未实施】** 本文件写于 2026-07-16，描述的是 Web Workbench
> （React + Vite、FastAPI、`domain/store/app` 分层、三栏修订编辑器、Demo 模式）方案，
> **从未落地**。现行实现是 Windows Tkinter GUI + CLI + `core/` 平铺模块，
> 权威说明见 `CONTEXT.md`。保留仅为决策留档，AI 助手勿据此实现或推断当前结构。
>
> 版本：v1.0-draft | 2026-07-16
>
> 基于 `design.md` 综合设计文档，本 PRD 定义新系统的功能需求、验收标准和交付路线图。

---

## 1. 产品定位

batch_ocr 是一个**批量 PDF/图片 OCR 处理 + AI 校订**工具，面向对处理质量有要求的个人用户（学者、法律从业者、翻译人员）。

### 核心价值主张

1. **批量高效**：拖入一批 PDF/图片，自动识别、降级、校订、输出
2. **质量可信**：原文不可变，修订可追溯，每步错误可见
3. **部署简单**：Python 依赖 + Web 浏览器，无需云服务

### 目标用户

| 用户画像 | 场景 | 关键需求 |
|---------|------|---------|
| 学术研究者 | 扫描版论文集 OCR → 术语统一 | 高精度 OCR + 术语表一致性 |
| 律师/法务 | 合同扫描件识别 + 核对 | 原文不可变 + 可追溯修订 |
| 翻译人员 | 外文 PDF 识别 → 术语统一 | 双引擎降级 + 翻译记忆 |
| 个人文档数字化 | 照片/截图文字提取 | 拖拽即用，最少配置 |

### 非目标用户

- 高并发生产环境（不提供水平扩展、集群）
- 实时流式 OCR（不处理视频帧流）
- 企业级用户管理（无多租户、RBAC）

---

## 2. 功能需求

### 2.1 核心 OCR 处理管线

| ID | 需求 | 优先级 | 说明 |
|----|------|--------|------|
| F-OCR-01 | 批量 PDF/图片导入 | P0 | 支持 PDF、PNG、JPG、TIFF、BMP；拖拽 + 文件选择 |
| F-OCR-02 | PDF 文本层预检 | P0 | 自动区分可复制 PDF 和扫描件；可复制件直接抽文字层 |
| F-OCR-03 | 双引擎 OCR 路由 | P0 | GLM-OCR 优先 → RapidOCR 本地降级；降级链生成显式 event |
| F-OCR-04 | 逐页进度报告 | P0 | 统一按页面数计算进度，event 流逐页报告 |
| F-OCR-05 | 不可变原文存储 | P0 | OCR 原文以 artifact hash 存储，永不覆盖 |
| F-OCR-06 | 批量并发处理 | P1 | 多文件并发（可配最大 workers） |
| F-OCR-07 | 冷却管理 | P1 | GLM-OCR 429 降级 + 自动冷却恢复 |
| F-OCR-08 | 敏感内容降级 | P1 | GLM 敏感拦截 → RapidOCR 本地处理 + 页面标记 |
| F-OCR-09 | 图像预处理增强 | P2 | 低质量图片自动增强（DPI 升、去偏斜） |

### 2.2 Job 管理

| ID | 需求 | 优先级 | 说明 |
|----|------|--------|------|
| F-JOB-01 | 创建 Job | P0 | 扫描文件 → 创建 job (status=accepted) → 入队 Worker |
| F-JOB-02 | 查看 Job 状态 | P0 | 显示完整状态机、当前阶段、进度、阶段错误 |
| F-JOB-03 | 取消 Job | P0 | 设置 durable cancelling 状态，worker 检测后优雅停止 |
| F-JOB-04 | Job 事件时间线 | P0 | append-only 事件流，按时间顺序回放完整处理过程 |
| F-JOB-05 | 错误页面可见 | P1 | UI 展示每页错误类型、降级引擎、可重试性 |
| F-JOB-06 | 重试失败 Job | P1 | 重新入队失败 job（保留已有 artifact） |

### 2.3 修订体系

| ID | 需求 | 优先级 | 说明 |
|----|------|--------|------|
| F-REV-01 | 三阶修订模型 | P0 | raw → working → published；raw 只读，working 可编辑，published 只读 |
| F-REV-02 | 页面文本编辑 | P1 | 在 working revision 上编辑文本，支持撤销/重做 |
| F-REV-03 | 版本比较 | P2 | diff 对比 raw ↔ working 或 raw ↔ published |
| F-REV-04 | 发布修订 | P1 | working → published 生成新 artifact |
| F-REV-05 | 回滚发布 | P2 | published → 回退到之前 published 版本 |

### 2.4 AI 校订

| ID | 需求 | 优先级 | 说明 |
|----|------|--------|------|
| F-AI-01 | 批量 AI 校订 | P1 | DeepSeek/Qwen 40 页/批校订，默认关闭 |
| F-AI-02 | 校订仅为 suggestions | P0 | AI 生成 suggestions，不改原文；用户审查后采纳 |
| F-AI-03 | 术语表应用 | P1 | 校订前注入术语表；校订后按术语表替换 |
| F-AI-04 | 翻译记忆缓存 | P2 | MD5 去重缓存翻译/校订结果（旧系统已验证模式） |
| F-AI-05 | 评分仅做参考 | P1 | quality_score 不自动生效，仅 UI 展示参考 |

### 2.5 输出

| ID | 需求 | 优先级 | 说明 |
|----|------|--------|------|
| F-OUT-01 | Markdown 导出 | P0 | 基于 published 文本生成 MD（无 AI 加工时基于 raw） |
| F-OUT-02 | TXT 导出 | P0 | 纯文本导出 |
| F-OUT-03 | 可搜索 PDF | P1 | OCR 文本层嵌入原 PDF |
| F-OUT-04 | 报告 HTML | P2 | 可视化处理报告（错误统计、兜底明细、耗时） |

### 2.6 设置与管理

| ID | 需求 | 优先级 | 说明 |
|----|------|--------|------|
| F-CFG-01 | API Key 管理 | P0 | 独立 secret store（环境变量优先），不入 model_cards.json |
| F-CFG-02 | 连接测试真实 | P0 | 区分：可连接 / 认证通过 / 引擎兼容 / 功能可用 |
| F-CFG-03 | 模型槽位映射 | P1 | slots 概念保留，适配器按档位注册 |
| F-CFG-04 | 资源记账可视化 | P1 | 📊 用量 tab：调用次数、耗时、token、错误分布、兜底明细 |
| F-CFG-05 | 配置项生效验证 | P0 | 每个配置项在代码中有对应读取点，不出现"写了不读" |

### 2.7 Demo 模式

| ID | 需求 | 优先级 | 说明 |
|----|------|--------|------|
| F-DEMO-01 | 离线可运行 | P0 | 无 API Key 时可启动 Demo 模式 |
| F-DEMO-02 | 合成数据预览 | P1 | DemoAdapter 提供真实感 fixture 数据展示所有 UI 状态 |
| F-DEMO-03 | Demo ↔ 生产切换 | P2 | UI 顶部状态栏一键切换模式 |

---

## 3. 非功能需求

| ID | 需求 | 指标 | 优先级 |
|----|------|------|--------|
| NF-01 | 启动时间 | < 3 秒（不含首次依赖安装） | P0 |
| NF-02 | 单 Job 内存上限 | < 500MB（500 页以内） | P1 |
| NF-03 | 断点续跑 | Worker 中断后重启恢复进度 | P0 |
| NF-04 | 首次用户上手 | 无需阅读文档即可完成首次 OCR | P1 |
| NF-05 | AI 编程友好 | 80% 以上公共函数有类型注解 + docstring | P1 |
| NF-06 | 可测试性 | 核心模块单元测试覆盖率 > 70% | P1 |
| NF-07 | 状态锁保护 | SQLite WAL + Lock，无并发写冲突 | P0 |
| NF-08 | 安全 | API Key 不落盘到项目目录 | P0 |

---

## 4. 验收标准（按交付阶段）

### 阶段 1 — Core Pipeline（MVP）

| AC ID | 验收标准 | 关联需求 |
|-------|---------|---------|
| AC-1.1 | 拖入混合 PDF/图片目录 → 创建 job → 自动扫描文件 → 显示 job 状态 accepted | F-JOB-01, F-OCR-01 |
| AC-1.2 | Worker 从 accepted 开始处理到 completed，阶段流 inspect → ocr → output | F-OCR-03 |
| AC-1.3 | 可复制 PDF 直接抽文本层，无 OCR 调用 | F-OCR-02 |
| AC-1.4 | 扫描 PDF 走 GLM-OCR 优先，GLM 失败走 RapidOCR 降级，降级有 event 记录 | F-OCR-03, F-OCR-08 |
| AC-1.5 | 每页 OCR 原文以 artifact 存储，hash 不可变，pages 表不存文本 | F-OCR-05 |
| AC-1.6 | CLI 入口 `python -m batch_ocr --input ./pdfs --output ./out` 完成全流程 | F-OCR-01~05 |
| AC-1.7 | 单个 Job 可取消（设置 cancelling → worker 检测后停止） | F-JOB-03 |
| AC-1.8 | 取消后已有 artifact 保留，可查看部分结果 | F-JOB-03 |

### 阶段 2 — Web Workbench

| AC ID | 验收标准 | 关联需求 |
|-------|---------|---------|
| AC-2.1 | `start_web.bat` 启动 HTTP 服务 → 浏览器打开工作台 | F-JOB-01 |
| AC-2.2 | 工作台首页：快速导入、最近 job 列表、服务状态 | F-JOB-02 |
| AC-2.3 | Job 详情页：阶段状态机（inspect→ocr→output）、事件时间线、进度条 | F-JOB-02, F-JOB-04 |
| AC-2.4 | 取消按钮真实可达（设置 cancelling 状态） | F-JOB-03 |
| AC-2.5 | 三栏编辑器：页面缩略图 / 文本画布 / 属性面板 | F-REV-01 |

### 阶段 3 — Revision & AI

| AC ID | 验收标准 | 关联需求 |
|-------|---------|---------|
| AC-3.1 | raw 页面不可编辑；working 页面可编辑 | F-REV-01 |
| AC-3.2 | 编辑后发布 → 新 artifact，published 只读 | F-REV-04 |
| AC-3.3 | AI 校订默认关闭；开启后生成 suggestions，不修改原文 | F-AI-01, F-AI-02 |
| AC-3.4 | 术语表注入校订 prompt | F-AI-03 |
| AC-3.5 | Demp 模式无 API Key 可运行，展示所有 UI 状态 | F-DEMO-01 |

### 阶段 4 — Polish

| AC ID | 验收标准 | 关联需求 |
|-------|---------|---------|
| AC-4.1 | Markdown / TXT 输出，基于 published 或 raw | F-OUT-01, F-OUT-02 |
| AC-4.2 | 资源记账 tab 显示调用统计和错误分布 | F-CFG-04 |
| AC-4.3 | 连接测试四种状态正确区分 | F-CFG-02 |
| AC-4.4 | 旧系统数据导入工具 dry-run 可预览 | NF-03 |
| AC-4.5 | 配置项全部有代码读取验证 | F-CFG-05 |

---

## 5. Out of Scope (明确不做)

| 项目 | 原因 | 后续可能 |
|------|------|---------|
| 自动翻译能力 | 校订 suggestion 就绪后独立 provider | Phase 5+ |
| Codex X Platform 集成 | 核心功能独立优先 | 核心就绪后 |
| DOCX/PDF 输出 | format_converter 独立模块 | Phase 4+ |
| 桌面壳 (Tauri/Electron) | Web 工作台足够 | 用户有需求时 |
| 暗色模式 | CSS variables 预留但暂不实现 | UI 就绪后 |
| 多语言 UI | 目标用户单一 | 不计划 |
| 自动质量评分生效 | 评分参考不替代人工 | 永不 |
| 响应式移动端 | 桌面工具 | 不计划 |

---

## 6. 交付路线图

```
Phase 1: Core Pipeline (预计 2-3 周)
├── 项目骨架搭建（pyproject.toml、文件结构）
├── 数据库 schema + 迁移
├── Domain 层：scanner / pdf_utils / ocr 模型
├── Store 层：database + artifact
├── Adapter 层：GLM-OCR / RapidOCR / 注册表
├── App 层：service / orchestrator / worker
├── CLI 入口：python -m batch_ocr
└── 验收：AC-1.1 ~ AC-1.8

Phase 2: Web Workbench (预计 2-3 周)
├── Web Server (FastAPI routes + static)
├── Frontend 骨架 (React + Vite + shadcn/ui)
├── 工作台首页 + Job 详情页
├── 事件时间线实时更新
├── 取消/重试能力
└── 验收：AC-2.1 ~ AC-2.5

Phase 3: Revision & AI (预计 2 周)
├── 修订版本模型 + UI 编辑能力
├── 三栏编辑器
├── AI 校订 adapter + suggestions
├── 术语表整合
├── Demo 模式 + 合成数据
└── 验收：AC-3.1 ~ AC-3.5

Phase 4: Polish (预计 1-2 周)
├── 输出模块（MD/TXT）
├── 资源记账可视化
├── 连接测试四态
├── 旧数据导入工具
├── 配置项验证
└── 验收：AC-4.1 ~ AC-4.5
```

---

## 7. 风险与缓解

| 风险 | 影响 | 概率 | 缓解措施 |
|------|------|------|---------|
| GLM-OCR API 变更 | OCR 核心不可用 | 中 | 通用 adapter 接口 + RapidOCR 兜底 |
| RapidOCR 多线程安全 | 并发崩溃 | 低 | 每 worker 独立 engine 实例 |
| 大 PDF OOM | 进程崩溃 | 中 | 生成器逐页 + 大页切分 |
| AI 编程生成不一致 | 质量下降 | 中 | CONTEXT.md + spec 前置读 + codegraph 检查 |
| Web 工作台兼容性 | 部分浏览器不可用 | 低 | 限定现代 Chrome/Firefox |
