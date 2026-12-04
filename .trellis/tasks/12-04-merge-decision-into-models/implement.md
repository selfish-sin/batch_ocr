# 执行计划：合并决策模型到模型管理页

## 前置检查

- 读 `CONTEXT.md`、`design.md`、`prd.md`、`.trellis/spec/backend/{index,error-handling,quality-guidelines,runtime-regression-contracts}.md`。
- codegraph explore 已做：无现成解引用实现；`judge_settings` 5 处调用、`load_struct_layers` 9 处调用需保持签名不变。
- 基线：`python -m pytest tests/ -q` → 1184 passed（改前跑一次确认）。
- Key 红线基线：`git diff model_cards.json | grep -E 'sk-[A-Za-z0-9_-]{10,}'` 应为空。

## 有序步骤（每步一个 commit）

### 步骤 1：core 解引用（无 UI 变化）

1. 在 `core/ocr_judge.py` 新增 `resolve_card_ref(card, cards)`：按 design.md 契约实现，含 `model_id`/`model` 双写、ref 失效静默回落、不修改原卡。
2. `judge_settings(cards)`：取到 `card` 后先 `card = resolve_card_ref(card, cards)`，其余逻辑不变。
3. `core/page_review.py`：`review_card()` 保持；`review_settings()` 内对 `card` 调 `resolve_card_ref(card, cards)`（注意 `cards` 参数可能为 None，函数需容忍）。
4. 测试 `tests/test_decision_models.py` 新增 3 例：
   - ref 命中时三要素来自结构层卡、用途参数来自 judge 卡；
   - 卡上显式字段覆盖引用值；
   - ref 失效 / 被引用层 disabled → 回落卡自身字段。
5. 跑 `python -m pytest tests/test_decision_models.py tests/test_ocr_judge.py tests/test_page_review.py -q`。
6. commit：`refactor(judge): 判分与复核卡支持显式引用结构层连接配置`。

### 步骤 2：GUI 界面合并（数据契约不变）

1. `gui.py:1990` 删除 `tab_decision` 注册；`gui.py:7816-7823` 删除跳转块。
2. `gui.py:7714 _build_model_tab()`：把 `_build_judge_section(tab)` / `_build_review_section(tab)` 插到 `_build_struct_section(tab)` 之前（第一屏可见）；两方法内部 `tab` 用传入参数即可（此时传的是 `tab_model`）。
3. `_build_decision_tab()` 与 `self.tab_decision` 相关引用清理：搜索 `tab_decision` 全部出现处，逐一处理（含 `gui.py:3823` 附近的事件绑定、其他分支）。
4. 更新 `tests/test_judge_tab.py`：断言改为「无决策页签、控件挂在模型页下」；`_judge_body` / `_review_body` 归属断言改为 `app.tab_model`。
5. 跑 `python -m pytest tests/test_judge_tab.py tests/test_gui_card_keys.py -q`，并做一次真实 Tk 截图确认第一屏可见（沿用 `output/logs/` 下的截图脚本）。
6. commit：`refactor(gui): 决策配置并入模型页并取消独立页签`。

### 步骤 3：GUI 编辑器引用下拉

1. `_edit_judge_card()` / `_edit_review_card()` 增加「引用模型池卡」下拉：`values` 来自 `_struct_layers()`，显示 `name (model)`，存 `id`。
2. 新增 `_struct_layer_choices()` 返回 `[(id, label)]`，并为结构层新建/编辑补 `id`（缺失时生成，用 `uuid.uuid4().hex[:8]`，前缀 `llm-`）；保存时写回层卡，不动 Key。
3. 选择引用后：写 `card["ref"]`，清空本地 `base_url` / `model_id` / `api_key_env` 输入框并禁用；「取消引用」按钮恢复手填。
4. 两个编辑器保存时调用 `_scrub_card_keys()` → `_save_cards()`，禁止明文 Key。
5. `_render_judge_section()` / `_render_review_section()` 用 `resolve_card_ref` 显示来源；加 VLM 提示文案。
6. 测试：在 `tests/test_judge_tab.py` 或新测试里覆盖「下拉选项来自结构层」「保存 ref 后显示来源」。
7. 跑 `python -m pytest tests/ -q` 全量。
8. commit：`feat(gui): 判分与复核编辑器支持引用模型池卡`。

### 步骤 4：文档回写与归档

1. 更新 `CONTEXT.md`：当前状态、文件索引（新增 `resolve_card_ref`）、坑点（VLM 与文本模型区分、ref 失效回落）、功能状态（决策页已合并）。≤300 行。
2. 更新 `task.json` 的 `dev_type: M1`、`scope`、`description`。
3. commit：`docs(context): 回写决策模型合并与引用解析`。
4. 走 `/trellis:verify-change` 与 `/trellis:archive-change`。

## 验证命令

```bash
# 改前基线
python -m pytest tests/ -q

# 每步定向
python -m pytest tests/test_decision_models.py tests/test_ocr_judge.py tests/test_page_review.py -q
python -m pytest tests/test_judge_tab.py tests/test_gui_card_keys.py -q

# 全量
python -m pytest tests/ -q

# Key 明文复检
git diff model_cards.json | grep -E 'sk-[A-Za-z0-9_-]{10,}'
```

## 风险文件 / 回滚点

- `gui.py`（10717 行大文件，改动点多）：严格按步骤 2/3 分开提交，每步跑定向测试。
- `core/ocr_judge.py` / `core/page_review.py`：签名不变，只加解引用一层。
- 回滚：按 commit 逆序；旧文件无 `ref` 天然兼容，无需数据迁移。

## 未验证项（需用户参与）

- 真实 OpenAI 兼容端点拉模型列表、真实 VLM 判分/复核调用（需用户 Key 与额度）。
- GUI 实际观感：合并后第一屏是否真的看得到两块——需真实截图确认。
