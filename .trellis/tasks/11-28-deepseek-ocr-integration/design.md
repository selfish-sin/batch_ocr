# 接入 DeepSeek-OCR — Design

## 架构（复用现成适配器，零新文件）
```
config.yaml ocr.engines.deepseek (enabled/api_key_env/base_url/model/prompt/...)
        │
        ├─ core/extra_engines.build_extra_engines()
        │     └─ OpenAICompatOCREngine(engine_id="deepseek", api_key_env="SILICONFLOW_EVAL_KEY",
        │                              prompt="<image>\nFree OCR.", strip_marks=True, ...)
        │
        ├─ main._create_ocr_router()
        │     └─ _extra_card_keys["deepseek"] = "deepseek-ocr"  → engine_map 双注册
        │
        ├─ model_cards.json visual_cards += deepseek-ocr 卡（api_key="", extra.api_key_env）
        │
        └─ core/engine_lanes.py
              ├─ AUTO_POOL_ORDER += "deepseek-ocr"
              ├─ _AUTO_SPEED_WEIGHT["deepseek-ocr"] = 4.0（逐页云，与 xf 同档）
              ├─ _AUTO_CARD_KEY_ENV["deepseek-ocr"] = ("SILICONFLOW_EVAL_KEY",)
              └─ RETIRED_CARDS 保留 "siliconflow-ocr"（旧引擎），不含新卡
```

## 契约与关键点
1. **engine_id 用 `deepseek` 不用 `siliconflow`**：旧 id 在 RETIRED_CARDS / GUI retired / 历史记账里已被判死，复用会撞过滤；用新 id 干净隔离。
2. **prompt 必须显式传**：`DEFAULT_PROMPT="OCR:"` 与评测用的 `Free OCR.` 不同；配置里写 `prompt: "<image>\nFree OCR."`（YAML 双引号里 `\n` 需写成 `\\n` 或用块标量）。
3. **strip_marks=True**：即使 `free_ocr` 正常无标记，保留开关防漏（Paddle-VL 系标记污染坑点 70）。
4. **base_url**：评测用 `https://api.siliconflow.cn/v1/chat/completions`（完整端点，与 xf 卡一致），不用 `/v1`（`OpenAICompatOCREngine` 直接 POST base_url，不拼路径）。
5. **自动分发池**：`deepseek-ocr` 是逐页云，走 `AUTO_LANE_PAGE_CAP=300` + `hold_account` 闸门；权重 4.0（实测 p50 3.3s，快于 xf 4.0 的基线，但保守同档）。
6. **卡片字段**：参照 `modelbest-ocr` 卡，`builtin: true`、`type: visual`、`model_id: deepseek-ai/DeepSeek-OCR`、`extra` 带 base_url/api_key_env/rpm/max_concurrent。

## 为什么这样设计
- 不新造适配器：`OpenAICompatOCREngine` 已内建 RPM 令牌桶（防 429）、账号闸门（防多本叠加）、`strip_vl_marks`（防标记污染）、错误语义（坑点 70/77），新造等于重踩坑。
- 不改 `RETIRED_CARDS` 语义：旧 `siliconflow-ocr` 仍是退役状态（防止旧配置复活），新卡用新 id 不受影响。
- 进池但保守：`AUTO_LANE_PAGE_CAP=300` + 账号闸门 + 60s 熔断（p95 7.3s 远低于阈值），把 11-26 逐页云进池的风险压到可控。

## 数据模型
- 无 schema 变更；仅 `engine_map` 多两个键、`AUTO_POOL_ORDER` 多一项、`visual_cards` 多一张卡。

## 验证策略
- 单元：`pytest tests/test_extra_engines.py tests/test_engine_lanes.py tests/test_main_engine_selection.py tests/test_auto_dispatch.py`。
- 集成：真实 Key 走 `main._create_ocr_router` 单页（用 `_jobs/siliconflow_ocr_eval/samples/` 里已有样本），确认结果 engine=`deepseek`、文本非空。
- 安全：`git diff | grep sk-` 为空后才提交。

## 回滚形态
- 代码改动 `git revert`；卡片 GUI 删；config 段删；新 Key 留在 .env 不影响生产。
