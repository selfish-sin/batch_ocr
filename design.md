# batch_ocr 重构 — 综合设计文档

> **【历史规划档案 · 未实施】** 本文件描述 2026-07 的新架构设计
> （`domain/store/app` 分层、Web Workbench、修订版本模型、不可变 artifacts），
> **从未落地**。现行架构与数据流见 `CONTEXT.md`，AI 助手勿据此推断当前结构。
> 其中 §8 UI 交互契约、§10 错误处理体系仅作设计意图留档。
>
> 版本：v1.0-draft | 2026-07-16
>
> **说明**：本文档从旧系统 v4.x 单体（Tkinter+CLI）和首次重构 v0.1 provider contract skeleton 中提取有效思路，结合 AI 编程最佳实践，形成新架构设计。旧系统的具体实现、假交互和过时假设不再保留。

---

## 1. 设计目标与原则

### 1.1 核心目标

1. **可维护性第一**：每个模块只做一件事，通过接口契约通信，不共享可变状态
2. **所有交互真实**：每个用户可见操作对应已验证的命令、可持久化的状态转换和可观察的结果
3. **AI 编程友好**：设计让 AI 代码生成工具能准确理解上下文、安全修改代码
4. **独立可用**：不依赖 Codex X Platform，始终保持独立 CLI/Web 双入口
5. **增量交付**：按可独立验证的 capability 分期实现，每期可独立归档和回滚

### 1.2 设计原则

| 原则 | 说明 | 违背示例（旧系统） |
|------|------|-------------------|
| **单一职责** | 一个模块只对一个变动维度负责 | `main.py` 同时做 CLI 解析、引擎初始化、工作流编排、输出、资源记账 |
| **接口契约** | 模块间通过抽象接口通信 | `_run_ai()` 强耦合 DeepSeekProcessor 的 batch/逐页模式 |
| **不可变事实** | OCR 原文一旦生成不可变；修订产生新版本，不覆盖原稿 | `update_page_ai()` 直接覆盖 `proofread_text` |
| **显式状态机** | 工作流状态转换有明确的 legal transitions | `run_workflow()` 用 stages 列表隐式编排 |
| **错误可见** | 所有失败携带 error_type、可重试性、下一步动作 | GLM 失败静默转 RapidOCR，用户不知情 |
| **配置单点** | 每个配置项只有一个来源，且被真实读取 | `config.yaml` 的 `deskew/auto_rotate/enhance_dpi` 从未被读 |

---

## 2. 两个项目的教训提炼

### 2.1 旧系统（v4.x）—— 要保留的好思路

| 好思路 | 位置 | 保留方式 |
|--------|------|---------|
| GLM-OCR + RapidOCR 双引擎 + 兜底 | `ocr_router.py` | 保留为 Provider Adapter 模式，兜底生成显式 fallback event |
| PDF 文本层预检 | `main.py:190` / `pdf_utils.py:57` | 保留为 `document.inspect@1` capability |
| SQLite WAL + `threading.Lock()` | `database.py:19-29` | 保留，但改为版本化 job/stage 表而非 ad hoc JSON |
| 翻译记忆缓存（MD5 去重） | `ai_processor.py _hash()` / `database.py:378` | 保留，明确归 Project 所有 |
| 批量 40 页/批 AI 调用 | `ai_processor.py:138` proofread_batch | 保留，升为 Application Service 批量策略 |
| 资源记账 | `database.py:92-125` | 保留，增加更多维度和错误分类 |
| 模型卡片 + 槽位映射 | `model_cards.json` | 保留设计概念，secrets 移到独立 secret store |
| 跳过信号机制 | `main.py:29` `.skip_signal` | 重做为 Job 级别 pause/cancel 状态 |

### 2.2 旧系统 —— 必须避免的坑

