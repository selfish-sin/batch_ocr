# 目标行为（按你的要求）

1. **黑窗口消失**：双击 `start.bat` 时 cmd 窗口不再挂全程（一闪即退）；`start.vbs` 仍是全程零窗口的最优启动方式；gui.py 在导入早期就隐藏控制台作为兜底。
2. **关闭主窗口 → 收进系统托盘**：处理在后台继续跑，托盘图标右键「退出」才真正退出；退出时强杀全部后台子进程（main.py 进程树 + PaddleOCR worker），现在代码已有 taskkill /F /T，原样保留。
3. **桌面通知（托盘气泡，零新增系统依赖）**：只通知**必须你人工处理**的事件；系统能自动兜底处理的一律不打扰。

# 通知口径（按你「只通知我不能不处理的」）

| 事件 | 是否通知 | 理由 |
|---|---|---|
| 批次完成（含可交付/需复核/失败计数） | ✅ 每批 1 条 | 你原话要求「完成任务通知」 |
| 单本需人工复核（`book_done` overall=review） | ✅ 逐本弹（10 秒限流） | 必须人工复核 |
| 单本识别未完整（recognition_incomplete） | ✅ 逐本弹（同上） | 输出缺内容，需你决定是否重跑 |
| API Key 缺失 / 鉴权失败 / 额度不足 | ✅ 立即弹 | 必须你操作（配 Key、充值） |
| 引擎自动降级 / 逐页失败 / 限流冷却 / 熔断 | ❌ 不通知 | 系统自动兜底，日志可见 |
| 批次异常退出 / 全部失败 | ✅ 立即弹 | 没产出，需你介入 |

自动兜底（llm_degraded 的 network/server/rate_limited 等）只在日志区标黄，不弹桌面通知。

# 改动清单

**新增依赖**：`requirements.txt` 加 `pystray>=0.19.5`（托盘图标，纯 ctypes 后端，Pillow 已有）。实现时 `venv/Scripts/pip install pystray`；若离线装不上则回退为纯 ctypes 自实现托盘（接口相同）。

**新文件**：
- `core/tray_icon.py` — TrayIcon 类：pystray 图标（64px 主题色圆角方块 +「批」字）、菜单（显示主窗口[双击默认动作] / 退出）、`run_detached()` 后台线程跑、`stop()`、暴露内部 hwnd 供气泡通知用。
- `core/desktop_notify.py` — Notifier 类：ctypes `Shell_NotifyIconW` NIF_INFO 气泡（原生右下角弹窗，不需要 winotify/开始菜单注册）；内置同类 10 秒限流 + 每批次数上限 + `reset_batch()`；线程安全（GUI 读 stdout 的工作线程直接调用）。

**改 `gui.py`**：
- 控制台隐藏代码挪到文件最顶部（heavy import 之前），启动即隐藏。
- `__init__`：读 `config.yaml` 的 `gui:` 段（yaml.safe_load，PyYAML 已是依赖）；按配置创建 TrayIcon + Notifier。
- `_on_window_close`（现 175 行）：配置开启时改为 `root.withdraw()` + 气泡「已收进托盘，后台继续」；否则走原退出逻辑。
- 新增 `_show_window()`（deiconify+lift+focus）与 `_quit_app()`（现关闭逻辑原样搬入 + tray.stop()）。
- 通知挂点：`_handle_event`（book_done 复核 / recognition_incomplete / llm_degraded 的 must_act 三类）、`_run_process` 子进程退出处（批次完成/异常汇总，含耗时）、`_show_completion_summary` 在窗口已收进托盘时跳过弹窗（通知已发）。
- 批次开始时 `notifier.reset_batch()` 重置限流计数。

**改 `config.yaml`**：新增 `gui:` 段（tray.enabled / close_to_tray / notifications.enabled / min_interval_seconds），全部带默认值，缺字段不崩。

**改 `start.bat`**：GUI 分支从 `wscript start.vbs`（cmd 一直等它）改为 `start "" wscript start.vbs`，cmd 立即退出、黑窗一闪即没；注释里写明双击 start.vbs 全程零窗口。

**测试**：新增 `tests/test_desktop_notify.py`（mock ctypes 验证 NIF_INFO 载荷、限流/封顶逻辑、线程安全）；跑现有测试套件确认无回归。

**文档**：CONTEXT.md 增补托盘/通知说明与新文件索引（AGENTS.md 强制）；README 启动段落简短补充托盘与通知行为。

# 验证方式

- 单元测试全绿。
- `venv/Scripts/pythonw.exe gui.py` 启动验证托盘图标出现、关窗收进托盘、托盘菜单「显示主窗口/退出」、任务完成时气泡出现（跑一个小批次）。
