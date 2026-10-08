# Xiaomi-OCR-0 接入可行性评估（替代 GLM-OCR）

> 日期：2026-09-30 ｜ 性质：前期评估，未改任何生产代码
> 目标架构（用户口径）：**本地模型 + MinerU 免费额度**，不再续订 GLM-OCR

## 0. 结论先行

| 判断 | 结论 |
|---|---|
| 模型真实性 | **真实**。SeerRay-Lab 发布，arXiv:2609.36136（2026-09-28 提交），Apache-2.0，HF 已开源 |
| 精度 | **同规格最强**。OmniDocBench v1.6 = **96.83**，优于 GLM-OCR 95.22 / MinerU2.5-Pro 95.75 / PaddleOCR-VL-1.6 96.33 |
| 硬件可行性 | **可行**。0.8B bf16 ≈ 1.6 GB 权重；6 GB 卡实际可用 ~4.3 GB，够 |
| **走哪条路** | **必须走 llama.cpp GGUF**（Route B）。transformers 原生（Route A）**只用于验证，不可做生产**——同类 1B 模型实测仅 10 tok/s，换算到本模型约 **60~100 s/页**（见 §4） |
| 最大风险 | **GGUF 转换能否成功**（Qwen3.5 混合线性注意力 + Mamba + MTP），这是第一道 go/no-go |
| 卸载建议 | GLM-OCR **可以卸**；`hunyuan-ocr` **建议留作兜底**；PaddleOCR / RapidOCR **必须留**（安全网，成本 0） |
| 综合建议 | **值得做，但要分阶段验证后再动手改代码**；不要一次性"只留这个模型" |

## 0.5 Phase 0 实测结果（2026-09-30 已完成，全部通过）

**结论：GGUF 路线彻底打通，且现有二进制就能直接跑。最大风险已解除。**

| 检查项 | 结果 |
|---|---|
| 模型下载 | ✅ `model.safetensors` **1666 MB**（单文件模型，与仓库一致）落到 `D:\tmp\xiaomiocr0\weights\` |
| 转换脚本 | ✅ 从 llama.cpp **master**（commit `22bdcc4`，2026-09-30）克隆到 `D:\tmp\xiaomiocr0\llamacpp-src` |
| 架构支持 | ✅ `conversion/qwen3vl.py` 显式注册 **`Qwen3_5ForConditionalGeneration`**（`src/models/qwen35.cpp` 提供 C++ 实现） |
| 转换产物 | ✅ 主模型 f16 1485.5 MB → **Q8_0 795 MB (8.52 BPW)**；视觉塔 mmproj f16 197.7 MB；**全程仅 44 秒** |
| MTP 头 | ✅ 转换阶段 `blk.24.nextn.*` 正确写出；推理阶段被 llama.cpp 忽略（`unused tensor ... ignoring`），**不影响精度** |
| **现有二进制兼容性** | ✅ **b10712 直接加载成功**，无需换 llama.cpp 二进制（识别为 Qwen-VL 系列） |
| CUDA | ✅ 显存增量仅 **1.43 GB**（基线 1596 → 3030 MiB），比 hunyuan 的 2.1 GB 更省 |
| 服务启动 | ✅ 3 秒就绪 |

### 单页实测（真实扫描页 `D:\tmp\hyocr15\real_page.png`，梅洛-庞蒂）

| 指标 | Xiaomi-OCR-0 | HunyuanOCR-1.5（对照） |
|---|---|---|
| 冷启动单页 | **4.37 s** | 3.6~4.2 s |
| 热态单页 | **2.72 s**（prompt cache 命中 4089 token） | 3.6~4.2 s |
| 生成速度 | **144.9 tok/s**（热） | ~100 tok/s |
| prompt tokens | 4093 | 4152 |
| 输出 token | 394 | ~385 |
| 显存 | **1.43 GB** | 2.1 GB |

**输出质量对比（同一页，逐项）**：

| 项 | Xiaomi-OCR-0 | HunyuanOCR-1.5 |
|---|---|---|
| 正文准确率 | 完全一致（`problemgeschichtlich` 外文括注正确） | 完全一致 |
| 标点 | ✅ **全角**（，：。）直接可用 | ❌ 半角，需后处理 |
| 正文内圈码 | ✅ **原生 `①②③`** | ❌ `$ {}^{①} $` LaTeX 垃圾 |
| 脚注行 | ✅ **`① 勒韦：...` 干净** | ❌ `$ \textcircled{1} $勒韦:...` |
| 数字区间 | ✅ `第15—16页` 破折号正确 | ❌ `第15-16页` 半角 |
| 脚注①②③整块抓取 | ✅ | ✅ |
| 页面截断位置 | 一致 | 一致 |

> **对后处理的影响**：hunyuan 需要 `_normalize_circled` + `fix_ocr_punctuation` 那套 LaTeX 残渣修复；Xiaomi-OCR-0 **原生输出即接近 publish 级**，后处理可以更轻。

### 复用命令（Phase 0 产物路径）

```powershell
# 转换（已跑过，44 秒）
D:\tmp\hyocr15\.venv\Scripts\python.exe D:\tmp\xiaomiocr0\llamacpp-src\convert_hf_to_gguf.py D:\tmp\xiaomiocr0\weights --outfile D:\tmp\xiaomiocr0\xiaomiocr0-f16.gguf --outtype f16
D:\tmp\hyocr15\.venv\Scripts\python.exe D:\tmp\xiaomiocr0\llamacpp-src\convert_hf_to_gguf.py D:\tmp\xiaomiocr0\weights --outfile D:\tmp\xiaomiocr0\mmproj-xiaomiocr0-f16.gguf --mmproj
D:\tmp\hyocr15\llamacpp\rt\llama-quantize.exe D:\tmp\xiaomiocr0\xiaomiocr0-f16.gguf D:\tmp\xiaomiocr0\xiaomiocr0-Q8_0.gguf Q8_0

