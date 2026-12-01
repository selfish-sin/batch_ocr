# MiniCPM-OCR-Jev 判分探针（2026-12-01）

## 目的

验证 ModelBest 的 `MiniCPM-OCR-Jev` 能否作为 OCR 质量判分器/候选选择器，
用于拦截 DeepSeek 的 `}}}` 复读、或在多个引擎结果中选优。

## 接口事实

- `POST https://api.modelbest.cn/v1/chat/completions`，OpenAI 兼容；
  `model` 固定 `MiniCPM-OCR-Jev`（区分大小写）。
- 鉴权 `Authorization: Bearer <MODELBEST_API_KEY>`。
- `minicpm_ocr_jev.mode`：`score` / `score_best` / `score_best_batch`。
- `category`：`text` / `formula` / `table`（表格必须 HTML）。
- 单次最多 64 项；`stream=false`；不生成文本（completion_tokens 恒 0）。
- 返回 `choices[0].message.content` 是 JSON 字符串，取 `results[].prob_yes` /
  `verdicts[]`；`summary` 是整批统计。

## 实测结果

### 合成块图 + 同块文本（1000×300，微软雅黑 30px）

| 输入 | prob_yes | 判定 |
|---|---:|---|
| 与图片完全一致的正文 | **0.9964** | 通过 |
| 完全无关的另一段文字 | **0.0000188** | 拒绝 |
| `}}} }}} }}}` | **0.00014** | 拒绝 |

结论：**块级判分非常准**，正确/错误差距 4 个数量级。

### 真实整页图（200 DPI，长边 2200）+ 整页文本

| 输入 | prob_yes |
|---|---:|
| 第 10 页正常正文（DB 里 xiaomi 结果，751 字） | 0.00028 |
| 16k 字 `}}}` | 0.00605 |

`score_best` 在两候选中选中了 `}}}`（best_index=1），因为两者都接近 0，
噪声把差异放大。**整页用法不可用。**

### 原因

Jev 的工作方式是「原图 + 文本 + 文本渲染图」三元比较；它期望两者描述**同一块区域**。
整页图里有很多块，任何单块文本都无法与整页匹配；反过来，整页文本也不是单块内容。

## 对集成的影响

1. Jev 只能挂在**有 bbox 的块级结果**后面：
   - MinerU / PaddleOCR-VL / SoMark 的 blocks（有 bbox）；
   - 用 bbox 从原页裁图，配该块文本，逐块评分。
2. 现有逐页引擎（xiaomi / deepseek / xf）只给整页文本，**不能直接用 Jev**；
   除非先做版面切块。
3. 第一版只做 `scripts/jev_score.py` 试验工具，不接热路径；
   后续可在文档级适配器产出 blocks 后做可选后置校验（`prob_yes < 0.5` 标记复核）。

## 成本与延迟

- 单块评分约 2.1-2.2 秒，prompt_tokens 约 300（块级）。
- 整页评分约 3.7-4.1 秒，prompt_tokens 约 4k-6k。
- 按块批量的上限 64 项，适合文档级后置校验，不适合逐页实时门禁。

## 2026-12-01 脚本真实验证

`python scripts/jev_score.py --selftest`（真实 ModelBest API）：

- 合成块图 + 正确文本 `prob_yes=0.9974787580612886`；
- 同图 + 完全不相关文本 `prob_yes=2.2629851874630952e-05`；
- 2200×3000 整页图 + 16k 字 `}}}` 在客户端直接拒绝：
  `图片 2200x3000 接近整页；Jev 只能对 bbox 裁剪块评分，整页调用会误判`。

## 复现要点

- 合成块图用 PIL + `C:/Windows/Fonts/msyh.ttc`；
- 图片放 `messages[].content[].image_url.url`（data URI），文本放同一条消息的 `text`；
- 不要设置 `temperature` / `max_tokens` / 提示词；
- 响应 `model` 可能回显小写，解析以 `choices[0].message.content` 为准。
