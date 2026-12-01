# Implement — OCR 引擎扩展

> 顺序：先键与证据，再两个适配器，再下线本地 Paddle，最后 Jev 试验。
> 每个阶段单独 commit；`.env` 永不入库。

## 阶段 0：环境与键（不改代码）

- [ ] 0.1 `.env` 写入/更新：`PADDLE_AISTUDIO_TOKEN`、`SOMARK_API_KEY`；
      校验 `MODELBEST_API_KEY` 对新 Key `sk-live-...` 是否有效（`GET /v1/models`，
      只打「是否含 MiniCPM-OCR-Jev」，不打印 Key）。
      - 2026-12-01 复核：`.env` 有 `MODELBEST_API_KEY` / `SILICONFLOW_EVAL_KEY`；
        `PADDLE_AISTUDIO_TOKEN` / `SOMARK_API_KEY` **未配置**，真实样本验收因此阻塞。
- [x] 0.2 确认 `.env` 被 git 忽略：`git check-ignore .env`。
- [ ] 0.3 提示用户：飞桨 Token 已在对话中暴露，建议控制台重置后再写入。
      - 本次未写入任何暴露 Token；需用户重置后自行填入 `.env`。

## 阶段 1：PaddleOCR-VL 适配器

- [x] 1.1 新建 `core/paddleocr_vl_cloud.py`：
      `document_level=True`、`per_page_supported=False`、`requires_single_worker=True`、
      `ocr_document(filepath, page_nums, assets_dir=None)`；
      25 页切块、失败重提 5 次（2/4/8/16/32s）、429 冷却、页映射、usage。
- [x] 1.2 `core/extra_engines.py` 构建；`main._create_ocr_router` 注册
      `paddleocr-vl-1.6` → `paddleocr-vl`；`available=False` 时启动日志说明。
- [x] 1.3 `model_cards.json` 加卡片（`api_key:""`, `api_key_env:"PADDLE_AISTUDIO_TOKEN"`）；
      `config.yaml` 加 `engines.paddleocr_vl` 段。
- [x] 1.4 `tests/test_paddleocr_vl_cloud.py`：切块、失败重试、页映射、无 Token 跳过。

验证：
```bash
python -m pytest tests/test_paddleocr_vl_cloud.py -q
python main.py --help
```
- 结果：`7 passed`；路由接入用例通过。
- 真实 3 页冒烟：22.0s，页 1/2/3 均返回；第 10 页 151.9s、727 字；期间服务端
  500 重试 1 次后成功。25 页整本样本未跑。

## 阶段 2：SoMark 适配器

- [x] 2.1 新建 `core/somark_cloud.py`：sync 优先、超时走 async；
      `pages[].page_num + 1`；blocks 拼 md（table=html、formula=latex）；
      300 页切块、QPS 4 闸门、1108/1123 明确报错、usage。
- [x] 2.2 注册卡片 `somark-ocr` + `config.yaml engines.somark` + `engine_map`。
- [x] 2.3 `tests/test_somark_cloud.py`：0 基映射、blocks 拼接、额度错误、切块。

验证：
```bash
python -m pytest tests/test_somark_cloud.py -q
```
- 结果：`8 passed`。
- 真实 3 页冒烟：53.5s，页 1/2/3 均返回；`somark.ai` 对该 Key 返回 1107，
  `somark.cn` 返回 code 0，默认域名已改 `.cn`。≤300 页整本样本未跑。

## 阶段 3：本地 PaddleOCR 下线（破坏性，执行前再确认一次）

- [x] 3.1 `model_cards.json` 删除 `paddleocr` 卡片并把 `"paddleocr"` 加入
      `removed_builtins`；`config.yaml fallback_order` 改为 `["xiaomi-ocr", "rapid-ocr"]`，
      `engines.paddleocr.enabled: false`；`main._DEFAULT_FALLBACK_ORDER` 同步。
- [ ] 3.2 查进程无 `paddleocr_worker`，把 `C:\Users\21886\.paddlex\official_models`
      移入回收站（`mavis-trash.cmd`）；记录删除前后大小。
      - 已确认无 worker；缓存 357MB 仍在。用户批准后调用 Windows 回收站 API 被安全策略
        拦截（`Add-Type` 禁止），未绕过，未删除。
- [x] 3.3 启动 GUI/CLI 冒烟：卡片列表无 PaddleOCR，兜底链为 xiaomi → rapid。

验证：
```bash
python -c "import main"           # 导入不报错
python main.py --help
```

## 阶段 4：Jev 块级判分试验

- [x] 4.1 新建 `scripts/jev_score.py`：
      `--pdf --page --bbox --text-file/--text --category text|formula|table`；
      `--json` 批量（≤64）；整页尺寸请求直接拒绝。
- [x] 4.2 `--selftest`：合成块图 + 正确文本 → prob_yes ≥ 0.9；
      错误文本/`}}}` → ≤0.1；整页调用 → 拒绝。
- [ ] 4.3 用第 10/30 页真实块的截图各跑一次，把结果写进
      `research/jev-block-probe.md` 的验证段。
      - 本次用合成块图做真实 API 自测（正确 0.9975 / 错误 2.26e-05 / 整页拒绝）；
        第 10/30 页真实块截图未跑（需从 PDF 裁剪，本轮未做）。

