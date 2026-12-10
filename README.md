# batch_ocr

把扫描件 / 可复制 PDF、图片批量转成 **Markdown / TXT** 的单机 Windows 工具。
个人自用，不对外分发；功能状态与已知坑点以 [`CONTEXT.md`](./CONTEXT.md) 为准。
EPUB 生成已于 2026-12-10 下线，改由外部 agent 基于 MD 制作精排版（MD 体例契约见
[`docs/md-generation-paradigm.md`](./docs/md-generation-paradigm.md)）。

## 现在的流程

```text
输入 → scanner → SQLite → 文本识别（MinerU 云主引擎，失败页回落本地链）
                        → 文档生成（六阶段管线）→ output/books/{markdown,txt}
```

只有两段：`recognize`（文本识别）+ `output`（文档生成）。
AI 校订、翻译、术语表是 2026-07 的规划，**没有实现**，别按旧文档找它们。

- 主引擎：MinerU 云（文档级，整本 PDF 上传解析、按页回填）。免费 5000 份文件/天，
  **按提交份数计费，与页数无关**；单文件 ≤200MB、≤200 页，超限客户端按页数/体积切块。
  额度打满自动冷却到次日零点，失败页回落本地逐页链。
  官方频控：**提交 50 份/分钟、取结果 1000 次/分钟**（两者各自共用一个频控；官方保留按系统负载动态调整限流的权利，超限即被拒绝；单用户 5000 份/天，其中 html ≤100 份/天）。
  完整口径与本项目用量对照见 CONTEXT.md 的「MinerU 使用策略」。
  事故复盘：docs/mineru_incident_2026-11-24.md（11-24 夜「全线 pending」停摆 8h40m 的完整时间线与证据）。
- 兜底链：`xiaomi-ocr` → `rapid-ocr`（本地，免 Key；PaddleOCR 已于 2026-12-01 下线）。
- 结构恢复：三层 LLM（`model_cards.json → struct_cards.layers`），只影响章节划分；
  不配也能出书，会标「需复核」。
- 交付硬线：字数守恒 ≥95%、结构有依据、识别完整。
  三条全绿才算 pass，否则标「需复核」但照常出书（失败页以引用块标注）。
  内容质量分（`content_quality.tier`）只进报告，不参与交付判定。

## 启动

```powershell
# GUI（推荐，无黑窗；关窗收进托盘后台继续，退出走托盘菜单）
双击 start.vbs

# CLI
python main.py --input ./pdfs --output ./output --formats md,txt
```

GUI 用 `venv\Scripts\pythonw.exe`；CLI / 测试用 PATH 上的 `python`
（本机是 `D:\path\python.exe`）。两套环境职责不同，见 `scripts/verify.ps1` 顶部说明。

## 配置

| 位置 | 放什么 |
|---|---|
| `.env`（不进 Git） | API Key。键名照 `.env.example` 填；**绝不写进被 Git 跟踪的文件** |
| `config.yaml` | 引擎开关、fallback 顺序、熔断、质量门、GUI 托盘/通知 |
| `model_cards.json` | `slots.ocr` 槽位、OCR 卡片、结构恢复层 |
| GUI「模型」页 | 上面两处的可视化编辑；开始处理时会把当前选中的卡片显式传给子进程 |

现行真正要用的 Key：`MINERU_API_KEY`（主引擎）、`SENSENOVA_API_KEY` /
`STRUCT_LLM_*`（结构层）。GLM / DeepSeek / Qwen-MT 是退役或规划项。

**MinerU 多 Key 轮换**（2026-11-25）：`.env` 里写 `MINERU_API_KEYS=key1,key2,key3`（逗号分隔，
`MINERU_API_KEY` 仍作兼容的第一把）。只在**鉴权失败 / 额度耗尽**（key 级故障）时自动换下一把；
云端整体停摆（任务 pending / 超时）**不换 key**——那不是 key 的问题，换了也白烧额度。
日志只打 key 指纹，不打完整 key。详见 CONTEXT.md 坑点 65。

`config.yaml` 里 `ocr.circuit_breaker.*`、`document_fallback_wait_seconds`、
`engines.mineru.fallback` 只在**逐页引擎作主引擎**时生效；当前主引擎是文档级
MinerU，它们不参与决策，切回 `xiaomi-ocr` 等逐页卡即启用。**有代码读取点，不是死配置，别删。**

## CLI 参数

| 参数 | 说明 |
|---|---|
| `--input/-i` | 文件或目录（必需；多路径用 `\|` 分隔，Windows 文件名允许分号故不用分号） |
| `--output/-o` | 产物根目录（默认 `./output`） |
| `--stages` | `recognize,output`（默认）；只想重新出书用 `output` |
| `--formats` | `md` / `txt` 任意组合（CLI 默认 `md`；GUI 默认两个都勾） |
| `--ocr-card` | 本次运行用的卡片 id（如 `mineru-ocr`、`xiaomi-ocr`） |
| `--force-ocr` | 强制硬识别，跳过可复制文本层 |
| `--force` | 忽略缓存 |
| `--workers`、`--repair-blank` | 并发文件数 / 空白页复判修复 |

## 输出目录

```text
output/
├── books/markdown/{name}.md      # 成品（同目录 images/ 是它引用的图，别单独移走）
├── books/txt/{name}.txt
├── assets/images/                # 共享图库（内容哈希命名）
├── batch_ocr.db                  # 状态库，不可删
├── logs/ usage/ structure_cache/ .output-ownership/
└── quality_audit/                # 体检报告 books_audit.txt / .json
```

## 验收与体检（改代码后）

```powershell
# 一条命令：F821（阻断）/ venv 依赖 / 混合行尾 / pytest 全量；-Quick 跳过 pytest
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick

# 存量成品离线体检：只读扫 md，输出「需复核 / 提示」清单，不重跑、不花额度
python scripts\audit_books.py --top 20

# GPU / CUDA 环境体检（装新模型或排查 GPU 未生效时先跑）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\cuda_report.ps1
```

体检的判据是「可疑」不是「错」：REVIEW 为清洗残留 / 识别未完成 / 空壳 /
图片死链 / 重复块 ≥5 处，WARN 为少量重复等常见合法排版。报告可 grep 定位书名，
再决定要不要重跑那一本。判据改动见 `tests/test_audit_books.py`。

## 排障

先查 `output/logs/batch_ocr.log` 与 GUI 日志区；结算页和任务行会带失败原因与建议。
带回归用例锁的坑点表（「日志里搜不到 CUDA 不代表没上 GPU」、半截 PDF、
云端一页吞掉后面若干页等）在 `CONTEXT.md` —— 改任何相关代码前先读它。

## 开发者参考

- `CONTEXT.md`：唯一权威说明（架构、数据流、关键文件行号、坑点表、硬交付线）
- `AGENT_WORKFLOW.md` / `AGENTS.md`：AI 助手工作流与提交纪律
- `.trellis/spec/backend/`：数据库、错误处理、日志、清理策略等约定
  （注意 `quality-guidelines.md` 的分层要求是未落地的规划，见该文件头声明）
- `prd.md` / `design.md` / `implement.md`：**2026-07 的历史规划，未实施**，勿据此改代码
