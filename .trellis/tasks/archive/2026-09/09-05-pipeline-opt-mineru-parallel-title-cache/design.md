# pipeline-opt-mineru-parallel-title-cache - Design

## 架构

**A. MinerU 块并行（core/mineru_api.py）**
- `MinerUClient.__init__` 加 `max_concurrent: int = 2`；`parse_pdf` 的 `for chunk in _chunk_ranges` 改为 `ThreadPoolExecutor(max_workers=min(max_concurrent, len(chunks)))`，每块仍走 `_extract_chunk`（其内部已含瞬时重试/退避，粒度不变）。
- 块失败语义不变：异常 → 该块全部页记 errors，不影响其他块。结果合并保持页码键，与块完成顺序无关（dict 按键更新，无顺序依赖）。
- 线程安全：`requests.Session` 发送是线程安全的（连接池内部加锁）；`_build_chunk_pdf` 用 `mkstemp` 各自独立临时文件；pages/errors 由主线程在 future 完成后合并，worker 不共享写。
- `MinerUCloudEngine.__init__` 把已有的 `max_concurrent` 透传给 client（目前只给了自己那个空转的 limiter）。`requires_single_worker=True` 不变——并行只在块级。

**B. 标题定位归一化缓存（core/generation/llm_structure.py）**
- `locate_title_in_pages` 内部：对每个 page block 懒建 `pb["_norm_lines"] = [_normalize_title(l.strip()) for l in content.splitlines()]`，同一批 blocks（同一对象）后续条目/后续阶段（质检门→assemble 切章）直接复用。
- 两行拼接用缓存值：`joined = norms[li] + norms[li+1]`，与现语义逐字节一致（现实现就是 norm(当前行)+norm(下一行)）。
- 匹配判据、目录页排除、two_line 开关、返回 (pi, li) 全部不动——`_norm_hit`、skip 逻辑原样。
- 为什么缓存在 block dict 上而不是函数参数：质检门（llm_structure.quality_gate）与切章（assemble._build_anchors）都收同一个 page_blocks 列表，签名零改动、调用方零改动；blocks 在 polish 之后内容不再变（render 只改 chapters），缓存不会脏。键名 `_norm_lines` 不序列化（blocks 不落 JSON）。

## 契约
无对外契约变化。`parse_pdf` 返回 `{原页码: md}, {原页码: 错误}` 不变；`locate_title_in_pages` 返回 `(page_idx, line_idx) | None` 不变。

## 数据模型
无 schema 变化。

## 回滚形态
纯性能改动、语义等价：git revert 单 commit 即回退。缓存键随 page_blocks 生命周期自然失效（每次生成重新 collect）。

## 协作模式
纯后端/CLI（PROJECT-SHAPE：无前端四态；契约一致性「不适用」——无对外 API/IPC 变化）。