| 坑 | 表现 | 根因 | 新系统解法 |
|-----|------|------|-----------|
| 历史"重新处理"假 | 只恢复参数不重跑 | GUI↔CLI subprocess 通信 | 共享 Application Service，所有操作真实 |
| 进度单位矛盾 | 按文件+按页混用 | `tqdm` 按文件更新 | 统一使用页面数为进度单位 |
| 连接测试虚假成功 | HTTP 400/404 也算成功 | 状态码分类错误 | 区分 reachable/authenticated/compatible/usable |
| 硬中断无优雅取消 | kill 子进程，靠 SQLite 恢复 | 无取消状态机 | durable job state + worker reconciliation |
| 校订 prompt 矛盾 | 禁止改字+要求改重复短语 | 需求不精确 | 校订为非破坏性 suggestions 需确认 |
| 配置不生效 | 一半配置项从未被读 | 先写配置后改代码 | 配置项只有被代码读后才存在 |
| version 漂移 | GUI/CLI/README 各说各 | 人工维护 | 从 `pyproject.toml` 统一读取 |
| credentials 在 JSON | `model_cards.json` 含 api_key | 无 secret 管理 | secrets 走环境变量/独立 secret store |

### 2.3 首次重构（provider skeleton）—— 要保留的设计

| 设计 | 位置 | 保留方式 |
|------|------|---------|
| 模块按 capability 拆分 | `src/batch_ocr_provider/` 各文件 | 保留为新系统模块结构模板 |
| DemoAdapter + HttpAdapter 双模式 | `frontend/src/api/adapter.ts` | 保留，开发/离线用 Demo，生产用 HTTP |
| 修订状态机 raw/working/published | `frontend/src/app.tsx` | 保留，增加正确性验证 |
| UI 四状态 loading/empty/error/content | Workbench UI 设计 | 保留，新系统所有组件必须覆盖 |
| 合成文档 fixture | `frontend/src/api/adapter.ts:46-66` | 保留用于测试和离线演示 |

### 2.4 首次重构 —— 必须修正的问题

| 问题 | 表现 | 修复方向 |
|------|------|---------|
| 过度设计 provider contract | 大量 Codex X 适配无实际 OCR 代码 | 降低抽象层级，先做独立可用核心功能 |
| 前端 DemoAdapter 数据太假 | synthetic 文字重复 | 使用真实 OCR 小样本或更真实 fixture |
| 无后端 worker | 只定义接口骨架 | Task Worker + 简单队列 |
| 无数据库 | all in-memory | SQLite 持久化 |
| 零外部依赖 | 无 OCR 能力 | 合理管理依赖 |

---

## 3. 目标架构总览

### 3.1 架构分层

```text
┌──────────────────────┐   ┌──────────────────────┐
│  Web 工作台           │   │  CLI (可选)            │
│  React + Vite        │   │  Python argparse       │
│  shadcn/ui           │   │                       │
└──────┬───────────────┘   └─────────┬─────────────┘
       │                             │
       ▼                             ▼
┌──────────────────────────────────────────────────┐
│  Application Service API                          │
│  ┌─ Command Bus (验证 + 路由) ─────────────────┐  │
│  │ create_job / cancel_job / get_job / ...      │  │
│  └──────────────────────────────────────────────┘  │
└──────────────────────┬───────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────┐
│  Job Orchestrator (Durable State Machine)          │
│  accepted → running → [paused] → succeeded/failed │
│  每阶段: inspect → ocr → [proofread] → publish    │
│  每个转换 → append-only JobEvent                  │
└──────┬──────────────┬──────────────┬─────────────┘
       │              │              │
       ▼              ▼              ▼
┌────────────┐ ┌────────────┐ ┌──────────────────┐
│ Domain     │ │ Provider   │ │ Artifact Store    │
│ inspect    │ │ Adapters   │ │ 不可变制品 hash   │
│ OCR 域     │ │ GLM/Rapid  │ │ provenence 元数据 │
│ revision   │ │ AI 模型    │ │                  │
└────────────┘ └────────────┘ └──────────────────┘
                       │
                       ▼
              ┌──────────────────────┐
              │ SQLite + Fs Store    │
              │ jobs/stages/events   │
              │ artifacts/settings   │
              └──────────────────────┘
```

### 3.2 双入口模式

