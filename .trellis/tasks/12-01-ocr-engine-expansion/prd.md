# OCR 引擎扩展：飞桨/SoMark 手动卡、本地 Paddle 下线、Jev 块级判分

## Goal

在不影响现有自动分发的前提下，增加两个云端文档级引擎
（PaddleOCR-VL AI Studio、SoMark），下线本机 PaddleOCR，并验证 MiniCPM-OCR-Jev
作为 OCR 质量判分器的可行用法。初版只做手动选卡；2026-12-01 晚按用户追加要求，
两张新卡也进入自动分发池并可在 GUI 勾选/排序。

## Background（2026-12-01 实测）

### PaddleOCR-VL AI Studio

- 用官方 job API 实测 3 页：提交 `200`（1.6s 拿到 jobId），轮询约 3 分钟 `done`，
  `extractedPages 3/3`；结果 JSONL 的 `layoutParsingResults` 按页返回 markdown，
  内容与原文一致。
- 社区同款问题（`PaddlePaddle/Paddle#79872`）：任务在服务端处理中途随机 500；
  同一文件重提多数第 2-4 次成功，25 页拆块更稳。
- 限制：单文件 ≤1000 页、每日 20000 页、超限 429；100MB 以上提交易超时。
- 用户贴的脚本遇 `failed` 直接 `sys.exit()`，无重试/无分块，所以"每次都遇到问题"。

### SoMark

- `POST /api/v1/parse/sync` 或 `/parse/async` + `/parse/async_check`。
- 返回 `outputs.json.pages[]`，每页带 `page_num`（0 基）、`blocks`、`bbox`。
- 限制：单请求 ≤300 页 / ≤200MB，QPS 4；免费 500 页/日、2000 页/月，付费 $0.015/页。
- 初版用户决定：只做手动选卡；2026-12-01 晚追加要求：新加云卡必须能在自动分发池勾选，现已落地。

### 云知声 U2-OCR（2026-12-01 晚追加）

- U Plan Free 赠送 U2-OCR 文档解析权益；用户后期自建「云知声」卡希望进入自动分发。
- 该卡只写了 `base_url=https://maas-api.unisound.com/v1`、`model_id=U2-OCR`、
  `api_key_env=CARD_KEY_CUSTOM_1796122902`，没有 `extra.engine`。
- `/v1/models` 实测本 Key 只有 `u2-flash/u2-med/u2-radimed`；U2-OCR 是权益名，
  真正建任务的 model 必须是 `u2-flash`。

### 本地 PaddleOCR

- 不是项目内模型目录：外挂 `D:\path\python.exe` + `core/paddleocr_worker.py`；
  模型缓存在 `C:\Users\21886\.paddlex\official_models`，357MB。
- 配置 `ocr.fallback_order = ["xiaomi-ocr", "paddleocr", "rapid-ocr"]`；GUI 是内建卡。
- 用户决定：删掉本地 PaddleOCR。

### MiniCPM-OCR-Jev

- 块级有效：同一块图 + 正确文本 `prob_yes=0.996`；错误文本 `0.0000188`；`}}}` `0.00014`。
- **整页无效**：整页图 + 整页文本时，正常文本 `0.00028`、`}}}` `0.006`，
  `score_best` 反而选中 `}}}`。因此只能按块（bbox 裁剪图 + 该块文本）使用。

### OXR

- 本地部署要求最低 24GB 显存、推荐 48GB、仅 Linux、BF16 + vLLM，无 GGUF/llama.cpp。
- 本机 6GB RTX 3060 + Windows：不可行；要效果走 API，不换本地小米模型。

## Requirements

### R1 PaddleOCR-VL 手动卡（必须）

- 新增文档级适配器 `core/paddleocr_vl_cloud.py`，实现现有文档级接口
  （`document_level=True`、`ocr_document(filepath, page_nums, ...)`）。
- 提交按 25 页分块；某块 `state=failed`（服务端 500）时重提，最多 5 次，
  指数退避；429 按提示退避；成功块不重跑。
- 结果按 `layoutParsingResults` 顺序映射回块内页号；写库走现有逐页回填路径。
- Token 只从 `.env` 的 `PADDLE_AISTUDIO_TOKEN` 读取，绝不进 `model_cards.json`。
- 卡片 `paddleocr-vl-1.6` 初版只手动；2026-12-01 晚追加后默认进 `AUTO_POOL_ORDER` / `lane_order`，可在 GUI 勾选/排序。

