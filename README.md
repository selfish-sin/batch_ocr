# 批量 OCR 处理系统

> 版本 v4.6 | 默认 MinerU 云（文档级主引擎），本地链兜底

## 1. 简介

批量 OCR 处理系统是一个 Python 工具，用于把扫描件 PDF、可复制 PDF、图片批量转换为结构化文本，并可选地进行 AI 校订与翻译，最终输出 Markdown 文件。

- **多级 OCR 路由**：默认 **MinerU 云（文档级，整本 PDF 上传解析、按页回填 Markdown）**；失败页回落本地逐页链 Xiaomi-OCR-0 → PaddleOCR → RapidOCR。GLM-OCR 已于 2026-10-08 因额度耗尽退役。
- **AI 校订 / 翻译**：DeepSeek-chat 做文字校订，Qwen-MT-plus 做外文中译；支持术语表注入与翻译记忆缓存。
- **断点续跑**：SQLite（WAL 模式）记录每个文件、每个环节、每个页面的状态，崩溃后可恢复。
- **GUI + CLI**：Tkinter 图形界面（拖拽导入、实时进度、用量统计），也可纯命令行运行。

## 2. 功能特性

| 能力 | 说明 |
|------|------|
| 多格式输入 | PDF（扫描件/可复制）、JPG/JPEG/PNG/TIFF/TIF/BMP/WEBP |
| 多引擎 OCR | 主引擎 MinerU 云（文档级，整本上传）；失败页逐页回落 Xiaomi-OCR-0 → PaddleOCR → RapidOCR |
| 文本层抽取 | 可复制 PDF 直接抽文本层跳过 OCR（可用 `--force-ocr` 强制硬识别） |
| AI 校订 | 修正 OCR 错字、标点、断行；支持跨页断句修复、NGram 防重复 |
| 外文中译 | 学术出版级翻译，术语表强制统一，脚注/编号保留 |
| 翻译记忆 | 段落 MD5 缓存，重复内容零 API 调用 |
| 输出格式 | Markdown |
| 资源记账 | 每次运行统计各引擎 token、耗时、调用次数、失败/兜底明细 |
| 断点续跑 | 文件级 + 页面级状态跟踪，崩溃不丢进度 |
| 图形界面 | 拖拽导入、标准/自定义模式、术语表编辑、历史重输出、用量看板 |

## 3. 技术栈

| 层级 | 技术 | 用途 |
|------|------|------|
| GUI | Tkinter + tkinterdnd2 | 桌面界面，拖拽导入，实时进度 |
| OCR 默认主引擎 | **MinerU 云（mineru.net v4，文档级）** | 整 PDF 上传按页回填 MD；≤200MB 且 ≤200 页/块，超 200MB 自动按体积二分重切 |
| OCR 本地兜底 | Xiaomi-OCR-0 / PaddleOCR / RapidOCR | 逐页链，GUI 模型卡可换主引擎 |
| MinerU 额度 | 免费 5000 份文件/天 | **按文件份数计**（一次提交=1 份，与页数无关）；打满即冷却到次日零点 |
| 输出 | Markdown | 默认且唯一正式格式 |
| AI 校订/翻译 | DeepSeek-chat / Qwen-MT-plus | 批量校对、翻译，术语表注入 |
| PDF 渲染 | PyMuPDF（fitz） | PDF 转图片、文本层分析 |
| 图像处理 | PIL/Pillow + numpy | 预处理（CLAHE、去噪、自适应二值化） |
| 状态持久化 | SQLite（WAL 模式） | 断点续跑、环节状态、翻译记忆、资源记账 |
| 并发 | ThreadPoolExecutor | OCR/AI 多线程并行 |
| 配置 | YAML + .env | 引擎参数与 API 密钥分离 |

## 4. 系统架构