```text
独立 Web 工作台                    CLI 模式
  start_web.bat                      python -m batch_ocr \
  → HTTP 服务                         → --input ./pdfs \
  → 打开浏览器                        → --output ./out
       │                                    │
       ▼                                    ▼
  ┌────────────────────────────────────────────┐
  │  Application Service (共享)                  │
  │  - 参数验证                                 │
  │  - Job 创建/查询/取消                       │
  │  - 事件流                                   │
  │  - 资源记账                                 │
  └────────────────────────────────────────────┘
```

---

## 4. 核心数据流

### 4.1 完整处理管线

```text
用户提交作业 → create_job(input, params)
  │
  ├─ 校验参数 → 400 错误
  ├─ 扫描文件 → scanner.py
  ├─ 创建 job 记录 (status=accepted)
  ├─ 生成 job-accepted event
  └─ 入队 worker
       │
       ▼
  Worker Loop (每 job 独立编排)
  │
  ├─ stage=inspect
  │   ├─ analyze_pdf_text_layer() → 区分可复制/扫描
  │   ├─ 生成文档页面记录 + events
  │   └─ stage done event
  │
  ├─ stage=ocr
  │   ├─ 逐页/批量:
  │   │   ├─ 可复制 → PDF 文字层抽取
  │   │   └─ 扫描 → GLM-OCR 优先 → RapidOCR 兜底
  │   ├─ 每页生成:
  │   │   ├─ raw_ocr artifact (hash, 不可变)
  │   │   └─ page_ocr_completed event
  │   └─ stage done event
  │
  ├─ stage=proofread (可选, 默认关闭)
  │   ├─ AI 生成 correction suggestions
  │   └─ suggestion artifact (不改 raw)
  │
  └─ stage=output
      ├─ raw OCR Markdown
      ├─ [可选] corrected Markdown (需 publish 后)
      └─ artifacts + events
```

### 4.2 关键差异（新 vs 旧）

| 维度 | 旧系统 | 新系统 |
|------|--------|--------|
| 原文存储 | `pages.ocr_text` 列（可覆盖） | 独立 artifact，hash 寻址，永不更改 |
| 修订 | 直接覆盖 `proofread_text` 列 | working revision patch，发布后生成新 artifact |
| 进度 | 文件级 tqdm + 页级 status 不统一 | 统一按页面百分比，由 job_orchestrator 计算 |
| 取消 | `.skip_signal` 全局文件 + kill | durable job status = cancelling，worker 检测 |
| 错误 | 失败页静默跳过 | 每错误生成 event，UI 实时可见 |
| 校订 | 默认开启 + 自动覆盖原文 | 默认关闭，只生成 suggestions 不改原文 |

---

## 5. 模块边界与职责

### 5.1 模块清单

| 模块 | 路径 | 职责 | 外部依赖 |
|------|------|------|---------|
| Application Service | `app/service.py` | 命令总线、参数验证、job 创建 | `jobs`, `orchestrator` |
| Job Orchestrator | `app/orchestrator.py` | 任务状态机、阶段编排、pause/resume | `domain/*`, `adapters/*` |
| Scanner | `domain/scanner.py` | 文件扫描、扩展名/大小过滤 | — |
| PDF Utils | `domain/pdf_utils.py` | 文本层分析、PDF 转图、页数获取 | PyMuPDF |
| OCR Domain | `domain/ocr.py` | OCR 结果模型、页面分段、置信度模型 | — |
| Revision Domain | `domain/revision.py` | 修订模型、patch 生成、版本链 | — |
| Glossary | `domain/glossary.py` | 术语表加载/查询/YAML 持久化 | — |
| GLM OCR Adapter | `adapters/glm_ocr.py` | GLM-OCR API 调用、冷却管理 | httpx |
| RapidOCR Adapter | `adapters/rapid_ocr.py` | 本地 RIP OCR | rapidocr-onnxruntime |
| AI Adapter | `adapters/ai_proofread.py` | DeepSeek/Qwen 文本处理器 | openai |
| Artifact Store | `store/artifact.py` | 不可变制品存储、hash 校验 | — |
| Database | `store/database.py` | SQLite 持久化、迁移 | sqlite3 |
| Worker | `worker.py` | 后台任务执行、事件推送 | 各 domain |
| Web Server | `web/server.py` | 静态文件 + API 路由 | FastAPI 或 http.server |

