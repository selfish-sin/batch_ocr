# HunyuanOCR-1.5（hy1.5）本地化可行性验证

日期：2026-08-31 ｜ 性质：前期调研，未改任何生产代码

## 结论：可行（且 llama.cpp 路径已提速 10 倍）

RTX 3060 Laptop（6GB）两条路径均跑通：

- **推荐：llama.cpp Q8_0 GGUF 常驻服务**——同页 **3.6~4.2 秒/页（约 100 tok/s）**，比 transformers 快 10 倍，比 GLM 云端（15s）快 3.5~4 倍；进程显存约 2.1GB，全尺寸 120 DPI 页直接喂（服务端自动控制视觉 token），无需预缩放
- 备选：transformers 原生（长边必须预缩到 2048，36s/页）——仅当不想常驻 llama-server 时用

质量与 GLM-OCR 相当且抓到了 GLM 漏掉的整块页脚脚注；零 token 成本、无配额约束。

## 验证环境

- GPU：RTX 3060 Laptop 6GB（驱动 591.86 / CUDA 13.1），系统另有进程占 ~1.7GB 显存
- 实验独立 venv（`D:\tmp\hyocr15`，未动项目 venv）：Python 3.12 + torch 2.13.0+cu130 + transformers 5.16.1 + torchvision 0.28.0+cu130
- 权重：`tencent/HunyuanOCR` 根目录 = **HyOCR-1.5**（单文件 bf16 2.24GB，架构 `hunyuan_vl`，~1B 参数）；`v1.0/`（旧版分片）与 `dflash/`（投机解码草稿，356M）未参与本次推理

## 关键数据

真实页：梅洛-庞蒂《辩证法的历险》p.077，扫描页 2110×3040（= 管线当前 120 DPI 渲染档），含密集正文、外文括注（problemgeschichtlich）、圈码脚注①②③、页脚书名页码、背面透印。

| 输入 | 视觉输入token | 显存峰值 | 生成耗时 | 速度 |
|---|---|---|---|---|
| 原图长边 3040 | 6413 | **8.58GB ❌ 溢出共享内存** | 137s | 2.8 tok/s |
| **长边 2048** | 2928 | **3.53GB ✓** | 36s | 10.2 tok/s |
| 长边 1536 | 1680 | 2.53GB ✓ | 36s | 11.1 tok/s |
| GLM-OCR 云端（同页） | — | — | 15s | 604 字符 |

### llama.cpp GGUF 提速验证（llama-b10712 cu12.4 + Q8_0，-ngl 99 常驻服务）

| 输入 | prompt tokens | 进程显存 | 热态/页 | 速度 |
|---|---|---|---|---|
| 长边 2048 页 | 2928 | ~2.1GB | **3.6s**（冷 14.4s） | 104 tok/s |
| 全尺寸 3040 页 | 4152 | ~2.1GB | **4.2s**（冷 25.6s） | 97 tok/s |

- 服务端内部自动控制视觉 token（全尺寸 4152 vs transformers 的 6413），无显存溢出，**接入无需预缩放**
- 质量与 transformers 等价：脚注①②③整块抓到、problemgeschichtlich 无误；差异仅外观层（半角标点、圈码输出成 `$ {}^{①} $`/`\textcircled`），由 `clean_publish_markdown` 类后处理统一

质量对比：

- **HyOCR（2048 档）**：正文 100% 准确（外文括注、引号全对），脚注①②③整块抓到，透印零幻影文字；圈码输出为干净 `①②③` + 全角标点
- **GLM**：正文同样全对，但**漏掉整块页脚脚注**（对本书类 OCR 是实际损失）
- 1536 档内容同样 100% 准，但圈码变成 `$ {}^{\text{①}} $` LaTeX 垃圾 + 半角标点（一行后处理可修，但 2048 档不需要）
- 合成基准页（`output/_bench_page.png`）：三段重复章节全识别、标题自动加 `##` 层级

## 部署路径结论

- **首选 llama.cpp 常驻服务**：`llama-server -m HunyuanOCR-Q8_0.gguf --mmproj mmproj-*.gguf -ngl 99`（GGUF 取 `ggml-org/HunyuanOCR-GGUF`，Q8_0 对 1B 模型近乎无损）；OpenAI 兼容 HTTP 接口，引擎适配器走 HTTP，比进程内 transformers 简单且快 10 倍
- 备选 transformers 原生：`HunYuanVLForConditionalGeneration`（transformers ≥ 5.13），Windows 直跑，但必须预缩放长边 2048 且 36s/页
- vLLM 路径不可行：官方统一环境要 CUDA 13 + flash-attn 2.8.3，Windows 无 flash-attn 预编译
- 进一步提速空间（未验证）：官方 DFlash 投机解码 llama.cpp fork（需自行编译）
- 采样参数官方口径：`temperature=0, top_p=1.0, top_k=-1, repeat_penalty=1.08`

## 坑点（本次踩过）

1. **不要直接喂 120 DPI 全尺寸图**：长边 3040 → 6413 视觉 token → 显存溢出到共享内存，速度掉 3.6 倍。**接入时必须先缩到长边 2048**
2. `use_fast=False`（README 写法）走 torchvision 后端，不装 torchvision 直接报"无法加载 image processor"；装 cu130 版 torchvision 即可（新版参数改叫 `backend="pil"/"torchvision"`）
3. `hf download --exclude` 传多个模式会被 CLI 当成"显式文件名列表"反而全下（Python `snapshot_download(allow_patterns=[...])` 才可靠）
4. 长输出时 `max_new_tokens` 给足（官方 8000/32768），密集页 385 token 实测够

## 若正式接入

- `main.py build_ocr_engines` 的 engine_map 加 `HunyuanOCREngine`，照 `MinerUCloudEngine` 的 HTTP 适配器模式：`ocr_image() -> {text, confidence, engine}`，错误带 `error_type`（本地引擎错误面小：连接拒绝/超时/OOM）
- llama-server 作为常驻子进程或独立服务管理（启动 12s 即就绪），`ocr_image` 发 base64 图到 `/v1/chat/completions`
- 300 页书估算：热态 4s/页 ≈ **20 分钟跑完**（GLM 云端并发 2 约 37 分钟）
- 现有 `assess_ocr_quality` 质量门与 `clean_publish_markdown` 后处理直接复用；圈码/标点归一化挂进后处理
- 依赖代价几乎为零：不需要 torch（llama-server 自带 CUDA 运行时），仅需 requests + 权重文件 1.3GB（Q8_0+mmproj）+ llama.cpp 二进制 0.7GB

## 复现

- 脚本：`tools/hyocr15_bench/{infer.py, resize_run.py, glm_compare.py, bench_llamacpp.py}`（glm_compare.py 需项目 venv + .env 的 GLM_API_KEY）
- llama-server 启动：`D:\tmp\hyocr15\llamacpp\rt\llama-server.exe -m HunyuanOCR-Q8_0.gguf --mmproj mmproj-HunyuanOCR-Q8_0.gguf -ngl 99 -c 8192 --port 8123`（cwd=llamacpp 目录）
- 实验环境 `D:\tmp\hyocr15`（transformers venv + 权重 + llama.cpp，可整目录删除）