```
┌─────────────────────────────────────────────────────────────────────┐
│                           GUI (Tkinter)                             │
│  文件拖入 → 环节勾选 → 启动子进程 → queue消费stdout → 实时进度      │
└──────────────────────────────┬──────────────────────────────────────┘
                               │ subprocess.Popen
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                         main.py (CLI入口)                            │
│  run_workflow()  ─── 文件级并行编排                                  │
│       │                                                             │
│       ├── run_recognize()  ── [环节①] 文本识别                       │
│       ├── run_translate()   ── [环节②] 翻译（自定义模式）            │
│       ├── run_proofread()   ── [环节③] 文字校订（可前置翻译）        │
│       └── run_output()      ── [环节④] 文档生成                      │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
         ┌─────────────────────┼─────────────────────┐
         ▼                     ▼                     ▼
┌─────────────────┐  ┌──────────────────┐  ┌──────────────────┐
│  core/pdf_utils │  │  core/ocr_router │  │ core/ai_processor │
│ pdf_to_images() │─▶│ 所选主引擎       │  │ DeepSeek / Qwen   │
│ 100~300 DPI     │  │   ↓ 失败 ↓      │  │ 校对/翻译/润色   │
│ 分块渲染(>50MP) │  │ RapidOCR(兜底)   │  │ 翻译记忆缓存     │
└─────────────────┘  └──────────────────┘  └──────────────────┘
                               │
                     ┌─────────┴─────────┐
                     ▼                   ▼
          ┌─────────────────┐  ┌──────────────────┐
          │ core/database   │  │ core/output_*    │
          │ SQLite WAL模式  │  │ Markdown 输出   │
          │ 断点续跑/记账   │  │ Markdown 输出   │
          └─────────────────┘  └──────────────────┘
```

### 四大处理环节

1. **文本识别（OCR）**：PDF 先分析文本层（可复制件直接抽文本层跳过 OCR）；其余页整本交 MinerU 云解析。MinerU 失败/漏页的再逐页回落 Xiaomi-OCR-0 → PaddleOCR → RapidOCR。文档级引擎上传 PDF 原件、不经过本机渲染，故渲染 DPI 对它无效（只影响本地兜底链）。
2. **翻译（Translate，可选）**：仅自定义模式把 `translate` 放入 stages；或标准流程用 `--auto-translate` 在 proofread 阶段前置翻译。Qwen-MT-plus 批量翻译，术语表强制统一。
3. **文字校订（Proofread）**：DeepSeek-chat 批量（默认 40 页/批）校对，修正 OCR 错误、跨页断句、NGram 防重复；外文文件先翻译再校订。
4. **文档生成（Output）**：生成 Markdown 文件。

## 5. 安装与依赖

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 准备 API Key（见第 6 节）

# 3. 运行
python main.py --input ./pdfs --output ./out
# 或图形界面
python gui.py
# 或一键启动（Windows）
start.bat
```

> 依赖：rapidocr-onnxruntime、PyMuPDF、Pillow、numpy、PyYAML、openai、requests、tkinterdnd2、tqdm 等（详见 `requirements.txt`）。

## 6. 配置

### 6.1 API Key（环境变量 / .env）

在 `.env` 文件（项目根目录）或系统环境变量中设置：

```bash
MINERU_API_KEY=xxxxx                # MinerU 云（主引擎，无 Key 则自动跳过）
DEEPSEEK_API_KEY=sk-xxxxx           # DeepSeek（校订，必需）
QWEN_MT_API_KEY=sk-xxxxx            # Qwen-MT 翻译（可选，缺→翻译不可用）
```

也可在 GUI「模型配置」页填写，保存时会同步写入 `.env`。

### 6.2 config.yaml（系统参数）

v4.2 起以下项均被代码真正读取：

```yaml
ocr:
  engines:
    rapid:
      enabled: true                  # 低档兜底（快 + Markdown）
      confidence_threshold: 0.0
    mineru:
      enabled: true                  # 云端文档级（mineru.net，需 MINERU_API_KEY）
      daily_file_cap: 5000           # 免费额度（份文件/天）；批次规模超剩余额度会预警并降级本地链
      transient_cooldown_seconds: 30 # 限流/5xx/网络故障后的冷却；期间后续书直接走本地链
      fallback: true                 # ★仅当主引擎≠mineru 时才起作用；MinerU 自己当主引擎时该项无实际作用
    # 逐页 fallback 链顺序（卡片 id；文档级引擎 mineru-ocr 只能当主引擎，不进此链）
    fallback_order: ["xiaomi-ocr", "paddleocr", "rapid-ocr"]
  # 熔断器：主引擎连续失败 failure_threshold 次后直接走 fallback；
  # 冷却 cooldown_seconds 起步，反复熔断自动翻倍（30→60→120…）封顶 max_cooldown_seconds
  circuit_breaker:
    failure_threshold: 5
    cooldown_seconds: 30
    max_cooldown_seconds: 300
  # 主引擎冷却/熔断时，整本切 MinerU 前先轮询等待恢复的上限（秒）；恢复即提前继续
  document_fallback_wait_seconds: 120
  preprocess:
    denoise: true

