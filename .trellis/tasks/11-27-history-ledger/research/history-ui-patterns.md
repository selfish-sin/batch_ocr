# 外部实践：密集处理历史 / 任务台账 UI

> 2026-11-27 WebSearch 调研，供设计取舍；**不是规范**，需结合本项目 Tkinter 桌面现实裁剪。

## 核心结论（可直接用于本任务）

1. **索引与产物分离**：Spark Tray / Qwibo 都用「DB 存状态+路径，文件在磁盘」，UI 读索引，不逐行扫盘；重跑产生新行，**不覆盖旧历史**。→ 本项目历史页只读 DB + ownership 索引，行操作才去碰文件。
2. **历史不可变**：`Remove` 只删记录、`Delete` 才删产物，两者分开；已有 `重新处理`=新批次，符合此模式。
3. **状态 = 小圆点/徽标 + 文字**，不能只靠颜色；失败行要「跳出来」（红框/醒目底色 + 原因 + 重试入口）。
4. **路径是最难的一列**：行内只放主标识（书名 + 父目录），中间省略号；完整源/输出路径放详情面板，并可复制、在资源管理器中显示。
5. **批次两层 + 扁平切换**：批次头显示「N 本 · M 成功 · K 失败 · 耗时」，其下缩进书本行；同时保留跨批次扁平视图（例如「只看失败」）。
6. **筛选/搜索**：状态 tab 带实时计数、搜索框覆盖文件名+路径、防抖 250–300ms、显示「命中 X / 共 Y」、活动条件可移除。
7. **行内动作按状态矩阵**：完成→打开/显示目录/复制路径/重输出；失败→查看原因与日志/重试；不要把 hover 当唯一入口（键盘用户不可达）。
8. **密度与性能**：50–500 行适合分页（「显示 41–60 / 共 234」），几百行以内客户端过滤足够；行高 32–48px、表头 sticky、数字右对齐、状态左对齐、hover 高亮。
9. **空/加载/错误三态**要显式设计；「筛选后为空」与「真的没有历史」必须区分。
10. **Tkinter 现实**：`ttk.Treeview` 自身不虚拟滚动，万行以下分页足够；用 `tag_configure` 做行底色/斑马纹；`tree.move()` 做列排序；搜索用 `StringVar.trace_add` 防抖；列宽固定并用省略号，完整值放 tooltip/详情。

## 来源

- Spark Tray Job Queue：https://www.sparktray.io/docs/job-queue
- Calibrated Software Copy Manager：https://docs.calibratedsoftware.com/tin-man/tin-man-desktop/playback-panels/copy-manager
- Qwibo Jobs & output（queue.db + 文件两层、不可变历史、Sync disk）：https://qwibo.github.io/docs/user-guide/jobs-and-output
- ENVY DESIGN Background job progress（失败行红框、进度=步骤+日志）：https://envydesign.jp/patterns/en/safe-background-job
- NN/g-derived Data Tables（查找/比较/行动四任务、sticky、对齐）：https://www.fernandoux.com/en/wiki/techniques/data-tables-ux
- Data Table UI Design（对齐、密度、分页、空态）：https://innovialabs.uz/en/blog/data-table-ui-design
- Tkinter Treeview 排序/筛选/分页/性能：https://pythonguides.cn/python-tkinter-table-tutorial/ 、http://www.sheratonhq.com/news/164397 、https://www.sundawu.cn/post-301325.html

## 对本项目的取舍建议

- 不做虚拟化滚动：585 本书量级用分页 + 客户端过滤即可，复杂度更低。
- 不做 checkbox 多选/批量导出：单人自用工具，先做「找得到、看得懂、能动手」。
- 详情面板与「完成记录」结算页共用数据契约，但 UI 不合并。
- 「重新处理」必须明确只改本次运行，不覆盖历史行（与 Qwibo 的不变历史一致）。
