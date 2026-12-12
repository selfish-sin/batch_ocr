# 实施计划：TeleOCR-Parse 文档级 OCR 引擎

## 前置检查（编码前）

- [ ] 读 `research/teleocr-parse-api.md` 与 `.trellis/spec/backend/{error-handling,quality-guidelines,index}.md`。
- [ ] 确认工作树 `model_cards.json` 用户未提交的「小红书」struct 卡仍保留、未被本任务覆盖。
- [ ] Key 由用户自行放入 `.env` 的 `TELEOCR_API_KEY`（规划阶段不落盘任何明文 Key）。

## 有序清单

1. `core/teleocr_cloud.py`（新文件）
   - `TeleOCRError`（error_type/code/status_code）
   - `_classify(code, status, message)`：10000/flag、10202/10203/10903/10304、401/403/429/≥500、额度 message→quota_error
   - `TeleOCRClient.submit(base64) -> requestId`、`wait_async(requestId) -> result`；`RateLimiter(qpm=60, max_concurrent=1)`；取消探针
   - `pages_from_result(result, chunk_pages) -> (pages, errors)`：`data.words_result` array；`pages[].page_id` 0 基映射；content→text（text/title/equation/table html/image caption）；markdown 兜底
   - `TeleOCRParseEngine`：`engine_id="teleocr-parse"`、`document_level=True`、`per_page_supported=False`、`billing="pages"`、`requires_single_worker=True`；`available`/`_mark_failure`(quota→次日零点)/`take_usage`/`set_submission_sink`/`recover_document_submission`/`ocr_document`（切块 + 账本 + 1 QPS）
2. `config.yaml`：新增 `engines.teleocr`（enabled/api_key_env=TELEOCR_API_KEY/base_url/qps=1/chunk_pages/poll_interval/task_timeout/request_timeout）。
3. `model_cards.json`：visual_cards 新增 `teleocr-parse` 卡（`api_key=""`、`extra.api_key_env`、`extra.api_protocol="doc_async"`、base_url、note 注明 1 QPS/免费 5000 页）。**只加不改既有卡**。
4. `core/extra_engines.py`：import `TeleOCRParseEngine`，新增 `teleocr` 分支（照抄 somark 分支，qps 从 config/card）。
5. `main.py:_create_ocr_router`：`_extra_card_keys` 加 teleocr 映射，确保进 `engine_map`（engine_id 与 card_id 双键按实际命名对齐）。
6. `core/engine_lanes.py`：`ADAPTER_CARDS` / `ADAPTER_ENGINES` / `_BUILTIN_PROTOCOLS`(doc_async) / `_AUTO_CARD_KEY_ENV`(TELEOCR_API_KEY) / `_DOC_ASYNC_HOSTS`(api-maas.teleai.com.cn) 登记。**不动 AUTO_POOL_ORDER**。
7. `tests/test_teleocr_cloud.py`（新）：页映射、错误分类、QPS 节流、取消、Pull 轮询、空/错位结果。
8. 更新受影响既有测试（如 `test_engine_ledger_coverage.py`、`test_card_protocol.py`、`test_gui_card_keys.py`）使覆盖新卡/新引擎。
9. 归档阶段（Phase 3.3）同步 `CONTEXT.md`：索引表加 `core/teleocr_cloud.py`，当前状态刷新。

## 验证命令

```bash
cd /d/projects/batch_ocr
python -m pytest tests/test_teleocr_cloud.py -q
python -m pytest -q                          # 基线 1320 passed
git diff -- model_cards.json | grep -nE 'sk-[A-Za-z0-9_-]{10,}'   # 必须为空
python scripts/health_report.py              # 只读体检，不烧额度
```

真实样本端到端（需用户提供 Key + 小 PDF）由用户确认后执行，不冒充自动化验收。

## 风险文件 / 回滚点

- `model_cards.json`：只增卡，不碰用户未提交改动；提交前明文扫描。
- `main.py` / `engine_lanes.py` / `extra_engines.py`：新增映射，改坏会 `no_adapter` 或误判协议 → 用现有 `test_card_protocol` / `test_gui_probe_dispatch` 兜。
- 页映射错误 → 整本错页：`pages_from_result` 单测必须有错位回归用例。
- 1 QPS 漏限 → 429/封号：limiter 单测 + `max_concurrent=1`。

## task.py start 前检查

- [ ] PRD 收敛 pass 通过、design.md/implement.md 存在
- [ ] `implement.jsonl` / `check.jsonl` 各含真实条目
- [ ] 用户已审阅三件套并同意进入实现
- [ ] 当前无未解决阻塞问题
