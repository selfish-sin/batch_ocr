# HunyuanOCR-1.5（hy1.5）本地化可行性验证

日期：2026-08-31 ｜ 性质：前期调研，未改任何生产代码

## 结论：可行

RTX 3060 Laptop（6GB）上 transformers 原生路径跑通。**长边 2048 预缩放档位：峰值显存 3.53GB、约 36 秒/密集扫描页、正文+脚注 100% 保真**；质量与 GLM-OCR 相当，且抓到了 GLM 漏掉的整块页脚脚注。速度约为 GLM 云端串行的 1/2.4（36s vs 15s），但零 token 成本、无配额约束。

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

质量对比：

- **HyOCR（2048 档）**：正文 100% 准确（外文括注、引号全对），脚注①②③整块抓到，透印零幻影文字；圈码输出为干净 `①②③` + 全角标点
- **GLM**：正文同样全对，但**漏掉整块页脚脚注**（对本书类 OCR 是实际损失）
- 1536 档内容同样 100% 准，但圈码变成 `$ {}^{\text{①}} $` LaTeX 垃圾 + 半角标点（一行后处理可修，但 2048 档不需要）
- 合成基准页（`output/_bench_page.png`）：三段重复章节全识别、标题自动加 `##` 层级

## 部署路径结论

- **首选 transformers 原生**：`HunYuanVLForConditionalGeneration` + `AutoProcessor`（transformers ≥ 5.13 原生集成，无需 trust_remote_code 外的代码），Windows 直跑、无需 WSL
- vLLM 路径不可行：官方统一环境要 CUDA 13 + flash-attn 2.8.3，Windows 无 flash-attn 预编译
- 提速空间（未验证）：官方 DFlash 投机解码（仅 vLLM 路径）和 llama.cpp GGUF（有 DFlash fork），宣称大幅降低长输出延迟——若嫌 36s/页慢，下一步可试 GGUF
- 采样参数官方口径：`do_sample=False, top_p=1.0, top_k=-1, repetition_penalty=1.08`

## 坑点（本次踩过）

1. **不要直接喂 120 DPI 全尺寸图**：长边 3040 → 6413 视觉 token → 显存溢出到共享内存，速度掉 3.6 倍。**接入时必须先缩到长边 2048**
2. `use_fast=False`（README 写法）走 torchvision 后端，不装 torchvision 直接报"无法加载 image processor"；装 cu130 版 torchvision 即可（新版参数改叫 `backend="pil"/"torchvision"`）
3. `hf download --exclude` 传多个模式会被 CLI 当成"显式文件名列表"反而全下（Python `snapshot_download(allow_patterns=[...])` 才可靠）
4. 长输出时 `max_new_tokens` 给足（官方 8000/32768），密集页 385 token 实测够

## 若正式接入

- `main.py build_ocr_engines` 的 engine_map 加 `HunyuanOCREngine`，照 `GLMOCREngine`/`MinerUCloudEngine` 适配器模式：`ocr_image() -> {text, confidence, engine}`，错误带 `error_type`
- 模型懒加载（首次 ocr 才进显存），单实例串行；ocr 前预缩放长边 2048
- 依赖代价：torch+transformers+torchvision ~4GB（进项目 venv 或 sidecar venv，需决策）；权重 2.24GB 本地路径可配
- 现有 `assess_ocr_quality` 质量门可直接复用；本地引擎无网络错误面，只剩 OOM/加载失败两类

## 复现

- 脚本：`tools/hyocr15_bench/{infer.py, resize_run.py, glm_compare.py}`（glm_compare.py 需项目 venv + .env 的 GLM_API_KEY）
- 实验环境 `D:\tmp\hyocr15`（venv + 权重），可整目录删除
