# 文档级上传窗口 · 清单按书选模型 · 书级暂停 — 设计文档

- 状态：Draft（待评审，未动代码）
- 日期：2026-11-26
- 关联：`.trellis/tasks/2026-11-25-multi-batch-parallel/HANDOFF.md`
- 已确认决策：
  1. **单进程 lane 调度**（不按引擎拆子进程）
  2. **书级暂停粒度**（一本书全部块跑完才停）
  3. **同一本书的两个块**共享上传窗口，书没传完不碰下一本

---

## 0. 一句话结论

同一云端账号任一时刻最多 **2 个文档块**在飞；这 2 个都返回并落库后，才提交**同一本书**的下一组块；一本书的全部块完成后，才轮到下一本书。暂停只在**书边界**生效，已提交的块不打断。

---

## 1. 背景与根因

### 1.1 用户看到的现象

选择 `PaddleOCR 云（文档级 / PP-StructureV3）· 20,000 页/天` 后，任务“不停一直往上交”，担心触发云端并发限制。

### 1.2 代码事实

| 层 | 现状 | 位置 |
|---|---|---|
| 单本书内部 | 块是串行的：切块 → 提交 → 轮询 → 下载 → 下一块 | [paddleocr_api.py](file:///d:/projects/batch_ocr/core/paddleocr_api.py#L124-L147) |
| 书与书之间 | 没有按账号的上传闸门；`requires_single_worker` 只看**主引擎** | [main.py](file:///d:/projects/batch_ocr/main.py#L2863-L2873)、[ocr_router.py](file:///d:/projects/batch_ocr/core/ocr_router.py#L430-L437) |
| 兜底位 | 主引擎是 `xf-ocr` 时，Paddle 云在 `document_fallbacks`；两本书可同时进入兜底并上传同一账号 | [main.py](file:///d:/projects/batch_ocr/main.py#L923-L954) |
| GUI 判定 | 只把 `mineru` 当文档级，`paddle-cloud` 未纳入 | [gui.py](file:///d:/projects/batch_ocr/gui.py#L3457)、[gui.py](file:///d:/projects/batch_ocr/gui.py#L5801) |
| 并发归属 | 没有“按账号”的进程内/跨进程互斥 | 无 |

### 1.3 根因

不是 Paddle 客户端没等，而是**没有账号级上传窗口**：主引擎、兜底、多批次、续跑，任何调用方都能各自提交，互不知情。

---

## 2. 目标与非目标

### 2.1 目标

1. **窗口**：同一账号同时最多 2 个文档块；一批 2 个都返回并落库后，才提交下一批。
2. **书原子**：一本书的全部块完成前，不开始下一本。
3. **按书选模型**：用户清单每行可选 OCR 卡片；默认跟随模型页签槽位。
4. **不冲突才并行**：不同账号/不同逐页引擎可并行；同账号共享窗口、串行。
5. **暂停/继续**：书边界暂停，不打断已提交的云端作业，不重传已完成块。
6. **放行条件**：当前书最后一块返回并写入 DB 即放行下一本；**不等本地出书**（出书走独立输出池，不占云端窗口）。

### 2.2 非目标

- 一本书内部混跑多个引擎、页级切换引擎。
- 动态负载均衡、按实时延迟自动调窗口。
- 修改现有兜底链顺序（`core/ocr_router.py` 的 813+ 测试锁定）。
- 修改额度口径（Paddle 按页 20,000/天；MinerU 按块计份）。
- 用暂停替代停止：停止仍是强杀，会丢失在飞任务。

---

## 3. 术语与不变量

| 术语 | 定义 |
|---|---|
| 块（chunk） | 一次云端提交的 PDF 片段；Paddle ≤100 页/块，MinerU 190 页/块 |
| 窗口（window） | 按**账号**计的并发槽位，默认 2 |
| 书原子（book atomic） | 一本书的块队列未全部完成，不提交下一本的任何块 |
| lane | 单进程内的执行通道；文档 lane 一次一本书，逐页 lane 可多本 |
| 暂停安全点 | 书边界：当前书最后一块落库后、下一本开始前 |
| 账号（account） | 卡片到账号的映射；同账号的卡片共享窗口（如未来多张卡共用同一 Paddle token） |

**不变量**

1. 同账号在飞块数 ≤ `max_inflight_jobs`（默认 2）。
2. 一本书未完成，不提交另一本书的块。
3. 已提交的云端块必须走完“提交 → 轮询 → 下载 → 写页”，暂停/继续不打断。
4. 暂停期间不产生任何新提交。
5. 放行下一本只看“本书块全部完成”，不看本地输出是否完成。
6. 所有 DB 写仍走 `Database._exec`；不新开连接。

---

## 4. 总体架构

```
main.py
├─ RouterRegistry                 # 每张卡一个 router，本地引擎共享单例
├─ LaneScheduler                  # 单进程内按卡片分 lane
│  ├─ doc lane: paddle-cloud      # 一次一本书
│  ├─ doc lane: mineru            # 一次一本书
│  ├─ page lane: xf-ocr           # 可多本（受 batch.max_workers / lane 并发）
│  ├─ page lane: siliconflow      # 可多本
│  ├─ page lane: xiaomi-ocr       # 本地，多 lane 共享
│  ├─ page lane: paddleocr        # 本地，多 lane 共享
│  └─ page lane: rapid-ocr        # 本地，线程独立实例
├─ DocumentWindow(account)        # 账号级：book_lock + chunk_semaphore(2)
├─ PauseController                # .pause_signal，书边界检查
└─ OutputPool                     # run_output 独立线程池，不占云端窗口
```

关键点：

- **不拆子进程**：避免同输出目录互斥、多进程写库、结算页汇总这些历史坑。
- **文档引擎不跨线程**：文档 lane 单线程执行，满足 MinerU/Paddle 客户端非线程安全的前提。
- **本地引擎共享**：`xiaomi`/`paddleocr` 全进程一份；`rapid` 按 lane 线程独立实例（沿用 `_thread_local_ocr_router` 的思路）。
- **兜底救援也走窗口**：逐页 lane 触发 `_rescue_with_document_fallback` 时，同样向账号窗口申请，防止两条逐页 lane 同时向同一 Paddle 账号救援。

---

## 5. 详细设计

### 5.1 文件 → 引擎解析

优先级（从高到低）：

1. `--file-engines <manifest.json>` 中该文件的 `card_id`
2. DB `files.ocr_card`（续跑/重跑沿用用户上次选择）
3. `--primary` / `--ocr-card`
4. `model_cards.json` 的 `slots.ocr`

路径统一规范化：`os.path.normcase(os.path.abspath(path))`；manifest 里找不到的文件走默认。

**预检**：启动前一次性校验所有被选卡片存在且可构建；缺失 Key 的卡片给出警告（不静默改默认），文档级卡片缺 Key 时警告“选它的书将整本走本地兜底”。

### 5.2 单进程 lane 调度

```
resolve(files) -> [(path, card_id)]
group_by_card() -> {card_id: [path...]}   # 保留原始顺序
for each group:
    if card.document_level:
        lane_workers = 1                  # 一次一本书
    else:
        lane_workers = min(batch.max_workers, lane.max_books)
    start lane thread(s)
```

- 每组一个 lane；lane 内按原清单顺序取书。
- 文档 lane：`run_recognize` → 把 `run_output` 投递到 `OutputPool` → 立即取下一本（不等待出书）。
- 逐页 lane：现有 `ThreadPoolExecutor(workers)` 逻辑保留；每个线程用该卡 router 的线程镜像。
- 全局进度：总页数不变，按“书完成”更新；DB 写入由 WAL + `threading.Lock()` 串行。

### 5.3 账号窗口（核心）

```python
class DocumentWindow:
    def __init__(self, account: str, max_inflight: int = 2,
                 mode: str = "barrier"): ...
    # 书级独占：同账号一次只允许一本书进入
    @contextmanager
    def book(self): ...
    # 块级窗口：在 book 内使用，最多 max_inflight 个在飞
    def map(self, chunks, fn): ...
```

- **book()**：进程内 `threading.Lock`（按 account）；跨进程用 Windows 命名互斥体（P3，默认开启与否见 7.3）。
- **map()**：
  - `barrier`（默认）：把 chunks 按 `max_inflight` 分组；每组提交后 `as_completed` 等齐，再下一组。
  - `sliding`（可选）：`ThreadPoolExecutor(max_workers=max_inflight)` 跑全部 chunks，一个完成自动补一个。
- 同一本书的块只在本 book 上下文内提交，保证“书原子”。
- 兜底救援：`_rescue_with_document_fallback` 也先 `window.book()`，再 `map()`；因此救援书与主文档书在同账号下串行，不混跑。

### 5.4 PaddleOCRClient 改造

文件：[core/paddleocr_api.py](file:///d:/projects/batch_ocr/core/paddleocr_api.py#L91-L147)

新增参数：

```python
PaddleOCRClient(
    ...,
    max_inflight_jobs: int = 2,
    window_mode: str = "barrier",      # barrier | sliding
    stop_check=None,                   # 每批/每块提交前询问账号是否仍可用
)
```

`parse_pdf` 流程：

1. `submissions_this_call` 改为加锁累加（多块并发）。
2. 生成 chunks；`window_mode == "barrier"` 时按 2 个一组。
3. 每组：
   - 提交前调用 `stop_check()`；返回 `False` 时把剩余块标记为 `cooldown`，不再提交。
   - 并发执行 `_parse_chunk`（沿用 MinerU 的 `ThreadPoolExecutor + as_completed` 模式）。
   - 结果由主线程合并，worker 不共享写。
4. 单块失败只记该块页面的 `errors`；其他块继续。
5. `quota_error` / `auth_error` / `missing_api_key` 命中后：**停止提交剩余块**，剩余页统一记同类型错误，避免每块都去撞 429。
6. 临时块 PDF 由 `_build_chunk_pdf` 生成；沿用 MinerU 的“每块独立临时文件”约定，退出时统一 `_safe_remove`。

注意：`_build_chunk_pdf` 内部用 fitz；沿用 MinerU 的既有并发方式（每 worker 独立打开/保存），不跨线程共享 `fitz.Document`。

### 5.5 MinerU 对齐

- MinerU 已有 `max_concurrent`（默认 2）与 `_chunk_ranges` 并发，语义与窗口一致。
- 新增可选的 `window_mode`；默认保持 `sliding`，不改变现有行为。
- 纳入同一个 `DocumentWindow(account="mineru")`，保证 Paddle 与 MinerU 各自窗口独立。
- Key 池轮换逻辑不动；`quota_error` 换 Key 的既有规则不动。

### 5.6 书原子与“放行下一本”

```
文档 lane:
  取书 A
  window.book():
      window.map(chunks(A), submit_poll_download)
      写页落库
  书 A 完成 → 投递 output(A) 到 OutputPool → 取书 B
```

- 放行条件 = `window.map` 全部返回 + 成功页写 DB；**不等待 OutputPool**。
- 若本书有失败页：现有本地逐页链/兜底仍在该书内完成；完成后同样放行下一本。
- 若窗口内某块 quota：剩余块标记 quota_error，成功块照常落库；该书结束，下一本开始时会因账号冷却直接走本地链（现有 `available` 语义）。

### 5.7 暂停 / 继续

**控制面**

- 文件：`<output>/.pause_signal`（与 `.skip_signal` 同机制）。
- GUI 写入/删除；main 在书边界轮询（500ms~1s）。
- 启动时清理陈旧的 `.pause_signal`（与 skip 清理同处），避免下一批莫名停住。
- 停止时 GUI 删除 pause 文件。

**语义**

| 事件 | 行为 |
|---|---|
| 点暂停（运行中） | 所有 lane 进入 `pausing`；当前书剩余块继续跑完；到“下一本开始前”停住 |
| 当前书完成 | 写出 DB；`OutputPool` 继续跑（本地出书不受暂停影响，除非用户要求全停） |
| 暂停期间 | 不提交任何新云端块；不推进 `task_timeout` / `pending_abort` 计时 |
| 点继续 | 删除信号文件；lane 从下一本继续；已完成书/块不重传 |
| 点停止 | 走现有强杀；暂停状态一并清理；在飞云端任务可能成为孤儿（与现状一致，文档明示） |
| 进程崩溃 | 下次启动清 pause 信号；`files.ocr_card` 保留；文档级续跑按剩余页重新切块提交（既有成本） |

**状态输出**

- `[STATUS] stage="暂停"`：已到安全点，真正停住。
- `[STATUS] stage="暂停中"`：已收到请求，等待当前书完成。
- `[STATUS] stage="继续"`：恢复。
- GUI 心跳在暂停期间显示“已暂停”，不得判为卡死。

**粒度**

- 固定 `book`。`wave`（一批 2 块跑完就停）仅作为未来可选项，默认不启用，避免与“书必须传完”冲突。

### 5.8 按书选模型（GUI）

**用户清单行**（[gui.py](file:///d:/projects/batch_ocr/gui.py#L3141-L3173)）：

```
[状态图标] 书名 ………………………… [模型下拉 ▾] [进度] [×]
```

- 下拉选项：`跟随默认（<当前槽位名>）` + 所有 visual cards。
- 默认：跟随模型页签的 OCR 槽位；用户改过则固定为该卡。
- 运行中禁用下拉（批次已交给子进程）。
- 行内显示短名；tooltip 显示“文档级/逐页 · 本地/云 · 账号 lane”。

**批量操作**

- 标题行右侧加“本批模型”下拉（等价于模型页签槽位），只影响仍为“跟随默认”的行。
- 可选“全部跟随默认”按钮，一键清除行级覆盖。

**冲突提示**

- 同账号的多个卡片：提示“共享上传窗口，串行执行”，允许选择。
- 同账号在两个 GUI 批次：沿用现有 `_batch_engine_conflict`，把 `paddle-cloud` 纳入文档级判定。
- 同一本书不可能同时属于两个 lane（按路径去重，启动前校验）。

**GUI → 子进程**

- `_build_process_cmd` 生成临时 manifest（`output/logs/.engine_map_<batch_id>.json` 或系统临时目录），传 `--file-engines`。
- 命令日志里保留 manifest 路径，便于复现。
- 续跑时若 manifest 已删除，main 从 `files.ocr_card` 恢复。

### 5.9 数据模型

`files` 表新增（走 `_migrate_tables`，[database.py](file:///d:/projects/batch_ocr/core/database.py#L133-L176)）：

```sql
ocr_card TEXT   -- 用户为该文件选择的卡片 id；NULL = 跟随批次默认
```

新增方法：

```python
def set_file_engine(self, file_id, card_id): ...
def get_file_engine(self, file_id) -> str | None: ...
```

- `add_file` 不感知卡片；main 在批次登记/识别入口写入。
- `INSERT OR IGNORE` 的老记录保持 NULL，回退默认。
- 索引不新增（按 id 查询）。

### 5.10 CLI 契约

```
python main.py --input <dir> --output <out> \
  --file-engines <manifest.json> \
  [--pause-granularity book] \
  [--workers N] ...
```

`manifest.json`：

```json
{
  "version": 1,
  "default": "xf-ocr",
  "files": {
    "D:/books/a.pdf": "paddle-cloud",
    "D:/books/b.pdf": "xiaomi-ocr"
  }
}
```

- 未知卡片 / 非法 JSON：启动失败，退出码 2，不处理任何文件。
- 缺失文件条目：走 `default`。
- 不传 `--file-engines`：完全等价现状（单卡批次）。

### 5.11 配置

```yaml
ocr:
  lanes:
    enabled: true                 # false = 回退旧行为（单卡、无窗口）
    accounts:
      paddle-cloud: paddle-main   # 卡片 → 账号 lane；同账号共享窗口
      mineru: mineru-main
    defaults:
      max_inflight_jobs: 2
      window_mode: barrier        # barrier | sliding
    paddle-cloud:
      max_inflight_jobs: 2
      window_mode: barrier
    mineru:
      max_inflight_jobs: 2
      window_mode: sliding        # 保持现状
batch:
  pause_granularity: book
```

- 缺省用内置默认；配置损坏按默认并 warning，不阻断启动。
- 不改 `core/ocr_router.py` 的兜底链顺序。

### 5.12 错误与止损

| error_type | 窗口内行为 |
|---|---|
| `quota_error` (429) | 立即停止提交剩余块；剩余页记 `quota_error`；账号冷却到次日零点（现有逻辑） |
| `auth_error` / `missing_api_key` | 同上；账号标记不可用，本次运行不再尝试 |
| `timeout` | 单块失败；剩余块**不再提交**（账号疑似拥堵），由适配器冷却；该书失败页走本地链 |
| `rate_limited` / `server_error` / `network_error` | 单块失败；剩余块可继续（若 `stop_check` 判定账号仍可用） |
| `cancelled` | 不冷却；窗口正常释放 |
| `task_failed` / `invalid_response` | 单块失败；剩余块继续 |

关键新增：`stop_check` 在每组/每块提交前询问适配器 `available`，避免“cooldown 已置位但本书剩余块继续盲传”。

### 5.13 日志与可观测

- 批次开始：打印每个账号的窗口配置（`account=..., max_inflight=2, mode=barrier`）。
- 每次提交：`[云端] 账号=paddle 提交块 3/10（书《X》）`。
- 每组等待：`[云端] 等待 2 个块返回（书《X》）`，GUI 显示“云端解析中”而不是“又在上传”。
- 暂停：`[PAUSE] 请求已收到，等待当前书完成` / `[PAUSE] 已暂停，已完成 N 本`。
- 用量：沿用 `_flush_ocr_usage`，按块/页记账；窗口不改变记账口径。

---

## 6. 冲突矩阵

| 选择组合 | 是否允许 | 执行方式 |
|---|---|---|
| 两本书都选 `paddle-cloud` | 允许 | 同账号，书串行；每本书内 2 块一组 |
| 书 A `paddle-cloud` + 书 B `mineru` | 允许 | 两个账号窗口独立，可并行 |
| 书 A `xf-ocr` + 书 B `siliconflow` | 允许 | 两个逐页 lane 并行；各自限额 |
| 书 A `xf-ocr` + 书 B `xiaomi-ocr` | 允许 | 本地引擎共享，内部排队 |
| 书 A `paddle-cloud` + 书 B `paddle-cloud` 在不同 GUI 批次 | P3 前依赖 GUI 闸门；P3 后命名互斥拦截 | 同账号只允许一个批次 |
| 同一本书出现在两个清单/两个批次 | 禁止 | 启动前路径去重 + 输出目录互斥 |
| 同一本书内混跑不同引擎 | 不在目标内 | 不支持 |

---

## 7. 兼容、迁移与回滚

### 7.1 兼容

- 不传 `--file-engines`、`ocr.lanes.enabled=false` 时，行为与现状一致。
- `--workers` 语义：逐页 lane 内并发；文档 lane 恒为 1 本书。
- `requires_single_worker` 仍保留，但不再用它一票否决整批 `workers`（由 lane 策略接管）；若关闭 lanes，恢复旧逻辑。
- 现有 `tests/test_ocr_router.py`、`test_batch_parallel.py` 等不得改断言来“适配”；新增行为用新测试覆盖。

### 7.2 迁移

- `files.ocr_card` 自动 ALTER，老库无损。
- 旧批次记录 `ocr_card=NULL`，按默认卡处理。
- 旧 manifest 不存在时不影响启动。

### 7.3 回滚

- `ocr.lanes.enabled: false` → 回到“单主引擎 + 现有兜底”路径；`files.ocr_card` 保留但不生效。
- 新代码按模块隔离：`core/engine_lanes.py` 可整体不导入。
- 不修改既有 DB 列语义，回滚无需数据修复。
- 跨进程命名互斥（P3）单独开关 `ocr.lanes.cross_process_lock`，默认关闭，验证后再开。

---

## 8. 测试计划

### 8.1 单元测试（不联网）

| 测试 | 断言 |
|---|---|
| `test_document_window_barrier` | 提交 3 块、窗口 2：第 3 块在第 1/2 块都返回后才提交；同时在飞 ≤2 |
| `test_document_window_book_atomic` | 书 A 未完成时，书 B 的提交函数从未被调用 |
| `test_window_quota_stops_remaining` | 第 1 块 429 后，剩余块不再提交，均记 `quota_error` |
| `test_window_timeout_stops_remaining` | timeout 后 `stop_check` 返回 False，剩余块不提交 |
| `test_manifest_resolution` | 显式文件 → manifest；未列文件 → default；非法卡 → 启动失败 |
| `test_file_engine_db_migration` | 老库补 `ocr_card`；`set/get_file_engine` 往返 |
| `test_router_registry_shares_local` | 两张卡两个 router，xiaomi/paddle 实例为同一对象；rapid 每 lane 独立 |
| `test_pause_book_boundary` | 暂停请求后当前书块继续跑完，下一本不开始；继续后下一本开始 |
| `test_pause_clears_stale_signal` | 启动时删除陈旧 `.pause_signal` |
| `test_output_pool_not_blocking_next_book` | 书 A 输出未完成时，书 B 已可开始识别 |

### 8.2 集成测试（假引擎）

- 用 `FakeDocumentEngine`（每块 sleep 固定时间）替换真实云，验证：
  - 2 块一组；
  - 书 A 完成后才书 B；
  - 暂停/继续；
  - 输出池与 lane 解耦。
- 用 `FakePerPageEngine` 验证多 lane 并行与本地共享。

### 8.3 GUI 测试

- 行级下拉默认“跟随默认”；改槽位只影响跟随行。
- 运行中下拉禁用。
- 暂停按钮状态：运行 → 暂停中 → 已暂停 → 继续。
- `paddle-cloud` 被识别为文档级（预览/并发建议/批次闸门）。

### 8.4 回归

- 全量 `pytest tests -q`：期望 842+ passed，0 failed。
- `scripts/verify.ps1 -Quick`：`VERIFY OK`。
- 真实小批冒烟：2 本书都选 `paddle-cloud`，观察日志确认窗口行为与窗口上限。

---

## 9. 验收标准

1. 两本书都选 `paddle-cloud`：日志中同一账号任意时刻最多 2 个块在飞；第 3 块在第 1、2 块都落库后才提交。
2. 书 A（多块）未完成时，书 B 不出现任何提交记录。
3. 暂停：点暂停后不再有新提交；当前书跑完后状态变“已暂停”；继续后从下一本继续，已完成块不重传。
4. 出书不与上传抢窗口：书 A 的 `run_output` 未完成时，书 B 的识别/上传已开始。
5. 混合选择：`paddle-cloud` + `xiaomi-ocr` 两本可并行；同账号不同书不并行。
6. 未传 `--file-engines` 且 `ocr.lanes.enabled=false` 时行为与现状一致。
7. 全量测试与 `verify.ps1` 通过；无新增 `database is locked`。
8. 退出/重启：无孤儿子进程；陈旧 `.pause_signal` 被清理；`files.ocr_card` 保留。

---

## 10. 实施分期

### P0 — 止血（窗口 + 文档级判定）

- `core/engine_lanes.py`：`DocumentWindow`（进程内账号锁 + 2 宽 barrier）。
- `PaddleOCRClient`：`max_inflight_jobs` / `window_mode` / `stop_check`；`parse_pdf` 按组提交。
- 适配器：`ocr_document` 包 `window.book()`；quota/timeout 后停止剩余块。
- GUI：`document_level` 判定纳入 `paddle-cloud`（预览、并发建议、批次冲突）。
- 测试：窗口串行、书原子、quota 停止。

### P1 — 暂停/继续

- `PauseController` + `.pause_signal` + 书边界检查 + 启动清理。
- `[STATUS]` 暂停/继续事件；GUI 主界面暂停按钮与状态。
- 测试：书边界、暂停不打断在飞块、继续不重传。

### P2 — 按书选模型（后端）

- `files.ocr_card` 迁移 + `set/get_file_engine`。
- `--file-engines` manifest 解析与预检。
- `RouterRegistry` + `LaneScheduler` 单进程分组调度。
- `OutputPool` 解耦出书。
- 测试：manifest、lane、共享本地引擎、输出不阻塞。

### P3 — GUI 行级选模型 + 跨进程互斥

- 用户清单行内下拉、批量操作、冲突提示、命令带 manifest。
- 命名互斥体按账号跨进程（默认关闭，验证后开）。
- 真实小批冒烟与全量回归。

---

## 11. 风险与未决

| # | 风险 | 缓解 |
|---|---|---|
| 1 | `_create_ocr_router` 每次构造本地引擎会产生重复 worker/进程 | P2 抽出 `EngineBundle`，本地引擎全进程单例；Rapid 按 lane 线程克隆 |
| 2 | 多 lane 并发写 SQLite | 沿用 WAL + `threading.Lock` + `busy_timeout`；冒烟观察 `database is locked`，必要时限制 lane 数 |
| 3 | 文档客户端非线程安全 | 文档 lane 单线程；窗口不跨 lane 共享 client |
| 4 | 暂停延迟（大书多块） | 用户已确认书级；UI 明示“等待当前书完成”；后续可加 `wave` |
| 5 | 跨进程同账号仍可能超窗口 | P3 命名互斥；P0~P2 由 GUI 批次闸门兜底 |
| 6 | 兜底救援与主文档书争账号 | 统一 `window.book()`，救援书也串行；等待期间日志可见 |
| 7 | 输出池与批次退出竞态 | `run_workflow` 结尾 `OutputPool.shutdown(wait=True)`；异常也等待收尾 |
| 8 | 行号漂移 | 文档只引函数名 + 近似行号；实现时以实际代码为准 |

**未决（实现前确认）**

- 跨进程命名互斥是否 P0 就要开？（建议 P3，先靠 GUI 闸门）
- `mineru` 是否也改成 `barrier`？（建议保持 `sliding`，避免改变现有吞吐）
- 暂停时是否也暂停 `OutputPool`？（建议不暂停；出书是本地资源，不影响云端并发）

---

## 12. 附：与上一版方案的差异

| 项 | 上一版 | 本版（已确认） |
|---|---|---|
| 文档 lane 并发 | 1 | **2（按账号，可配）** |
| 上传形态 | 串行逐块 | **同一本书 2 块一组，等齐再下一组（barrier）** |
| 放行下一本 | 等识别落库 + 出书完成 | **等本书全部块返回并落库；出书走 OutputPool，不阻塞** |
| 暂停粒度 | 书级 | 书级不变，明确“本书剩余块跑完再停” |
| 按书选模型 | 单进程 lane | 单进程 lane 不变，新增 manifest + `files.ocr_card` + RouterRegistry |
