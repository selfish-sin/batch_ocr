# MD → 精排 EPUB（Pandoc 路线）· Design

## 1. 契约修复（Unit 1）

| 点 | 现状 | 改法 |
|---|---|---|
| 章锚点（`core/generation/render.py:121`） | `<a id="ch-000"></a>\n{marker} {title}` 无空行 | 锚点后加空行：`<a id="{cid}"></a>\n\n{marker} {title}` |
| 小节锚点（`core/text_utils.py::anchor_chapter_sections`） | `out.append(anchor); out.append(line)` 无空行 | 锚点后跟一个空串行：`out.append(anchor); out.append("")` |
| 空元数据（`render.py::render_front_matter`） | 空串照写 `key: ""` | 值为 `None` 或空字符串（`str` 且 `== ""`）的字段**省略该行**；整数/bool 照写 |
| 版本 | `OUTPUT_RULES_VERSION = 8` | 升 `9`（输出指纹变化 → 新生成/重输出自动用新格式） |
| 文档 | `docs/md-generation-paradigm.md` 第二节「抽不到写 \"\"」 | 改为「抽不到**省略该行**（不写空串、不写 null）」并注明旧产物可能仍含空串、消费方按缺失处理 |

兼容性：`strip_front_matter`（TXT 派生）只认 `key: value` 行，缺字段不受影响；`_toc_self_check` / `quality_scan` 正则仍匹配。旧 MD（含空串、锚点无空行）由转换器预处理兜底消化，不必重出。

## 2. 转换器（Unit 2）

### 文件
- `scripts/build_epub.py`：预处理 + 调 Pandoc + 可选 page-list 后处理 + 可选 epubcheck。
- `scripts/epub_style.css`：中文精排 CSS（正文/标题/表格/图/引用/标题页）。

### 预处理（纯函数，可单测）
1. `split_front_matter(text) -> (dict, body)`：`---\n...\n---\n` 用 `yaml.safe_load`；不是映射 / 无 front matter 直接报错。
2. **准入**：`fm.get("generator") == "batch_ocr"` 才继续；否则 `UnsupportedMarkdown`（旧体例/非本项目 MD），CLI 非零退出并提示。
3. **去生成目录**：删 `## 目录\n\n<!-- toc:begin -->...<!-- toc:end -->\n\n---` 段（交给 Pandoc `--toc`）；找不到 `toc:begin` 时按「无目录段」容错。
4. **锚点 → 标题属性**：`^<a id="([^"]+)"></a>\s*\n(#{1,6})\s+(.+?)\s*$` → `\2 \3 {#\1}`（要求标题文本不以 `{#` 结尾）。匹配不上的孤立锚点保留原样。
5. **页码锚点**：`<!--\s*page:(\d+)\s*-->` → 首次出现替换为独立 HTML 块 `<div class="pagebreak" id="page-N" epub:type="pagebreak" role="doc-pagebreak" title="N"></div>`；同页重复出现直接删（契约：page-list 取首次）。
6. 其余 HTML 注释（`<!-- ... -->`）删除；`[^N]` 脚注定义若存在交给 Pandoc 原生处理。

### 元数据映射（`--metadata-file` JSON）
`title` / `author`→creator / `contributor` / `publisher` / `year`→`date` / `isbn`→`identifier`（空则省略，Pandoc 自动生成 UUID）/ `lang = language or "zh-CN"`。`pages/chapters/generator/rules_version` 不传给 Pandoc。

### Pandoc 调用
```
pandoc <pre.md> -o <out.epub> --to epub3 --toc --toc-depth=3 --split-level=2
       --mathml --css <css> --metadata-file <meta.json> --resource-path <md 所在目录>
       [--embed-font <字体> ...]
```
- 3.10 起 `--epub-chapter-level` 已弃用 → 用 `--split-level`。
- `--split-level=2`：`#`(篇)/`##`(章) 各起新 xhtml；`###`(小节) 留在章内。
- `cwd` = MD 所在目录，图片相对路径 `images/<sha>.jpg` 由 `--resource-path` 解析进包。
- Pandoc 定位顺序：`--pandoc` 参数 > `PANDOC` 环境变量 > `shutil.which("pandoc")` > `%LOCALAPPDATA%\Pandoc\pandoc.exe` > `C:\Program Files\Pandoc\pandoc.exe`。

### page-list 后处理（stdlib zipfile，约 60 行）
扫描生成的 xhtml 找出每个 `id="page-N"` 所在文件 → 在 `EPUB/nav.xhtml` 的 landmarks 之后插入
`<nav epub:type="page-list" role="doc-pagebreak" id="page-list" hidden="hidden"><ol><li><a href="text/chNNN.xhtml#page-N">N</a></li>…</ol></nav>`；
重写 zip 保持 mimetype 第一且 ZIP_STORED、其余条目原序。无页码锚点则跳过。

### CLI
```
python scripts/build_epub.py <md> [<md> ...] [-o OUT_DIR | -o OUT.epub] [--pandoc PATH] [--css PATH]
                             [--embed-font PATH ...] [--check] [--json]
```
- 无 `-o` → `output/books/epub/<md stem>.epub`（`output/` 在 .gitignore，产物不入库）。
- `-o` 以 `.epub` 结尾且只给 1 本 MD 时按文件；否则按输出目录。
- `--check`：找 epubcheck jar（`--epubcheck-jar` > `EPUBCHECK_JAR` 环境变量 > 常见路径），java 子进程校验，有错非零退出。

## 3. 测试（Unit 2 配套）
`tests/test_build_epub.py`（pytest，纯预处理函数不依赖 Pandoc）：
- 去目录段、锚点转标题属性（含小节）、页码去重与 pagebreak 块、重复页码删、空元数据不写、metadata 映射、
- 旧体例 MD 拒绝；
- 集成用例：`shutil.which("pandoc")` 存在时用 tmp 最小 MD 跑 build_epub，断言产出 zip 含 nav/page-list/table/math；缺 Pandoc 自动 skip。
- render 契约新断言（`tests/test_publish_clean.py` 更新/新增）：锚点后有空行；空串字段省略。

## 4. 验收与回滚
- 三本样书实跑 + EPUBCheck 5.3.0（`java -jar D:/tmp/epubcheck5/epubcheck.jar <epub>`）。
- `scripts/verify.ps1` 全绿。
- 回滚：Unit 1、Unit 2 各自独立 commit，可单独 revert；不改 DB schema，无迁移。