### 5.2 禁止的跨层依赖

```
❌ UI 直接读数据库
❌ UI 直接调用 Provider Adapter
❌ Adapter 直接触发 Job 状态转换
❌ Worker 直接操作 UI 状态
❌ 两个模块共享同一个可变数据结构
```

### 5.3 接口契约示例

```python
# app/service.py
class OcrService:
    async def create_job(self, input_path: str, params: JobParams) -> Job: ...
    async def get_job(self, job_id: str) -> Job: ...
    async def cancel_job(self, job_id: str) -> None: ...
    async def get_job_events(self, job_id: str) -> List[JobEvent]: ...

# store/artifact.py
class ArtifactStore:
    def store(self, content: bytes, provenance: Provenance) -> ArtifactRef: ...
    def retrieve(self, ref: ArtifactRef) -> bytes: ...

# adapters/base.py
class OcrAdapter(ABC):
    @abstractmethod
    async def ocr_image(self, image: np.ndarray) -> OcrResult: ...
    @abstractmethod
    def is_available(self) -> bool: ...
```

---

## 6. 数据库与持久化模型

### 6.1 核心表（独立 job 级，不再用旧版 files 表做全局状态）

```sql
-- jobs: 任务级记录
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'accepted',
    input_path TEXT NOT NULL,
    params TEXT NOT NULL,           -- JSON
    progress INTEGER DEFAULT 0,     -- 0-100
    total_pages INTEGER DEFAULT 0,
    done_pages INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    error_msg TEXT
);

-- job_stages: 阶段级状态（取代旧版 JSON 列）
CREATE TABLE job_stages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    stage TEXT NOT NULL,            -- inspect/ocr/proofread/output
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER DEFAULT 0,
    started_at TEXT, finished_at TEXT,
    error_msg TEXT, extra TEXT,     -- JSON
    UNIQUE(job_id, stage)
);

-- files: 输入文件记录
CREATE TABLE files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    path TEXT NOT NULL, filename TEXT NOT NULL,
    total_pages INTEGER DEFAULT 0,
    UNIQUE(job_id, path)
);

-- pages: 页面记录 + artifact hash 引用（不再存文本）
CREATE TABLE pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id),
    page_num INTEGER NOT NULL,
    raw_artifact_hash TEXT,         -- 原始 OCR artifact
    corrected_artifact_hash TEXT,   -- 已发布修订
    ocr_engine TEXT, ocr_confidence REAL,
    status TEXT DEFAULT 'pending',
    error_msg TEXT,
    UNIQUE(file_id, page_num)
);

-- artifacts: 不可变制品（新增，取代旧版 pages 中存文本）
CREATE TABLE artifacts (
    hash TEXT PRIMARY KEY,          -- SHA-256
    kind TEXT NOT NULL,             -- raw_ocr/corrected/suggestion/markdown
    media_type TEXT NOT NULL,       -- application/json, text/markdown
    size INTEGER NOT NULL,
    provenance TEXT NOT NULL,        -- JSON: job_id, stage, engine, model
    content BLOB NOT NULL
);

-- revisions: 修订版本链（新增）
CREATE TABLE revisions (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    parent_revision_id TEXT REFERENCES revisions(id),
    type TEXT NOT NULL,             -- raw/working/published
    patch_data TEXT,                -- JSON diff
    page_blocks_changed INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

-- job_events: append-only 事件流（新增，取代 JSON 日志）
CREATE TABLE job_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    type TEXT NOT NULL,             -- job_accepted/stage_started/page_ocr_completed/...
    payload TEXT,                    -- JSON
    created_at TEXT NOT NULL
);
CREATE INDEX idx_events_job ON job_events(job_id, seq);

-- provider_calls: API 调用记账（旧版 usage_calls）
CREATE TABLE provider_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL, stage TEXT,
    provider TEXT NOT NULL, model TEXT,
    elapsed_ms INTEGER NOT NULL,
    prompt_tokens INTEGER, completion_tokens INTEGER,
    status TEXT NOT NULL, error_type TEXT,
    extra TEXT, created_at TEXT NOT NULL
);

-- project_settings: 项目设置（数据库化，取代 config.yaml）
CREATE TABLE project_settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
```

