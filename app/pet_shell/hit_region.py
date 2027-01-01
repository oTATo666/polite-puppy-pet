"""AG-6b 透明区点击穿透、Alpha 并集轮廓蒙版与全屏/锁屏节能协调器。

设计要点：
- 针对 Windows + pywebview（WinForms + WebView2 DirectComposition）实测验证：
  使用 `ExtCreateRegion` + `SetWindowRgn` 对顶层 HWND 应用 Alpha 并集轮廓裁剪，
  不触碰 `WS_EX_LAYERED`、绝不裸调 `SetWindowPos`、绝不使用键盘/鼠标钩子，
  透明角落原生点击穿透到下方窗口且零 `#F0F0F0` 灰底风险；
- Win32 GDI 句柄所有权铁律：`SetWindowRgn` 返回非 0 成功后由系统接管 `hrgn` 所有权，
  绝不再调用 `DeleteObject(hrgn)`；仅在 `SetWindowRgn` 返回 0 失败时释放 `hrgn`；
- 安全兜底：蒙版加载失败、右键菜单展开、或正在拖拽时强制 `SetWindowRgn(hwnd, 0, True)`
  保持全窗可交互（宁可挡点击，绝不让小狗点不到）；
- 资源卫生（D9）：窗口隐藏/最小化、锁屏或 `SHQueryUserNotificationState` 命中全屏视频/游戏时，
  自动暂停高频轮询并通知前端 `setPaused(true)`，离开后自动恢复。
"""
from __future__ import annotations

import ctypes
import logging
import struct
import sys
import threading
import time
from collections import OrderedDict
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageChops, ImageDraw, ImageFilter

_LOG = logging.getLogger("ppn.hit_region")

RDH_RECTANGLES = 1
DEFAULT_ALPHA_THRESHOLD = 16
DEFAULT_POLL_HZ = 12.0
PAUSED_POLL_INTERVAL_S = 0.5
_QUIET_CHECK_INTERVAL_S = 0.5
_MASK_CACHE_MAX = 32
_MASK_CACHE_LOCK = threading.Lock()
_MASK_CACHE: OrderedDict[tuple[Any, ...], "AlphaUnionMask"] = OrderedDict()

# Win32 SHQueryUserNotificationState 枚举
QUNS_NOT_PRESENT = 1            # 锁屏 / 屏保 / 快速切换用户
QUNS_BUSY = 2                   # 全屏应用 / 视频
QUNS_RUNNING_D3D_FULL_SCREEN = 3  # 全屏 D3D 游戏
QUNS_PRESENTATION_MODE = 4      # 演示模式
_QUIET_NOTIFICATION_STATES: dict[int, str] = {
    QUNS_NOT_PRESENT: "locked_or_screensaver",
    QUNS_BUSY: "fullscreen_busy",
    QUNS_RUNNING_D3D_FULL_SCREEN: "fullscreen_d3d",
    QUNS_PRESENTATION_MODE: "presentation_mode",
}


def is_system_quiet_or_locked(
    hwnd: int = 0,
    *,
    shell32: Any = None,
    user32: Any = None,
) -> tuple[bool, str]:
    """检测窗口隐藏/最小化、系统锁屏或全屏视频/游戏状态。"""
    if shell32 is None and user32 is None and sys.platform != "win32":
        return False, "non_win32"

    u32 = user32 or (ctypes.windll.user32 if sys.platform == "win32" else None)
    if hwnd and u32 is not None:
        try:
            if bool(u32.IsIconic(wintypes.HWND(hwnd))):
                return True, "window_minimized"
            if not bool(u32.IsWindowVisible(wintypes.HWND(hwnd))):
                return True, "window_hidden"
        except Exception:  # noqa: BLE001
            pass

    s32 = shell32 or (ctypes.windll.shell32 if sys.platform == "win32" else None)
    if s32 is not None:
        try:
            state = ctypes.c_int(0)
            hr = int(s32.SHQueryUserNotificationState(ctypes.byref(state)))
            if hr == 0:
                reason = _QUIET_NOTIFICATION_STATES.get(int(state.value))
                if reason:
                    return True, reason
        except Exception:  # noqa: BLE001
            pass

    return False, "active"


