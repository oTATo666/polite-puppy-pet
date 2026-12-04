"""宠物壳层骨架：把「皮肤会话 + 窗口几何 + 热键」组装成可运行对象。

**刻意不 import pywebview / pystray**：两者只在 `start()` 里惰性加载。
这样在没装 GUI 依赖的机器上（例如 7 夜观察期内）本模块仍可导入、可测试，
壳层启动时会如实降级为"无头模式"，而不是 ImportError 崩掉。

真正的透明窗、托盘、八向拖拽手柄由 M3 壳层实现；本模块只保证它们
拿到的状态与几何是正确的。
"""
from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.core import resources
from app.pet_shell import geometry as geo
from app.pet_shell import hotkeys
from app.pet_shell.state import SkinSession

DEFAULT_WINDOW = geo.Rect(120, 120, 420, 520)


@dataclass(frozen=True)
class GuiProbe:
    webview: bool
    tray: bool

    @property
    def available(self) -> bool:
        return self.webview


def probe_gui() -> GuiProbe:
    """只探测模块是否存在，不 import（import pywebview 会拉起 WebView2 运行时）。"""
    def has(name: str) -> bool:
        try:
            return importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            return False

    return GuiProbe(webview=has("webview"), tray=has("pystray"))


class PetShell:
    """壳层状态机。所有方法都不弹窗、不阻塞，便于无头测试。"""

    def __init__(
        self,
        skins_root: Path | str,
        *,
        monitors: list[geo.Rect] | None = None,
        window: geo.Rect | None = None,
        requested_hotkey: str | None = hotkeys.DEFAULT_HOTKEY,
        hotkey_probe: Callable[[str], bool] | None = None,
        gui: GuiProbe | None = None,
        active_pack: str | None = None,
        overrides: dict[str, str] | None = None,
        bundled_skins_root: Path | str | None = None,
    ) -> None:
        self.skins_root = Path(skins_root)
        self.bundled_skins_root = (
            Path(bundled_skins_root)
            if bundled_skins_root is not None
            else resources.bundled_skins_dir()
        )
        self.skin = SkinSession.load(
            self.skins_root, bundled_root=self.bundled_skins_root
        )
        if active_pack is not None or overrides is not None:
            self.skin.restore(active_pack, overrides)
        self.gui = gui or probe_gui()
        self.monitors: list[geo.Rect] = monitors or [geo.Rect(0, 0, 1920, 1080)]
        self.window = geo.keep_visible(window or DEFAULT_WINDOW, self.monitors)
        self.hotkey = hotkeys.resolve(
            requested_hotkey,
            hotkey_probe or (lambda _c: True),   # 无头环境按"可注册"处理，真正注册在 start()
        )

    # ---------- 状态 ----------
    @property
    def headless(self) -> bool:
        return not self.gui.available

    def describe(self) -> dict:
        return {
            "headless": self.headless,
            "gui": {"webview": self.gui.webview, "tray": self.gui.tray},
            "window": self.window.as_tuple(),
            "monitors": [m.as_tuple() for m in self.monitors],
            "hotkey": self.hotkey.hotkey,
            "hotkey_degraded": self.hotkey.degraded,
            "skin": self.skin.summary(),
            "frame": str(self.current_frame() or ""),
        }

    def current_frame(self, kind: str = "idle") -> Path | None:
        return self.skin.resolve(kind=kind)

    # ---------- 交互 ----------
    def on_drag(self, edge: str, dx: int, dy: int) -> geo.Rect:
        """八向拖拽缩放入口：几何算好后由壳层写回原生窗口。"""
        self.window = geo.resize(self.window, edge, dx, dy)
        self.window = geo.keep_visible(self.window, self.monitors)
        return self.window

    def on_monitors_changed(self, monitors: list[geo.Rect]) -> geo.Rect:
        """显示器热插拔 / 分辨率变化：把可能丢在屏幕外的窗口拉回来。"""
        if monitors:
            self.monitors = monitors
        self.window = geo.keep_visible(self.window, self.monitors)
        return self.window

    def on_drop_pack(self, path: Path | str) -> str | None:
        """用户把皮肤目录拖到宠物身上。"""
        return self.skin.import_pack(Path(path))

    def switch_skin(self, pack_id: str) -> bool:
        return self.skin.switch_pack(pack_id)

    def mix_form(self, form: str, pack_id: str) -> bool:
        return self.skin.mix(form, pack_id)

    # ---------- 启动 ----------
    def start(self) -> dict:
        """真正拉起窗口。缺 pywebview 时返回 degraded 说明，不抛异常。"""
        if self.headless:
            return {
                "started": False,
                "degraded": True,
                "reason": "未安装 pywebview，壳层降级为无头模式（核心日报/验包不受影响）",
            }
        return {"started": True, "degraded": False, "window": self.window.as_tuple()}