### R2 SoMark 手动卡（必须）

- 新增文档级适配器 `core/somark_cloud.py`：同步优先、超时/大文件走异步。
- `pages[].page_num + 1` 映射到原书页号；blocks 拼成该页 markdown。
- 单块 ≤300 页切分；QPS 4 闸门；免费额度用尽（1108/1123）时明确报错，不静默降级。
- 卡片 `somark-ocr` 初版不进自动分发；2026-12-01 晚追加：默认进 `AUTO_POOL_ORDER` / `lane_order`，同时作为 Xiaomi 的前置云端替代写进 `fallback_order` 第一项，走文档级前置救援，不进 router 逐页链。

### R3 本地 PaddleOCR 下线（必须）

- GUI 卡片加入 `removed_builtins`（启动不再补回）；
- `ocr.fallback_order` 去掉 `paddleocr`；现为 `somark → xiaomi → rapid`（SoMark 是文档级前置替代，逐页链仍 `xiaomi → rapid`）；
- `C:\Users\21886\.paddlex\official_models` 走可恢复删除（回收站），删前确认无进程使用；
- 源码 `core/paddleocr_adapter.py` / `paddleocr_worker.py` 保留（git 跟踪，C 级禁删）。

### R4 Jev 块级判分（试验）

- 新增独立脚本 `scripts/jev_score.py`：输入页图 + bbox + 文本 + category，
  输出 `prob_yes` / verdict；支持批量 items（≤64）。
- 只允许块级调用；整页调用在脚本里直接拒绝并说明原因。
- 在文档级适配器（MinerU/SoMark/PaddleOCR-VL）产出 blocks 后，可作为可选后置校验；
  本任务先做脚本与一次真实样本验证，不接入热路径。
- **前台可管理（2026-12-01 用户追加，当日晚调整为独立页签）**：先做过模型页「决策模型」区，
  但用户反馈「前台其实没见」；现提升为与「模型」平级的独立「决策」页签，模型页保留
  「打开决策页」入口。卡片落 `model_cards.json -> judge_cards`；可启停、改阈值/端点/模型/
  Key 环境变量，Key 只进 `.env`；提供真实测试按钮，脚本复用同一卡片配置。

### R5 OXR 结论（文档）

- 在 `design.md` 写明本地不可行的依据；不实现本地替换，不删除小米模型。

### R6 云知声后期自建卡可进自动分发（必须）

- `card_engine_id()` 按 unisound 端点/`ocr_api` 推断引擎，不要求用户手写 `extra.engine`。
- 自定义卡 id 必须能注册进 `engine_map`，`lane_order` 指到它时走 `unisound` 文档级分支。
- `normalize_model()` 把 U2-OCR 归一为 `u2-flash`；`normalize_base_url()` 去尾段 `/v1`。
- Key 从卡片 `api_key_env` 指向的 `.env` 变量读取，卡片 `api_key` 恒空。

## Non-goals

- 不把新引擎加入自动分发：**初版约束，已于 2026-12-01 晚被用户追加要求覆盖**；新卡现可进池。
- 不改现有 mineru/xf 引擎实现本身；仅扩展自动分发池与装配顺序。
- 不删除 git 跟踪的适配器源码。
- 不做 OXR 本地部署。

## Acceptance Criteria

- [ ] PaddleOCR-VL：一本 25 页样本端到端成功；人为失败块能重试并最终落库。
- [ ] SoMark：一本 ≤300 页样本成功，页号映射正确（首尾页抽查）。
- [ ] 本地 PaddleOCR：GUI 不再出现卡片；`fallback_order` 无 paddleocr；
      `.paddlex` 模型缓存已移入回收站；应用能正常启动并回落到 xiaomi/rapid。
- [ ] Jev：脚本对正确块给高分、对 `}}}` 给低分；整页调用被拒绝。
- [ ] 现有 `tests/` 全绿。
- [ ] `CONTEXT.md` 与相关 spec 回写新引擎与坑点。
- [x] 自动分发池：GUI 勾选项含 MinerU / PaddleOCR-VL / SoMark / 讯飞；`lane_order` 为生效源，定向 `75 passed`、全量 `1129 passed`。
- [x] 云知声后期自建卡：候选可见、可注册进 `engine_map`，U2-OCR/`.../v1` 归一；定向 `98 passed`、真实卡片离线装配通过；真实 OCR 解析未跑。