def build_rgndata_bytes(rects: list[tuple[int, int, int, int]]) -> bytes:
    """将已排序且互不重叠的 (l, t, r, b) 矩形列表打包为 Win32 RGNDATA 字节流。"""
    valid = [(int(l), int(t), int(r), int(b)) for l, t, r, b in rects if r > l and b > t]
    if not valid:
        return b""
    min_x = min(r[0] for r in valid)
    min_y = min(r[1] for r in valid)
    max_x = max(r[2] for r in valid)
    max_y = max(r[3] for r in valid)
    count = len(valid)
    header = struct.pack("<8i", 32, RDH_RECTANGLES, count, count * 16, min_x, min_y, max_x, max_y)
    body = b"".join(struct.pack("<4i", l, t, r, b) for l, t, r, b in valid)
    return header + body


class AlphaUnionMask:
    """单帧/多帧动画全帧 Alpha 并集轮廓蒙版（映射到窗口实际物理像素坐标系）。"""

    def __init__(
        self,
        width: int,
        height: int,
        bitmap: bytes,
        *,
        frame_count: int = 1,
        source_path: str = "",
    ) -> None:
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        if len(bitmap) != self.width * self.height:
            raise ValueError("bitmap 尺寸不匹配")
        self._bitmap = bitmap
        self.frame_count = max(1, int(frame_count))
        self.source_path = source_path

    @classmethod
    def from_file(
        cls,
        image_path: Path | str,
        window_width: int,
        window_height: int,
        *,
        padding_px: int = 6,
        shadow_pad_px: int = 6,
        alpha_threshold: int = DEFAULT_ALPHA_THRESHOLD,
    ) -> "AlphaUnionMask | None":
        """预计算动图全部帧的 Alpha 并集轮廓，失败或全透明时返回 None（触发全窗可交互兜底）。"""
        path = Path(image_path)
        win_w = max(1, int(window_width))
        win_h = max(1, int(window_height))
        if not path.is_file():
            return None
        cache_key: tuple[Any, ...] | None = None
        try:
            resolved = str(path.resolve())
            st = path.stat()
            cache_key = (
                resolved,
                int(st.st_mtime_ns),
                int(st.st_size),
                win_w,
                win_h,
                int(padding_px),
                int(shadow_pad_px),
                int(alpha_threshold),
            )
            with _MASK_CACHE_LOCK:
                cached = _MASK_CACHE.get(cache_key)
                if cached is not None:
                    _MASK_CACHE.move_to_end(cache_key)
                    return cached
        except OSError:
            cache_key = None
        try:
            with Image.open(path) as im:
                n_frames = max(1, int(getattr(im, "n_frames", 1)))
                union_alpha: Image.Image | None = None
                for idx in range(n_frames):
                    try:
                        im.seek(idx)
                    except EOFError:
                        break
                    rgba = im.convert("RGBA")
                    alpha = rgba.getchannel("A")
                    if union_alpha is None:
                        union_alpha = alpha.copy()
                    else:
                        if alpha.size != union_alpha.size:
                            alpha = alpha.resize(union_alpha.size, Image.Resampling.BILINEAR)
                        union_alpha = ImageChops.lighter(union_alpha, alpha)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("计算 Alpha 并集轮廓失败（%s）：%s", path.name, type(exc).__name__)
            return None

        if union_alpha is None:
            return None

        src_w, src_h = union_alpha.size
        if src_w <= 0 or src_h <= 0:
            return None

        pad = max(0, int(padding_px))
        avail_w = max(1, win_w - 2 * pad)
        avail_h = max(1, win_h - 2 * pad)
        scale = min(avail_w / src_w, avail_h / src_h)
        draw_w = max(1, int(round(src_w * scale)))
        draw_h = max(1, int(round(src_h * scale)))
        off_x = pad + (avail_w - draw_w) // 2
        off_y = pad + (avail_h - draw_h) // 2

        scaled = union_alpha.resize((draw_w, draw_h), Image.Resampling.BILINEAR)
        canvas = Image.new("L", (win_w, win_h), 0)
        canvas.paste(scaled, (off_x, off_y))

        # 外扩柔和投影边距，避免 drop-shadow 被硬裁切，同时提升边缘命中容错
        sp = max(0, int(shadow_pad_px))
        if sp > 0:
            ksize = sp * 2 + 1
            if ksize % 2 == 0:
                ksize += 1
            canvas = canvas.filter(ImageFilter.MaxFilter(size=min(ksize, 25)))

        thresh = max(1, min(255, int(alpha_threshold)))
        binary = canvas.point(lambda v: 255 if v >= thresh else 0)
        raw = binary.tobytes()
        if not any(raw):
            return None
        mask = cls(win_w, win_h, raw, frame_count=n_frames, source_path=str(path))
        if cache_key is not None:
            with _MASK_CACHE_LOCK:
                _MASK_CACHE[cache_key] = mask
                _MASK_CACHE.move_to_end(cache_key)
                while len(_MASK_CACHE) > _MASK_CACHE_MAX:
                    _MASK_CACHE.popitem(last=False)
        return mask

    def hit_test(self, x: int, y: int) -> bool:
        """判断窗口内局部坐标 (x, y) 是否命中不透明轮廓区。"""
        if x < 0 or y < 0 or x >= self.width or y >= self.height:
            return False
        return self._bitmap[y * self.width + x] != 0

    def opaque_ratio(self) -> float:
        total = self.width * self.height
        if total <= 0:
            return 0.0
        opaque = sum(1 for b in self._bitmap if b)
        return opaque / total

    def to_rects(
        self,
        *,
        extra_rects: list[tuple[int, int, int, int]] | None = None,
        band_height: int = 2,
    ) -> list[tuple[int, int, int, int]]:
        """生成按 y 升序、x 升序且严格互不重叠的水平游程矩形列表（供 ExtCreateRegion 使用）。"""
        w, h = self.width, self.height
        if extra_rects:
            img = Image.frombytes("L", (w, h), self._bitmap)
            draw = ImageDraw.Draw(img)
            for l, t, r, b in extra_rects:
                x0 = max(0, min(w - 1, int(l)))
                y0 = max(0, min(h - 1, int(t)))
                x1 = max(0, min(w - 1, int(r) - 1))
                y1 = max(0, min(h - 1, int(b) - 1))
                if x1 >= x0 and y1 >= y0:
                    draw.rectangle((x0, y0, x1, y1), fill=255)
            bits = img.tobytes()
        else:
            bits = self._bitmap

        step = max(1, int(band_height))
        rects: list[tuple[int, int, int, int]] = []
        y = 0
        while y < h:
            y_end = min(h, y + step)
            # 合并本水平带内的多行：任一行不透明则该列计为不透明
            if y_end - y == 1:
                row = bits[y * w : (y + 1) * w]
            else:
                merged = bytearray(w)
                for yy in range(y, y_end):
                    base = yy * w
                    for xx in range(w):
                        if bits[base + xx]:
                            merged[xx] = 255
                row = bytes(merged)

            x = 0
            while x < w:
                if row[x]:
                    x0 = x
                    x += 1
                    while x < w and row[x]:
                        x += 1
                    rects.append((x0, y, x, y_end))
                else:
                    x += 1
            y = y_end
        return rects


