# pipeline-opt-mineru-parallel-title-cache - PRD

## 需求
消除两条管线里已定位的纯浪费：① MinerU 多块上传/轮询串行等待；② 结构质检门与切章对同一批标题做无缓存的全页池归一化扫描（且扫两遍）。

## 具体例子
- 给一本 372 页扫描 PDF 走 MinerU 主引擎（切 2 块），期望总云端等待 ≈ 单块等待（2 块并行），而不是 2 倍串行。
- 给一本 680 页 / 262 章词条的书跑生成管线，期望 `quality_gate` + `assemble` 的标题定位把每行 `_normalize_title` 从「条目×页×行 ×2 遍」降为「全书每行 1 次」。

## 验收标准
- [ ] `MinerUClient.parse_pdf` 多块并行（并发数可配，默认 2），单块失败仍只记 errors 不中断；返回契约 `{pages, errors}` 不变
- [ ] 并行度从 `MinerUCloudEngine(max_concurrent=…)` 接线到 client（卡片 extra.max_concurrent 已存在）
- [ ] 标题定位：同一批 page_blocks 上每行 `_normalize_title` 只算一次，`quality_gate` 与 `assemble._build_anchors` 共享缓存；匹配结果与现状逐字节一致（校验=切章 口径不变）
- [ ] `pytest tests/test_mineru_api.py tests/generation/test_quality_gate.py tests/generation/test_llm_structure.py tests/generation/test_assemble.py` 全绿
- [ ] 新增用例：多块并行并发度证明（mock 块耗时重叠）+ 缓存命中证明（normalize 调用次数）

## 不做项
- 不改 MinerU 上传契约/轮询策略/瞬时重试逻辑（坑点 22 ①）
- 不改标题匹配语义（两行拼接、目录页排除、命中判据全不动）
- 不做常驻 worker / MinerU 块并行 >2 / 块内 pipeline 化

## 影响范围
- `core/mineru_api.py`（parse_pdf 并行化）、`core/mineru_cloud_adapter.py`（max_concurrent 透传）
- `core/generation/llm_structure.py`（locate 缓存）、`core/generation/assemble.py`（共用缓存）
- 使用方：`run_recognize` 文档级分支、v2 生成管线 ④⑤

## 风险与回滚
- 风险等级：M1
- 不可逆操作：无
- 回滚方式：git revert 对应 commit；语义零变化（纯性能），缓存键随 page_blocks 内容失效
