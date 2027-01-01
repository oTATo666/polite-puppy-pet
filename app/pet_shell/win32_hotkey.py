"""Windows 原生热键（RegisterHotKey）、单实例互斥体、工作区枚举与 DPI 客户区精确尺寸。

红线 13：绝不使用键盘钩子（SetWindowsHookEx），仅使用 Win32 RegisterHotKey / UnregisterHotKey。
非 Windows 平台或无头测试环境下安全降级，不抛异常。
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.pet_shell import geometry as geo
from app.pet_shell import hotkeys

_LOG = logging.getLogger("ppn.win32")

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183

MONITORINFOF_PRIMARY = 0x00000001
SPI_GETWORKAREA = 0x0030

SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010

APP_USER_MODEL_ID = "PolitePuppyNext.DesktopApp"

SM_CXICON = 11
SM_CYICON = 12
SM_CXSMICON = 49
SM_CYSMICON = 50
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1

_VK_MAP: dict[str, int] = {
    "Space": 0x20,
    "Tab": 0x09,
    "Enter": 0x0D,
    "Return": 0x0D,
    "Esc": 0x1B,
    "Escape": 0x1B,
    "`": 0xC0,
    "~": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
}
for _i in range(1, 13):
    _VK_MAP[f"F{_i}"] = 0x6F + _i


def parse_win32_hotkey(combo: str) -> tuple[int, int]:
    """把规范化的热键字符串（如 'Ctrl+Alt+Space'）转为 (modifiers, vk)。"""
    norm = hotkeys.normalize(combo)
    parts = norm.split("+")
    mods = MOD_NOREPEAT
    for m in parts[:-1]:
        if m == "Ctrl":
            mods |= MOD_CONTROL
        elif m == "Alt":
            mods |= MOD_ALT
        elif m == "Shift":
            mods |= MOD_SHIFT
        elif m == "Win":
            mods |= MOD_WIN
    key = parts[-1]
    if key in _VK_MAP:
        vk = _VK_MAP[key]
    elif len(key) == 1 and ("A" <= key <= "Z" or "0" <= key <= "9"):
        vk = ord(key)
    else:
        raise ValueError(f"不支持的 Win32 热键主键：{key!r}")
    return mods, vk


def probe_win32_hotkey(combo: str) -> bool:
    """探测该热键能否在当前 Windows 会话注册（立即注册再释放，不留占位）。"""
    if sys.platform != "win32":
        return False
    try:
        mods, vk = parse_win32_hotkey(combo)
    except ValueError:
        return False
    user32 = ctypes.windll.user32
    probe_id = 0x7E01
    ok = bool(user32.RegisterHotKey(None, probe_id, mods, vk))
    if ok:
        user32.UnregisterHotKey(None, probe_id)
    return ok


class Win32HotkeyListener:
    """在独立消息循环线程内注册并监听单个 Win32 RegisterHotKey。"""

    def __init__(self, hotkey_id: int = 0x7E10) -> None:
        self._hotkey_id = hotkey_id
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._registered = False
        self._combo: str | None = None
        self._lock = threading.Lock()

    @property
    def active_combo(self) -> str | None:
        return self._combo if self._registered else None

    def start(self, combo: str, on_trigger: Callable[[], None]) -> bool:
        """在后台线程注册热键并开始消息循环；返回是否注册成功。"""
        if sys.platform != "win32":
            return False
        try:
            mods, vk = parse_win32_hotkey(combo)
        except ValueError:
            return False

        self.stop()
        self._ready.clear()
        self._registered = False
        self._combo = hotkeys.normalize(combo)

        def _loop() -> None:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            self._thread_id = int(kernel32.GetCurrentThreadId())
            ok = bool(user32.RegisterHotKey(None, self._hotkey_id, mods, vk))
            self._registered = ok
            self._ready.set()
            if not ok:
                return
            msg = wintypes.MSG()
            try:
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == WM_HOTKEY and msg.wParam == self._hotkey_id:
                        try:
                            on_trigger()
                        except Exception:  # noqa: BLE001 - 回调异常不终止热键循环
                            pass
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            finally:
                user32.UnregisterHotKey(None, self._hotkey_id)
                self._registered = False

        with self._lock:
            self._thread = threading.Thread(target=_loop, name="ppn-win32-hotkey", daemon=True)
            self._thread.start()
        self._ready.wait(timeout=2.0)
        return self._registered

    def stop(self) -> None:
        """优雅停止热键消息循环并注销热键，不留后台线程。"""
        with self._lock:
            thread = self._thread
            tid = self._thread_id
            self._thread = None
            self._thread_id = None
        if thread is None:
            return
        if sys.platform == "win32" and tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:  # noqa: BLE001
                pass
        thread.join(timeout=2.0)
        self._registered = False


class SingleInstanceMutex:
    """Windows 单实例互斥体（默认 Global\\PolitePuppyNext.GUI）。

    AG-1D 修复：若 CreateMutexW 返回 NULL 且 GetLastError() == ERROR_ACCESS_DENIED (5)，
    说明已有高权限（管理员）实例持有该全局互斥体，严禁回落到 Local\\ 放行，必须直接拦截。
    """

    DEFAULT_NAME = r"Global\PolitePuppyNext.GUI"

    def __init__(self, name: str = DEFAULT_NAME) -> None:
        self.name = name
        self._handle: int | None = None
        self.already_running = False
        self.access_denied = False

    def acquire(self, *, kernel32: Any = None) -> bool:
        """获取互斥体；若已有实例运行（含跨权限 ERROR_ACCESS_DENIED）返回 False。"""
        if kernel32 is None and sys.platform != "win32":
            return True
        k32 = kernel32 or ctypes.windll.kernel32
        k32.SetLastError(0)
        handle = k32.CreateMutexW(None, False, self.name)
        err = int(k32.GetLastError())
        if not handle:
            if err == ERROR_ACCESS_DENIED:
                self.already_running = True
                self.access_denied = True
                _LOG.warning(
                    "单实例互斥体 %s 触发 ERROR_ACCESS_DENIED (5)：检测到已有高权限实例运行，拒绝启动双实例",
                    self.name,
                )
                return False
            # 其他未知系统错误同样保守拦截，不静默放行双实例
            self.already_running = True
            _LOG.warning("创建单实例互斥体 %s 失败（err=%d），保守阻止重复启动", self.name, err)
            return False
        self._handle = int(handle)
        if err == ERROR_ALREADY_EXISTS:
            self.already_running = True
            self.release(kernel32=k32)
            return False
        return True

    def release(self, *, kernel32: Any = None) -> None:
        if not self._handle:
            return
        if kernel32 is None and sys.platform != "win32":
            self._handle = None
            return
        k32 = kernel32 or ctypes.windll.kernel32
        try:
            k32.CloseHandle(wintypes.HANDLE(self._handle))
        except Exception:  # noqa: BLE001
            pass
        self._handle = None


def _system_dpi_scale() -> float:
    """获取当前进程主屏 DPI 缩放比（如 150% → 1.5），用于把 Win32 物理工作区转为 pywebview 逻辑坐标。"""
    if sys.platform != "win32":
        return 1.0
    try:
        user32 = ctypes.windll.user32
        if hasattr(user32, "GetDpiForSystem"):
            dpi = int(user32.GetDpiForSystem())
            if dpi >= 96:
                return dpi / 96.0
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def _phys_rect_to_logical(left: int, top: int, right: int, bottom: int, scale: float) -> geo.Rect:
    s = scale if scale >= 1.0 else 1.0
    lx = int(round(left / s))
    ly = int(round(top / s))
    lw = max(1, int(round((right - left) / s)))
    lh = max(1, int(round((bottom - top) / s)))
    return geo.Rect(lx, ly, lw, lh)


def _primary_workarea_fallback() -> geo.Rect | None:
    """使用 SystemParametersInfoW(SPI_GETWORKAREA) 获取主屏排除任务栏后的逻辑工作区。"""
    if sys.platform != "win32":
        return None
    try:
        r = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(r), 0):
            if r.right > r.left and r.bottom > r.top:
                return _phys_rect_to_logical(r.left, r.top, r.right, r.bottom, _system_dpi_scale())
    except Exception:  # noqa: BLE001
        pass
    return None


@dataclass(frozen=True)
class MonitorInfo:
    """单个显示器的逻辑工作区与设备标识（用于高 DPI 逻辑坐标持久化与拔屏回主屏夹取）。"""

    device_id: str
    rect: geo.Rect
    is_primary: bool = True
    dpi: int = 96


def enumerate_monitor_infos() -> list[MonitorInfo]:
    """枚举当前 Windows 所有显示器的逻辑工作区与稳定设备标识（主屏排第 0 位）。"""
    fallback_rect = _primary_workarea_fallback() or geo.Rect(0, 0, 1920, 1040)
    fallback = [MonitorInfo(device_id="DISPLAY_PRIMARY", rect=fallback_rect, is_primary=True, dpi=96)]
    if sys.platform != "win32":
        return fallback
    try:
        user32 = ctypes.windll.user32
        scale = _system_dpi_scale()
        dpi_val = max(96, int(round(scale * 96)))
        primary_list: list[MonitorInfo] = []
        others: list[MonitorInfo] = []

        class MONITORINFOEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

        MonitorEnumProc = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _cb(hmon, _hdc, _lprect, _lparam):
            mi = MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcWork
                if r.right > r.left and r.bottom > r.top:
                    rect = _phys_rect_to_logical(r.left, r.top, r.right, r.bottom, scale)
                    is_pri = bool(mi.dwFlags & MONITORINFOF_PRIMARY)
                    dev_id = str(mi.szDevice or "").strip() or (
                        "DISPLAY_PRIMARY" if is_pri else f"DISPLAY_{len(others) + 2}"
                    )
                    info = MonitorInfo(device_id=dev_id, rect=rect, is_primary=is_pri, dpi=dpi_val)
                    if is_pri:
                        primary_list.append(info)
                    else:
                        others.append(info)
            return True

        user32.EnumDisplayMonitors(None, None, MonitorEnumProc(_cb), 0)
        ordered = primary_list + others
        if ordered:
            return ordered
    except Exception:  # noqa: BLE001
        pass
    return fallback


def enumerate_monitors() -> list[geo.Rect]:
    """枚举当前 Windows 所有显示器逻辑工作区（rcWork 排除任务栏，已按 DPI 归一化对齐 pywebview）。"""
    return [m.rect for m in enumerate_monitor_infos()]


def pick_monitor_info(rect: geo.Rect, monitors: list[MonitorInfo]) -> MonitorInfo | None:
    if not monitors:
        return None
    idx = geo.pick_monitor(rect, [m.rect for m in monitors])
    return monitors[idx]


def restore_rect_with_monitor(
    saved: dict[str, Any] | None,
    default: geo.Rect,
    monitor_infos: list[MonitorInfo],
    *,
    force_size: tuple[int, int] | None = None,
    margin: int = 4,
) -> tuple[geo.Rect, str]:
    """按逻辑坐标 + 显示器标识恢复窗口位置；副屏拔掉后自动夹取至主屏可见工作区。"""
    if not monitor_infos:
        return default, "DISPLAY_PRIMARY"
    primary = next((m for m in monitor_infos if m.is_primary), monitor_infos[0])

    if not isinstance(saved, dict):
        clamped = geo.clamp_to_monitor(default, primary.rect, margin=margin)
        return clamped, primary.device_id

    try:
        sx = int(saved["x"])
        sy = int(saved["y"])
        sw = int(force_size[0]) if force_size is not None else max(120, int(saved["w"]))
        sh = int(force_size[1]) if force_size is not None else max(120, int(saved["h"]))
    except (KeyError, TypeError, ValueError):
        clamped = geo.clamp_to_monitor(default, primary.rect, margin=margin)
        return clamped, primary.device_id

    candidate = geo.Rect(sx, sy, sw, sh)
    saved_mon_id = str(saved.get("monitor_id") or "").strip()
    if saved_mon_id:
        matched = next((m for m in monitor_infos if m.device_id == saved_mon_id), None)
        if matched is not None:
            return geo.clamp_to_monitor(candidate, matched.rect, margin=margin), matched.device_id
        # 副屏已拔掉：自动夹取到主屏工作区可见范围（保持逻辑尺寸不变）
        return geo.clamp_to_monitor(candidate, primary.rect, margin=margin), primary.device_id

    # 旧版未记录 monitor_id：按当前多屏可见性自动夹取并补齐显示器标识
    all_rects = [m.rect for m in monitor_infos]
    if geo.is_visible(candidate, all_rects):
        idx = geo.pick_monitor(candidate, all_rects)
        chosen = monitor_infos[idx]
        return geo.clamp_to_monitor(candidate, chosen.rect, margin=margin), chosen.device_id
    return geo.clamp_to_monitor(candidate, primary.rect, margin=margin), primary.device_id


def clamp_into_workarea(rect: geo.Rect, monitors: list[geo.Rect], *, margin: int = 4) -> geo.Rect:
    """将窗口完整夹取进所在显示器的 rcWork 工作区内（排除任务栏），绝不掉到任务栏后面。"""
    if not monitors:
        return rect
    idx = geo.pick_monitor(rect, monitors)
    m = monitors[idx]
    max_x = max(m.x, m.right - rect.w - margin)
    max_y = max(m.y, m.bottom - rect.h - margin)
    min_x = min(m.x + margin, max_x)
    min_y = min(m.y + margin, max_y)
    x = min(max(rect.x, min_x), max_x)
    y = min(max(rect.y, min_y), max_y)
    return geo.Rect(int(x), int(y), rect.w, rect.h)


def logical_to_physical_px(logical_px: int, dpi: int) -> int:
    """按目标 DPI 把逻辑像素精确换算为物理像素（如 150% DPI=144 下 220 → 330）。"""
    safe_dpi = max(96, int(dpi or 96))
    return max(1, int(round(int(logical_px) * safe_dpi / 96.0)))


def get_window_dpi(hwnd: int) -> int:
    """读取窗口当前 DPI（优先 GetDpiForWindow，回退 GetDpiForSystem / 96）。"""
    if sys.platform != "win32":
        return 96
    try:
        user32 = ctypes.windll.user32
        if hwnd and hasattr(user32, "GetDpiForWindow"):
            val = int(user32.GetDpiForWindow(wintypes.HWND(hwnd)))
            if val >= 96:
                return val
        if hasattr(user32, "GetDpiForSystem"):
            val = int(user32.GetDpiForSystem())
            if val >= 96:
                return val
    except Exception:  # noqa: BLE001
        pass
    return 96


def get_window_physical_size(hwnd: int) -> tuple[int, int]:
    """读取窗口当前真实物理像素尺寸（GetWindowRect，失败返回 (0, 0)）。

    透明宠窗在 pywebview 里先按含边框的 Size 创建、再切 frameless，WinForms 会把外框
    收缩成「原客户区」尺寸；因此绝不能用「逻辑尺寸 × DPI」推算蒙版，必须读真实外框。
    """
    if sys.platform != "win32" or not hwnd:
        return (0, 0)
    try:
        rect = wintypes.RECT()
        if ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            w = int(rect.right) - int(rect.left)
            h = int(rect.bottom) - int(rect.top)
            if w > 0 and h > 0:
                return (w, h)
    except Exception:  # noqa: BLE001
        pass
    return (0, 0)


def get_pywebview_hwnd(win: Any) -> int:
    """从 pywebview WinForms 窗口提取原生 HWND（无则返回 0）。"""
    if win is None or sys.platform != "win32":
        return 0
    try:
        native = getattr(win, "native", None)
        handle = getattr(native, "Handle", None)
        if handle is not None:
            if hasattr(handle, "ToInt64"):
                return int(handle.ToInt64())
            return int(handle)
    except Exception:  # noqa: BLE001
        pass
    try:
        title = getattr(win, "title", None)
        if title:
            hwnd = int(ctypes.windll.user32.FindWindowW(None, str(title)))
            if hwnd:
                return hwnd
    except Exception:  # noqa: BLE001
        pass
    return 0


def set_window_client_size(hwnd: int, logical_w: int, logical_h: int) -> tuple[int, int] | None:
    """按窗口当前 DPI 与客户区差值，精确用 SetWindowPos 设定物理宽高（不缩水、不被 200 下限钳制）。"""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        user32 = ctypes.windll.user32
        dpi = get_window_dpi(hwnd)
        phys_w = logical_to_physical_px(logical_w, dpi)
        phys_h = logical_to_physical_px(logical_h, dpi)

        wrect = wintypes.RECT()
        crect = wintypes.RECT()
        dw = dh = 0
        if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(wrect)) and user32.GetClientRect(
            wintypes.HWND(hwnd), ctypes.byref(crect)
        ):
            cur_ww = int(wrect.right - wrect.left)
            cur_wh = int(wrect.bottom - wrect.top)
            cur_cw = int(crect.right - crect.left)
            cur_ch = int(crect.bottom - crect.top)
            if cur_ww >= cur_cw and cur_wh >= cur_ch:
                dw = cur_ww - cur_cw
                dh = cur_wh - cur_ch

        target_w = phys_w + dw
        target_h = phys_h + dh
        ok = bool(
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                None,
                0,
                0,
                target_w,
                target_h,
                SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE,
            )
        )
        return (target_w, target_h) if ok else None
    except Exception:  # noqa: BLE001
        return None


def set_app_user_model_id(
    app_id: str = APP_USER_MODEL_ID,
    *,
    shell32: Any = None,
) -> bool:
    """设置 Windows 显式 AppUserModelID，确保任务栏分组、固定与图标一致。"""
    if shell32 is None and sys.platform != "win32":
        return False
    s32 = shell32 or ctypes.windll.shell32
    try:
        if shell32 is None:
            s32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
            s32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        hr = int(s32.SetCurrentProcessExplicitAppUserModelID(str(app_id)))
        return hr == 0
    except Exception:  # noqa: BLE001
        return False


class WindowIconHandle:
    """持有窗口小/大 HICON 句柄，退出时统一 DestroyIcon 释放。"""

    def __init__(
        self,
        *,
        small_hicon: int = 0,
        big_hicon: int = 0,
        small_size: tuple[int, int] = (0, 0),
        big_size: tuple[int, int] = (0, 0),
        user32: Any = None,
    ) -> None:
        self.small_hicon = int(small_hicon or 0)
        self.big_hicon = int(big_hicon or 0)
        self.small_size = small_size
        self.big_size = big_size
        self._user32 = user32

    @property
    def active(self) -> bool:
        return bool(self.small_hicon or self.big_hicon)

    def destroy(self) -> int:
        """调用 DestroyIcon 释放所有非零图标句柄（幂等，返回释放个数）。"""
        released = 0
        u32 = self._user32 or (ctypes.windll.user32 if sys.platform == "win32" else None)
        if u32 is not None and self._user32 is None:
            try:
                u32.DestroyIcon.argtypes = [wintypes.HICON]
                u32.DestroyIcon.restype = wintypes.BOOL
            except Exception:  # noqa: BLE001
                pass
        for attr in ("small_hicon", "big_hicon"):
            h = int(getattr(self, attr, 0) or 0)
            setattr(self, attr, 0)
            if h and u32 is not None:
                try:
                    if u32.DestroyIcon(wintypes.HICON(h) if self._user32 is None else h):
                        released += 1
                except Exception:  # noqa: BLE001
                    pass
        return released


def apply_window_icon(
    hwnd: int,
    ico_path: Path | str,
    *,
    user32: Any = None,
) -> WindowIconHandle:
    """按 GetSystemMetrics(SM_CXSMICON / SM_CXICON) 高 DPI 自适应尺寸绑定窗口标题栏与任务栏图标。"""
    path = Path(ico_path)
    if not hwnd or not path.is_file():
        return WindowIconHandle(user32=user32)
    if user32 is None and sys.platform != "win32":
        return WindowIconHandle()

    u32 = user32 or ctypes.windll.user32
    is_real_win32 = user32 is None
    if is_real_win32:
        try:
            u32.GetSystemMetrics.argtypes = [ctypes.c_int]
            u32.GetSystemMetrics.restype = ctypes.c_int
            u32.LoadImageW.argtypes = [
                wintypes.HINSTANCE,
                wintypes.LPCWSTR,
                wintypes.UINT,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            u32.LoadImageW.restype = wintypes.HANDLE
            u32.SendMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            u32.SendMessageW.restype = wintypes.LPARAM
        except Exception:  # noqa: BLE001
            pass

    try:
        sm_w = max(1, int(u32.GetSystemMetrics(SM_CXSMICON) or 16))
        sm_h = max(1, int(u32.GetSystemMetrics(SM_CYSMICON) or sm_w))
        big_w = max(1, int(u32.GetSystemMetrics(SM_CXICON) or 32))
        big_h = max(1, int(u32.GetSystemMetrics(SM_CYICON) or big_w))

        ico_str = str(path.resolve())
        h_small = int(u32.LoadImageW(None, ico_str, IMAGE_ICON, sm_w, sm_h, LR_LOADFROMFILE) or 0)
        h_big = int(u32.LoadImageW(None, ico_str, IMAGE_ICON, big_w, big_h, LR_LOADFROMFILE) or 0)

        hwnd_arg = wintypes.HWND(hwnd) if is_real_win32 else int(hwnd)
        if h_small:
            u32.SendMessageW(hwnd_arg, WM_SETICON, ICON_SMALL, h_small)
        if h_big:
            u32.SendMessageW(hwnd_arg, WM_SETICON, ICON_BIG, h_big)
        return WindowIconHandle(
            small_hicon=h_small,
            big_hicon=h_big,
            small_size=(sm_w, sm_h),
            big_size=(big_w, big_h),
            user32=user32,
        )
    except Exception:  # noqa: BLE001
        return WindowIconHandle(user32=user32)


# ---------- AG-6d 进程树残留守卫（按镜像名检查主进程与归属子进程） ----------

TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


@dataclass(frozen=True)
class ProcessEntry:
    pid: int
    ppid: int
    image_name: str


def snapshot_processes() -> list[ProcessEntry]:
    """使用 Win32 CreateToolhelp32Snapshot 采集当前进程列表（纯 ctypes，零 shell=True）。"""
    if sys.platform != "win32":
        return []

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []
    entries: list[ProcessEntry] = []
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                entries.append(
                    ProcessEntry(
                        pid=int(pe.th32ProcessID),
                        ppid=int(pe.th32ParentProcessID),
                        image_name=str(pe.szExeFile),
                    )
                )
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    return entries


def find_app_process_tree(
    root_image: str = "PolitePuppyNext.exe",
    child_images: tuple[str, ...] = ("msedgewebview2.exe",),
    *,
    processes: list[ProcessEntry] | None = None,
) -> dict[str, Any]:
    """按镜像名定位主进程及其归属子进程树（仅统计归属主进程的 WebView2，绝不误伤无关进程）。"""
    procs = list(processes) if processes is not None else snapshot_processes()
    root_low = str(root_image).strip().lower()
    child_set = {str(c).strip().lower() for c in child_images if str(c).strip()}

    by_ppid: dict[int, list[ProcessEntry]] = {}
    for p in procs:
        by_ppid.setdefault(p.ppid, []).append(p)

    roots = [p for p in procs if p.image_name.lower() == root_low]
    visited: set[int] = {p.pid for p in roots}
    queue: list[int] = [p.pid for p in roots]
    descendants: list[ProcessEntry] = []

    while queue:
        cur_pid = queue.pop(0)
        for ch in by_ppid.get(cur_pid, ()):
            if ch.pid in visited:
                continue
            visited.add(ch.pid)
            descendants.append(ch)
            queue.append(ch.pid)

    matched_children = [
        p for p in descendants if (not child_set or p.image_name.lower() in child_set)
    ]
    return {
        "root_image": root_image,
        "roots": [{"pid": p.pid, "ppid": p.ppid, "image_name": p.image_name} for p in roots],
        "children": [
            {"pid": p.pid, "ppid": p.ppid, "image_name": p.image_name} for p in matched_children
        ],
        "all_descendants_count": len(descendants),
        "total_count": len(roots) + len(matched_children),
        "clean": (len(roots) == 0 and len(matched_children) == 0),
    }
