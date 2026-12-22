"""单实例锁：重复启动时唤起已有进程的主窗口，不另开新进程。

机制（Windows 命名内核对象）：
- 命名互斥体 CreateMutexW 判重：GetLastError == ERROR_ALREADY_EXISTS 说明
  首个实例还在跑；首个实例必须持有互斥体句柄直到进程退出（句柄随进程
  结束自动释放）。
- 命名事件 CreateEventW（自动复位）唤起：后启动的实例 SetEvent 通知，
  首个实例在 GUI 主循环里非阻塞轮询（root.after，300ms）收到后调用
  _show_window() 恢复并聚焦主窗口，本进程随即退出。

非 win32 平台全部放行（返回 True / 空操作），不影响跨平台测试。
"""

import ctypes
import hashlib
import os
import sys

def _scope_tag() -> str:
    """默认命名对象按用户+安装路径隔离，避免同会话他人/他处预先抢注。"""
    ident = "|".join((os.environ.get("USERDOMAIN", ""),
                      os.environ.get("USERNAME", ""),
                      os.path.dirname(os.path.abspath(__file__))))
    return hashlib.md5(ident.encode("utf-8", "ignore")).hexdigest()[:10]


_MUTEX_NAME = rf"Local\BatchOCR_SingleInstance_{_scope_tag()}"
_EVENT_NAME = rf"Local\BatchOCR_ShowWindowEvent_{_scope_tag()}"

ERROR_ALREADY_EXISTS = 183
WAIT_OBJECT_0 = 0

_kernel32 = None
_held_mutex = None  # 首个实例持有的互斥体句柄（模块级，存活到进程退出）


def _k32():
    global _kernel32
    if _kernel32 is None:
        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool,
                                           ctypes.c_wchar_p]
        _kernel32.CreateMutexW.restype = ctypes.c_void_p
        _kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_bool,
                                           ctypes.c_bool, ctypes.c_wchar_p]
        _kernel32.CreateEventW.restype = ctypes.c_void_p
        _kernel32.SetEvent.argtypes = [ctypes.c_void_p]
        _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        _kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        _kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    return _kernel32


def is_first_instance(name=None):
    """创建命名互斥体。True=本进程是首个实例；False=已有实例在运行。

    name 仅测试用；正式路径用模块默认名。
    """
    global _held_mutex
    if sys.platform != "win32":
        return True
    k32 = _k32()
    handle = k32.CreateMutexW(None, False, name or _MUTEX_NAME)
    if not handle:
        # fail-closed：创建失败时若放行，会退化为「探测+拉起」不原子，
        # 重新触发 2026-11-25/26 同目录重复批次事故；也不能静默返回 False
        # 让 GUI 误以为「已有实例」而无声退出，必须显式报错。
        raise OSError(ctypes.get_last_error(),
                      "无法创建单实例互斥体，拒绝启动以避免重复批次")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(handle)
        return False
    _held_mutex = handle  # 持有句柄，进程存活期间互斥体不释放
    return True


def batch_mutex_name(output_dir):
    """按输出目录生成「批次互斥体」名：同一输出目录只允许一个 main.py 在跑。

    2026-11-25 事故：同一目录先后/并发起了 10 个批次，3 个 run 同时未收尾，
    各自重启时把对方标成 interrupted，还会重复上传同一本书、争抢 MinerU 额度。
    以输出目录作键（而不是全局名）是为了让「不同 output」仍可并行。
    """
    norm = os.path.normcase(os.path.abspath(output_dir or "."))
    digest = hashlib.md5(norm.encode("utf-8", "ignore")).hexdigest()[:12]
    return rf"Local\BatchOCR_BatchWorker_{digest}"


def launch_guard_name(output_dir):
    """按输出目录生成「启动闸」名：GUI 起子进程前短暂持有。

    2026-11-26 事故：两个 GUI 窗口同时点「开始处理」，各自 is_busy 探测都在
    对方子进程拿到批次互斥体**之前**返回空闲 → 同目录起了两个一模一样的批次。
    探测和拉起必须是一个跨进程的原子动作，因此单独加一把只用几百毫秒的闸。
    """
    norm = os.path.normcase(os.path.abspath(output_dir or "."))
    digest = hashlib.md5(norm.encode("utf-8", "ignore")).hexdigest()[:12]
    return rf"Local\BatchOCR_LaunchGuard_{digest}"


def try_lock(name: str):
    """非阻塞抢一把短命互斥体：句柄 = 抢到；None = 别人正持有。

    非 win32 返回 True（调用方用 ``if guard is None`` 判冲突，True 视为成功）。
    """
    if sys.platform != "win32":
        return True
    k32 = _k32()
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return None  # fail-closed：创建失败视为抢锁失败，不放行原子闸
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(handle)
        return None
    return handle


def unlock(handle) -> None:
    """释放 :func:`try_lock` 的句柄（句柄随进程退出也会释放）。"""
    if not handle or handle is True:
        return
    try:
        _k32().CloseHandle(handle)
    except Exception:
        pass


def is_busy(name=None):
    """只探测、不持有互斥体：GUI 在拉起子进程前用。

    is_first_instance 会把句柄留在模块全局（进程存活期间一直占着），
    GUI 若直接用它判断，子进程反而会被自己挡在门外，所以单独给一个探测函数。
    """
    if sys.platform != "win32":
        return False
    k32 = _k32()
    handle = k32.CreateMutexW(None, False, name or _MUTEX_NAME)
    if not handle:
        return True  # fail-closed：无法确定空闲时按忙处理
    busy = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
    k32.CloseHandle(handle)
    return busy


def signal_show_window(name=None):
    """通知已运行的实例显示主窗口（后启动的实例调用后应立即退出）。"""
    if sys.platform != "win32":
        return
    k32 = _k32()
    event = k32.CreateEventW(None, False, False, name or _EVENT_NAME)
    if event:
        k32.SetEvent(event)
        k32.CloseHandle(event)


def create_show_event(name=None):
    """首个实例创建命名事件并返回句柄，供 GUI 主循环轮询。"""
    if sys.platform != "win32":
        return None
    return _k32().CreateEventW(None, False, False, name or _EVENT_NAME)


def wait_show_event(handle):
    """非阻塞轮询事件：已置位返回 True（自动复位事件消费后复位）。"""
    if not handle:
        return False
    return _k32().WaitForSingleObject(handle, 0) == WAIT_OBJECT_0
