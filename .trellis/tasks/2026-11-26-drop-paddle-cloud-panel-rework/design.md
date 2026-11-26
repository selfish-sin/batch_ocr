# Design：删 PaddleOCR 云 + 并发真旋钮 + 批次面板重做

## 1. 删除清单（paddle-cloud 全链路）

保留 `core/paddleocr_adapter.py`、`core/paddleocr_worker.py`、卡片 `paddleocr`（本地中层 PP-OCRv5）——那是本地逐页链的一环，与云端无关。

| 文件 | 动作 |
| --- | --- |
| `core/paddleocr_api.py` | 删除 |
| `core/paddleocr_cloud_adapter.py` | 删除 |
| `main.py` | 删引擎构造 / `engine_map["paddle-cloud"]` / lane 装配 / 自动分发候选 / 配额打印 / 恢复入口 |
| `core/auto_dispatch.py` | 候选表去掉 `paddle-cloud`；顺位只剩 `mineru-ocr` |
| `core/engine_lanes.py` | lane→引擎映射去掉 `paddle-cloud` |
| `core/ocr_router.py` / `core/text_utils.py` / `core/database.py` | 去掉 `paddle-cloud` 特判与常量 |
| `config.yaml` | 删 `engines.paddle_cloud`；`auto_dispatch.document_order` / `lane_order` 只留 `mineru-ocr` |
| `model_cards.json` | 删卡片 `paddle-cloud`；`auto-ocr` 卡 `document_order` 改 `["mineru-ocr"]`，note 同步 |
| `gui.py` | 删 legacy 卡名、配额行「Paddle 剩余 x/20,000 页」、卡片弹窗里的别名 |
| `tests/` | `test_auto_dispatch` / `test_document_ocr` / `test_engine_lanes` / `test_cloud_engines` / `test_submission_ledger` / `test_mineru_quota` / `test_gui_key_pool` 中 paddle-cloud 用例删除或改为 MinerU |
| `CONTEXT.md` / `docs/CONTEXT_PITFALLS.md` | 当前状态与坑点表回写；历史坑点保留但标注「引擎已下线」 |

`ocr_submissions` 账本里的 `engine='paddle-cloud'` 旧记录：迁移时不再有该引擎，`_recover_cloud_submissions` 按 engine 找不到引擎即记 `lost`（已有行为），不做数据迁移。

## 2. 并发控件对齐

| 旋钮 | 后端真身 | 现状 | 改法 |
| --- | --- | --- | --- |
| 书级并行 | `config.ocr.auto_dispatch.max_lanes` → `--auto-lanes N` | 只能改配置文件 | 面板新增「书级并行」Spinbox，直接传 `--auto-lanes` |
| 云端在飞块 | 卡片 `extra.max_concurrent`（MinerU 生效） | 藏在卡片弹窗 | 面板只读展示「云端在飞块：N（来源：MinerU 卡）」，附「调整」按钮直达卡片弹窗 |
| 文件并发 | `--workers` | 生效 | 保留；文档级主引擎时提示「已强制 1」 |
| 页面级 OCR 并发 | `--ocr-workers`，`requires_single_worker` 时压回 1 | 一直可调但常被覆盖 | 主引擎为文档级时**禁用**并显示实际生效值；逐页引擎时可用 |
| 预渲染上限 | `--max-inflight`（0=自动 ocr×2） | 对文档级无意义 | **删除该 Spinbox**，由后端自动 |

面板底部固定一行「本次生效」灰字，实时显示将传给子进程的完整参数（`workers / ocr_workers / auto_lanes / 主引擎`），有覆盖时注明来源。

## 3. 批次面板布局

```
┌─ 批次 ─────────────────────────────────────────────────────────────┐
│ 输入  [目录…] [文件…] [清空]                    筛选 [PDF ▾]        │
├─ 本批设置 ─────────────────────────────────────────────────────────┤
│ 输出            │ 并发（真旋钮）              │ 生效值（只读）      │
│ ☑Markdown       │ 文件并发      [2 ▲▼]        │ 页面级OCR并发 1     │
│ ☑EPUB ☐TXT      │ 书级并行(lane) [4 ▲▼]       │  （文档级引擎强制） │
│ ☐忽略缓存       │ 云端在飞块    2  [调整…]     │ 预渲染 自动(=1×2)   │
│                 │ 每批提交  [4 本 ▾]          │ 主引擎 自动分发      │
├─ 用户清单 ───────────────────────────────┬─ 批次结果 ──────────────┤
│ 6 本 · 完成1 失败2 跳过0 剩3             │ ⬤ 运行中 1/6            │
│ 本批模型 [自动分发（云端主导） ▾]        │ ┌─────────────────────┐ │
│ [全部跟随默认] [清空清单]                │ │ ✓ 3 完成            │ │
│ ──────────────────────────────────────── │ │ ✗ 2 失败            │ │
│ ○ 启蒙辩证法…           跟随本批·自动分发 │ │ ⏭ 1 跳过            │ │
│ ○ 还原与给予…           跟随本批·自动分发 │ └─────────────────────┘ │
│ ◐ 黑格尔传…             跟随本批·自动分发 │ 额度 MinerU 4,981/5,000 │
│ ✗ 图像的肉身…   [MinerU ▾]        24/228  │ ┌ 失败 ───────────────┐ │
│ ✓ 启蒙辩证法…           跟随本批·自动分发 │ │ 图像的肉身  根因…   │ │
│                                           │ │            [重试]   │ │
└───────────────────────────────────────────┴─────────────────────────┘
│ [▶ 开始] [■ 停止] [⏸ 暂停] [⏭ 跳过]   ┊ [完成记录] [项目体检] [全书检索] │
└───────────────────────────────────────────────────────────────────┘
```

