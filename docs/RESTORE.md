# 换机 / 重装恢复清单

> 目标：新机器上从零到「体检 0 失败、首个批次出成品」。
> 本文件只写**不在 git 里的东西**——代码本身 clone 就有。

## 0. 先做备份（现在还在这台机器上）

下面这些不进 git，硬盘挂了就没了。建议整体复制到移动硬盘或网盘：

| 路径 | 内容 | 体积量级 | 丢了会怎样 |
|---|---|---|---|
| `vendor/` | llama.cpp CUDA 运行时 + Xiaomi-OCR-0 权重（Q8_0 + mmproj） | ~1.5GB | 本地兜底引擎不可用，只剩 paddle/rapid |
| `tools/epubcheck/` | epubcheck 5.3.0（jar + lib） | ~30MB | **EPUB 校验静默跳过**（仍判 pass，等于没验） |
| `output/assets/fonts/` | 霞鹜文楷（封面字体） | ~10MB | 封面退系统字体，可能生成失败 |
| `.env` | 所有 API Key | 几 KB | 云端与结构层全部不可用 |
| `output/` | 成品库、`batch_ocr.db`、`structure_cache/`、`.output-ownership/` | 数 GB | 成品与识别结果全丢，重跑要再花额度 |

最小集合：`vendor/` + `tools/epubcheck/` + `.env` + `output/assets/fonts/`。
`output/` 里的 `batch_ocr.db` 是识别结果的唯一来源（重输出靠它），务必一起备。

## 1. 环境前置

| 项 | 要求 | 检查命令 |
|---|---|---|
| 系统 | Windows 10/11 | — |
| Python | 3.13（PATH 上有 `python`，另建 `venv/`） | `python -V` |
| Java | JRE/JDK 8+（epubcheck 用，`java` 在 PATH） | `java -version` |
| NVIDIA 驱动 | 可选；有独显时本地引擎走 CUDA | `nvidia-smi` |
| Git | 任意近期版本 | `git --version` |

没装系统 CUDA Toolkit 是**正常的**：CUDA 运行时随 `vendor/llamacpp/` 一起分发。

## 2. 恢复步骤

```powershell
# ① 代码
git clone <仓库> d:\projects\batch_ocr
cd d:\projects\batch_ocr

# ② 两套解释器（GUI 从 venv 启动，OCR/出书也走它）
python -m venv venv
venv\Scripts\python -m pip install -r requirements.txt

# ③ 复制不在 git 的资产（按第 0 节的备份）
#    vendor\  tools\epubcheck\  output\assets\fonts\  .env

# ④ 体检：只读、不联网
python scripts\health_report.py

# ⑤ 验 Key（可选，只打鉴权端点，不消耗解析额度）
python scripts\health_report.py --probe

# ⑥ 本地引擎端到端冒烟（走真实装配路径跑一页）
python scripts\smoke_xiaomi_engine.py

# ⑦ 全量验收（F821 / venv 依赖 / 行尾 / pytest）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1
```

## 3. 判定标准

- 第 ④ 步：**失败 0 项**。警告可以留（三条「已知无作用配置」是设计取舍，不是故障）。
- 第 ⑤ 步：MinerU 与三层结构 LLM 全部「鉴权通过」。
- 第 ⑥ 步：打印 `PASS` 且 primary=xiaomi。
- 第 ⑦ 步：`VERIFY OK`。
- 然后导入一本小书跑全流程，成品目录出现 md/epub/txt 三件套。

## 4. 没有备份时怎么补

| 缺什么 | 怎么补 |
|---|---|
| `vendor/llamacpp/` | 下载 llama.cpp 的 **cu12.4** Windows release，解压到该目录（需要 `llama-server.exe` 与 `ggml-cuda.dll`） |
| `vendor/models/xiaomi-ocr-0/` | 按 `docs/xiaomi_ocr0_feasibility.md` §0.5 转换 + 量化（原始 HF 权重 → GGUF Q8_0 + mmproj） |
| `tools/epubcheck/` | 从 epubcheck 官方 release 下 5.3.0 zip，解压到 `tools/epubcheck/epubcheck-5.3.0/`（本项目 `下载.sh` 只是同一动作的脚本） |
| 字体 | 把任意 CJK 字体放到 `output/assets/fonts/`，或用 `BATCH_OCR_COVER_FONT` 指路径 |
| `.env` | 照 `.env.example` 填；键名一个都不能少（`MINERU_API_KEY` / `STRUCT_LLM_API_KEY` / `STRUCT_LLM_KEY_TOKENRHYTHM`） |

## 5. 体检项 → 故障对照

| 体检项 | 失败/警告含义 | 动作 |
|---|---|---|
| 项目 venv（GUI 启动环境） | 缺 markdown/fastapi/uvicorn/yaml/fitz | `venv\Scripts\python -m pip install -r requirements.txt`（坑点 20） |
| 结构恢复可用层 | 全层不可用 → 全书降级出书 | 至少补齐一层的 base_url + model + Key |
| 已知无作用配置 | 设计取舍，不是故障 | 不用管；想减少困惑可删（先看 config.yaml 注释） |
| Xiaomi-OCR-0 资产 | 本地兜底链首环不可用 | 恢复 `vendor/` |
| epubcheck | 缺 jar → EPUB 校验静默跳过 | 恢复 `tools/epubcheck/`，确认 java 在 PATH |
| NVIDIA GPU | 无独显或驱动未装 | 本地引擎退 CPU（很慢）；判断是否真用上 GPU 只看显存增量或进程模块表，**日志不可信** |
| 状态库「陈旧 processing」 | 上次进程被强杀 | 下次启动批次自动收口（坑点 33/55），无需手工改库 |

## 6. 明确不要做的

- 不要为了「让体检全绿」去删 `output/quality_audit/` 或改库——体检只读，绿色不是目标，能出书才是。
- 不要在新机器上用旧 `output/` 直接跑「重输出」而不核对源文件路径：`files.path` 存的是旧绝对路径，源不在盘时只能走缓存重输出，识别类问题修不了。
- 不要把 `.env` 提交进 git，也不要贴进任何报告。
