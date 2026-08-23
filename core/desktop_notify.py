"""桌面通知：Windows 托盘气泡（Shell_NotifyIconW NIF_INFO，原生右下角弹窗）。

两个层次：
- show_balloon() —— 对已存在的托盘图标弹气泡（零新增依赖，不走 winotify/开始菜单注册）。
- Notifier —— 通知策略层：同类限流 + 每批上限 + 可开关，线程安全（GUI 读 stdout 的
  工作线程直接调用）。

通知口径（只通知「必须人工处理」的事件，自动兜底处理的不打扰，见 config.yaml 的
gui.notifications 注释）：批次完成 / 单本需复核 / 识别未完整 / API Key 缺失、鉴权失败、
额度不足 / 批次异常。引擎自动降级、逐页失败、限流冷却等只在日志区呈现。
"""

import ctypes
import threading
import time

NIM_MODIFY = 0x00000001          # NIM_MODIFY
NIF_INFO = 0x00000010            # NOTIFYICONDATAW.uFlags 的 NIF_INFO 位
NIIF_INFO = 0x00000001           # dwInfoFlags：普通信息气泡（带提示音）
NIIF_NOSOUND = 0x00000010        # dwInfoFlags：静音气泡


class NOTIFYICONDATAW(ctypes.Structure):
    """NOTIFYICONDATAW（字段布局与 Windows SDK / pystray 定义一致）。"""

    class _VERSION_OR_TIMEOUT(ctypes.Union):
        _fields_ = [
            ("uTimeout", ctypes.c_uint),
            ("uVersion", ctypes.c_uint),
        ]

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_ulong),
            ("Data2", ctypes.c_ushort),
            ("Data3", ctypes.c_ushort),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("hWnd", ctypes.c_void_p),
        ("uID", ctypes.c_uint),
        ("uFlags", ctypes.c_uint),
        ("uCallbackMessage", ctypes.c_uint),
        ("hIcon", ctypes.c_void_p),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", ctypes.c_ulong),
        ("dwStateMask", ctypes.c_ulong),
        ("szInfo", ctypes.c_wchar * 256),
        ("version_or_timeout", _VERSION_OR_TIMEOUT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", ctypes.c_uint),
        ("guidItem", _GUID),
        ("hBalloonIcon", ctypes.c_void_p),
    ]

    _anonymous_ = ["version_or_timeout"]


def _shell_notify(data):
    try:
        return bool(ctypes.windll.user32.Shell_NotifyIconW(NIM_MODIFY,
                                                           ctypes.byref(data)))
    except Exception:
        return False


def show_balloon(hwnd, uid, title, message, sound=True):
    """对已存在的托盘图标弹气泡。

    hwnd/uid 必须与托盘图标注册时一致（本项目的 TrayIcon 以
    ``hWnd=图标消息窗口``、``uID=id(icon)`` 注册）。图标未就绪或调用失败时
    返回 False，调用方静默降级即可。
    """
    if not hwnd:
        return False
    try:
        data = NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        data.hWnd = hwnd
        data.uID = uid & 0xFFFFFFFF
        data.uFlags = NIF_INFO
        data.szInfoTitle = (title or "")[:63]
        data.szInfo = (message or "")[:255]
        data.dwInfoFlags = NIIF_INFO if sound else NIIF_NOSOUND
        return _shell_notify(data)
    except Exception:
        return False


class Notifier:
    """通知策略：同类限流 + 每批上限，线程安全。

    sender 为 ``callable(title, message) -> bool``（GUI 传入托盘气泡发送器）；
    发送失败或未配置时静默跳过。
    """

    def __init__(self, enabled=True, min_interval=10.0, batch_cap=8, sender=None):
        self.enabled = enabled
        self.min_interval = float(min_interval)      # 同类通知最短间隔（秒）
        self.batch_cap = int(batch_cap)              # 每批同类通知上限（0=不限）
        self._sender = sender
        self._last_sent = {}    # kind -> monotonic 时间戳
        self._batch_counts = {}  # kind -> 本批已发次数
        self._lock = threading.Lock()

    def reset_batch(self):
        """新一批开始时重置计数（批次完成通知本身只发一条，不受此影响）。"""
        with self._lock:
            self._batch_counts = {}

    def notify(self, kind, title, message):
        """按策略发送一条通知；被限流/封顶/未启用/无发送器时返回 False。"""
        if not self.enabled:
            return False
        now = time.monotonic()
        with self._lock:
            last = self._last_sent.get(kind)
            if last is not None and now - last < self.min_interval:
                return False
            if self.batch_cap:
                if self._batch_counts.get(kind, 0) >= self.batch_cap:
                    return False
                self._batch_counts[kind] = self._batch_counts.get(kind, 0) + 1
            self._last_sent[kind] = now
        sender = self._sender
        if sender is None:
            return False
        try:
            return bool(sender(title, message))
        except Exception:
            return False