# 生产同构启动（照 hunyuan 适配器的参数形态）
D:\tmp\hyocr15\llamacpp\rt\llama-server.exe -m D:\tmp\xiaomiocr0\xiaomiocr0-Q8_0.gguf --mmproj D:\tmp\xiaomiocr0\mmproj-xiaomiocr0-f16.gguf -ngl 99 -c 8192 --host 127.0.0.1 --port 8200
```

### Phase 0 新发现的坑点

1. **`huggingface_hub` 直连 HF 会卡死**：Xet 传输后端在本机直连时 `.incomplete` 停在 0 字节不动（tqdm 停在 1/6）。解法有两条：`HF_HUB_DISABLE_XET=1`，或直接用 `curl.exe -L -C - --retry` 拉 `resolve/main/*`（实测 **11~15 MB/s**，1.66 GB 约 2 分钟）。**curl 更稳。**
2. **`--image-min-tokens 1024`**：llama-server 启动会警告 `Qwen-VL models require at minimum 1024 image tokens ... try adding --image-min-tokens 1024`。本次默认设置输出已完全正确，但若后续遇到漏字/错位，这是第一个要试的开关。
3. **PowerShell 脚本必须存成 UTF-8 with BOM**：`write_to_file` 默认写无 BOM，PS 5.1 会按 GBK 解析导致中文串语法崩。本次 `build_gguf.ps1` 踩过。
4. **`-no-cnv` 在 b10712 不存在**（新版本参数）；测试宁可起 `llama-server` 走 HTTP，与生产适配器完全同构，也避免 CLI 交互模式挂起。

### 连带的清理（已执行）

- 删除 `D:\tmp\hyocr15\llamacpp\cudart.zip`(373.3 MB) + `llama-bin.zip`(239 MB) —— 已解压的安装包
- 删除中断下载残留 `D:\tmp\xiaomiocr0\weights\.cache`(914.1 MB)
- 删除两个空日志 `gui_debug.log` / `gui_test.log`
- 合计回收约 **1.5 GB**；测试服务已停止，显存回到 1474 MiB

> Route A（transformers 原生）**已无必要**：GGUF 路线实测 2.7~4.4 s/页，transformers 预估 60~100 s/页，差距 20 倍以上。§3 的 Route A 仅留作精度交叉验证的备选。

## 1. 模型事实（已核实）

| 项 | 值 | 来源 |
|---|---|---|
| 名称 / 发布方 | Xiaomi-OCR-0 / SeerRay-Lab | HF 模型卡 |
| 参数 / 基座 | 0.8B，`Qwen/Qwen3.5-0.8B-Base` | 模型卡 |
| 架构 | `Qwen3_5ForConditionalGeneration`（`model_type: qwen3_5`） | config.json |
| 文本塔 | hidden 1024 / 24 层 / GQA 8:2 / head_dim 256 / **18 层线性注意力 + 6 层全注意力**（`full_attention_interval: 4`） | config.json |
| 视觉塔 | 12 层 ViT，hidden 768，patch 16，spatial_merge 2 | config.json |
| 特殊结构 | **含 Mamba/SSM 参数**（`mamba_ssm_dtype`）+ **MTP 头**（`mtp_num_hidden_layers: 1`） | config.json |
| 上下文 | 262144（256K） | config.json |
| 精度 / 许可 | bfloat16 / Apache-2.0 | config.json |
| 保存时 transformers | **5.8.1**（模型卡 README 里写的 5.17.0 与 config 不符，以 config 为准） | config.json |
| 输出格式 | 整页 → Markdown（表格 OTSL、公式 LaTeX）；另支持区域文本 / 表格 / 公式 / KIE(JSON) | 模型卡 |

### 1.1 精度对比（OmniDocBench v1.6，越高越好）

| 模型 | 参数量 | OmniDocBench v1.6 | Real5 | Wild |
|---|---|---|---|---|
| **Xiaomi-OCR-0** | **0.8B** | **96.83** | 95.24 | **87.94** |
| PaddleOCR-VL-1.6 | 0.9B | 96.33 | 93.19 | 87.36 |
| MinerU2.5-Pro | 1.2B | 95.75 | 88.94 | 87.33 |
| GLM-OCR（当前主引擎） | 0.9B | 95.22 | 90.32 | 85.08 |

> 注：TeleOCR 1.2B 的 Overall 96.87 略高，但 Wild 88.53 也高；两者实质同档。

## 2. 本地环境可行性（已实测）

| 检查项 | 结果 |
|---|---|
| `transformers` 是否支持该架构 | **是**。`D:\tmp\hyocr15\.venv`（tf **5.16.1**）与 `D:\path\python.exe`（tf **5.8.1**）**都已有** `Qwen3_5ForConditionalGeneration` / `Qwen3_5Config` / `Qwen3_5VisionModel` |
| CUDA torch 可用性 | `D:\tmp\hyocr15\.venv` → torch **2.13.0+cu130**，`cuda.is_available()=True` ✅ |
| llama.cpp 是否支持该架构 | **是**。现有构建 `b10712 (daef7b687)` 的二进制里存在 `QWEN35 MTP: missing LM head` 等字符串，说明 **QWEN35 架构（含 MTP）已在支持列表内** |
| 显存预算 | 0.8B bf16 权重 ~1.6 GB + 视觉塔 + KV ≈ 2.5~3 GB；卡总 6 GB，系统常驻 ~1.6 GB → **够，但余量不宽裕** |
| 现成 GGUF | **不存在**（HF/搜索均未发现第三方量化）→ **必须自行转换** |
| llama.cpp 转换脚本 | 当前 `D:\tmp\hyocr15\llamacpp\rt\` 里**没有** `convert_hf_to_gguf.py`，需从 llama.cpp 仓库另取 |

## 3. 两条路线

### Route B（推荐 · 生产）：自转 GGUF → llama.cpp 常驻服务

- 形态与本项目 `hunyuan-ocr` **完全一致**：`core/hunyuan_ocr_adapter.py` 几乎可以复制改名。
- 预期速度：hunyuan 1B Q8_0 实测 3.6~4.2 s/页；**0.8B 应更快**（同量化档大致 2.5~4 s/页量级）。
- 优点：不依赖任何 Python 环境（免维护）、显存占用可控、适配器形态已验证。
- **风险与成本**：
  1. 需要 llama.cpp 的新版二进制（当前 b10712 是否含转换支持未知）+ `convert_hf_to_gguf.py`。
  2. Qwen3.5 的**混合线性注意力/SSM 权重**能否被转换脚本正确落盘（MTP 头被忽略不影响推理）。
  3. 量化选型（Q8_0 对 0.8B 近乎无损，体积约 0.9 GB + mmproj）。
- **这是整件事的 go/no-go 关卡**。

### Route A（不推荐 · 仅验证）：transformers 原生

- 好处：**今天就能跑通**，用来验证精度/输出格式/后处理兼容性。
- 致命缺点：**速度**。同规格 1B 模型 transformers 原生实测 **10.2 tok/s**（`docs/hyocr15_feasibility.md`）；本模型单页密集正文输出量更大（模型卡示例 max_new_tokens=4096），换算 **60~100 s/页**。
  - 300 页书 ≈ **5~8 小时**（llama.cpp 路线约 20 分钟）。
- 结论：**只能当"精度验证台"，不能当生产引擎**。

## 4. 接入成本（代码改动点，已定位到行）

总体量级：**M 级任务**（跨 5 个文件）。改动面小、模式现成，但**修改点分散、必须有回归测试**。

### 4.1 `main.py`

| 位置 | 改什么 |
|---|---|
| L47 附近 | 加 `from core.xxx_ocr_adapter import XxxOCREngine` |
| L1510 | `_DEFAULT_FALLBACK_ORDER` 调整（GLM 退役则移除 `"glm-ocr"`） |
| L1562-1563 附近 | 读 `ocr.engines.xxx.enabled` |
| L1632-1643 | **照抄 hunyuan 构造块**，新增 `engine_map["xxx-ocr"] = ("xxx", engine)` |
| L1694-1697 | `fallback_order` 短键归一化 dict 加一项 |
| L1740 | router 构造参数 `hunyuan_engine=` 旁新增对应参数 |
| L1801 | 用量统计 `engine_order` 加新引擎 |
| L1541-1549 | 档位注释更新 |

### 4.2 `core/ocr_router.py`（最需小心）

- `__init__` 增加新引擎参数；`preheat_local_servers()` 扩展；`primary_ok` / 熔断接入。
- 建议**顺手把 `hunyuan_engine` 泛化成 `local_server_engines: list`**，避免每加一个本地引擎就改一遍 router 签名。

### 4.3 `core/` 适配器（新增 1 个文件）

- Route B：复制 `core/hunyuan_ocr_adapter.py` → `core/xiaomi_ocr_adapter.py`，改默认路径/prompt/端口即可，**约 80% 代码可复用**。
- 必带契约：`ocr_image() -> {text, md_raw, confidence, words, engine}`、失败带 `error_type`、`take_usage()`、`available` 属性、`ensure_server()`、`close()` + `atexit`。

### 4.4 GUI（`gui.py`）——**6 处硬编码 `hunyuan-ocr` 需要处理**

| 行 | 内容 | 处理 |
|---|---|---|
| L3608-3623 | 内置卡片模板（paddle/rapid/mineru 写死） | 加新卡模板 |
| L3909 | `IMG_QUALITY_ENGINES = {"glm-ocr", "hunyuan-ocr"}` | 加新引擎；GLM 退役则移除 |
| L3913-3924 | `DEFAULT_DPI_TEXT` / `DEFAULT_DPI_VALUE` | 加新引擎条目 |
| L4168-4174 | 自检送图规格的 `if card_id == "hunyuan-ocr"` 分支 | 泛化 |
| L4528-4532 / L4573-4578 | `if card_id == "hunyuan-ocr"` → 状态探测 + 「拉起服务」按钮 | **建议泛化为数据驱动**（卡片 `extra.service_status: true`），否则每加一个本地服务引擎都要再硬编码一次 |
| L4597-4700 | `_refresh_hy_status_async` / `_hy_engine` / `_launch_hy_server` | 同上，泛化 |

> `is_local` 相关的 worker 数/最大并发逻辑（L3688-3700）**已是数据驱动，无需改**。

### 4.5 配置

- `model_cards.json`：新增 `visual_cards` 一张（`id: xxx-ocr`、`is_local: true`、`extra` 含 `server_exe`/`model_path`/`port`/`auto_start`/`startup_timeout`/`request_timeout`）。
- `config.yaml`：`ocr.engines` 加开关 + `fallback_order` 一行。

## 5. 卸载评估（"完全卸载，只留这个模型"）

### 5.1 可以卸：GLM-OCR（云端） — **已于 2026-10-08 执行**

触发条件：GLM-OCR 额度耗尽（用户确认不再续订）。实际卸载面（与原计划略有出入，已按实际落地为准）：

- `model_cards.json` 移除 `glm-ocr` 卡，`slots.ocr` 切 `xiaomi-ocr`；`config.yaml` 摘 `ocr.engines.glm` 段，`fallback_order` 去 `glm-ocr`
- `main.py`：GLM 构造块与 import、`_DEFAULT_FALLBACK_ORDER`、`engine_order`（**保留 `glm`/`hunyuan` 在列表尾部**，让历史记账行排序不报错）、`--ocr-workers` 文档；`ocr_workers` 自动判定改为仅 `rapid` → 2；**`_resolve_ocr_card` 增加 `glm-ocr → xiaomi-ocr` 槽位迁移**——卡片删掉后，老配置的 `slots.ocr=glm-ocr` 与 `--ocr-card glm-ocr` 若不迁移会直接报「无效 OCR 模型卡」（原计划只考虑了 GUI 侧迁移，CLI 侧是实施时发现的缺口）
- `gui.py`：`_default_cards` 的 GLM 卡模板、`IMG_QUALITY_ENGINES`、`DEFAULT_DPI_TEXT/VALUE`、`_ENV_KEY_FOR_CARD`、`_sync_env_file` 的 GLM Key 段、自检分支的 `GLMOCREngine` import；**`retired` 集合加入 `glm-ocr`，且老配置 `slots.ocr=glm-ocr` 先迁移到 `xiaomi-ocr`**（否则卡片删后槽位悬空）
- `core/ocr_router.py`：`_gate_text_quality` 的 `engine_id == "glm"` 改为类常量 `_TRUNCATION_GATE_ENGINES = {glm, xiaomi, hunyuan}`——**原计划未预见的一点**：截断检测只对 GLM 生效的理由是「其 confidence 写死 0.95 无质量信号」，而 Xiaomi-OCR-0 同样写死 0.95 且不返词级明细（`core/xiaomi_ocr_adapter.py:476`），故这层防护必须一并转给 xiaomi，否则随 GLM 一起消失
- 删除文件：`core/glm_ocr_adapter.py`、`tools/hyocr15_bench/glm_compare.py`（依赖适配器的一次性对比脚本，硬编码绝对路径且无 Key 即失效）
- **保留未删**：`OCREngineRouter` 的 `glm_engine` 构造参数、`glm_error`/`glm_error_type` 兼容别名、`classify_llm_error(code_prefix="glm")` 行为——前者属公共契约，后两者是历史 `usage_calls` 记账行的解读口径，删了会让旧数据报错
- 测试同步：`test_main_engine_selection.py` / `test_hunyuan_engine.py` 的桩引擎 GLM→Xiaomi（卡片 id 与断言一并改）；`test_ocr_precision.py` 的 GLM 编码测试迁到 Xiaomi 适配器；`test_providers.py` 的 `test_glm_adapter_delegates` 改为直锁 `classify_llm_error` 的 glm 前缀行为

> **高危混淆点（已守住）**：**`glm-ocr` 是 OCR 引擎，与结构层 LLM 无关**。结构层用的是 `struct_cards.layers` 的 L1 **glm-5.2**（SenseNova），还有降级路径名 `glm_headings`（GLM 页标题切章）。**卸 GLM-OCR 绝不能碰结构层和 `glm_headings`**，否则出书结构链全线降级。重命名或清理时务必区分。

### 5.2 建议留作兜底：`hunyuan-ocr`

- 它是**已验证**的本地引擎（3.6~4.2 s/页，免 Key，2.1 GB 显存）。
- 在 Xiaomi-OCR-0 实测跑赢它之前，卸掉等于**用未验证的东西替换已验证的东西**。
- 6 GB 显存装不下两个 VLM 同时常驻，但可以让它 `preheat: false`（不预热、按需拉起），平时不占显存。

### 5.3 必须留：PaddleOCR / RapidOCR

- 本地、免费、非 VL、极快、零 Key。是"云端额度用完 / 本地模型挂了"时的最后安全网。
- 卸载成本收益为负：省不下多少空间，却让系统变成单点。

### 5.4 MinerU 云

- 保留（1000 页/天免费额度，文档级兜底）。它不进逐页 fallback 链，只做主引擎失败页的补漏/整本兜底。

### 5.5 风险：只留一个模型的后果

| 场景 | 只有 Xiaomi-OCR-0 | 保留 Paddle/Rapid 兜底 |
|---|---|---|
| 模型文件损坏 / llama-server 起不来 | 只剩 MinerU 1000 页/天，超额即停 | 自动降级，继续出书 |
| 某页识别乱码被质量门拦 | 该页彻底失败 | 兜底引擎补上 |
| 显存被其它程序抢占 | 可能 OOM | 降级到非 VL 引擎（省显存） |

**结论：不要"只留一个"。留 1 个主引擎 + 1 个本地非 VL 兜底，成本为 0、收益是可用性。**

## 6. 建议的执行顺序（分阶段，每阶段可独立叫停）

### Phase 0：可行性验证（不动生产代码）

1. 取 llama.cpp 新版（含 `convert_hf_to_gguf.py` + CUDA 构建）。
2. `hf download SeerRay-Lab/Xiaomi-OCR-0` 到独立目录（**不要放 `hyocr15`**）。
3. 转 GGUF（Q8_0）+ mmproj，量化后验证：`llama-cli --list-devices` 认出 `CUDA0`。
4. 用**同一张真实页**（建议复用 `D:\tmp\hyocr15\real_page.png`）做四方对比：
   - Xiaomi-OCR-0（llama.cpp）、HunyuanOCR-1.5、GLM-OCR（退役前最后一次）、MinerU
   - 记录：**s/页、tok/s、显存峰值、正文准确率、脚注/圈码/表格/公式**表现
5. 若 transformers 路线想顺手验一下精度 → 用 `D:\tmp\hyocr15\.venv`（tf 5.16.1 + torch cu130），**只测单页，不批量**。

**Phase 0 通过门槛（建议）**：≥ HunyuanOCR 的 s/页 不劣于 2 倍，且精度不低于 GLM-OCR。

### Phase 1：接入（M 级任务，走 Trellis）

按 §4 改动点实施；**同时把 GUI 的 `hunyuan-ocr` 硬编码泛化成数据驱动**。要回归的既有能力：

- fallback 链（含 MinerU 文档级补漏、熔断、永久错误不重试）
- 质量门（`assess_ocr_quality`）对新引擎输出生效
- GUI 卡片状态 / 「拉起服务」/ OCR 精度区 / 自检送图规格
- 用量记账 `take_usage()` 与结算页

### Phase 2：GLM 退役

新引擎稳定跑通一个批次后，再按 §5.1 卸 GLM-OCR。

### Phase 3（可选）：清理

见 §7。

## 7. 顺带的磁盘/显存清理评估

### 显存：**没有 CUDA 浪费**

空载 1596 MiB / 6144 MiB 的构成是**桌面组件的 GPU 加速**，不是 CUDA 运行时的浪费。可回收项：

- **NVIDIA Overlay ×2 进程** —— 关掉 NVIDIA App 的"游戏内叠加"即可
- **Edge WebView 两份版本同时常驻**（`153.0.4234.48` + `154.0.4258.37`）；旧版目录 `C:\Program Files (x86)\Microsoft\EdgeWebView\Application\153.0.4234.48` 可清
- **MuMu 模拟器 5 个进程**（`MuMuRemoteBackend/Healthd/Service` 等）—— 不用就退

### 磁盘：有冗余，但**不紧张**（D 剩 411.6 GB / C 剩 120 GB）

| 项 | 体积 | 建议 |
|---|---|---|
| `llamacpp\cudart.zip` + `llama-bin.zip` | **612 MB** | **直接删**（已解压的安装包） |
| `D:\path\...\onnxruntime`（CUDA provider 用不上） | 366 MB | 二选一：① 修好让 RapidOCR 上 GPU ② 承认放弃、重装纯 CPU 包 |
| `D:\tmp\hyocr15\.venv` | 2.92 GB | **先别删**——做 Xiaomi-OCR-0 时它是 Route A 验证台 |
| `D:\tmp\hyocr15\weights\`（HF bf16 原始权重） | ~2.4 GB | 转完 GGUF 后可留作备份；确认不需要原始权重再删 |
| `D:\Games\MinerU\.venv` | 5.68 GB | **不可删**——独立软件 MinerU 的运行时（有 `启动MinerU.bat` 等） |
| `D:\projects\batch_ocr\venv` | 354 MB | **不可删**——`start.vbs`/`start.ps1` 用它启动 `gui.py` |
| `D:\path\...\torch`+`paddle` | — | **不可删**——PaddleOCR worker 的运行环境 |

> 换算下来：**能安全清掉的只有 612 MB 安装包 + 366 MB 半残状态**。其余"看起来重复"的部分（每个消费者自带一份 cuBLAS ~450 MB）是无系统 CUDA Toolkit 的固有代价，装了 Toolkit 也不会去重。

## 8. 待你决策

1. **走 Route B（GGUF）为主线，同意吗？**（Route A 只做验证台）
2. **Phase 0 是否现在就做**（下载 ~1.6 GB + 转换 + 单页对比，估计半天）？
3. **`hunyuan-ocr` 留不留作兜底？**（建议留，`preheat: false`）
4. **612 MB 安装包是否现在清掉？**
