# CUDA / GPU 环境地图（batch_ocr）

> 核对日期：2026-09-30 ｜ 全部数据为实测（命令与证据见文末）
> 用途：装新模型、排查「GPU 没生效」、换机器时，**先读本文 + 跑 `scripts\cuda_report.ps1`**，不要再去全盘乱找。

## 0. 三行 TL;DR

1. **GPU 能用**：RTX 3060 Laptop 6GB，驱动 591.86（CUDA 13.1 能力）。空闲可用显存约 **5.1 GB**（系统常驻占 ~1.7 GB）。
2. **没有系统级 CUDA Toolkit**（无 `nvcc`）——**不影响任何事**。本机所有 CUDA 能力都来自「预编译二进制各自自带 CUDA 运行时」。
3. **本应用当前真正在用的 CUDA 只有一条**：`xiaomi-ocr` 引擎 → `D:\projects\batch_ocr\vendor\llamacpp\`（llama.cpp **cu12.4** 构建）。实测显存 +1.43 GB，进程载入 `nvcuda.dll`。

> ★**2026-09-30 起资产已收进项目 `vendor/`，不再散落 `D:\tmp`**。本文档中仍写 `D:\tmp\hyocr15\...` 的行均为**历史记录**（hunyuan-ocr 时期实测），当前口径以本节与 §1 速查表为准。hunyuan-ocr 已于 09-30 被 Xiaomi-OCR-0 取代并退役接线。

## 1. 位置速查表（背下这张表就够了）

| 是什么 | 绝对路径 | 状态 |
|---|---|---|
| NVIDIA 驱动工具 | `C:\WINDOWS\system32\nvidia-smi.exe` | 可用，驱动 591.86 |
| **llama.cpp CUDA 后端**（xiaomi-ocr 算力来源） | `D:\projects\batch_ocr\vendor\llamacpp\` | **在用**，`ggml-cuda.dll` 513.7 MB |
| llama.cpp 自带 CUDA 12 运行时 | 同上目录 `cudart64_12.dll` / `cublas64_12.dll` / `cublasLt64_12.dll` | 0.5 / 95.4 / 451.6 MB |
| Xiaomi-OCR-0 权重（Q8_0 + F16 + mmproj） | `vendor\models\xiaomi-ocr-0\*.gguf` | 3 个文件共约 2.4 GB（生产用 Q8_0 795MB） |
| HunyuanOCR 权重（**已退役，2026-10-08 删除**） | ~~`vendor\models\hunyuan-ocr-1.5\`~~ | **已删**（原 3.7GB）；适配器文件与测试仍在，git 可回溯 |
| **CUDA torch 环境 A** | `D:\Games\MinerU\.venv` | torch **2.7.1+cu126**，GPU 可用，带 transformers 4.57.6 |
| **CUDA torch 环境 B** | `D:\tmp\hyocr15\.venv` | torch **2.13.0+cu130**，GPU 可用，带 transformers 5.16.1 |
| 项目 GUI/主流程解释器 | `D:\projects\batch_ocr\venv` | `start.vbs`/`start.ps1` 用它跑 `gui.py`；含 rapidocr_onnxruntime + onnxruntime(CPU) + pymupdf + tkinterdnd2，**本来就不需要 torch** |
| PaddleOCR worker 解释器 | `D:\path\python.exe` | `model_cards.json` 里 `paddleocr.client_python` 显式指定；torch 2.12.0**+cpu**、paddle 3.3.1 **CPU 版** |
| Ollama 的 CUDA runner（非本应用） | `C:\Users\<user>\AppData\Local\Programs\Ollama\lib\ollama\cuda_v12\|cuda_v13\` | — |
| 驱动安装残留（别当 CUDA 用） | `C:\Program Files\NVIDIA Corporation\Installer2\...\cudart64_65.dll` | 无关 |

**没有** `C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA`，**没有** `CUDA_PATH`。这是正常的、刻意的选择。

## 2. 本应用「用过 CUDA」的证据与时间线

### 2.1 主力路径：hunyuan-ocr → llama.cpp CUDA（2026-08-31 至今，持续在用）

- **2026-08-31**：`D:\tmp\hyocr15\` 落地（llama-b10712 **cu12.4** 构建 + Q8_0 权重）。调研结论见 `docs/hyocr15_feasibility.md`，其中明确记录 GPU 实测：
  - 显存峰值：2048 档 3.53 GB / 3040 全尺寸 8.58 GB（溢出共享内存）
  - 热态 **3.6~4.2 s/页**，**97~104 tok/s**，进程显存 ~2.1 GB
- **2026-08-31 14:39**：`output\logs\hunyuan_server.log` 建立（llama-server 常驻）。
- **2026-09-19 起**：`output\logs\batch_ocr.log` 反复记录 `HunyuanOCR llama-server 已就绪（pid=20640/44888/41300/40268/41768）`，预热 10~25 s。
- **2026-09-30 实测复核（本轮）**：
  - `llama-cli.exe --list-devices` → `CUDA0: NVIDIA GeForce RTX 3060 Laptop GPU (6143 MiB, 5118 MiB free)`
  - 生产同参启动 llama-server：显存 **1724 MiB → 3999 MiB（+2.2 GB）**，进程出现在 nvidia-smi 计算进程列表
  - 进程已载入模块：`ggml-cuda.dll`、`cudart64_12.dll`、`cublas64_12.dll`、`cublasLt64_12.dll`、`nvcuda.dll`、`nvcuda64.dll`

> **坑点（重要）**：`hunyuan_server.log` 里搜 `CUDA` / `offload` / `load_tensors` **全是 0 命中**，但 GPU 确实在用。
> 这个 llama.cpp 构建不打印 `build:` / `system info:` / `load_tensors:` / device 枚举行，**日志不能用来判断是否上了 GPU**。
> 判据请用：`nvidia-smi` 显存增量 + 进程模块表（见 §4）。

### 2.2 退化路径：ONNX Runtime GPU（装过，现在断了）

- `D:\path\Lib\site-packages\onnxruntime\capi\` 里有 `onnxruntime_providers_cuda.dll` **和** `onnxruntime_providers_tensorrt.dll`
- dist-info 同时存在 `onnxruntime_gpu-1.26.0.dist-info` 与 `onnxruntime-1.26.0.dist-info`（CPU 包）
- **当前** `ort.get_available_providers()` → `['AzureExecutionProvider', 'CPUExecutionProvider']`，**CUDAExecutionProvider 不在**
- 结论：当初为让 RapidOCR / ONNX 推理走 CUDA 装过 `onnxruntime-gpu`，后来被 `pip install onnxruntime`（CPU 版）覆盖；且缺 CUDA 12 + cuDNN 9 运行时 DLL 在 PATH，CUDA EP 加载不了。
- **若想让 RapidOCR 走 GPU**：重装 `onnxruntime-gpu` + 把 CUDA 12/cuDNN 9 DLL 放到可搜索路径（可复用 `D:\path\Lib\site-packages\ctranslate2\` 里现成的 `cudart64_12.dll` / `cublas64_12.dll` / `cudnn64_9.dll`）。注意 6 GB 显存要和 hunyuan 抢。

## 3. 装新模型：走哪条路（决策树）

显存预算：6 GB 总量，系统常驻 ~1.7 GB，**实际可用 ~4.3 GB**（llama.cpp 报 5118 MiB free 是启动瞬间值）。

| 模型形态 | 推荐路线 | 落点 |
|---|---|---|
| 有 GGUF（或能转换）的 VLM | **llama.cpp 常驻服务**（本项目已验证形态） | 新目录如 `D:\tmp\<model>\llamacpp\`，照 `core/hunyuan_ocr_adapter.py` 抄 |
| 只有 HF 权重，0.5~2 B | **transformers + CUDA torch**，用环境 A 或 B | 见下表 |
| 只有 HF 权重，> 2 B / 需要高吞吐 | vLLM | **本机不可行**（Windows 无 flash-attn 预编译，见 feasibility 文档） |
| ONNX 模型（det/rec 类） | onnxruntime-gpu | 见 §2.2，需修 |

**优先复用哪套 CUDA torch**：

| 环境 | torch | transformers | 适合 |
|---|---|---|---|
| `D:\Games\MinerU\.venv` | 2.7.1+cu126 | 4.57.6 | 老架构模型；已是完整可用环境（accelerate/mineru 齐全） |
| `D:\tmp\hyocr15\.venv` | 2.13.0+cu130 | 5.16.1 | **新架构模型优先用它**（transformers 5.x） |

> **不要往项目两个解释器里装 torch**（`D:\path\python.exe` = PaddleOCR worker、`venv` = GUI 主流程）——都是生产环境，污染风险高。新模型一律放独立 venv。

**新 llama.cpp 模型落地清单（2026-09-30 起的新约定）**
1. 二进制**复用** `vendor\llamacpp\`（已含 CUDA 后端），**不要重新下载**；只有需要新版架构支持时才升级，升级后务必重跑体检确认 4 个 CUDA 文件仍在。
2. 权重放 `vendor\models\<model-name>\`，与二进制分离；自转 GGUF 用 `convert_hf_to_gguf.py` + `llama-quantize`（源脚本取 llama.cpp master）。
3. 压缩等级按显存选：6GB 卡上 Q8_0（~800MB，≈无损）是安全档；Q4_K_M 可再省但小字精度要实测。
4. 验 CUDA：`vendor\llamacpp\llama-cli.exe --list-devices` 必须列出 `CUDA0: ...`。
5. 服务用 `-ngl 99` 全量离线；显存预算 5.1 GB 空闲里，单个 VL 模型建议 ≤2 GB。
6. 接入前跑 `scripts\cuda_report.ps1` 确认余量，接入后跑一次单页真实样本对比再进链路。

## 4. 一键体检（下次直接用这个）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\cuda_report.ps1
```