batch:
  max_workers: 1                     # 默认并发文件数（CLI --workers 优先）
  file_filter:
    extensions: [".pdf", ".jpg", ".jpeg", ".png", ".tiff", ".tif", ".bmp", ".webp"]
    min_size: 0                      # KB
    max_size: 1024000                # KB（约 1GB）

error_handling:
  page_max_retries: 2                # 单页 OCR 失败重试次数
  report_failed_pages: true          # 记录失败/兜底页信息

log:
  level: "INFO"                      # DEBUG / INFO / WARNING / ERROR
```

> 注意：`deskew` / `auto_rotate` / `enhance_dpi` 等旧项因未实现已删除；DPI 由引擎类型自动决定。

### 6.3 model_cards.json（模型卡片与槽位）

OCR 槽位 `slots.ocr` 指向 `visual_cards` 中的卡片。内置 MinerU 卡主要字段：

```json
{
  "id": "mineru",
  "base_url": "http://127.0.0.1:8000",
  "model_id": "hybrid-engine",
  "extra": {
    "root_dir": "D:\\Games\\MinerU",
    "auto_start": true,
    "effort": "medium",
    "parse_method": "ocr",
    "startup_timeout": 300,
    "request_timeout": 600
  }
}
```

首次 OCR 请求会检查 `/health`；不可达且 `auto_start=true` 时，从 `root_dir` 加载 `gpu_env.bat` 并启动 `.venv\Scripts\mineru-api.exe`。GUI 的“测试”只检查真实健康状态，不会自动启动服务。若 `hybrid-engine` 明确因缺少 `CUDA_PATH` 返回任务失败，adapter 会在 MinerU 内部改用 `pipeline` 重试，并让本次运行的后续页面直接复用 pipeline；日志与用量记录会显示 requested/effective backend。

> v4.6：PaddleOCR-VL 已从正式链路退役（太慢）。旧卡片/槽位会自动迁移到 `rapid-ocr`。

## 7. 使用方式

### 7.1 图形界面（GUI）

```bash
python gui.py
# 或双击 start.bat（GUI 模式）；推荐直接双击 start.vbs —— 全程无黑窗口
```

界面包含：主处理页（标准/自定义模式、拖拽区、环节勾选、实时日志）、历史记录（含「从缓存重新输出」）、模型配置和 📊 用量。开始处理时，GUI 会把模型配置页当前选中的 OCR 卡片显式写入命令；无需先额外点击“保存配置”才能让本次选择生效。

**系统托盘与桌面通知**：关闭主窗口会收进系统托盘（处理在后台继续），真正退出用托盘图标右键菜单「退出」；退出时自动强杀全部后台子进程。桌面通知只发「必须人工处理」的事件（批次完成 / 单本需复核 / 识别未完整 / API Key 缺失、鉴权失败、额度不足 / 批次异常），自动兜底处理的不打扰。行为由 `config.yaml` 的 `gui:` 段控制。

**单实例**：软件运行期间再次双击桌面图标（或任何启动方式）不会另开新进程，而是唤起已运行实例的主窗口（包括从托盘收回）——重复点击永远只有一个实例。

### 7.2 命令行（CLI）

```bash
# 标准流程：识别→输出 Markdown
python main.py --input ./pdfs --output ./out

# 输出 MD（唯一支持的输出格式）
python main.py --input ./pdfs --output ./out --formats md

# 强制硬识别（跳过PDF可复制文本层）
python main.py --input ./pdfs --output ./out --force-ocr

# 默认本地快引擎（也可显式指定）
python main.py --input ./pdfs --output ./out --ocr-card rapid-ocr

# 本次运行明确选择 MinerU 云（卡片 id 是 mineru-ocr，不是 mineru）；省略时读取 model_cards.json 的 slots.ocr
python main.py --input ./pdfs --output ./out --ocr-card mineru-ocr

# 并发 + 忽略缓存
python main.py --input ./pdfs --output ./out \
    --stages recognize,output --formats md --workers 2 --force
