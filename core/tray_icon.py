"""系统托盘图标（pystray 封装）：常驻后台 + 右键菜单 + 气泡通知。

- 图标：优先用项目根目录自带的 QQ_1783700246356_256x256.ico（与桌面快捷方式
  同款）；缺失时回退为程序生成的圆角方块 + 「批」字。
- 菜单：显示主窗口（双击默认动作）/ 退出。
- 通知：通过 desktop_notify.show_balloon 对同一图标弹气泡（hwnd/uid 与
  pystray 注册时一致）。
- pystray 缺失时 HAS_TRAY=False，TrayIcon 全部方法安全空转，不影响主流程。
"""

import os
import threading

try:
    import pystray
    from PIL import Image, ImageDraw, ImageFont
    HAS_TRAY = True
except Exception:
    pystray = None
    HAS_TRAY = False

from core.desktop_notify import show_balloon
from core.runtime_paths import resource_root

_TRAY_UID_BASE = "batch_ocr"

# 与桌面快捷方式同款的品牌图标（打包后位于只读资源根，Pillow 直接读 ICO）
_PROJECT_ICON_FILE = os.path.join(str(resource_root()),
                                  "QQ_1783700246356_256x256.ico")


def _load_project_icon():
    """读取项目自带图标（RGBA）；缺失/损坏返回 None。"""
    try:
        with Image.open(_PROJECT_ICON_FILE) as im:
            return im.convert("RGBA")
    except Exception:
        return None


def _make_icon_image(size=64):
    """回退图标：圆角方块 + 「批」字（仅当项目图标不可用时使用）。"""
    scale = max(1, size // 64)
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, size - 1, size - 1],
                        radius=12 * scale, fill=(160, 139, 106, 255))
    font = None
    try:
        font = ImageFont.truetype("msyh.ttc", 30 * scale)  # 微软雅黑
    except Exception:
        try:
            font = ImageFont.load_default(size=30 * scale)
        except Exception:
            font = ImageFont.load_default()
    try:
        bbox = d.textbbox((0, 0), "批", font=font)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
        d.text(((size - w) / 2 - bbox[0], (size - h) / 2 - bbox[1]),
               "批", font=font, fill=(255, 255, 255, 255))
    except Exception:
        pass
    return img


class TrayIcon:
    """托盘图标封装。on_show / on_quit 由 pystray 线程回调，调用方自行转主线程。"""

    def __init__(self, title, on_show=None, on_quit=None):
        self._icon = None
        self.title = title
        self.on_show = on_show
        self.on_quit = on_quit
        if not HAS_TRAY:
            return
        menu = pystray.Menu(
            pystray.MenuItem("显示主窗口", self._show, default=True),
            pystray.MenuItem("退出", self._quit),
        )
        icon_image = _load_project_icon() or _make_icon_image()
        self._icon = pystray.Icon(_TRAY_UID_BASE, icon_image, title, menu)

    # ── 生命周期 ────────────────────────────────────────────
    def start(self):
        """后台线程跑 pystray 消息循环；失败返回 False。"""
        if self._icon is None:
            return False
        try:
            self._icon.run_detached()
            return True
        except Exception:
            try:
                threading.Thread(target=self._icon.run, daemon=True).start()
                return True
            except Exception:
                return False

    def stop(self):
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass

    # ── 属性 ────────────────────────────────────────────────
    @property
    def available(self):
        return self._icon is not None

    @property
    def hwnd(self):
        """pystray 图标的消息窗口句柄（注册图标用的 hWnd）；未就绪返回 None。"""
        if self._icon is not None:
            h = getattr(self._icon, "_hwnd", None)
            if h:
                return int(h)
        return None

    @property
    def uid(self):
        """pystray 注册图标用的 uID（= id(icon) 截断 32 位）。"""
        if self._icon is not None:
            return id(self._icon) & 0xFFFFFFFF
        return 0

    # ── 通知 ────────────────────────────────────────────────
    def notify(self, title, message):
        """对托盘图标弹气泡；图标未就绪/失败时静默返回 False。"""
        hwnd = self.hwnd
        if not hwnd:
            return False
        return show_balloon(hwnd, self.uid, title, message)

    # ── 菜单回调（pystray 线程）──────────────────────────────
    def _show(self, icon, item):
        if self.on_show is not None:
            try:
                self.on_show()
            except Exception:
                pass

    def _quit(self, icon, item):
        if self.on_quit is not None:
            try:
                self.on_quit()
            except Exception:
                pass