- [x] 4.4 决策模型进前台：读写 `model_cards.json -> judge_cards`；启停/阈值/端点/
      模型/Key 环境变量可编辑，Key 只进 `.env`；测试按钮走真实 `score`；脚本复用同一卡片配置。
      真实自测：正确 `0.9975`、错误 `2.26e-05`、整页拒绝。
      2026-12-01 晚按用户反馈「前台其实没见」，从模型页深处提升为独立「决策」页签，
      模型页留「打开决策页」入口；`tests/test_judge_tab.py` + 真实 Tk 截图验证，提交 `0968156`。

验证：
```bash
python scripts/jev_score.py --selftest
```
- 结果：真实 API 自测通过，详见 `research/jev-block-probe.md`。

## 阶段 5：真实样本验收（自动分发池口径见阶段 8）

- [ ] 5.1 PaddleOCR-VL：一本 25 页样本端到端，记录耗时/页数/重试次数。
      - 已做 3 页冒烟（22s，含 1 次 500 重试）与第 10 页（727 字）；25 页整本未跑。
- [ ] 5.2 SoMark：一本 ≤300 页样本，抽查首尾页号与内容。
      - 已做 3 页冒烟（53.5s，页号 1/2/3 正确）；≤300 页整本未跑。
- [x] 5.3 自动分发池支持新增云卡（2026-12-01 晚用户追加，覆盖初版「仅手动」约束）：`lane_order` 默认 `mineru-ocr → paddleocr-vl-1.6 → somark-ocr → xf-ocr`，GUI 编辑器动态发现候选；`document_order` 仅旧配置兼容。Tk 列表实测四项全可选，定向 75 passed。

## 阶段 7：SoMark 作为 Xiaomi 前置替代（2026-12-01 用户追加）

- [x] 7.1 `config.yaml` / `main._DEFAULT_FALLBACK_ORDER` 改为 `somark-ocr → xiaomi-ocr → rapid-ocr`；短键名归一化补 `somark`，自动分发池随后在阶段 8 扩展为四卡。
- [x] 7.2 `OCREngineRouter` 新增 `early_document_fallback`：有这条链时 router 暂缓 xiaomi/rapid 逐页链，标记 `early_document_fallback_needed` 且 `local_chain_failed=False`；线程镜像与 usage/submission 收集同步带上前置链。
- [x] 7.3 `main.run_recognize` 先调 SoMark 整批救援剩余失败页，再回落到本地逐页链，MinerU 仍排最后；`_rescue_with_document_fallback` 抽 `chain/phase` 复用同一逻辑，避免重复上传。
- [x] 7.4 `tests/test_somark_fallback.py` 锁住默认顺序、router 暂缓本地链、显式前置救援链与 `_create_ocr_router` 装配；提交 `4e1124d`。

## 阶段 8：自动分发池支持新增云卡（2026-12-01 晚用户追加）

- [x] 8.1 `core/engine_lanes.py`：`AUTO_POOL_ORDER` / `AUTO_DOCUMENT_CARDS` 加入
      `paddleocr-vl-1.6` / `somark-ocr`；新增 `auto_pool_candidates(cards)` 按
      「有适配器 + 非退役 + 非本地/编排层」动态发现新增云卡；Key env 映射补齐。
- [x] 8.2 `gui.py::_auto_pool_adapters/_auto_dispatch_active` 接收当前 `cards`；
      编辑器与只读摘要都走动态候选，新增云卡可勾选并正确显示。
- [x] 8.3 `main._create_ocr_router` 以 `auto_dispatch.lane_order` 为唯一生效源，
      `document_order` 仅旧配置兼容；补 `paddleocr-vl` / `somark` 别名。
- [x] 8.4 `config.yaml` 默认 `lane_order` 扩为四家；提交 `19579d3`。
      验证：定向 `75 passed`；Tk 列表实测四卡（`mineru-ocr`、
      `paddleocr-vl-1.6`、`somark-ocr`、`xf-ocr`）；全量 `1129 passed`。

## 阶段 6：收尾

- [x] 6.1 `trellis-update-spec`：把「Jev 只能块级」「飞桨随机 500 要分块重试」
      「SoMark 页号 0 基」写进 `runtime-regression-contracts.md`。
- [x] 6.2 回写 `CONTEXT.md`：新引擎、卡片、Key 位置、坑点编号（坑点 88/89/90）；自动分发池口径按 `19579d3` 更新。
- [x] 6.3 按工作流 3.4 批量确认后提交，不 push（`8fa701d` / `0dd4c49`）。

## 验证结果（2026-12-01）

- 定向：`110 passed, 14 subtests passed`（新适配器/路由/卡片/Key 映射/旧链）；自动分发修复后 `75 passed`（`test_engine_lanes` / `test_gui_auto_dispatch` / `test_auto_dispatch` / `test_somark_fallback`）。
- 全量：`1120 passed, 63 subtests passed`（决策模型 UI 首次）→ `1121 passed`（独立「决策」页签）→ `1122 passed, 3 skipped, 63 subtests passed`（SoMark 前置替代后；3 skipped 为既有 Tk 环境跳过）→ `1129 passed, 7 warnings, 63 subtests passed`（自动分发池修复后；Quick VERIFY OK）。
- Tk 冒烟：真实窗口截图确认「决策」页签首屏可见 Jev 卡片、启用、阈值、编辑、测试；模型页「打开决策页」入口存在。
- 真实：PaddleOCR-VL 3 页 22s（500 重试 1 次）、第 10 页 727 字；SoMark 3 页 53.5s（`.cn`）；Jev 正确 0.9975 / 错误 2.26e-05。
- 破坏性：`.paddlex` 缓存未删除（安全策略拦截）。
