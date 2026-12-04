"""AG-6b 真窗口行为测试：透明点击穿透、Alpha 并集轮廓、GDI 句柄所有权、全屏节能与高 DPI 多屏夹取。"""
from __future__ import annotations

import ctypes
import hashlib
import struct
import time
from pathlib import Path

from PIL import Image, ImageDraw

from app.core import config
from app.pet_shell import geometry as geo
from app.pet_shell.bridge import PET_SIZE_PRESETS, PetBridge
from app.pet_shell.hit_region import (
    QUNS_BUSY,
    QUNS_NOT_PRESENT,
    QUNS_PRESENTATION_MODE,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    AlphaUnionMask,
    PetInteractionLoop,
    Win32RegionController,
    build_rgndata_bytes,
    is_system_quiet_or_locked,
)
from app.pet_shell.win32_hotkey import (
    MonitorInfo,
    logical_to_physical_px,
    restore_rect_with_monitor,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


def _make_two_frame_webp(path: Path) -> Path:
    """合成 2 帧位移透明动图 .webp（四角透明，帧 0 偏左，帧 1 偏右）。"""
    f0 = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    ImageDraw.Draw(f0).rectangle((30, 35, 70, 85), fill=(220, 40, 40, 255))
    f1 = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    ImageDraw.Draw(f1).rectangle((50, 35, 90, 85), fill=(40, 160, 220, 255))
    f0.save(path, format="WEBP", save_all=True, append_images=[f1], duration=[100, 100], loop=0)
    return path


class _FakeGdi32:
    def __init__(self) -> None:
        self.next_handle = 100
        self.created: list[int] = []
        self.deleted: list[int] = []

    def ExtCreateRegion(self, _xform, size: int, _buf) -> int:
        assert size >= 32
        self.next_handle += 1
        h = self.next_handle
        self.created.append(h)
        return h

    def DeleteObject(self, handle) -> int:
        val = int(handle.value if hasattr(handle, "value") else handle)
        self.deleted.append(val)
        return 1


class _FakeUser32:
    def __init__(self, *, set_rgn_result: int = 1, iconic: bool = False, visible: bool = True) -> None:
        self.set_rgn_result = set_rgn_result
        self.iconic = iconic
        self.visible = visible
        self.calls: list[tuple[int, int | None, bool]] = []

    def SetWindowRgn(self, hwnd, hrgn, redraw: bool) -> int:
        h_val = int(hwnd.value if hasattr(hwnd, "value") else hwnd)
        r_val = None if hrgn is None else int(hrgn.value if hasattr(hrgn, "value") else hrgn)
        self.calls.append((h_val, r_val, bool(redraw)))
        return self.set_rgn_result

    def IsIconic(self, _hwnd) -> int:
        return 1 if self.iconic else 0

    def IsWindowVisible(self, _hwnd) -> int:
        return 1 if self.visible else 0


class _FakeShell32:
    def __init__(self, quns_state: int = 5) -> None:
        self.quns_state = quns_state  # 5 == QUNS_ACCEPTS_NOTIFICATIONS (normal)

    def SHQueryUserNotificationState(self, ptr) -> int:
        ctypes.cast(ptr, ctypes.POINTER(ctypes.c_int))[0] = self.quns_state
        return 0


# ---------------- 1. 多帧 .webp Alpha 并集轮廓 + 透明角穿透命中 ----------------

def test_01_multiframe_webp_alpha_union_mask_and_corner_pass_through(tmp_path):
    webp = _make_two_frame_webp(tmp_path / "anim.webp")
    mask = AlphaUnionMask.from_file(webp, 200, 200, padding_px=6, shadow_pad_px=4)
    assert mask is not None
    assert mask.frame_count == 2

    # 四角透明空白区必须穿透（hit_test == False）
    for corner in ((2, 2), (197, 2), (2, 197), (197, 197)):
        assert mask.hit_test(*corner) is False, f"透明角 {corner} 应穿透"

    # 两帧位移后的左右不透明核心区均被并集蒙版覆盖（hit_test == True）
    assert mask.hit_test(70, 100) is True   # 帧 0 偏左区域
    assert mask.hit_test(130, 100) is True  # 帧 1 偏右区域
    assert 0.1 < mask.opaque_ratio() < 0.8

    # 生成严格排序且互不重叠的 RGNDATA 字节流
    rects = mask.to_rects()
    assert len(rects) > 0
    for i in range(1, len(rects)):
        prev_l, prev_t, prev_r, prev_b = rects[i - 1]
        cur_l, cur_t, cur_r, cur_b = rects[i]
        assert cur_r > cur_l and cur_b > cur_t
        assert (cur_t, cur_l) >= (prev_t, prev_l)
        if cur_t == prev_t:
            assert cur_l >= prev_r  # 同带绝不重叠

    buf = build_rgndata_bytes(rects)
    dw_size, i_type, n_count, n_rgn_size = struct.unpack_from("<4i", buf, 0)
    assert dw_size == 32 and i_type == 1 and n_count == len(rects) and n_rgn_size == len(rects) * 16


# ---------------- 2. SetWindowRgn 句柄所有权铁律 + 菜单/拖拽/蒙版失败安全兜底 ----------------

def test_02_set_window_rgn_gdi_ownership_and_safety_fallbacks(tmp_path):
    webp = _make_two_frame_webp(tmp_path / "anim.webp")
    mask = AlphaUnionMask.from_file(webp, 200, 200, padding_px=6, shadow_pad_px=4)
    assert mask is not None

    # 2.1 SetWindowRgn 成功（返回 1）：系统接管 hrgn，严禁 DeleteObject
    u32_ok = _FakeUser32(set_rgn_result=1)
    g32_ok = _FakeGdi32()
    ctrl_ok = Win32RegionController(hwnd=0x1234, user32=u32_ok, gdi32=g32_ok)

    cursor_box = [(2, 2)]  # 位于透明角
    loop = PetInteractionLoop(
        ctrl_ok,
        quiet_fn=lambda: (False, "active"),
        visible_fn=lambda: True,
        cursor_fn=lambda: cursor_box[0],
    )
    loop.set_mask(mask)
    assert ctrl_ok.mode == "contour"
    assert len(g32_ok.created) == 1
    assert g32_ok.deleted == [], "SetWindowRgn 成功后严禁调用 DeleteObject"
    assert loop.status()["last_cursor_hit"] is False  # 透明角穿透

    # 光标移到立绘中心 -> 精准命中
    cursor_box[0] = (100, 100)
    loop.step_once()
    assert loop.status()["last_cursor_hit"] is True

    # 气泡展开 -> 合并气泡区后保持 contour，顶部气泡区命中
    cursor_box[0] = (100, 10)
    loop.set_ui_state(bubble_visible=True)
    assert ctrl_ok.mode == "contour"
    assert loop.status()["last_cursor_hit"] is True

    # 右键菜单展开 -> 强制恢复全窗可交互（SetWindowRgn(hwnd, None, True)）
    loop.set_ui_state(menu_open=True)
    assert ctrl_ok.mode == "full"
    assert u32_ok.calls[-1][1] is None

    # 菜单关闭 -> 恢复轮廓穿透
    loop.set_ui_state(menu_open=False, bubble_visible=False)
    assert ctrl_ok.mode == "contour"

    # 正在拖拽 -> 强制恢复全窗可交互
    loop.set_ui_state(dragging=True)
    assert ctrl_ok.mode == "full"
    loop.set_ui_state(dragging=False)
    assert ctrl_ok.mode == "contour"

    # 蒙版加载失败（mask=None） -> 强制全窗可交互兜底
    loop.set_mask(None)
    assert ctrl_ok.mode == "full"

    # 2.2 SetWindowRgn 失败（返回 0）：必须 DeleteObject 释放 hrgn 并回退全窗可交互
    u32_fail = _FakeUser32(set_rgn_result=0)
    g32_fail = _FakeGdi32()
    ctrl_fail = Win32RegionController(hwnd=0x5678, user32=u32_fail, gdi32=g32_fail)
    applied = ctrl_fail.apply_rects(mask.to_rects(), signature="test_fail")
    assert applied is False
    assert ctrl_fail.mode == "full"
    assert g32_fail.deleted == g32_fail.created, "SetWindowRgn 失败返回 0 时必须 DeleteObject 释放 hrgn"


# ---------------- 3. 全屏 / 锁屏 / 隐藏自动暂停与恢复（资源卫生 D9） ----------------

def test_03_fullscreen_lock_and_hidden_auto_pause_and_resume():
    # 3.1 验证 is_system_quiet_or_locked 精准覆盖全屏/锁屏/隐藏/最小化
    for quns_val in (QUNS_NOT_PRESENT, QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE):
        q, reason = is_system_quiet_or_locked(
            hwnd=0x100,
            shell32=_FakeShell32(quns_val),
            user32=_FakeUser32(iconic=False, visible=True),
        )
        assert q is True and reason != "active"

    q_min, r_min = is_system_quiet_or_locked(
        hwnd=0x100,
        shell32=_FakeShell32(5),
        user32=_FakeUser32(iconic=True, visible=True),
    )
    assert q_min is True and r_min == "window_minimized"

    q_hid, r_hid = is_system_quiet_or_locked(
        hwnd=0x100,
        shell32=_FakeShell32(5),
        user32=_FakeUser32(iconic=False, visible=False),
    )
    assert q_hid is True and r_hid == "window_hidden"

    # 3.2 验证 PetInteractionLoop 在全屏/隐藏进入与退出时派发 on_pause_change 并 1s 内优雅退出
    u32 = _FakeUser32(set_rgn_result=1)
    g32 = _FakeGdi32()
    ctrl = Win32RegionController(hwnd=0x2222, user32=u32, gdi32=g32)

    quiet_state = [(False, "active")]
    visible_state = [True]
    events: list[tuple[bool, str]] = []

    loop = PetInteractionLoop(
        ctrl,
        poll_hz=30.0,
        quiet_fn=lambda: quiet_state[0],
        visible_fn=lambda: visible_state[0],
        cursor_fn=lambda: (10, 10),
        on_pause_change=lambda p, r: events.append((p, r)),
    )
    loop.step_once()
    assert loop.paused is False and events == []

    # 进入全屏 D3D 游戏 -> 自动暂停
    quiet_state[0] = (True, "fullscreen_d3d")
    loop.step_once()
    assert loop.paused is True and events[-1] == (True, "fullscreen_d3d")

    # 退出全屏 -> 自动恢复
    quiet_state[0] = (False, "active")
    loop.step_once()
    assert loop.paused is False and events[-1] == (False, "active")

    # 窗口隐藏 -> 自动暂停
    visible_state[0] = False
    loop.step_once()
    assert loop.paused is True and events[-1] == (True, "window_hidden")

    # 后台线程启动并在 <1s 内优雅退出
    assert loop.start() is True
    assert loop.running is True
    t0 = time.monotonic()
    stopped = loop.stop(timeout=1.0)
    elapsed = time.monotonic() - t0
    assert stopped is True and loop.running is False and elapsed < 1.0


# ---------------- 4. 高 DPI 逻辑坐标持久化 + 副屏拔掉自动夹取回主屏工作区（D10） ----------------

def test_04_high_dpi_logical_coords_and_unplugged_secondary_monitor_clamp(tmp_path):
    primary = MonitorInfo(device_id=r"\\.\DISPLAY1", rect=geo.Rect(0, 0, 1707, 1020), is_primary=True, dpi=144)
    secondary = MonitorInfo(device_id=r"\\.\DISPLAY2", rect=geo.Rect(1707, 0, 1920, 1040), is_primary=False, dpi=96)

    # 180 / 220 / 280 逻辑像素在 150% DPI (144) 下精确映射到物理像素
    assert logical_to_physical_px(PET_SIZE_PRESETS["small"], 144) == 270
    assert logical_to_physical_px(PET_SIZE_PRESETS["medium"], 144) == 330
    assert logical_to_physical_px(PET_SIZE_PRESETS["large"], 144) == 420

    # 保存位于副屏的逻辑坐标与 monitor_id
    bridge = PetBridge(tmp_path / "ud_dpi")
    bridge.shell.monitors = [primary.rect, secondary.rect]
    res = bridge.save_window_rect("pet", 3200, 600, 220, 220, monitor_id=secondary.device_id)
    assert res["ok"] is True and res["monitor_id"] == r"\\.\DISPLAY2"
    saved = config.load_config(bridge.cfg_path)["window_state"]["pet"]
    assert saved["coord_space"] == "logical"
    assert saved["monitor_id"] == r"\\.\DISPLAY2"
    assert (saved["w"], saved["h"]) == (220, 220)

    # 双屏在线时精确恢复到副屏
    rect_dual, mon_dual = restore_rect_with_monitor(
        saved, geo.Rect(100, 100, 220, 220), [primary, secondary], force_size=(220, 220)
    )
    assert mon_dual == r"\\.\DISPLAY2"
    assert rect_dual.x == 3200 and rect_dual.y == 600

    # 副屏拔掉（仅剩主屏）：自动夹取回主屏工作区可见区域，逻辑宽高保持 220x220
    rect_rescued, mon_rescued = restore_rect_with_monitor(
        saved, geo.Rect(100, 100, 220, 220), [primary], force_size=(220, 220)
    )
    assert mon_rescued == r"\\.\DISPLAY1"
    assert rect_rescued.x >= primary.rect.x
    assert rect_rescued.y >= primary.rect.y
    assert rect_rescued.right <= primary.rect.right
    assert rect_rescued.bottom <= primary.rect.bottom
    assert (rect_rescued.w, rect_rescued.h) == (220, 220)


# ---------------- 5. pet.html 质感与暂停接口契约 + 硬红线守卫 ----------------

def test_05_pet_html_polish_pause_contract_and_hard_redlines():
    pet_html = (REPO_ROOT / "app" / "pet_shell" / "ui" / "pet.html").read_text(encoding="utf-8")
    assert "drop-shadow(" in pet_html
    assert "scale(1.03)" in pet_html
    assert "ppn-bounce" in pet_html
    assert "backdrop-filter: blur(" in pet_html
    assert "window.__ppnSetPaused = setPaused" in pet_html
    assert "pet_ui_state" in pet_html
    for forbidden_dom in ("innerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden_dom not in pet_html

    # 硬红线静态守卫：零键盘钩子、零 shell=True、透明窗口 A 零裸 SetWindowPos、safety.py 冻结哈希不变
    for rel in ("app/pet_shell/hit_region.py", "app/pet_shell/runtime.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "SetWindowsHookEx" not in src
        assert "shell=True" not in src
        assert "SetWindowPos(" not in src

    digest = hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
    assert digest == FROZEN_SAFETY_SHA