### 6.2 迁移策略

- 旧数据库只读导入，不就地修改
- 首次交付只迁移术语表（glossary YAML）
- 历史数据保留在旧软件中，新系统不自动导入
- 迁移工具必须 `dry-run` 可预览、idempotent、报告完整

---

## 7. 修订版本模型

### 7.1 三阶修订体系

```text
raw (只读, artifact hash)
  │
  │ 用户 UI 编辑 → working revision
  ▼
working (可变, 可撤销/重做, revisions 表 patch_data)
  │
  │ 用户显式发布 (publish)
  ▼
published (只读, 新 artifact, pages.corrected_artifact_hash)

raw / published_history ← rollback 切换, 不删除历史
```

### 7.2 各层级约束

| 层级 | 创建者 | 能否覆盖 | 存储 | 用途 |
|------|--------|---------|------|------|
| raw | Worker (OCR 完成) | 永不 | artifact + pages.raw_artifact_hash | 不可辩驳原文 |
| working | 用户编辑 + 自动保存 | 可, 有撤销栈 | revisions (type=working, patch_data) | 正在进行的修订 |
| published | 用户显式发布 | 不可覆盖 | artifact + pages.corrected_artifact_hash | 可供输出 |
| model suggestion | AI 建议(可选) | 不改原文 | suggestion object | 用户审查后采纳 |

### 7.3 核心禁止规则

1. **不允许自动替换 raw OCR** — AI 修整不得无提示覆盖原文
2. **不允许静默 fallback** — 校订不可用时报错，不能用翻译模型替换
3. **不允许跨页移动内容** — 跨页连续文本只可在 document reconstruction 中处理
4. **不允许"质量评分"替代人工验证** — 评分只做参考，不可自动生效
5. **不允许无版本链的覆盖写** — 每步修改必须产生新 revision

---

## 8. UI 交互契约

### 8.1 核心原则（来自旧系统 13+ 个假交互教训）

| 原则 | 说明 | 违反后果 |
|------|------|---------|
| 每个按钮有真实结果 | 要么执行可验证操作，要么说明不可用原因 | "重新处理"变"恢复参数" |
| 状态永远可观察 | 进度用统一单位（页），不混页/文件 | 进度条误导 |
| 错误必须可见 | 失败生成 event 显示 error_type + 可重试性 | 失败页静默跳过 |
| 版本永远可区分 | UI 显示当前在看 raw/working/published | 用户不知自己修订是否生效 |
| 配置一定生效 | 每项配置被代码读取 | 改 50 项 30 项无效果 |
| 测试连接必须真实 | 区分 reachable/authenticated/compatible/usable | 404 当"连接成功" |

### 8.2 信息架构

```text
顶部导航: [工作台] [任务] [文档] [设置] [📊 用量]

工作台首页
  ├─ 快速导入 (文件选择/拖拽)
  ├─ 最近任务 (job_id, 状态, 进度)
  ├─ 服务状态 (就绪 / Demo / 不可用)
  └─ 下一步提示

任务详情页
  ├─ 阶段状态机 (inspect → ocr → output)
  ├─ 事件时间线 (append-only 流)
  └─ 操作 (取消/重试)

文档编辑器 (三栏)
  ├─ 左侧: 页面缩略图列表
  ├─ 中间: 文本画布 (block 编辑, revision badge)
  └─ 右侧: 属性面板 + 版本切换 + diff 对比
```

### 8.3 UI 状态覆盖

```typescript
type UIState<T> =
  | { status: 'loading'; message?: string }
  | { status: 'empty'; hint: string; action?: { label: string; handler: () => void } }
  | { status: 'error'; error: ErrorInfo; retryable: boolean; onRetry?: () => void }
  | { status: 'content'; data: T };
```

---

## 9. Provider 适配器模型

### 9.1 统一接口

