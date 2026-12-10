# 复查发现：设计纠错与新增风险（2026-12-10 第二轮，代码级验证）

> 本文件记录对 `prd.md` / `design.md` / `implement.md` 的代码级复查结果。
> 验证方式：实际 import 模块跑函数、读源码、比对正则字符码。所有结论可复现。

## 一、必须纠正的设计错误

### E1 【契约冲突】交付门新增指标会违反既有契约

**既有契约**（三处一致）：

- `core/quality_scan.py:194` `quality_tier` docstring：「不新增状态机：**交付判定仍以四绿为准**，档位只影响展示与离线清单。」
- `core/generation/pipeline.py:445-447` 注释：「只写报告与日志，**不进 delivery_verdict**：存量书不因口径变化被自动改判（spec §4.5-3）。」
- `core/generation/assemble.py:428-434` `delivery_verdict` docstring：四绿定义。

**原设计错误**：`design.md` 写「新增成品可交付指标，超阈值判 review」——这会把 `content_quality` 接进 `delivery_verdict`，直接违反上述契约，且会让存量书在用户主动重输出时被改判为 review。

**纠正**：新指标（脚注覆盖率 / TOC 死链 / 空章比例 / 超长行 / 重复标题）**只进 `report["content_quality"]` 与 `review_reasons` 提示**，不参与 `overall` 判定。`delivery_verdict` 只做「四绿 → 三绿」（去 epubcheck）。

### E2 【规则混淆】脚注修复被写成一个规则，实际是两条独立机制

实测确认：

| 机制 | 现状 | 受影响规模 |
|---|---|---|
| R6 `$\textcircled{N}$` → `[^N]` | **正常工作**（`core/text_utils.py:897,1283`，实测 `clean_publish_markdown("正文$\textcircled{1}$注释")` → `正文[^1]注释`） | — |
| 裸圈码 `①` → `[^N]` | **完全没有规则**（R6 正则只认 `$\textcircled{N}$`） | 256 本 |
| `[^N]内容` 行内脚注 → `[^N]: 内容` 定义 | 逻辑在 `core/epub_generator.py:558 _extract_inline_footnotes`，**仅在 `_chapter_to_xhtml:968`（EPUB 链路）调用**，MD 链路从未调用 | 216 本 |

**纠正**：拆成两条规则，各自独立可测：

- **R14**：迁移 `_extract_inline_footnotes` 到 MD 清洗出口（处理云端引擎输出的 `[^N]内容` 行内形式，保守策略 ≤120 字）。
- **R17**：新增裸圈码归一（`①` → `[^N]`）+ 行首注释块生成定义；必须排除 CIP 分类号上下文与列表序号。

### E3 【既有缺陷】TOC 注入不幂等，会被新设计放大

实测（`inject_heading_anchors_and_toc` 连续调用两次）：

```
PASS1: ## 书签 + 2 条链接 + 2 个 <a id>
PASS2: 嵌套两层 ## 书签、标题「书签」被当成正文标题、<a id> 全部重复
IDEMPOTENT: False
```

根因：`_TOC_HEADER_RE`（`core/text_utils.py:196`）只认「目录/CONTENTS」，**不认「书签」**，所以第二次调用会把已生成的 TOC 块当成正文标题重新处理。

**纠正**：TOC 两遍改造必须先修幂等性——`## 书签` 纳入 `_TOC_HEADER_RE`，或函数入口检测已存在 TOC 块则直接返回。这是**独立于删 EPUB 的既有 bug**，应单独一个切片提交（可独立回滚）。

## 二、验证方式纠错

### E4 「存量未改动」不能用 git status 验收

`git ls-files output/books` → **0 个文件**。`output/` 不受 git 跟踪，验收必须用 mtime 快照或文件清单哈希。

### E5 `tools/epubcheck` 的 git 跟踪状态

`git ls-files tools/epubcheck` → 只有 `下载.sh`（1 个文件）。`epubcheck.jar`（1.2MB）**不在 git**，删除时按 `cleanup-policy.md` 判定，不走 `git rm`。

### E6 GUI / main 的 EPUB 触点比原设计列的更全