```

### 7.3 CLI 参数说明

| 参数 | 说明 |
|------|------|
| `--input/-i` | 输入文件夹或文件（必需） |
| `--output/-o` | 输出目录（默认 `./output`） |
| `--workers/-w` | 并发文件数（默认读 config.yaml `batch.max_workers`，建议≤2） |
| `--stages` | recognize / output（默认 `recognize,output`） |
| `--formats` | 仅支持 `md`（默认 `md`） |
| `--ocr-card` | 本次运行使用的 OCR 卡片 ID；省略时读取 `model_cards.json` 的 `slots.ocr`，无效 ID 会拒绝启动 |
| `--force-ocr` | 强制硬识别，跳过可复制文本层 |
| `--force` | 忽略缓存重新处理 |

## 8. 输出格式与目录结构

```
output/
├── batch_ocr.db                      # SQLite 状态库（不可删，否则丢缓存）
├── markdown/{filename}.md            # 唯一输出文件
├── usage/{run_id}.md                  # 资源消耗报告
└── logs/batch_ocr.log                # 运行日志
```

Markdown 文本优先级：`translated_text`（外文中译）> `proofread_text`（中文校订）> `ocr_md_text`（MinerU 原始 Markdown）> `ocr_text`（纯文本兜底）。

## 9. 术语表

`glossary/default.yaml` 为 YAML 术语表，GUI「术语表」tab 可编辑；校订/翻译时自动注入提示词并做后处理替换。

## 10. 性能优化要点

1. **文档级优先**：MinerU 整本解析成功就不必逐页渲染与识别，省一整轮本地开销。
2. **渲染 DPI 只对本地链有意义**：MinerU 上传 PDF 原件，不经过本机页面渲染。
3. **本地兜底链内部串行**：Xiaomi/Paddle 各自有请求锁，页级并发调高不会让它们变快；瓶颈在引擎本身。
4. **逐页生成器**：`pdf_to_images()` 一次只在内存保留 1 页；超大页分块渲染。
5. **断点续跑**：文件级 + 页面级状态跟踪；SQLite WAL 崩溃不丢数据。
6. **资源记账**：每次运行统计各引擎 token/耗时/调用次数。

## 11. 常见问题 / 故障排查

| 问题 | 可能原因 / 解决 |
|------|----------------|
| 跑完没有 `.md` 文件 | 检查 Markdown 输出环节是否启用，并查看运行日志 |
| 外文 PDF 没翻译 | 标准流程需加 `--auto-translate`；自定义模式把 `translate` 放进 `--stages` |
| 选了 Qwen-MT 却没翻译 | 卡片 `api_key` 为空且无 `.env` 兜底 → 翻译不可用，检查 `QWEN_MT_API_KEY` |
| 主界面滚轮滚不动 | 已修复（Canvas+Scrollbar + 全局绑定）；若仍异常检查日志区 |
| MinerU 整批突然变慢 | 大概率是额度打满或瞬时故障冷却中：查日志 `额度已用尽` / `暂停云端解析`，此后失败页走本地链（慢很多） |
| 某本书 MinerU 一页都没成功 | 查日志是否 `file size exceeds limit (200MB)`；现已自动按体积二分重切，仍失败说明单页就超限 |
| 本地兜底只剩 RapidOCR | Xiaomi llama-server 未起（查 `output/logs/xiaomi_server.log`）或 Paddle 依赖缺失 |
| 残留 llama-server 占着显存/端口 | 父进程被强杀时它不会自动退出；在任务管理器结束 `llama-server` 即可 |
| RapidOCR 多线程崩溃 | 多线程应每 worker 独立 `create_engine()` |
| 还想用旧 PaddleOCR-VL | 已退役；槽位会自动迁到 RapidOCR。源码仍保留但不接入 |

## 12. 已知问题

| 问题 | 状态 |
|------|------|
| 排版 PDF 文本溢出静默截断 | 📝 待修复 |
| MinerU 瞬时故障冷却期间后续书不走云端 | ⚠️ 设计如此，避免每本都白跑一次上传往返 |
| 翻译记忆哈希旧版未归一化 | ✅ v4.5 已加 `_normalize_for_cache` |
| `config.yaml` 旧项（deskew/auto_rotate/enhance_dpi） | ✅ 已清理删除 |

## 13. 开发者参考

代码结构与函数级行号见 [`CONTEXT.md`](./CONTEXT.md)。
