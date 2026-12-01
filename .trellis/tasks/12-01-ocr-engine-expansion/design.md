# Design — OCR 引擎扩展

## 1. 文档级适配器契约（复用 MinerU）

新引擎与 `MinerUCloudEngine` 同接口，主流程零改动：

```python
engine_id = "paddleocr-vl" / "somark"
document_level = True
per_page_supported = False
requires_single_worker = True

def available -> bool
def ocr_image(image) -> dict          # 占位，恒返回 internal_error
def ocr_document(filepath, page_nums, assets_dir=None) -> {
    "ok": bool, "pages": {pn: md}, "errors": {pn: msg}, "engine": engine_id
}
def take_usage() -> list[dict]
```

`main.run_recognize` 的文档级分支已按此契约调用；适配器只负责「切块 → 提交 → 轮询 →
按页回填」。图片资产：`assets_dir` 非空时把返回图片落到 `<assets_dir>/images/`，
md 用 `![](images/<sha>.jpg)` 引用；本任务先支持 PaddleOCR-VL 的 markdown 图片，
SoMark 先只回文本。

## 2. PaddleOCR-VL AI Studio 适配器

- 端点：`POST https://paddleocr.aistudio-app.com/api/v2/ocr/jobs`，
  `GET .../jobs/{jobId}`；`Authorization: bearer <token>`。
- Token：`.env` 的 `PADDLE_AISTUDIO_TOKEN`；缺失时 `available=False`，不构建。
- 切块：25 页/块（社区实测比整本稳），块内 `optionalPayload` 全关（版面/去畸变/图表）。
- 重试：`state=failed` 且 `errorMsg` 含 500/503/504 → 重提同一块，最多 5 次，
  退避 2/4/8/16/32 秒；401/403 立即停；429 按 60s 退避。
- 结果：`jsonUrl` 下载 JSONL；一行一个输入文件，`layoutParsingResults[i]` 对应块内
  第 i 页；`markdown.text` 写该页；`markdown.images` 按 `assets_dir` 落盘。
- 记账：每块一条 usage（engine=`paddleocr-vl`，status ok/error，页数）。
- 页数上限 1000/文件、20000 页/日由服务端返回；本地只做 25 页切块与 429 冷却。

## 3. SoMark 适配器

- 端点：`POST https://somark.ai/api/v1/parse/sync`（≤300 页、同步）；
  超时或大文件走 `POST /parse/async` + `/parse/async_check`。
- Key：`.env` 的 `SOMARK_API_KEY`；`api_key` 放 multipart 表单。
- 切块：≤300 页/块；QPS 4 用进程内闸门（复用 `RateGate` 或 `hold_account`）。
- 结果：
  - `data.result.outputs.json.pages[]`，每页 `page_num` 从 0 开始 → `pn = page_num + 1`；
  - `blocks[]` 的 `content` 按顺序拼成该页 markdown：`type=table` 保留 HTML，
    `type=equation` 用 LaTeX（`element_formats` 指定 `table=html`、`formula=latex`）；
  - `outputs.markdown` 仅作兜底（当 pages 缺失时按整本 md 写第 1 页并报错警告）。
- 额度：`POST /usage` 可查；1108/1123 明确报错（不静默换本地）。
- 记账：每块一条 usage（页数、耗时）。

## 4. 卡片与注册点

- `model_cards.json` 增加两张 `visual_cards`（`builtin: true`）：
  `paddleocr-vl-1.6`、`somark-ocr`；`api_key` 恒空串，只写 `api_key_env`。
- `core/engine_lanes.py`：`ADAPTER_CARDS` / `ADAPTER_ENGINES` 加入两个 id；
  初版不进自动池，2026-12-01 晚追加后默认进 `AUTO_POOL_ORDER` / `lane_order`
  （GUI 可勾选/排序，`document_order` 仅旧配置兼容）。
- `core/extra_engines.py`：按 `engines.paddleocr_vl` / `engines.somark` 构建；
  卡片 `extra.engine` 覆盖 model/base_url。
- `main._create_ocr_router`：把 `paddleocr-vl-1.6` / `somark-ocr` 映射到对应引擎，
  并注册进 `engine_map`；`available=False` 时启动日志明确提示。
