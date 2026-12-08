# 实施计划

> 一个步骤 = 一个可独立验证的逻辑单元；每步验证通过后单独提交（commit 纪律）。
> 提交前必跑：`git diff model_cards.json | Select-String 'sk-[A-Za-z0-9_-]{10,}'` 必须为空。

## Step 1 — 协议判定函数

- [ ] `core/engine_lanes.py` 新增 `PROTOCOLS`、`_BUILTIN_PROTOCOLS`、`card_api_protocol(card)`。
- [ ] `unknown` 兜底，禁止回落 `layout_parsing`。
- [ ] `tests/test_card_protocol.py`：8 张现有卡 + `extra.api_protocol` 显式覆盖 + 未知卡 + 空卡。
- 验证：`venv/Scripts/python.exe -m pytest tests/test_card_protocol.py -q`
- 提交：`feat(engine): 新增卡片接口协议判定单一事实源`

## Step 2 — 连接测试按协议分派

- [ ] `gui._do_test_connection` 改为按 `card_api_protocol` 分派。
- [ ] 新增 `_test_paddle_card`（`GET /jobs/<fake>`）与 `_test_somark_card`（`POST /usage` 表单）。
- [ ] 新增 `_test_orchestrator_card`：列池内引擎 + 协议 + 就绪状态，零网络。
- [ ] `unknown` 分支给可执行提示（教用户填 `extra.api_protocol`）。
- [ ] 抽纯函数 `probe_plan(card) -> (kind, endpoint)` 供单测，GUI 只负责渲染。
- 验证：`pytest tests/test_gui_probe_dispatch.py tests/test_gui_unisound_probe.py -q`
- 人工：GUI 对 paddleocr-vl / somark / auto-ocr 各点一次连接测试
- 提交：`fix(gui): 连接测试按接口协议分派，修复 paddleocr-vl/somark 误报`

## Step 3 — 判分协议自洽

- [ ] `core/ocr_judge.py` 新增 `JEV_NATIVE_MODELS` + `resolve_judge_mode(model, declared) -> (mode, source)`。
- [ ] `judge_settings` 接入（新增 `mode_source` 键，不改既有键）。
- [ ] `build_judge_client` 在 `auto_downgrade` 时 WARN 一次。
- [ ] `gui._set_card_model`：判分卡写 `extra.mode`；卡片行显示 `协议=…`。
- [ ] `tests/test_judge_mode.py`：四个分支 + GUI 写卡断言（沿用 `tests/test_judge_tab.py` 的 monkeypatch 手法）。
- 验证：`pytest tests/test_judge_mode.py tests/test_ocr_judge.py tests/test_judge_tab.py -q`
- 提交：`fix(judge): 判分协议按模型能力自洽，修 Jev 对通用 VLM 的无效调用`

## Step 4 — 卡片数据修复

- [ ] `jev-judge`：`extra.mode=generic`。
- [ ] `page-review`：`mimo-v2.6-flash` / `tokenrhythm.studio/v1/chat/completions` / `TOKENRHYTHM_API_KEY`。
- [ ] `ModelVerse` 结构层 `base_url` → `https://api.modelverse.cn/v1`。
- [ ] 8 张视觉卡补 `extra.api_protocol`。
- [ ] `api_key` 全部保持空串。
- 验证：`pytest tests/test_page_review.py -q`；`health_report.py --probe` 全 OK
- 提交：`chore(models): 修复判分/复核卡协议与孤儿引用`

## Step 5 — 配置自检

- [ ] `scripts/health_report.py` 新增 `check_card_protocols` 组（只读、零网络）。
- [ ] 覆盖：协议可判定 / 有适配器 / key_env 可解析 / 判分协议自洽 / 复核卡引用未失效。
- [ ] `tests/test_health_report.py` 补对应断言（含"故意做坏一张卡"的反例）。
- 验证：`pytest tests/test_health_report.py -q`；`python scripts/health_report.py`（不带 --probe）
- 提交：`feat(health): 体检新增卡片协议自洽检查`

## Step 6 — 收尾

- [ ] 全量 `pytest` 通过。
- [ ] CONTEXT.md 更新：`gui.py` 连接测试条目、`core/engine_lanes.py` 新增协议函数、`core/ocr_judge.py` mode 推断、`scripts/health_report.py` 新增检查组。
- [ ] `docs/CONTEXT_PITFALLS.md` 补一条坑点：**「连接测试兜底 layout_parsing」**——未知协议不得默认成同步接口。
- [ ] 归档任务，同步 CONTEXT.md 当前状态块。

## 回滚点

| 步骤 | 回滚方式 |
|---|---|
| Step 1-3 | 单 commit revert，无数据依赖 |
| Step 4 | `git checkout -- model_cards.json`（改前先把现有未提交改动单独提交，避免混入） |
| Step 5 | 删掉检查组函数即可，不影响运行期 |

## 风险

- `gui.py` 是 11019 行的单文件，改动必须控制在 `_do_test_connection` 附近，避免牵动布局代码。
- `judge_settings` 被 `main.py`、`gui.py`、`scripts/jev_score.py` 共用，新增键只能加不能改语义。
- 现有工作树有未提交的 `model_cards.json`（日日新层）与未跟踪任务目录，Step 4 前先处理干净。