```python
class OcrAdapter(ABC):
    @abstractmethod
    async def ocr_image(self, image: np.ndarray) -> OcrResult:
        """识别单张图片。"""
        ...
    @abstractmethod
    def is_available(self) -> bool: ...
    @property
    @abstractmethod
    def adapter_id(self) -> str: ...
    @abstractmethod
    def take_usage(self) -> List[UsageRecord]: ...

class AiTextAdapter(ABC):
    @abstractmethod
    async def proofread_batch(self, pages: List[PageText]) -> BatchResult: ...
    @abstractmethod
    async def translate_batch(self, pages: List[PageText]) -> BatchResult: ...
    @abstractmethod
    def is_available(self) -> bool: ...
```

### 9.2 内置适配器优先级

| 适配器 | 优先级 | 场景 | 需 Key |
|--------|-------|------|--------|
| PDF 文本层 | 0 | 可复制 PDF | 否 |
| GLM-OCR | 1 | 通用扫描文档 | 是 |
| RapidOCR | 2 (兜底) | GLM 不可用时、敏感内容 | 否 |

### 9.3 扩展新引擎

```python
# 实现子类 + 注册
class MyOCR(OcrAdapter):
    async def ocr_image(self, image): ...
from adapters.registry import register_adapter
register_adapter("my-ocr", MyOCR, requires_key=True)
```

---

## 10. 错误处理体系

### 10.1 错误类型

| 类型 | 含义 | 可重试 | 兜底 | 用户可见 |
|------|------|-------|------|---------|
| missing_api_key | API Key 未配置 | 否 | 下个引擎 | 配置页高亮 |
| cooldown | 429 冷却中 | 是 | 下个引擎 | 状态栏 |
| network_error | 网络失败 | 是 | 下个引擎 | 是 |
| timeout | 超时 | 是 | 下个引擎 | 是 |
| server_error | 5xx | 是 | 下个引擎 | 是 |
| sensitive_content | 敏感拦截 | 否 | 本地引擎 | 标记该页 |
| empty_result | OCR 空文本 | 是 | 下个引擎 | 是 |

### 10.2 错误传播

```python
@dataclass
class ErrorInfo:
    error_type: str                 # 上表类型
    message: str                    # 人类可读描述
    retryable: bool                 # 可重试?
    retry_after: Optional[float]    # 建议等待秒
    fallback_possible: bool         # 有兜底?
    fallback_engine: Optional[str]  # 兜底引擎

    def to_event_payload(self) -> dict:
        return {
            "error_type": self.error_type,
            "message": self.message,
            "retryable": self.retryable,
        }
```

### 10.3 兜底链

```text
GLM-OCR
  ├─ success → 返回 OCR 结果
  ├─ cooldown → event(cooldown) → RapidOCR 兜底
  ├─ sensitive_content → event(sensitive) → RapidOCR 兜底 + page 标记
  └─ network_error → event(network) 重试 3 次 → RapidOCR 兜底

结果: 每页 OCR 必有一个 artifact (哪怕 RapidOCR 空文本也有 artifact)
```

---

## 11. 资源记账系统

### 11.1 数据采集点

| 采集点 | 模块 | 记录字段 |
|--------|------|---------|
| GLM OCR 调用 | GLM Adapter | provider, model, elapsed_ms, prompt_tokens, completion_tokens, status, error_type |
| RapidOCR 调用 | Rapid Adapter | provider, elapsed_ms, status, extra.no_token_info=true |
| AI 校订/翻译 | AI Adapter | provider, model, elapsed_ms, tokens, batch_pages, status |
| 缓存命中 | AI Adapter | provider, status=ok, extra.cache_hit=true (耗时记 0) |

### 11.2 汇总方式

- 每 job 完成 → `provider_calls` 按 provider 聚合 → 生成 usage report
- CLI 末尾打印简明汇总，Web UI 提供 📊 用量 tab 可视化和筛选
- 报告可查看：调用次数、耗时、token 消耗、错误分布、兜底明细

---

## 12. AI 编程协作指南

### 12.1 前置原则

```
每次改动代码前必须执行:
1. 读 CONTEXT.md (项目权威说明，精确到函数行号)
2. 读相关 .trellis/spec/ (编码规范与已知坑点)
3. 用 codegraph 查目标符号定义、调用链、影响面
4. 确认无重复实现后再动手
```

### 12.2 代码组织规范