class Win32RegionController:
    """顶层 HWND 轮廓裁剪控制器（SetWindowRgn + ExtCreateRegion，严守 GDI 句柄所有权）。"""

    def __init__(
        self,
        hwnd: int,
        *,
        user32: Any = None,
        gdi32: Any = None,
    ) -> None:
        self.hwnd = int(hwnd or 0)
        self._user32 = user32
        self._gdi32 = gdi32
        self.mode: str = "full"  # "full" | "contour"
        self._last_sig: Any = None

    def _apis(self) -> tuple[Any, Any]:
        if self._user32 is not None and self._gdi32 is not None:
            return self._user32, self._gdi32
        if sys.platform != "win32":
            return None, None
        return ctypes.windll.user32, ctypes.windll.gdi32

    def apply_rects(self, rects: list[tuple[int, int, int, int]], *, signature: Any = None) -> bool:
        """应用轮廓区域；成功移交 hrgn 后严禁 DeleteObject，仅失败时释放。"""
        if not self.hwnd or not rects:
            self.reset_full()
            return False
        if signature is not None and signature == self._last_sig and self.mode == "contour":
            return True

        u32, g32 = self._apis()
        if u32 is None or g32 is None:
            return False

        rgndata = build_rgndata_bytes(rects)
        if not rgndata:
            self.reset_full()
            return False

        try:
            buf = ctypes.create_string_buffer(rgndata)
            hrgn = g32.ExtCreateRegion(None, len(rgndata), buf)
            if not hrgn:
                self.reset_full()
                return False
            ok = int(u32.SetWindowRgn(wintypes.HWND(self.hwnd), wintypes.HRGN(hrgn), True))
            if ok == 0:
                # 仅在 SetWindowRgn 返回 0 失败时释放 hrgn；成功时系统接管所有权，严禁 DeleteObject
                try:
                    g32.DeleteObject(wintypes.HGDIOBJ(hrgn))
                except Exception:  # noqa: BLE001
                    pass
                self.reset_full()
                return False
            self.mode = "contour"
            self._last_sig = signature
            return True
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("SetWindowRgn 应用轮廓失败，回退全窗可交互：%s", type(exc).__name__)
            self.reset_full()
            return False

    def reset_full(self) -> bool:
        """恢复全窗可交互（解除轮廓裁剪；系统自动释放旧 HRGN）。"""
        if self.mode == "full" and self._last_sig is None:
            return True
        self.mode = "full"
        self._last_sig = None
        if not self.hwnd:
            return True
        u32, _ = self._apis()
        if u32 is None:
            return True
        try:
            u32.SetWindowRgn(wintypes.HWND(self.hwnd), None, True)
            return True
        except Exception:  # noqa: BLE001
            return False


