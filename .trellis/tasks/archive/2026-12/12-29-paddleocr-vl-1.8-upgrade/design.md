# Design — PaddleOCR-VL 1.8 升级

## 边界与契约

- 服务端契约不变：仍是 `POST https://paddleocr.aistudio-app.com/api/v2/ocr/jobs`，`model="PaddleOCR-VL-1.8"`，`optionalPayload` 三个开关与 `layoutParsingResults` 结果结构保持原样。因此 `core/paddleocr_vl_cloud.py` 只改 `DEFAULT_MODEL` 与文档说明，不动请求/解析/重试/账本逻辑。
- 引擎内部 id 不变：`paddleocr-vl`（落库统计与 `RECOVERABLE_SUBMISSION_ENGINES` 依赖它），卡片 id 由 `paddleocr-vl-1.6` 升为 `paddleocr-vl-1.8`。

## 单一事实源与兼容策略

在 `core/engine_lanes.py` 定义唯一的旧 ID 兼容表与归一化函数：

```python
LEGACY_CARD_IDS = {"paddleocr-vl-1.6": "paddleocr-vl-1.8"}

def canonical_card_id(cid: str) -> str: ...
```

各消费点统一先归一化，避免各处各写一份 `if cid in (...)`：

| 位置 | 变更 |
|---|---|
| `core/engine_lanes.py` | `AUTO_POOL_ORDER` / `AUTO_DOCUMENT_CARDS` / `ADAPTER_CARDS` / `_BUILTIN_PROTOCOLS` / `_AUTO_CARD_KEY_ENV` 全改 1.8；`card_api_protocol` / `auto_card_ready` / `auto_pool_cards` / `auto_is_document_level` 等入口按 `canonical_card_id` 归一化，旧+新同现去重 |
| `core/ocr_chains.py` | `CARD_ALIASES["paddleocr-vl"]` → `paddleocr-vl-1.8`；`_CARD_ENGINE_IDS` 同时登记新旧 ID → `paddleocr-vl`；`load_chain_config` / `resolve_chains` 消费配置 ID 时归一化 |
| `core/extra_engines.py` | `_card_override` 用 `canonical_card_id` 匹配卡片（旧卡或新卡都能提供 base_url/model/qpm 覆盖） |
| `main.py` | `_extra_card_keys["paddleocr-vl"]` → `paddleocr-vl-1.8`；`engine_map` 同时注册旧 ID 别名指向同一引擎实例，兼容历史 `slots.ocr` / `lane_order` |
| `gui.py` | 探针分派、卡片 Key 环境变量、内置卡模板升级到 1.8，并按 `canonical_card_id` 判旧 ID |
| `scripts/health_report.py` | 卡片存在性判定按 `canonical_card_id` 归一化；保留退役卡精确匹配（不把 1.8 误报为退役 `paddleocr`） |
| `model_cards.json` / `config.yaml` | 卡片 id/name/model_id、模型配置与 `lane_order` 升到 1.8 |

## 取舍与风险

- 不写自动迁移脚本修改用户历史 DB/配置：旧 ID 通过别名解析，用户配置原样可用；`config.yaml` 中的 `lane_order` 直接改到 1.8，GUI 保存后落新 ID。
- 不开启 `useLayoutDeform`：1.8 默认关闭，开启需真实样本验证形变阈值，避免在未实测时改变识别行为。
- 现有工作树有用户未提交的 `model_cards.json` 改动（移除 opencsg 结构层）；提交时只暂存本任务相关 hunk，不触碰该改动，也不把它混入提交。
- 验证全部离线：不消耗 PaddleOCR 每日页数额度；真实 1.8 在线解析效果需用户 Token 实跑确认。