```
常量/配置 → 单点定义，不散落各处
错误类型 → 统一的 ErrorInfo 模型
配置字段 → 只有被代码读取后才算"存在"
异步/线程 → 统一使用 asyncio (或明确选择 threading 并标注)
类型注解 → 所有公共函数必须有类型签名
```

### 12.3 任务优先级

| 任务类型 | 流程 |
|---------|------|
| 新功能/大改动 | Trellis 三阶段 (Plan → Execute → Finish) |
| Bug 修复 | 短路径: 分析根因 → 修复 → verify → archive |
| 小改动/重构 | 直接改 + trellis-check + trellis-update-spec |

### 12.4 Git 纪律

```
- main 为主干
- 复杂任务 git worktree 隔离 feat 分支
- 按逻辑单元分批提交: <type>(<scope>): <desc>
  type: feat/fix/refactor/docs/test/chore
- 每个任务完成后必须提交
- 提交前 git diff --stat 确认改动范围
```

---

## 13. 遗留设计决策（deferred）

| 决策 | 说明 | 后续决定时间点 |
|------|------|--------------|
| Codex X Platform 集成 | 独立 provider adapter，当前不做 | 核心功能就绪后 |
| 自动翻译能力 | 旧翻译能力移出到独立 provider | 校订 suggestion 就绪后 |
| 通用导出 (PDF/DOCX/HTML) | 由 format_converter 负责 | OCR artifact 稳定后 |
| 桌面壳 | Web 工作台足够时不做 | 用户有需求时 |
| 翻译记忆所有权 | 归 advanced translation 还是本项目 | 翻译 feature 规划时 |
| 暗色模式 | CSS variables 预留，当前不做 | UI 基本完成时 |

---

## 附录 A：文件结构建议

```
batch_ocr/
├── app/                    # 应用服务层
│   ├── __init__.py
│   ├── service.py          # OcrService (命令总线)
│   ├── orchestrator.py     # Job 状态机
│   └── schemas.py          # Pydantic models
├── domain/                 # 领域层
│   ├── __init__.py
│   ├── ocr.py              # OCR 结果模型
│   ├── revision.py         # 修订模型
│   ├── scanner.py          # 文件扫描
│   ├── pdf_utils.py        # PDF 工具
│   ├── glossary.py         # 术语表
│   └── quality.py          # 质量评估
├── adapters/               # 外部系统适配器
│   ├── __init__.py
│   ├── base.py             # OcrAdapter / AiTextAdapter 基类
│   ├── registry.py         # 适配器注册表
│   ├── glm_ocr.py          # GLM-OCR
│   ├── rapid_ocr.py        # RapidOCR
│   ├── ai_proofread.py     # DeepSeek/Qwen 文本处理
│   └── rate_limiter.py     # QPM 限流器
├── store/                  # 持久化层
│   ├── __init__.py
│   ├── database.py         # SQLite
│   ├── artifact.py         # 不可变制品仓库
│   └── migrations.py       # 数据库迁移
├── web/                    # Web 服务
│   ├── __init__.py
│   ├── server.py           # FastAPI / http.server
│   ├── routes.py           # API 路由
│   └── static/             # 前端构建产物
├── frontend/               # React 前端
│   ├── src/
│   │   ├── api/adapter.ts  # ProviderAdapter
│   │   ├── components/     # UI 组件
│   │   │   ├── ui/         # shadcn/ui
│   │   │   ├── workbench/  # 工作台组件
│   │   │   └── layout/     # 布局组件
│   │   ├── pages/          # 页面
│   │   └── app.tsx         # 主应用
│   ├── package.json
│   └── vite.config.ts
├── scripts/                # 工具脚本
│   ├── import_legacy.py    # 旧数据导入
│   └── verify.py           # 验收脚本
├── tests/                  # 测试
│   ├── test_app/
│   ├── test_domain/
│   ├── test_adapters/
│   └── conftest.py
├── glossary/               # 术语表 YAML
├── pyproject.toml
├── config.yaml             # 仅运行时参数
├── CONTEXT.md              # 项目权威说明
├── design.md               # 本文档
├── prd.md                  # 需求文档
└── implement.md            # 实施计划
```
