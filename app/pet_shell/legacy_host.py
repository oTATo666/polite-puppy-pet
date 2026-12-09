"""v2.9 完整母体无损托管层（AG-1C）。

职责：
- 仅在启动 GUI 时惰性加载 `repo/legacy_v29/main.py`，绝不污染无头 CLI；
- 复用旧版 `PetApp(no_tray=True)` 提供的 `LocalServer`（70+ `/api/*` 路由）、
  `VoiceEngine`、`SpeechEngine` 与 `_ChatApi`，但不调用旧版 `PetApp.run()`；
- 将外置 `user_data/voices/`、`user_data/v29_data/表情包/` 绑定给旧版服务，
  不覆盖 `user_data/config.json` 与 `user_data/puppy.db`；
- 通过 `CombinedWindowApi` 暴露旧版全部 `pywebview.api.*`（含 `resize_window` 兼容），
  并将 `pet_say` / `pet_state` / `hide_window` 精准转发给 Next 双窗运行时；
- 优雅退出时按序停止 `VoiceEngine`、`SpeechEngine`、`LocalServer`，杜绝僵尸进程。
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from app.core import paths, resources

_LOG = logging.getLogger("ppn.legacy_host")
LEGACY_DIR = resources.resource_path("legacy_v29")

# index.html 实际调用的 10 个核心 pywebview.api 方法（用于单元测试守卫）
REQUIRED_LEGACY_API_METHODS: tuple[str, ...] = (
    "chat",
    "get_token",
    "hide_window",
    "pet_say",
    "pet_state",
    "resize_window",
    "stop_speak",
    "voice_poll",
    "voice_start",
    "voice_stop",
)


def load_legacy_module(data_dir: Path | None = None, *, force_reload: bool = False) -> Any:
    """惰性加载 legacy_v29/main.py，并把外置目录安全绑定到 user_data/。"""
    mod_name = "_ppn_legacy_v29_main"
    if not force_reload and mod_name in sys.modules:
        mod = sys.modules[mod_name]
        if data_dir is not None:
            _bind_external_dirs(mod, Path(data_dir))
        return mod

    legacy_dir = resources.resource_path("legacy_v29")
    main_file = legacy_dir / "main.py"
    if not main_file.is_file():
        raise FileNotFoundError(f"未找到 v2.9 母体入口：{main_file}")

    repo_root = str(resources.resource_root())
    legacy_str = str(legacy_dir)
    # 保证 repo 根优先（锁定 repo/puppy_agent/core/safety.py），legacy_v29 次之供其同级模块导入
    if legacy_str not in sys.path:
        sys.path.append(legacy_str)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    if force_reload:
        sys.modules.pop(mod_name, None)

    spec = importlib.util.spec_from_file_location(mod_name, str(main_file))
    if spec is None or spec.loader is None:
        raise RuntimeError("无法构造 legacy_v29/main.py 模块规范")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)

    if data_dir is not None:
        _bind_external_dirs(mod, Path(data_dir))
    return mod


def _bind_external_dirs(mod: Any, data_dir: Path) -> None:
    """将旧版可写数据、表情包、语音与本地大脑路径安全绑定至外置 user_data/ 与只读资源目录。"""
    ud_v29 = data_dir / "v29_data"
    ud_v29.mkdir(parents=True, exist_ok=True)
    if hasattr(mod, "set_external_data_dir"):
        mod.set_external_data_dir(ud_v29)

    stickers = ud_v29 / "表情包"
    if stickers.is_dir():
        mod.sticker_dir = lambda _s=stickers: _s

    voices_root = data_dir / "voices"
    voices_root.mkdir(parents=True, exist_ok=True)
    if hasattr(mod, "set_external_voices_dir"):
        mod.set_external_voices_dir(voices_root)
    elif hasattr(mod, "VOICE_ROOT"):
        mod.VOICE_ROOT = voices_root

    # 显式把 local_brain.data_path 指向当前有效 legacy_v29/brain.json（兼容开发态与冻结态）
    try:
        import local_brain as _lb

        brain_file = resources.resource_path(Path("legacy_v29") / "brain.json")
        if brain_file.is_file():
            _lb.data_path(brain_file)
            _lb.load(force=True)
    except Exception:  # noqa: BLE001
        pass

    # 重置 SuperPackSlot 缓存，确保按最新 addons_root() + data_dir() 挂载 addons/super_pack/
    if hasattr(mod, "_SUPER_SLOT_CACHE") and isinstance(mod._SUPER_SLOT_CACHE, dict):
        mod._SUPER_SLOT_CACHE["slot"] = None


class CombinedWindowApi:
    """窗口 B 顶层 `js_api`：无损透传旧版 `_ChatApi` 全部能力并联动窗口 A 桌宠。"""

    def __init__(
        self,
        legacy_api: Any,
        *,
        on_hide_window: Callable[[], None] | None = None,
        on_resize_window: Callable[[int, int], dict[str, Any]] | None = None,
        on_pet_say: Callable[[str], None] | None = None,
        on_pet_state: Callable[[str], None] | None = None,
        on_toggle_panel: Callable[[], None] | None = None,
    ) -> None:
        self._legacy = legacy_api
        self._on_hide_window = on_hide_window
        self._on_resize_window = on_resize_window
        self._on_pet_say = on_pet_say
        self._on_pet_state = on_pet_state
        self._on_toggle_panel = on_toggle_panel

    # ---- index.html 核心 10 方法 ----
    def get_token(self) -> str:
        return str(self._legacy.get_token())

    def chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._legacy.chat(payload)

    def hide_window(self) -> None:
        _LOG.info("CombinedWindowApi.hide_window 被调用（来自旧版前端）")
        if self._on_hide_window:
            self._on_hide_window()
        else:
            self._legacy.hide_window()

    def close_chat(self) -> None:
        self.hide_window()

    def toggle_chat(self) -> None:
        if self._on_toggle_panel:
            self._on_toggle_panel()
        else:
            self._legacy.toggle_chat()

    def resize_window(self, w: int = 0, h: int = 0) -> dict[str, Any]:
        if self._on_resize_window:
            return self._on_resize_window(int(w or 0), int(h or 0))
        return self._legacy.resize_chat(int(w or 0), int(h or 0))

    def resize_chat(self, w: int = 0, h: int = 0) -> dict[str, Any]:
        return self.resize_window(w, h)

    def get_chat_size(self) -> dict[str, Any]:
        return self._legacy.get_chat_size()

    def pet_say(self, text: str = "") -> None:
        if self._on_pet_say:
            self._on_pet_say(str(text or ""))
        try:
            self._legacy.pet_say(text)
        except Exception:  # noqa: BLE001 - 旧版无 pet 窗句柄时静默忽略
            pass

    def pet_state(self, state: str = "") -> None:
        if self._on_pet_state:
            self._on_pet_state(str(state or ""))
        try:
            self._legacy.pet_state(state)
        except Exception:  # noqa: BLE001
            pass

    def voice_start(self, lang: str = "zh-CN") -> dict[str, Any]:
        return self._legacy.voice_start(lang or "zh-CN")

    def voice_poll(self) -> dict[str, Any]:
        return self._legacy.voice_poll()

    def voice_stop(self) -> dict[str, Any]:
        return self._legacy.voice_stop()

    def speak(self, text: str = "", intent: str = "", mode: str = "") -> dict[str, Any]:
        return self._legacy.speak(text, intent, mode)

    def stop_speak(self) -> dict[str, Any]:
        return self._legacy.stop_speak()

    # ---- 旧版 _ChatApi 其余扩展方法无损透传 ----
    def get_read_mode(self) -> dict[str, Any]:
        return self._legacy.get_read_mode()

    def set_read_mode(self, mode: str = "") -> dict[str, Any]:
        return self._legacy.set_read_mode(mode)

    def list_voices(self) -> dict[str, Any]:
        return self._legacy.list_voices()

    def set_voice(self, pid: str = "") -> dict[str, Any]:
        return self._legacy.set_voice(pid)

    def open_window(self, kind: str = "", payload: Any = None) -> dict[str, Any]:
        return self._legacy.open_window(kind, payload)

    def draw_image(self, prompt: str = "", width: int = 768, height: int = 768) -> dict[str, Any]:
        return self._legacy.draw_image(prompt, width, height)

    def make_deck(self, topic: str = "", bullets: Any = None) -> dict[str, Any]:
        return self._legacy.make_deck(topic, bullets)

    def get_hotkeys(self) -> dict[str, Any]:
        return self._legacy.get_hotkeys()

    def set_hotkeys(self, bindings: Any) -> dict[str, Any]:
        return self._legacy.set_hotkeys(bindings)


class LegacyV29Host:
    """托管旧版 v2.9 后台服务（LocalServer + VoiceEngine + SpeechEngine + _ChatApi）。"""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = paths.ensure_data_dir(Path(data_dir))
        self._mod: Any = None
        self.app: Any = None
        self.port: int = 0
        self._started = False

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}" if self.port else ""

    @property
    def api_token(self) -> str:
        return str(getattr(self._mod, "API_TOKEN", "")) if self._mod else ""

    def start(self, *, auto_start_clone: bool = True) -> str:
        """启动旧版 LocalServer 并返回 http://127.0.0.1:<port>；不拉起旧版窗口与托盘。

        AG-6f：若本机具备 voice-clone-env + 外置 ref.wav，自动配置默认本地 F5 接口，
        并在后台线程静默拉起 f5_server.py（CREATE_NO_WINDOW，不阻塞 GUI 启动）。
        """
        if self._started:
            return self.base_url
        self._mod = load_legacy_module(self.data_dir)
        if hasattr(self._mod, "auto_configure_clone_tts"):
            try:
                self._mod.auto_configure_clone_tts()
            except Exception:  # noqa: BLE001
                pass
        self.app = self._mod.PetApp(no_tray=True, debug=False)
        self.port = int(self.app.server.start())
        self._started = True
        # 允许本轮启动重新拉起本地 F5（清除上一次优雅退出留下的停止标记）
        if hasattr(self._mod, "_CLONE_STOPPED"):
            try:
                self._mod._CLONE_STOPPED.clear()
            except Exception:  # noqa: BLE001
                pass
        if auto_start_clone and (os.environ.get("PUPPY_DISABLE_AUTO_F5") or "").strip().lower() not in ("1", "true", "yes"):
            mod = self._mod
            if hasattr(mod, "launch_clone_service"):
                def _bg_launch() -> None:
                    import time as _time
                    t0 = _time.perf_counter()
                    try:
                        launched = bool(mod.launch_clone_service())
                        elapsed_ms = round((_time.perf_counter() - t0) * 1000.0, 2)
                        _LOG.info(
                            "[ag7-voice] f5_autostart_triggered launched=%s trigger_ms=%.2f",
                            launched,
                            elapsed_ms,
                        )
                    except Exception:  # noqa: BLE001
                        _LOG.debug("后台自动拉起 F5 服务忽略异常", exc_info=True)
                threading.Thread(target=_bg_launch, name="f5-auto-start", daemon=True).start()
        return self.base_url

    def attach_panel_window(self, panel_win: Any) -> None:
        """把 Next 窗口 B 句柄挂给旧版 PetApp，使旧版内部 _chat_eval / open_asset_window 正常运作。"""
        if self.app is not None:
            self.app.chat = panel_win

    def create_window_api(
        self,
        *,
        on_hide_window: Callable[[], None] | None = None,
        on_resize_window: Callable[[int, int], dict[str, Any]] | None = None,
        on_pet_say: Callable[[str], None] | None = None,
        on_pet_state: Callable[[str], None] | None = None,
        on_toggle_panel: Callable[[], None] | None = None,
    ) -> CombinedWindowApi:
        if self._mod is None or self.app is None:
            raise RuntimeError("请先调用 LegacyV29Host.start()")
        legacy_chat_api = self._mod._ChatApi(self.app)
        return CombinedWindowApi(
            legacy_chat_api,
            on_hide_window=on_hide_window,
            on_resize_window=on_resize_window,
            on_pet_say=on_pet_say,
            on_pet_state=on_pet_state,
            on_toggle_panel=on_toggle_panel,
        )

    def stop(self) -> None:
        """优雅关闭旧版全部后台线程与 HTTP 服务，防僵尸进程。"""
        if not self._started:
            return
        self._started = False
        app = self.app
        self.app = None
        if app is None:
            return
        app.quitting = True
        for fn in (
            lambda: app.voice.stop(),
            lambda: app.speech.shutdown(),
            lambda: getattr(self._mod, "stop_clone_service", lambda: None)(),
            lambda: app.server.stop(),
        ):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
