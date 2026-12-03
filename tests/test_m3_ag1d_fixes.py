"""AG-1D · M3 真机实测 5 项缺陷 + 1 处 UI 避让回归测试。"""
from __future__ import annotations

from app.pet_shell import geometry as geo
from app.pet_shell.bridge import PET_SIZE_PRESETS
from app.pet_shell.legacy_host import CombinedWindowApi
from app.pet_shell.runtime import PET_MIN_SIZE, UI_DIR, GuiRuntime
from app.pet_shell.win32_hotkey import (
    ERROR_ACCESS_DENIED,
    SingleInstanceMutex,
    clamp_into_workarea,
    logical_to_physical_px,
)


class _FakeKernel32AccessDenied:
    """模拟 CreateMutexW('Global\\...') 返回 NULL 且 GetLastError() == ERROR_ACCESS_DENIED (5)。"""

    def __init__(self) -> None:
        self.requested_names: list[str] = []
        self._last_err = 0

    def SetLastError(self, code: int) -> None:
        self._last_err = code

    def GetLastError(self) -> int:
        return self._last_err

    def CreateMutexW(self, _sa, _owner, name: str):
        self.requested_names.append(name)
        self._last_err = ERROR_ACCESS_DENIED
        return 0

    def CloseHandle(self, _h) -> bool:
        return True


# ---------------- 1. P2：跨权限 ERROR_ACCESS_DENIED (5) 严禁回落放行 ----------------

def test_mutex_access_denied_blocks_duplicate_and_never_falls_back_to_local():
    fake_k32 = _FakeKernel32AccessDenied()
    mutex = SingleInstanceMutex()
    ok = mutex.acquire(kernel32=fake_k32)
    assert ok is False, "遇到 ERROR_ACCESS_DENIED (5) 必须判定已有高权限实例在运行，禁止放行"
    assert mutex.already_running is True
    assert mutex.access_denied is True
    # 严禁回落到 Local\ 重试
    assert fake_k32.requested_names == [SingleInstanceMutex.DEFAULT_NAME]


# ---------------- 2. P1：工作区排除任务栏后完整夹取，重启绝不掉任务栏后面 ----------------

def test_clamp_into_workarea_keeps_pet_completely_above_taskbar():
    # 2560x1440 / 150% DPI 常见排除任务栏后的可用工作区（底部 48px 为任务栏）
    work = [geo.Rect(0, 0, 2560, 1392)]
    # 模拟重启前位置靠下，直接放 220x220 会掉进任务栏后面
    off_bottom = geo.Rect(2300, 1280, 220, 220)
    clamped = clamp_into_workarea(off_bottom, work)
    assert clamped.bottom <= work[0].bottom, f"底边 {clamped.bottom} 超过工作区底边 {work[0].bottom}"
    assert clamped.right <= work[0].right
    assert clamped.x >= work[0].x and clamped.y >= work[0].y
    assert (clamped.w, clamped.h) == (220, 220)


# ---------------- 3. P1：180 档 min_size 放宽不被钳到 200 + 150% DPI 精确物理尺寸 ----------------

def test_pet_min_size_allows_180_and_dpi_scaling_exact():
    assert PET_MIN_SIZE[0] <= PET_SIZE_PRESETS["small"] < 200
    assert PET_MIN_SIZE[1] <= PET_SIZE_PRESETS["small"] < 200
    # 150% DPI = 144：180/220/280 逻辑精确映射为 270/330/420 物理像素
    assert logical_to_physical_px(PET_SIZE_PRESETS["small"], 144) == 270
    assert logical_to_physical_px(PET_SIZE_PRESETS["medium"], 144) == 330
    assert logical_to_physical_px(PET_SIZE_PRESETS["large"], 144) == 420


# ---------------- 4. P0：pet.html 右键菜单紧凑防裁切 + UI 避让顶栏右侧 ----------------

def test_pet_context_menu_compact_horizontal_forms_and_drawer_fab_placement():
    pet_html = (UI_DIR / "pet.html").read_text(encoding="utf-8")
    assert "max-height: calc(100vh - 8px)" in pet_html
    assert "overflow-y: auto" in pet_html
    assert 'class="form-row"' in pet_html
    assert 'data-form="academy"' in pet_html
    assert 'data-form="miko"' in pet_html
    assert 'data-form="slugger"' in pet_html
    assert 'menu.style.bottom = "4px"' in pet_html

    drawer_js = (UI_DIR / "next_drawer.js").read_text(encoding="utf-8")
    assert "top: 10px; left: 168px;" in drawer_js


# ---------------- 5. P2：原生窗口 B 拦截旧版 hide_window 自动隐藏 ----------------

def test_panel_ignores_legacy_auto_hide_window(tmp_path):
    rt = GuiRuntime(data_dir=tmp_path / "ud")
    hidden_called = []

    class _DummyPanel:
        def hide(self):
            hidden_called.append(True)

    rt._panel_win = _DummyPanel()
    rt._panel_visible = True

    class _DummyLegacy:
        def hide_window(self):
            hidden_called.append("legacy")

    api = CombinedWindowApi(_DummyLegacy(), on_hide_window=rt._ignore_legacy_hide_window)
    api.hide_window()
    assert hidden_called == [], "原生窗口 B 不应被旧版前端自动隐藏"
    assert rt._panel_visible is True


# ---------------- 6. AG-1E/1F：透明窗口 A 启动期绝不打断 pywebview 透明时序 ----------------

def test_transparent_pet_window_never_calls_raw_set_window_pos():
    runtime_src = (UI_DIR.parent / "runtime.py").read_text(encoding="utf-8")
    assert "set_window_client_size(" not in runtime_src, "透明窗口 A 禁止绕过 pywebview 裸调 SetWindowPos"
    assert "_pet_win.events.shown" not in runtime_src, (
        "透明窗口 A 禁止挂 events.shown 调 resize()（会以 SWP_SHOWWINDOW 打断 pywebview 透明 hack 露出 #F0F0F0 灰底）"
    )
    pet_html = (UI_DIR / "pet.html").read_text(encoding="utf-8")
    assert "background: transparent !important;" in pet_html