关键交互：

1. 行内下拉首项文案由「跟随默认」改为 **「跟随本批 · <本批实际模型>」**（只读文案，值仍为空），改「本批模型」时所有跟随行即时刷新——消除「上面写 A、下面写 B」的二义。
2. 行内下拉选过具体卡片时显示卡片名，行尾加「↺」恢复跟随。
3. 文档级主引擎时「页面级 OCR 并发」置灰，旁边直接写强制值，不再让用户白调。
4. 右栏失败明细从整块纯文本改为每条一行 + 「重试」按钮（复用现有单本重跑入口）。

## 4. 实施顺序（每步一个 commit）

1. `refactor(ocr): 移除 paddle-cloud 引擎与卡片`（core + main + config + model_cards + tests）
2. `fix(gui): 并发旋钮对齐真实参数`（gui.py + 生效值行）
3. `feat(gui): 批次面板重做`（布局 + 行内模型文案 + 结果卡片）
4. `docs(context): 回写引擎下线与面板变更`

## 5. 风险

- `auto_dispatch` 只剩 MinerU 一家：MinerU pending 史仍在（`pending_abort_seconds` 300s 兜底），单家时书级 lane 退化为串行，吞吐下降。面板需在「书级并行」旁注明「仅 1 家云时实际并发=1」。
- 删引擎会改变历史账本恢复行为（`paddle-cloud` 旧账记 `lost`），属预期。
- gui.py 单文件 40 万字节，改布局必须成块替换并跑 GUI 冒烟，禁止零散 sed。

## 6. 并发模型重构（2026-11-26 二次设计，用户要求「从头设计」）

### 6.1 现状为什么串不起来（决定性因素）

代码里**没有账号级的并发闸门**，只有两处局部限流，任一处放宽就会同时上传：

1. `PaddleOCRClient.parse_pdf` 用 `DocumentWindow(width=max_inflight_jobs=2, barrier)`
   把同一本书的块**两两并发提交**（`core/paddleocr_api.py:_parse_chunk` 前的 window.map）。
2. MinerU 侧 `workers = min(max_concurrent, len(chunks))`（`core/mineru_api.py`），
   `max_concurrent` 来自卡片 `extra.max_concurrent`（默认 2）。
3. 多本书由 `--workers` 与 `--auto-lanes` 并行时，**每本书各自持有一个 client 实例**，
   互相不知道对方在传同一个账号 → 上传叠加。

日志证据：21:01:48 两个 job 同秒提交；21:02:16 又两个；55 秒内 9 个 job 全部建出。

### 6.2 新模型：三层，各管一件事

| 层 | 管什么 | 参数（界面中文名） | 建议值 |
| --- | --- | --- | --- |
| 账号层 | 同一账号**同时只有一个任务在飞**（上传→等结果→落盘→下一个） | 同一账号同时上传任务数 | **1**（默认，用户要求严格串行） |
| 书层 | 同时处理几本书（跨引擎） | 同时跑几本书 | **1~2**（只剩 MinerU 一家云时 2 无收益） |
| 页层 | 本地逐页引擎的单页并发 | 本地单页识别并发 | 本地 1，网络逐页 2 |

实现方式：新增 `core/account_gate.py`，按「引擎族 + 账号标识」建进程级 `threading.BoundedSemaphore`，
在 `_submit → _poll → _download` 整个生命周期外层持有；**所有书、所有块、所有 worker 共用**。
这样 `DocumentWindow` 和 `max_concurrent` 只表达「一块内并行度」，真正的上传串行由账号闸门保证。
终态：账号闸门容量 1 时，任何时刻 JOB_URL 只收到一次 POST。

### 6.3 失败处理（配合上游随机 500）

- 单块任务 `state=failed` 且 errorMsg 带 5xx：**同一块重提交**，最多 3 次，退避 2s/5s/10s；
  内容相同再次提交会命中服务端缓存（实测第二次 `done` 仅 0s），重试成本极低。
- 连续 3 个任务失败才判引擎不可用并冷却 60s（不再单次失败就冷却）。
- 5xx 的「Client-Platform」猜想已实测否证：加 `Client-Platform: cherrystudio` 后 3 次全失败，
  不加以 3 次中 2 次成功；与成败无相关性。随机性来自服务端，只能靠重试吸收。

### 6.4 设置面板（去掉英文与黑话）

```
并发
  同一账号同时上传任务数   [1 ▾]   推荐 1：严格串行，前一个任务返回后再传下一个
  同时跑几本书             [2 ▾]   只在不同书用不同引擎时才有收益
  本地单页识别并发         [1 ▾]   仅本地引擎生效（云端整本上传，不走这里）
  ─────────────────────────────────────────────
  当前生效：串行上传=开 · 并行书=2 · 主引擎 MinerU 云
```

### 6.5 模型卡片：用户可删，内置只当「一次性模板」

- 卡片列表每行加「删除」（二次确认）；删除后记入 `model_cards.json` 的 `removed_builtins`，
  下次启动**不再自动补回**。
- `builtin` 只用于「首次安装填一份」，不是不可删。
- `auto-ocr` 这类编排卡可删，但删掉后在槽位下拉里消失（不做隐式回退）。

