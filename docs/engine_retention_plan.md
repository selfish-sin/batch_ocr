# 引擎留/卸预案（PaddleOCR vs HunyuanOCR）

> 状态：**待执行 —— 等用户给节点，不在本阶段改任何代码**
> 日期：2026-09-30 ｜ 性质：预案 + 核实记录
> 前提：GLM-OCR **仍在现行使用中**，待用户给节点后才退役；后续不再续订 GLM-OCR。
> 目标架构：本地模型（Xiaomi-OCR-0 候选）+ MinerU 免费额度 + 一个本地兜底。

## 0. 结论

**留 PaddleOCR，退役 hunyuan-OCR 的接线**（前提：Xiaomi-OCR-0 上线跑通）。

> ⚠️ **本结论推翻了 `docs/xiaomi_ocr0_feasibility.md` §5.2 的建议**（那里基于"已验证 3.6s/页"单维度建议留 hunyuan）。
> 看完真实调用数据与显存约束后，结论反转，依据见 §2/§3。

**但要分期**：

| 阶段 | 动作 |
|---|---|
| Xiaomi 上线前（现在） | **什么都不动**。hunyuan 是当前唯一的本地 VL 引擎，GGUF 路线若失败它就是主力 |
| Xiaomi 上线并稳定跑通一个批次后 | 退役 hunyuan 接线；**PaddleOCR 保留** |
| 若 GGUF 路线失败、Xiaomi 只能走 transformers（60~100s/页，不可用） | **反过来**：hunyuan 继续当主引擎，本预案作废 |

## 1. 核实结果：两个引擎都是活的