- 云知声后期自建卡（2026-12-01 晚）：`card_engine_id()` 按 unisound 端点/`ocr_api`
  推断 `unisound`；`extra_engines` 读卡片 `api_key_env`/`qpm`；适配器
  `normalize_model`/`normalize_base_url` 单点归一；`main` 把自定义卡 id 与
  `u2-ocr` 别名注册进 `engine_map`。
- `config.yaml`：新增两个 `enabled: true` 的段，`document_level: true` 注释；
  `lane_order` 更新为 `mineru-ocr → paddleocr-vl-1.6 → somark-ocr → xf-ocr`，
  `document_order` 仅作旧配置兼容。

## 5. Jev 块级判分

- 客户端 `core/ocr_judge.py`（或脚本内联，视复用需要）：
  - `score_block(image_bytes, text, category)` → `{prob_yes, verdict}`；
  - `score_best(image_bytes, candidates, category)` → `{best_index, scores, verdicts}`；
  - category：`text` / `formula` / `table`；table 必须 HTML。
- 硬约束：**只接受块图**；调用方必须传同一 bbox 的裁剪图与该块文本。
  整页图 + 整页文本在 `score_best` 下会把 `}}}` 选成更优（实测 0.006 vs 0.00028），
  客户端对「图片尺寸接近整页 / 文本长度远超块级」的请求直接拒绝并提示。
- 第一版只做 `scripts/jev_score.py` 试验工具：
  - 输入 `--pdf --page --bbox x0,y0,x1,y1 --text-file --category`；
  - 或 `--json` 批量 items（≤64）；
  - 输出分数与 verdict；不接主流程。
- 后续接入点（本任务不实现）：文档级适配器产出 blocks 后，逐块评分，
  `prob_yes < 0.5` 的块标记 `review_reasons`，不自动重跑。

### 5.1 决策模型前台管理（2026-12-01 用户追加）

- `model_cards.json` 新增 `judge_cards`，首卡 `jev-judge` 指向
  `https://api.modelbest.cn/v1/chat/completions` + `MODELBEST_API_KEY`。
- 模型页「决策模型」区显示卡片状态、Key 来源、阈值；支持启停、编辑
  Base URL/模型/Key 环境变量、真实测试。Key 只写 `.env`，卡片 `api_key` 恒空。
- `core.ocr_judge.judge_settings/build_judge_client` 是卡片→客户端的单一出口；
  `scripts/jev_score.py` 复用同一配置，避免 GUI 与脚本两套。
- 仍不接逐页热路径；整页调用硬拒绝。

## 6. 本地 PaddleOCR 下线

- `model_cards.json`：`removed_builtins` 加入 `"paddleocr"`（GUI 不再补回卡片）。
- `config.yaml`：`ocr.fallback_order` 改为 `["xiaomi-ocr", "rapid-ocr"]`。
- 模型缓存：`C:\Users\21886\.paddlex\official_models`（357MB）走
  `mavis-trash.cmd` 可恢复删除；删前确认无 `paddleocr_worker` 进程。
- 源码保留（C 级禁删）；`paddleocr` 仍在 `ADAPTER_CARDS` 里不影响，只是没有卡片入口。

## 7. 风险

| 风险 | 缓解 |
|---|---|
| PaddleOCR-VL 随机 500 重试仍失败 | 25 页小块 + 5 次退避；单块失败只标该块页，不整本失败 |
| 飞桨接口每日 20000 页/1000 页限制 | 每块检查响应错误码；429 冷却，不硬刷 |
| SoMark 页号 0 基映射错 | 首尾页抽查 + 单测固定 0→1 |
| SoMark 免费额度小（500/日） | 手动卡，额度不足明确报错；不自动派书 |
| Jev 被误用于整页 | 客户端硬拒绝 + 文档写明实测反例 |
| 删 `.paddlex` 影响其他项目 | 用户明确要求；走回收站可恢复；删前查进程 |

## 8. 测试计划

- `tests/test_paddleocr_vl_cloud.py`：mock 提交/轮询/失败重试/页映射/25 页切块。
- `tests/test_somark_cloud.py`：mock sync 响应，0 基页号 +1、blocks 拼接、额度错误。
- `tests/test_engine_lanes.py`：两张新卡在 `ADAPTER_CARDS` 但不在自动池。
- `scripts/jev_score.py --selftest`：合成块图正确/错误文本分数对比；整页请求被拒。
- 回归：`python -m pytest tests/ -q`。
