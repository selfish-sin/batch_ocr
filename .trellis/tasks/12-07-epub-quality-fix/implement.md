# 执行计划：单本 EPUB 成品修复

## 前置检查（动任何文件前）

1. 确认程序未运行（`batch_ocr.db` 无进程占用）；确认 git 工作树只有已知的 `model_cards.json` 与 `.arts/` 两处改动，**不混入本任务**。
2. 重读 `CONTEXT.md` 相关节（成品布局、DB 约定、EPUB 生成/校验）与 `.trellis/spec/backend/database-guidelines.md`。
3. 记录改前基线：目标 EPUB/MD/TXT 的 SHA-256、逐章字符数、DB 4 页原文、污染命中数（4/4/4/DB4）。

## 步骤（按序，逐步验证）

### 1. 备份（可回滚）

- 建 `output/_custom/archive_epub_fix_<stamp>/`，归档原 EPUB、MD、TXT、`output/batch_ocr.db` 副本，写 MANIFEST（原路径 + SHA-256 + 时间 + 用途）。
- 验证备份文件存在且哈希与原文件一致。

### 2. P0 清污染（DB + 三份成品）

- DB：在备份库副本上先 Dry-run 确认 file_id=2846 的 page 37/39/223/225 的 `ocr_text`/`ocr_md_text` 内容均为特征串；用受控写操作（程序退出后）置空这 4 页两列。
- EPUB：解包 → 删除 chapter-1/2/18/19 中含特征串的整段 `<p>`。
- MD/TXT：删除含特征串的整行/段落。
- 验证：三份成品 + DB 四处 `grep "The Ground Truth image"` 零命中。

### 3. P1 重切大章

- 按 design.md 第 2 节的确认清单，在解包目录把 ch20/21/22 内部小节标题提升为章边界，生成新 chapter-N.xhtml。
- 重建 OPF manifest/spine、nav.xhtml 目录（新增小节条目）。
- 验证：新文件数 = 原 24 + 新增子章数；manifest/spine/nav 三者 href 集合完全一致；无悬空链接。

### 4. P1 脚注结构化

- 按 design.md 第 3 节规则，把段首圈码注释块转 `aside epub:type="footnote"`，正文引用圈码转 `a epub:type="noteref"`。
- 排除 CIP 页圈码与无法配对的引用（保守保留原文）。
- 验证：`noteref` 数 = `aside` 数（或差值可解释）；每个 href 指向存在的 id；每章抽 2 条共 ≥10 条人工核对语义。

### 5. P2 元数据 / landmarks / ch0

- OPF 补 `<dc:creator>斯拉沃热·齐泽克</dc:creator>`、`<dc:contributor>吴静</dc:contributor>`。
- ch0 拆为版权页 + 前言两个 XHTML，解除整章 `body class="copyright"`。
- nav.xhtml `frontmatter` landmark 指向版权页，目录"前言"指向前言文件。
- 验证：OPF 元数据存在且值来自原文；landmarks href 命中实际文件；前言不再用 copyright 样式。

### 6. P3 CSS 清理

- 删 main.css 中药学模板注释与 `.formula`/`.f-comp`/`blockquote.yw` 规则。
- 验证：grep 零命中；epubcheck 仍通过。

### 7. 重打包 + 字符守恒 + epubcheck

- 重打包 EPUB（mimetype 首位、STORED、无 BOM）。
- 逐章字符数对比改前：除 4 段污染外应一致（脚注结构化只加标签不改文字；重切只移动文字）。
- 跑 `java -jar tools/epubcheck/epubcheck-5.3.0/epubcheck.jar <epub>`，要求 **0 错误 0 警告**。
- 如失败：读 epubcheck 输出定位修复；超过 3 次仍不过 → 从备份恢复 + `[WIP-FAIL]` 提交 + 报告用户。

### 8. 同源文本同步

- MD：删 4 段污染 + 在对应位置加小节标题（与 EPUB 目录一致）。
- TXT：删 4 段污染（纯文本不加标记）。
- 验证：三份成品正文一致（除格式标记）；污染零命中。

### 9. 收尾

- git commit：`<type>(<scope>): <desc>`，只提交本任务涉及文件；确认 `model_cards.json`/`.arts/` 未被 add。
- 按 M 级要求归档时同步 `CONTEXT.md`（成品修复状态 + 新坑点：MinerU 空白页幻觉 78 页/32 本、4 页空白判定手法）。
- 向用户报告：改了什么、epubcheck 结果、未验证项（如有）、备份位置、commit hash。

## 验证命令（速查）

```bash
# 污染零命中
python -c "import zipfile;z=zipfile.ZipFile('output/books/epub/无身体的器官：论德勒兹及其推论.epub');print(sum(b'The Ground Truth' in z.read(n) for n in z.namelist() if n.endswith('.xhtml')))"

# epubcheck
java -jar tools/epubcheck/epubcheck-5.3.0/epubcheck.jar "output/books/epub/无身体的器官：论德勒兹及其推论.epub"

# 链接/结构复检（manifest/spine/nav）
python - <<'PY'
import zipfile,re
z=zipfile.ZipFile('output/books/epub/无身体的器官：论德勒兹及其推论.epub')
opf=z.read('OEBPS/content.opf').decode(); nav=z.read('OEBPS/nav.xhtml').decode()
m=set(re.findall(r'<item[^>]+href="([^"]+)"',opf)); s=[re.search(r'href="([^"]+)"',x).group(1) for x in re.findall(r'<itemref[^>]*idref="[^"]+"[^>]*/>',opf)]
print('manifest missing:',[h for h in s if 'Text/'+h.split('/')[-1] not in m])
PY
```