| 检查项 | PaddleOCR | HunyuanOCR |
|---|---|---|
| 形态 | 独立常驻 worker 子进程（JSON-line） | llama.cpp llama-server（OpenAI 兼容 HTTP） |
| 跑在哪 | **CPU**（`paddle.is_compiled_with_cuda()` = **False**） | **GPU**（实测显存 +2.2 GB，载入 `ggml-cuda.dll`） |
| 依赖位置 | `D:\path\Lib\site-packages`（paddle 380 MB + paddlex 13 MB）+ 模型缓存 `C:\Users\21886\.paddlex` 356 MB | `D:\tmp\hyocr15\llamacpp\`（二进制 1.08 GB + 权重 1.3 GB） |
| 可运行性 | ✅ 实测 `import paddleocr` → **OK 3.5.0** | ✅ 实测 `--list-devices` 认出 `CUDA0`，服务可拉起 |
| 最近活动 | ✅ 2026-09-29 16:48 `worker ready pid=6652` | ✅ 2026-09-29 16:47 `预热完成（12.1s）` |
| 免 Key | ✅ | ✅ |
| 显存占用 | **0** | **约 2.1 GB** |

## 2. 真实调用数据（`output/batch_ocr.db`，全历史）

`pages.ocr_engine` 分布：

| 引擎 | 页数 | 说明 |
|---|---|---|
| `pdf_text` | 85,987 | 文本层直抽，非 OCR |
| **`glm`** | **74,445** | 绝对主力（现行） |
| `mineru` | 1,376 | 文档级补漏 |
| **`paddleocr`** | **365** | ✅ 真正在干活的逐页兜底 |
| `blank_skip` / `blank_inferred` | 808 | 空白页判定 |
| `paddleocr-vl` | 23 | 已退役的 VL 引擎 |
| `rapid` | 16 | |
| **`hunyuan`** | **1** | ❌ 全历史只处理了 1 页 |

`usage_calls.engine`（API/引擎调用次数）：`glm` 76,011 / `rapid` 650 / **`paddleocr` 483** / `mineru` 103 / **`hunyuan` 2**

**读法**：hunyuan 虽然 08-31 就接入、实测 3.6~4.2 s/页质量也好，但**实际几乎没被用上**。原因是它频繁处于"未就绪"状态被跳过——日志里反复出现：

```
[WARNING] __main__: Fallback 引擎 hunyuan 不可用 (available=False)，仍加入链路以备恢复
```

`available` 要求服务已健康（30s 缓存），批次开始时服务还没起来 → 该页直接落到 paddle。**它更像是"装了但没热身成功"的备胎，不是可靠兜底。**

## 3. 启动成本（每批次固定开销）

| 引擎 | 每批次启动耗时（日志实测） |
|---|---|
| PaddleOCR worker 冷启动 | 34s / 35s / 22s / 26s / 8s / 43s / **82s** / **52s** |
| HunyuanOCR llama-server 预热 | 9.8s / 10.1s / 10.7s / 17.3s / 24.8s / 12.1s |

**合计每批次约 20~105 秒**花在两个兜底引擎的启动上，而它们合起来历史只处理了 366 页（对照 glm 74,445 页）。

其中 PaddleOCR 的急启动来自 `main.py` 的专用预热循环（`ensure_ready` 只对名字含 "paddle" 的引擎生效），**即使它只是第 3 梯队兜底也会被同步拉起**——这是纯浪费，可在后续一并改成懒启动。

## 4. 为什么留 PaddleOCR（依据）

1. **显存互斥是硬约束（决定性理由）**
   Xiaomi-OCR-0 若走 llama.cpp 常驻约 2~2.5 GB；hunyuan 占 2.1 GB → 合计 4.1~4.6 GB，而 6 GB 卡扣掉系统常驻 ~1.6 GB 后**只有约 4.3 GB 可用** → 两者同时常驻**会 OOM / 无余量**。
   PaddleOCR 跑 CPU，**显存占用为 0**，与 Xiaomi 零冲突。

2. **实战可靠性差距悬殊**：365 页 vs 1 页；且 hunyuan 频繁 `available=False` 被跳过。

3. **维护面更小**：PaddleOCR 是纯 Python worker（依赖已就位，隔离在独立解释器）；hunyuan 要维护 llama.cpp 二进制 + 1.3 GB 权重 + 常驻服务 + 预热时序。

4. **第三梯队的职责只是"出书不中断"**：质量由第一层（Xiaomi 96.83）+ 第二层（MinerU 95.75）已经顶住，第三层不需要 VL 级质量。

**代价（要认）**：PaddleOCR 是非 VL 的检测+识别，走 `words_to_markdown` 版面还原；表格/公式/多栏复杂页会退化成普通文本行。这个质量损失只影响"前两层都失败的极少数页"。

## 5. 备选方案（如果你更看重兜底质量）

**留 hunyuan、退役 PaddleOCR** 的适用条件：

- 你希望第三梯队也是 VL 级版面质量；
- 能接受"Xiaomi 与 hunyuan 不能同时常驻"→ 需要把 hunyuan 改成 **`preheat: false` + 不自动拉起**，由 Xiaomi 健康检查失败时才冷启动（代价：失败页要等 12~25 s）；
- 愿意多写一段"按需冷启动"接线（现有 `ensure_server()` 只能"拉起并等"，没有"先探测再决定"的编排）。

**同构冗余的额外价值**：hunyuan 与 Xiaomi 都是 llama.cpp VL 服务，Xiaomi 出问题时**换模型文件即可**复用同一套服务框架，不需要改代码。

## 6. 执行清单（等节点，不在本阶段动手）

### 6.1 退役 hunyuan 接线（若 §0 结论成立）

| 文件 | 改动 |
|---|---|
| `main.py` | 移除 `from core.hunyuan_ocr_adapter import HunyuanOCREngine`（L47）、L1510 `_DEFAULT_FALLBACK_ORDER` 去掉 `hunyuan-ocr`、L1632-1643 构造块、L1694 短键归一化里的 `hunyuan`、L1740 `hunyuan_engine=` 参数、L1801 `engine_order`、L1541-1549 注释 |
| `core/ocr_router.py` | 移除 `hunyuan_engine` 参数与 `preheat_local_servers()` 的 hy 分支（**建议此时把它泛化成 `local_server_engines`，一次到位**） |
| `main.py` L1993-1997 | 移除 `ocr.engines.hunyuan.preheat` 预热调用 |
| `gui.py` | 移除/泛化 6 处 `hunyuan-ocr` 硬编码（L3909 送图编码集、L3913-3924 DPI 表、L4168 自检分支、L4528-4532 + L4573-4578 状态与「拉起服务」、L4597-4700 三个方法） |
| `model_cards.json` | 移除 `hunyuan-ocr` 卡 |
| `config.yaml` | 移除 `ocr.engines.hunyuan` 段与 `fallback_order` 里的 `hunyuan-ocr` |
| `core/hunyuan_ocr_adapter.py` | 可删或留档（**建议先留**，GGUF 失败时能立刻恢复） |
| `docs/hyocr15_feasibility.md` | 标注"已退役，被 Xiaomi-OCR-0 取代" |

**磁盘文件先不删**：`D:\tmp\hyocr15\` 2.4 GB 保留作回滚（D 盘剩 411 GB，不急）。

### 6.2 顺手的优化（同批次做，省 20~105s/批次）

- PaddleOCR 改**懒启动**：把 `main.py` 里只针对 paddle 的急切 `ensure_ready` 预热改成"首次真正需要时才启动"（保留 `primary=paddleocr` 时的急切预热）。
- 效果：兜底不触发时，每批次省 8~82 s。

### 6.3 绝对不能碰（高危混淆点）

- **`glm-ocr` ≠ 结构层 GLM**。结构层用的是 `struct_cards.layers` 的 **glm-5.2**（SenseNova 端点），另有降级路径名 **`glm_headings`**（GLM 页标题切章）。
- 退役 GLM-OCR 时**绝不能顺手清理结构层或 `glm_headings`**，否则出书结构链会全线降级。
- 同时注意：质量门里"带图截断检测仅 GLM"（CONTEXT 坑点 23）在 GLM-OCR 退役后失效，需一并处理。

## 7. 待确认

1. 认同"**留 PaddleOCR、退役 hunyuan 接线**"吗？（若更看重兜底 VL 质量，走 §5 备选）
2. §6.2 的"PaddleOCR 改懒启动"要不要跟退役同一批次做？