- `gui.py`：61-67（`HAS_EPUB_LIB`）、609（复核文案）、1041-1055（历史路径）、**1518-1521**（默认勾选+注释）、2262（UI 格）、**3726-3727**（批次收集）、**4782-4783**（主入口收集）、6828-6829（重输出收集）、**6911-6914**（依赖缺失跳过）、**6916-6927**（一次 generate）、**6940-6944**（产出判定）、7071-7073（重输出面板）。
- `main.py`：195（死导入）、2199-2201（docstring）、**2217/2230/2240/2249/2265/2279-2281/2310/2318**（epub 分支与返回键）、3879-3884（白名单）、3935（help）、4334（labels）、4465（汇总打印）。
- `scripts/regress_v2.py:32,38,71`：`EpubOptions` 导入、`THRESHOLDS["epubcheck"]=106/108`、生成参数。

## 三、新增建议（比原设计更稳的做法）

### S-A 分离「删除风险」与「范式改动风险」

MD 渲染路径不依赖 EPUB（`render_markdown` 只用 `clean_publish_markdown` + `inject_heading_anchors_and_toc`）。因此可以分两阶段验证：

1. **仅删除 EPUB**（不动范式）：抽 3 本书在临时目录重出，**MD 输出应逐字节一致**。这是删除安全性的最强证明。
2. **再改范式**：同样 3 本书，MD 输出按预期改善（脚注有定义、无长行、TOC 可解析）。

原设计把两件事混在一个验收里，失败时无法定位是哪一侧引入。

### S-B 先修既有 bug，再删功能

TOC 幂等性（E3）与删 EPUB 无关，但新 TOC 设计会放大它。建议作为**独立切片**先提交：既有 bug 单独修、单独回归、单独可回滚，不与删除混在一起。

### S-C `OUTPUT_RULES_VERSION` +1 的成本要提前告知

+1 会让 583 本全部缓存失效。用户已明确不重出，所以**当前无成本**；但日后任意一本书点「重输出」都会重跑结构 LLM（预算 `generation_budget_sec=300s`/本）。建议在 GUI 重输出面板加一行提示，而不是静默失效。

### S-D 脚注规则必须有保守失败路径

裸圈码归一风险最高：CIP 分类号（`I. ①内…`）、有序列表序号、图注编号都可能被误转。建议：

- 只处理**行首**圈码且后续内容长度 >10 字；
- 排除 `图书在版编目`/`CIP`/版权页上下文；
- 转换后若某 `[^N]` 无定义，**回退为原字符**而非留下悬空引用（宁可保留原样，不制造新缺陷）。

### S-E `_FORMATS` 保留 legacy 键需在入口拦截

`_FORMATS` 保留 `"epub"` 供 `migrate_legacy_layout` / 历史展示，但必须确保生成入口的 formats 白名单在 `_parse_formats`（`main.py:3879`）与 GUI 收集处**先拦住**，否则 `cached()` 会拿旧 EPUB 成品参与缓存判定，产生"看起来有 epub 缓存"的假命中。

### S-F 回归基线需要替换

`scripts/regress_v2.py:38` 的 `THRESHOLDS["epubcheck"]=106/108` 删除后，回归套件失去一条硬基线。建议用 `quality_scan.classify` 的 severity 分布 + 守恒/结构命中率作为新基线，避免"删了 EPUB 就没回归线"。

### S-G 迁移时注意 `GenerateOptions` 的重复赋值

`core/generation/pipeline.py:61` 与 `:65` 对 `self.epub_options` 赋值两次，`structure` 在 `:63` 依赖 `self.epub_options.structure`。删除 `epub_options` 时要一并理顺，避免留下悬空引用。

## 四、复查后的切片调整

原 S1-S7 调整为：

| 切片 | 内容 | 变更 |
|---|---|---|
| S1 | 修 TOC 幂等性（既有 bug） | **新增**，独立提交 |
| S2 | 迁移伪 EPUB 符号 | 原 S1 |
| S3 | R14 + R17 脚注 | 原 S2，拆成两条规则 |
| S4 | R15 页眉页脚 + R16 长行 | 原 S2 后半 |
| S5 | TOC 两遍 + level 3 | 原 S3 |
| S6 | 交付门三绿 + readiness 指标（只进报告） | 原 S4，**改契约** |
| S7 | 删 EPUB 生成侧 | 原 S5 |
| S8 | 删外围 CLI/GUI/脚本/依赖 | 原 S6 |
| S9 | 测试清理 + 文档回写 + 验收 | 原 S7 |

**验收顺序调整**：S7（删生成侧）完成后先做「MD 逐字节一致」验证，再继续 S8/S9。
