# 自动分发引擎（auto-ocr）— 设计

- 状态：已实现，验证中
- 日期：2026-11-26
- 关联：`CONTEXT.md`「云端文档级引擎策略」「兜底链 v3」、坑点 67/69/71

---

## 0. 一句话

新增一个**编排层引擎** `auto`：一本书进来，它按 `paddle-cloud → mineru` 的顺序挑
第一个「可用且真有产出」的云端文档级引擎；0 产出才换下一家；没用上的页交给
现有本地逐页链。用户只需要选 `auto` 一次，不用逐本选。

---

## 1. 为什么不是「某引擎的自动模式」

| 方案 | 问题 |
|---|---|
| 给 MinerU 加 `mode=auto` | MinerU 只知道自己的 Key/冷却，不知道 Paddle 云的额度；编排职责错位到适配器 |
| 在 `run_recognize` 里写 if/else 选引擎 | 识别主循环已经是三合一（文本层/文档级/逐页），再塞选型逻辑会继续膨胀，且多 lane 共享不了 |
| 新建子进程/队列调度 | 与现有单进程 lane + 命名互斥体冲突，收益不抵复杂度 |

编排层是独立类，与适配器同形（`document_level` / `ocr_document` / `take_usage`），
因此 router / run_recognize / lane 调度**一行都不用改语义**。

---

## 2. 契约

```python
class AutoDispatchEngine:
    engine_id = "auto"
    document_level = True        # run_recognize 走文档级分支（每本调一次）
    per_page_supported = False   # 逐页路径跳过它 → router 本地链接管
    requires_single_worker = True

    available: bool              # 至少一家候选可用（未冷却、有 Key）
    active_engine_id: str        # 已选 = last_engine_id；未选 = 首选可用引擎
    billing: "pages"|"chunks"    # 首选引擎的计费口径
    chunk_pages: int             # 首选引擎的单文件切块页数（Paddle 100 / MinerU 190）
    client                       # 首选引擎的 client（口径参数代理）
    last_engine_id: str          # 上一本实际出页的引擎（空 = 没拿到页）

    ocr_document(filepath, page_nums, assets_dir=None) -> {ok, pages, errors, engine, ...}
    take_usage() -> list[dict]   # 聚合候选引擎用量（它们不在 router 的兜底链里）
```

`pages` 里的页立即落库（沿用 `_document_ocr_pages` 的质量门），`engine` 是真实引擎名。

---

## 3. 数据流

```
run_recognize（pdf）
  → 文本层页先抽（不花额度）
  → pnums = 需 OCR 的页
  → ocr.document_level and ocr.primary_available
        → _apply_document_pages(db, auto, ...)
             → auto.ocr_document(filepath, pnums)
                   ├─ paddle-cloud.available? → ocr_document
                   │     ├─ 有 pages → 返回（不再试 mineru）
                   │     ├─ cancelled → 返回（不换人）
                   │     └─ 0 页 → 记 tried，试下一家
                   ├─ mineru.available? → 同上
                   └─ 全部 0 页 → {pages:{}, errors:{}, error_type:...}
             → 成功页落库，engine 名取 res["engine"]
  → 剩余 pnums（云端没返回的页）进逐页循环
        → router.ocr_image：per_page_supported=False → 跳过 auto
        → 本地链 xiaomi-ocr → paddleocr → rapid-ocr（含质量门/熔断）
  → 收尾：本地链仍失败 → 文档级兜底链（auto 模式下为空，避免整本重传第二家）
```

---

## 4. 分发规则（及其证据）

| 规则 | 依据 |
|---|---|
| 候选只含云端文档级 | 逐页 2~3 秒/页，几百页慢一个数量级；版面要自己拼（坑点 69） |
| 首选 paddle-cloud | 按页计费 20,000 页/天、实测 0.87 秒/页、有页级进度、无 pending 卡死史（坑点 69） |
| 次选 mineru | 按份 5,000 份/天、表格质量最好；但 2026-11-24 整夜 pending 且无取消端点（坑点 59/67） |
| 0 产出才换人 | 整本重传第二家 = 双倍计费；部分成功换人同样双倍（CONTEXT 云端文档级策略） |
| 不可用/冷却跳过 | 额度耗尽由适配器自己冷却到次日零点（坑点 36），编排层不复制状态机 |
| 取消不换人 | 用户点了停止还继续提交云端任务，等于白扣额度 |
| 全失败交本地链 | 缺页必须可见（page_integrity + 「⚠️ 识别失败」块），不能静默丢 |

---

## 5. 口径修正（复核发现，必须一起做）

`_document_ocr_pages` / `run_workflow` 预览原先按 `engine.engine_id` 与
`"paddle-cloud" in primary_id` 判断计费，auto 会落进错误分支：

| 位置 | 改前 | 改后 |
|---|---|---|
| 续跑提示 | `_eng_tag == "paddle-cloud"` → auto 走「按份」 | `engine.billing == "pages"` |
| 切块页数 | `engine.client.chunk_pages` → auto 无 client → 190 | `engine.chunk_pages`（代理首选引擎） |
| 状态行/事件/成功日志 | 写死 `engine="mineru"`、`"MinerU 文档级 OCR"` | 用 `res["engine"]`（`_used_tag`） |
| 批次预览 | `"mineru" in primary_id or is_paddle_cloud` → auto 判成非文档级 | `engine.billing` / `document_level` |

顺带修掉一个既存 bug：paddle-cloud 走文档级时，成功日志与事件也一直写 `MinerU`。

---

## 6. 回滚

- 用户侧：槽位改回任一具体卡片（GUI 一步）。
- 代码侧：删 auto 分支 + `core/auto_dispatch.py`，其余引擎与链路行为不变。
- 无 schema / 数据迁移 / 不可逆操作。
