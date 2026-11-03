# 任务交接：EPUB 自动封面 v2 并入生产（M1）

> 2026-11-04 封面风格 demo 已完成并经用户逐轮拍板，本任务把定稿设计并入生产。
> demo 代码在 `_jobs/cover_demo/`（demo_covers.py=3 套程序化版式，ai_covers.py=AI 背景路线），
> 24 张样图全部通过视觉验收。**demo 代码是移植基准，直接抄逻辑，不要重新设计。**
> 用户已批准并入（原话「可以了，并入流程吧」）。

## 用户拍板的最终设计（已锁定，不要改）
1. 版式：A 古籍竖排 / B 现代大字 / C 分栏式，三套程序化模板按书名哈希分配（同书永远同一张）；D AI 插画作可选增强，失败自动退回程序化
2. 印章：不要；底部 batch_ocr 注脚：不要
3. 全图不得出现「精校 / OCR 精校」字样（名不副实，用户明示）
4. 底行统一：「约 N 万字 · 全 M 章」（字数=OCR 全文字符数、章数=outline 章节数；缺一项只显另一项，都缺显「电子书」）
5. 配色 v2：8 组高对比（深底 + 近白墨 #f9f5ea + 亮金强调，对比度 ≥8:1）；纸面版式墨色 #241f18
6. 大标题：横排 152px 起档、竖排 134px 起档，纯不透明 + 加粗描边 + 暗色光晕（GaussianBlur 10，描边 max(3, size//34)、alpha 150）
7. 竖排惯例：「、」排「·」、连字符省略；竖排末列孤字 → ceil 均分重排（7+1 → 4+4）
8. 字体：霞鹜文楷（`_jobs/cover_demo/fonts/LXGWWenKai-Regular.ttf`，24.7MB，OFL 可分发）；无 Bold，用 PIL stroke_width 伪粗
9. AI 背景：SenseNova U1.5-Lite，`POST https://token.sensenova.cn/v1/images/generations`，model `sensenova-u1.5-lite`，size 1024x1536（原生 2:3 书封比例），response_format b64_json，免费档 1500 次/5h；key 现存 `_jobs/cover_demo/.env` 的 SENSENOVA_API_KEY，要迁到项目根 .env
10. AI 坑（必须原样带进生产）：
    - 免费档右下角烙「日日新」水印 → 底部 210px 纯实色调色板信息带（alpha 255）+ 3px 金线收边盖死，底行文字放带上
    - prompt 必须严令「不含任何文字、字母、数字、水印、印章」+「画面满铺到边缘，四周无留白边框」
    - 接口偶发长读超时（demo 遇 180s×2）→ 生产 timeout=(10,90)，**不内部重试**，失败退程序化
    - bg PNG 按 title+author 哈希缓存，重跑只重新叠字零成本
11. B 版顶部小字与金线下副题去重（相同只留顶部）；A 版无引首菱形装饰

## 生产现状关键点（改前必读）
- `core/generation/pipeline.py` `_resolve_cover`（约 L59-83）：封面优先级链 显式 cover_path > 源文件同名图 > 自动生成 > 无；L79 拼 kicker「OCR 精校 · 全 N 章」（要删）；调用点约 L335，`chapters=len(assembled["chapters"])`；`txt_text`（纯文本）在其前已算好，字数从它取：`words_wan = round(len(txt_text)/10000) or None`
- `report["cover"]={"mode","path"}` 契约不变，mode 仍为 "generated"
- `core/epub_generator.py` 的 `EpubOptions.auto_cover` 开关与 EPUB 封面嵌入机制（cover.jpg + properties="cover-image"）都不动
- `core/env_loader.py` 的 `load_env()` 是 .env 标准入口（幂等）
- 测试 `tests/generation/test_cover.py` 锁了：尺寸/缓存复现/无字体返 None/异常吞掉/管线三档优先级/EPUB 嵌入；引用了 `_fit_title/_wrap_title/_TITLE_MAX_LINES/_normalize_title/_font_file` —— 这些函数签名保持兼容
- `.trellis/spec/backend/index.md` 的 Pre-Development Checklist 与 Quality Check 适用（类型注解、无硬编码密钥、pytest 全绿）
- `output/` 与 `_jobs/` 均已 gitignore；task.py 不在仓库根，task 工件手建本目录即可

## 实施清单
1. 字体：`mkdir -p output/assets/fonts && cp _jobs/cover_demo/fonts/LXGWWenKai-Regular.ttf output/assets/fonts/`（机器本地；无此文件时字体链退 STKAITI/simkai/msyh）
2. .env：追加 `SENSENOVA_API_KEY=...`（.env 已 gitignore；key 不进 git、不进日志）
3. `core/generation/cover.py` 整体升 v2（建议整文件重写，以 demo 为准）：
   - `COVER_VERSION = 2`（旧 v1 缓存自然失效，存量书重输出即换新装帧）
   - 兼容保留：`_rgb/_gradient/_wrap/_wrap_title/_fit_title/_normalize_title/_font_file/_load_font/find_sibling_cover`、缓存写盘（tempfile+os.replace）、异常吞掉返 None
   - 签名变更：`generate_cover(book_title, cache_dir, *, author="", chapters=None, words_wan=None)`（kicker 参数删除）；缓存摘要 = version|title|author|chapters|words_wan
   - 模板分发：template_idx = sha256(title) % 3、palette_idx = sha256(title+"|palette") % 8；`_cover_classic/_cover_modern/_cover_split`，竖排用 _vclean/_vtext+孤字均衡，横排走 _fit_title(152..68, max_w 900, max_h 700)+光晕；参数照抄 demo_covers.py
   - AI 路线同文件实现（`import requests` 懒加载在函数内）：`load_env()` 后查 `os.environ.get("SENSENOVA_API_KEY")`，有才走；bg 缓存 `<cache_dir>/bg/<sha1(title|author)>.png`；超时不重试；任何异常 → 程序化模板
   - 字体链：env BATCH_OCR_COVER_FONT(_BOLD) > output/assets/fonts/LXGWWenKai-Regular.ttf > STKAITI > simkai > msyh…（保留 v1 跨平台候选）
4. pipeline 接线：`_resolve_cover` 加 `words_wan` 参数、删 kicker 拼接、改调 `generate_cover(title, cache_dir, author=author, chapters=chapters, words_wan=words_wan)`；调用点算 `words_wan`
5. 测试：更新 test_cover.py——适配新签名；新增 a) chapters/words 不同 → 缓存文件不同；b) 无 key 时不出网络请求（patch requests.post 断言不被调）仍出程序化封面；c) 有 key 但接口炸 → 退回程序化；d) mock 成功响应（内存造 1024×1536 JPEG b64）→ 出 AI 封面且 bg 缓存落盘
6. 验证：`venv/Scripts/python.exe -m pytest tests/ -x -q` 全绿（基线 525+）；用生产 API 实渲染 2-3 本真实书名人工过目；EPUB 过 epubcheck（现有 60/60 基线口径）
7. 提交：一个逻辑单元一个 commit（`<type>(<scope>): <desc>`），建议两笔——`feat(cover): 封面 v2 三模板高对比配色（demo 拍板落地）`、`feat(cover): SenseNova AI 背景可选增强与管线接线`；**禁止 push（必须用户显式批准）**
8. 归档：CONTEXT.md 同步（封面 bullet、文件索引表 cover.py 行、当前状态区块）；本任务目录归档；视觉基准 = `_jobs/cover_demo/out/`

