# 修正云知声 OCR 模型归一与限额错误分类 - Implementation Plan

## 执行清单

1. [x] 改 `core/unisound_async_adapter.py`：`DEFAULT_MODEL` → `u2-ocr`；`normalize_model()` 保留显式模型、把 `U2-OCR/u2_ocr/u2` 归一为 `u2-ocr`；`_CODE_TO_TYPE` 加 `100110 -> quota_error`；模块 docstring 与常量注释改写为新事实 → 验证: `python -m pytest tests/test_unisound_async.py -q`
2. [x] 改 `core/extra_engines.py`：构建注释与"归一为 u2-flash"日志改中性措辞 → 验证: `python -m pytest tests/test_extra_engines.py -q`
3. [x] 改 `gui.py`：`100001`/`100105` 文案去掉"u2-ocr 需单独开通"，补 `100110` 人话提示；探针注释同步 → 验证: `grep -n "u2-flash" gui.py` 只剩显式兼容口径
4. [x] 更新 `tests/test_unisound_async.py` + `tests/test_extra_engines.py`：归一规则、`100110` 分类与冷却断言 → 验证: `python -m pytest tests/test_unisound_async.py tests/test_extra_engines.py -q`
5. [x] 提交逻辑单元①（代码+测试）→ 验证: `git diff --stat` 仅含上述代码/测试文件，`git diff model_cards.json` 无明文 Key，`git commit -m "fix(ocr): ..."`
6. [x] 1 页真实 PDF 的 `u2-ocr` 端到端实测（用户已授权 1 页额度）：上传→建任务→轮询→JSON/MD 正文 → 验证: 脚本输出 `status=Success` 且两结果文件均含正文
7. [x] 文档口径同步：`CONTEXT.md` 两处、`.trellis/spec/backend/runtime-regression-contracts.md` 两处、`docs/CONTEXT_PITFALLS.md` 追加坑点 103（不删历史） → 验证: `grep -rn "归一为 u2-flash\|权益名 U2-OCR 归一" CONTEXT.md docs/ .trellis/spec/` 无旧口径残留
8. [x] 提交逻辑单元②（文档）→ 验证: `git commit -m "docs(context): ..."`
9. [x] 全量验收：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\\verify.ps1 -Quick` + 全量 pytest → 验证: VERIFY OK + 全绿
10. [x] 更新本 `implement.md` 勾选、按 `AGENT_WORKFLOW.md` §7 归档回写 CONTEXT.md 当前状态、提交归档改动

## 切片清单

无（M1 单Agent顺序执行）。

## 验收命令速查

```bash
python -m pytest tests/test_unisound_async.py tests/test_extra_engines.py -q
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick
python -m pytest -q
```