class PetInteractionLoop:
    """30Hz 桌宠交互与资源卫生协调器（轮廓点击穿透 + 拖拽/菜单安全兜底 + 全屏/锁屏/隐藏自动暂停）。"""

    def __init__(
        self,
        controller: Win32RegionController,
        *,
        poll_hz: float = DEFAULT_POLL_HZ,
        quiet_fn: Callable[[], tuple[bool, str]] | None = None,
        visible_fn: Callable[[], bool] | None = None,
        cursor_fn: Callable[[], tuple[int, int] | None] | None = None,
        on_pause_change: Callable[[bool, str], None] | None = None,
    ) -> None:
        self.controller = controller
        self.active_interval_s = 1.0 / max(5.0, float(poll_hz))
        self._quiet_fn = quiet_fn or (lambda: is_system_quiet_or_locked(controller.hwnd))
        self._visible_fn = visible_fn or (lambda: True)
        self._cursor_fn = cursor_fn or self._default_local_cursor
        self._on_pause_change = on_pause_change

        self._lock = threading.Lock()
        self._mask: AlphaUnionMask | None = None
        self._mask_version: int = 0
        self._menu_open: bool = False
        self._bubble_visible: bool = False
        self._dragging: bool = False
        self._paused: bool = False
        self._pause_reason: str = "active"
        self._last_cursor_hit: bool = True
        self._ticks: int = 0
        # 轮廓矩形缓存：签名不变时绝不重复跑 to_rects（高频纯 Python 游程会抢 GIL 拖垮 UI 线程）
        self._rects_cache: list[tuple[int, int, int, int]] | None = None
        self._rects_sig: Any = None
        # 后台轮询中按 0.5s 节流 SHQueryUserNotificationState，减少 Win32 频繁调用开销
        self._quiet_cache_at: float = 0.0
        self._quiet_cache_val: tuple[bool, str] = (False, "active")

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _default_local_cursor(self) -> tuple[int, int] | None:
        if sys.platform != "win32" or not self.controller.hwnd:
            return None
        try:
            u32 = ctypes.windll.user32
            pt = wintypes.POINT()
            rect = wintypes.RECT()
            if u32.GetCursorPos(ctypes.byref(pt)) and u32.GetWindowRect(
                wintypes.HWND(self.controller.hwnd), ctypes.byref(rect)
            ):
                return (int(pt.x - rect.left), int(pt.y - rect.top))
        except Exception:  # noqa: BLE001
            pass
        return None

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def pause_reason(self) -> str:
        with self._lock:
            return self._pause_reason

    @property
    def running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def set_mask(self, mask: AlphaUnionMask | None) -> None:
        with self._lock:
            self._mask = mask
            self._mask_version += 1
        # 立即应用一次区域更新（蒙版为 None 时立即恢复全窗可交互）
        self.step_once()

    def set_ui_state(
        self,
        *,
        menu_open: bool | None = None,
        bubble_visible: bool | None = None,
        dragging: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if menu_open is not None:
                self._menu_open = bool(menu_open)
            if bubble_visible is not None:
                self._bubble_visible = bool(bubble_visible)
            if dragging is not None:
                self._dragging = bool(dragging)
        self.step_once()
        return self.status()

    def step_once(self, *, _from_loop: bool = False) -> dict[str, Any]:
        """执行单步状态评估：全屏/锁屏/隐藏判定 + 安全兜底轮廓同步 + 光标命中检测。"""
        visible = True
        try:
            visible = bool(self._visible_fn())
        except Exception:  # noqa: BLE001
            visible = True

        if not visible:
            should_pause, reason = True, "window_hidden"
        else:
            now_mono = time.monotonic()
            if _from_loop and self._quiet_cache_at > 0.0 and (now_mono - self._quiet_cache_at) < _QUIET_CHECK_INTERVAL_S:
                should_pause, reason = self._quiet_cache_val
            else:
                try:
                    should_pause, reason = self._quiet_fn()
                except Exception:  # noqa: BLE001
                    should_pause, reason = False, "active"
                self._quiet_cache_at = now_mono
                self._quiet_cache_val = (should_pause, reason)

        pause_changed = False
        with self._lock:
            self._ticks += 1
            if should_pause != self._paused:
                self._paused = should_pause
                self._pause_reason = reason
                pause_changed = True
            else:
                self._pause_reason = reason
            mask = self._mask
            mask_ver = self._mask_version
            menu_open = self._menu_open
            bubble_visible = self._bubble_visible
            dragging = self._dragging

        if pause_changed and self._on_pause_change is not None:
            try:
                self._on_pause_change(should_pause, reason)
            except Exception:  # noqa: BLE001
                pass

        if should_pause:
            return self.status()

        # 安全兜底：菜单展开、拖拽中、或蒙版加载失败 -> 强制全窗可交互
        if menu_open or dragging or mask is None:
            self.controller.reset_full()
            with self._lock:
                self._last_cursor_hit = True
            return self.status()

        extra_rects: list[tuple[int, int, int, int]] | None = None
        if bubble_visible:
            # 顶部短气泡区（覆盖气泡渲染带，底部透明角仍保持穿透）
            bubble_h = max(36, int(round(mask.height * 0.24)))
            extra_rects = [(0, 0, mask.width, bubble_h)]

        sig = (mask_ver, bool(bubble_visible), mask.width, mask.height)
        if self._rects_cache is None or sig != self._rects_sig:
            self._rects_cache = mask.to_rects(extra_rects=extra_rects)
            self._rects_sig = sig
        self.controller.apply_rects(self._rects_cache, signature=sig)

        # 全局光标命中诊断（纯 GetCursorPos，零全局钩子）
        pos = self._cursor_fn()
        if pos is not None:
            lx, ly = pos
            hit = mask.hit_test(lx, ly) or (
                bubble_visible and 0 <= lx < mask.width and 0 <= ly < max(36, int(round(mask.height * 0.24)))
            )
            with self._lock:
                self._last_cursor_hit = bool(hit)

        return self.status()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.step_once(_from_loop=True)
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("PetInteractionLoop 单步异常：%s", type(exc).__name__)
            wait_s = PAUSED_POLL_INTERVAL_S if self.paused else self.active_interval_s
            self._stop_event.wait(wait_s)

    def start(self) -> bool:
        if self.running:
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="ppn-pet-interaction",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self, timeout: float = 1.0) -> bool:
        self._stop_event.set()
        t = self._thread
        self._thread = None
        stopped = True
        if t is not None:
            t.join(timeout=max(0.05, float(timeout)))
            stopped = not t.is_alive()
        self.controller.reset_full()
        return stopped

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "mode": self.controller.mode,
                "paused": self._paused,
                "pause_reason": self._pause_reason,
                "has_mask": self._mask is not None,
                "menu_open": self._menu_open,
                "bubble_visible": self._bubble_visible,
                "dragging": self._dragging,
                "last_cursor_hit": self._last_cursor_hit,
                "ticks": self._ticks,
            }