覆盖：GPU/驱动、CUDA Toolkit、llama.cpp CUDA 后端与运行时完整性、4 个 Python 解释器各自的 torch/onnxruntime/paddle CUDA 状态、全盘含 CUDA 运行时目录、当前显存占用。

**判断「GPU 到底用没用上」的正确姿势**（日志不可信）：

```powershell
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader   # 启动前后各跑一次看增量
Get-Process -Name llama-server | ForEach-Object { $_.Modules | Where-Object { $_.ModuleName -match 'cuda|cublas|nvcuda' } | Select-Object -ExpandProperty ModuleName -Unique }
```

## 5. 坑点

1. **日志判 GPU = 错**。本机 llama.cpp 构建不打印 device/offload 行，必须看显存增量或模块表。
2. **项目有两个解释器，别搞混，也都别删**。GUI/主流程 = `D:\projects\batch_ocr\venv`（`start.vbs`/`start.ps1` 用它启动 `gui.py`，装的是 rapidocr+onnxruntime+pymupdf+tkinterdnd2，**本来就不需要 torch/paddle**，不是"残缺"）；PaddleOCR worker = `D:\path\python.exe`（`model_cards.json` 的 `paddleocr.client_python` 显式指定）。PATH 上的 `python` 就是后者。
3. **没有 nvcc 不等于没 CUDA**。pip wheel 与 llama.cpp 自带运行时，走源码编译（flash-attn 等）才会需要 Toolkit，本机那条路是断的。
4. **`onnxruntime-gpu` 易被 CPU 包覆盖**，装完必须验 `get_available_providers()`。
5. **6 GB 显存是硬约束**。hunyuan 独占 ~2.1 GB；再挂一个 GPU 模型前先算余量，两个 VLM 同时常驻会爆。
6. **显存被系统与其它应用占 ~1.7 GB**（NVIDIA Overlay / Edge WebView / 桌面组件），实际可用按 ~4.3 GB 估。

## 6. 复现命令（本页数据来源）

```powershell
nvidia-smi                                                                 # 驱动/CUDA 能力/显存
where.exe nvcc                                                             # 无输出 = 无 Toolkit
D:\projects\batch_ocr\vendor\llamacpp\llama-cli.exe --list-devices          # 列出 CUDA0
D:\path\python.exe -c "import torch,onnxruntime as o,paddle;print(torch.__version__,torch.version.cuda,torch.cuda.is_available());print(o.get_available_providers());print(paddle.is_compiled_with_cuda())"
D:\Games\MinerU\.venv\Scripts\python.exe -c "import torch;print(torch.__version__,torch.version.cuda,torch.cuda.is_available())"
D:\tmp\hyocr15\.venv\Scripts\python.exe -c "import torch;print(torch.__version__,torch.version.cuda,torch.cuda.is_available())"
```