## 验收标准（DoD）
- pytest 全绿；同书重输出封面字节级一致（缓存命中）
- 无 key / 无网 / 无字体三条降级路径全部安静降级，不报错不连坐出书
- 全图无「精校」、无印章、无 batch_ocr 注脚；AI 封面右下水印不可见
- report["cover"] 契约不变；未 push

## 结果（2026-11-04，已归档）

**提交（两笔，未 push）**
- `0496495` `feat(cover): 封面 v2 三模板高对比配色（demo 拍板落地）`
- `eb1077a` `feat(cover): SenseNova AI 背景可选增强（失败自动退回程序化）`

**落地内容**
- `core/generation/cover.py` 整文件重写 v2（`COVER_VERSION=2`）：A/B/C 三模板按 `sha256(书名)%3`、8 组高对比配色按 `sha256(书名|palette)%8`；底行「约 N 万字 · 全 M 章」；竖排 `_vclean` + `_vcolumns` 孤字 ceil 均分；横排 `_fit_title_sized(152..68, 900×700)` + `_wrap_title_smart`（顿号优先）+ 光晕；字体链 env > `output/assets/fonts/LXGWWenKai-Regular.ttf` > STKAITI/simkai/msyh。
- AI 路线同文件：`_ai_background`（bg 缓存 `<covers>/bg/<sha1(title|author)>.png`，timeout `(10,90)` 不重试）+ `_cover_ai`（底部 210px 实色带 + 3px 金线压水印）；`BATCH_OCR_COVER_AI=0` 关；任何异常回落程序化。
- `pipeline._resolve_cover` 删 kicker、加 `chapters`/`words_wan`（调用点 `round(len(txt_text)/10000) or None`）；`report["cover"]` 契约不变。
- `tests/generation/test_cover.py` 扩到 36 例（含 AI 无 Key 不触网 / 接口炸退程序化 / 成功且 bg 落盘复用 / 章数字数进缓存摘要 / 末列孤字 / 竖排「、」→「·」/ 「精校」字面量断言）；`tests/conftest.py` 默认关 AI；`test_title.py` 期望路径补 chapters/words_wan。

**验证**
- 全量 `D:\path\python.exe -m pytest tests/ -q`：**603 passed**（`--basetemp` 规避 pytest 临时目录 GC 被环境安全删除策略拦截；业务用例 100% 通过）。
- 真机实渲染（`_jobs/cover_v2_check/`）：6 本真实书名覆盖三模板，底行/作者/无注脚均符合拍板；2 本走真实 SenseNova 接口（`_jobs/cover_v2_check/ai/`），背景底部「日日新/sensenova」水印区被实色信息带完全遮住。
- 真管线出书（`_jobs/cover_v2_e2e/`）：`report["cover"]={"mode":"generated","path":...}`，EPUB 内嵌 cover.jpg，`validate_epub` → 0 错 0 警。
- 字体降级：本机 `_font_file` 命中随项目霞鹜文楷，STKAITI/simkai/msyh 仍在链上（无 bundle 时可退）。

**遗留（非本任务）**
- 仓库实际分支是 `master`（非 `main`），未 push。
- `_jobs/cover_v2_check*`、`_snap_*` 是本机核对产物，`_jobs/` 已 gitignore。
