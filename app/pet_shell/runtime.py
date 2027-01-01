"""M3 真 GUI 运行时（AG-1C 双窗解耦 + v2.9 完整母体承载 + Next 副驾抽屉）。

设计要点：
- 惰性导入 webview / pystray / legacy_v29，无头 CLI 与单元测试绝不触发加载；
- 窗口 A（透明桌宠本体）：frameless=True, transparent=True, on_top=True，紧凑 220×220（可调 180/220/280），
  走 Next 本地回环路由 + data: URI 双保险喂图，支持新旧立绘热替换/混搭与拖放 .zip 验包；
- 窗口 B（原生伴随工作窗）：frameless=False, resizable=True，直接承载 v2.9 完整母体 index.html
  （100% 继承语音/麦克风/做 PPT/画图/表情包/记忆整理/模型扫描/人设/键位/电脑控制/插件/审计/急停），
  并零侵入注入 next_drawer.js 默认收起旧版小舞台、挂载「Next 副驾」同源 HTTP JSON 抽屉；
- 优雅退出：托盘「退出」按序注销 Win32 热键 → 停 pystray → 停 LegacyV29Host（Voice/Speech/LocalServer）
  → 停 Next 静态与 API 服务 → 销毁双窗，不留僵尸 python.exe。
"""
from __future__ import annotations

import hmac
import json
import mimetypes
import os
import secrets as py_secrets
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from PIL import Image, ImageDraw

from app.core import config, logging_setup, paths, resources
from app.pet_shell import geometry as geo
from app.pet_shell import hotkeys
from app.pet_shell.bridge import DEFAULT_PET_SIZE_PRESET, PET_SIZE_PRESETS, PetBridge
from app.pet_shell.hit_region import (
    AlphaUnionMask,
    PetInteractionLoop,
    Win32RegionController,
    is_system_quiet_or_locked,
)
from app.pet_shell.shell import PetShell, probe_gui
from app.pet_shell.win32_hotkey import (
    APP_USER_MODEL_ID,
    SingleInstanceMutex,
    Win32HotkeyListener,
    WindowIconHandle,
    apply_window_icon,
    clamp_into_workarea,
    enumerate_monitor_infos,
    enumerate_monitors,
    get_pywebview_hwnd,
    get_window_dpi,
    get_window_physical_size,
    logical_to_physical_px,
    pick_monitor_info,
    probe_win32_hotkey,
    restore_rect_with_monitor,
    set_app_user_model_id,
)

UI_DIR = resources.resource_path(Path("app") / "pet_shell" / "ui")
PET_MIN_SIZE = (120, 120)
DEFAULT_PET_SIZE = (PET_SIZE_PRESETS[DEFAULT_PET_SIZE_PRESET], PET_SIZE_PRESETS[DEFAULT_PET_SIZE_PRESET])
DEFAULT_PANEL_SIZE = (1020, 720)

# 宠窗与任务栏的最小安全边距（逻辑像素）：绝不允许贴死在右下角「显示桌面」按钮正上方
PET_SAFE_MARGIN = 36
# 与 pet.html 的 #stage padding 百分比严格同源：蒙版边距按「窗口真实宽度 × 比例」换算，
# 彻底摆脱 CSS 像素与物理像素换算假设，任何 DPI 下轮廓都与立绘像素级对齐。
PET_STAGE_PAD_RATIO = 6.0 / 220.0
# 轮廓外扩量：需覆盖 pet.html 的 drop-shadow（2px 偏移 + 4px 模糊 = 6 CSS px），
# 任何档位下都取到 MaxFilter 上限 12 物理像素，保证投影绝不被轮廓硬裁。
PET_SHADOW_PAD_RATIO = 12.0 / 220.0
# moved 事件在拖拽期间每帧触发，落盘合并窗口（秒）
PET_GEOM_SAVE_DEBOUNCE_S = 0.35

# 同源 Next HTTP JSON API 白名单（供抽屉 iframe 中的 panel.html 调用，绝不暴露任意属性）
ALLOWED_BRIDGE_METHODS: frozenset[str] = frozenset({
    "get_state",
    "get_frame_data_uri",
    "list_skins",
    "switch_skin",
    "set_form",
    "set_activity",
    "mix_form",
    "clear_mix",
    "import_skin_dir",
    "set_pet_size",
    "set_pet_on_top",
    "set_voice_muted",
    "set_voice_nfe_step",
    "stop_voice",
    "get_health",
    "list_reports",
    "get_latest_report",
    "run_dry_preview",
    "verify_file",
    "pick_and_verify_zip",
    "list_verifications",
    "list_archaeology",
    "list_commitments",
    "set_commitment_status",
    "chat_bootstrap",
    "chat_new_session",
    "chat_load_session",
    "chat_send",
    "open_panel",
    "hide_panel",
    "toggle_pet",
    "reset_windows",
    "list_songs",
    "audio_status",
    "play_song",
    "pause_song",
    "resume_song",
    "stop_song",
    "promise_status",
    "promise_snapshot",
    "promise_refresh",
    "promise_set_enabled",
    "promise_open_workbench",
    "get_promise_write_state",
    "set_promise_write_enabled",
    "submit_promise_confirmation",
    "get_promise_audit_logs",
    "export_promise_audit_report",
    "pet_bark",
    "voice_metrics",
    "hub_status",
    "hub_refresh",
    "hub_set_status_api_enabled",
    "hub_open_link",
    # P4-B：Treppenwitz 外挂（只走 tw CLI 子进程，绝不直写 tw.db）
    "tw_status",
    "tw_log",
    "tw_spark",
    "tw_approve_list",
    "tw_approve_action",
    "tw_undo",
    "get_diagnostics",
    "report_pet_diagnostic",
    "pet_ui_state",
})


def _is_loopback_host_header(host_header: str | None) -> bool:
    """校验 HTTP Host 头严格属于本机回环地址（防御 DNS rebinding）。"""
    if not host_header:
        return True  # HTTP/1.0 无 Host 头时仅靠绑定 127.0.0.1 约束
    raw = host_header.strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            return False
        host = raw[1:end]
        return host == "::1"
    host = raw.split(":", 1)[0]
    return host in ("127.0.0.1", "localhost")


def inject_initial_state_html(html_text: str, state: dict[str, Any] | None) -> str:
    """将首帧初始状态 JSON 安全内联注入 pet.html（启动即渲染，不依赖短轮询）。"""
    if not state:
        return html_text
    # 仅保留首帧渲染所需轻量字段并防 </script> 闭合注入
    payload = {
        "active_pack": state.get("active_pack"),
        "active_form": state.get("active_form"),
        "skin_source": state.get("skin_source"),
        "frame_src": state.get("frame_src"),
        "frame_name": state.get("frame_name"),
        "scale": state.get("scale", 1.0),
        "pet_size_preset": state.get("pet_size_preset", DEFAULT_PET_SIZE_PRESET),
        "data_dir_source": state.get("data_dir_source", ""),
    }
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    snippet = f"<script>window.__PPN_INITIAL_STATE__ = {safe_json};</script>\n"
    marker = "</head>"
    if marker in html_text:
        return html_text.replace(marker, snippet + marker, 1)
    return snippet + html_text


class _LocalAssetServer:
    """只读本地回环静态服务 + 同源 Next JSON API（带一次性 token 路由与 Host 回环校验）。"""

    def __init__(
        self,
        ui_dir: Path,
        skins_dir: Path,
        *,
        bundled_skins_dir: Path | None = None,
        bridge_provider: Callable[[], PetBridge | None] | None = None,
        bind_port: int = 0,
    ) -> None:
        self.ui_dir = ui_dir.resolve()
        self.skins_dir = skins_dir.resolve()
        self.bundled_skins_dir = (
            bundled_skins_dir.resolve()
            if bundled_skins_dir is not None
            else resources.bundled_skins_dir().resolve()
        )
        self.bridge_provider = bridge_provider
        self.bind_port = int(bind_port)
        self.token = py_secrets.token_urlsafe(16)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/{self.token}"

    def start(self) -> str:
        ui_root = self.ui_dir
        skins_root = self.skins_dir
        bundled_root = self.bundled_skins_dir
        token = self.token
        bridge_provider = self.bridge_provider

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: Any) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _check_loopback_host(self) -> bool:
                if not _is_loopback_host_header(self.headers.get("Host")):
                    self.send_error(HTTPStatus.FORBIDDEN, "non-loopback host")
                    return False
                return True

            def _reject_method(self) -> None:
                if not self._check_loopback_host():
                    return
                raw = json.dumps({"__error__": "method_not_allowed"}).encode("utf-8")
                self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
                self.send_header("Allow", "GET, POST")
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _check_pet_token(self) -> bool:
                """AG-4c：仅放行持有有效独立 X-Pet-Token 的本机回环请求（缺省或错误返回 401）。"""
                expected = (os.environ.get("PROMISE_PET_TOKEN") or os.environ.get("X_PET_TOKEN") or "").strip()
                provided = (self.headers.get("X-Pet-Token") or "").strip()
                if not expected or not provided or not hmac.compare_digest(provided, expected):
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED,
                        {"ok": False, "code": "UNAUTHORIZED", "message": "缺少或无效的 X-Pet-Token"},
                    )
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_loopback_host():
                    return
                parsed_url = urlsplit(self.path)
                raw_path = parsed_url.path
                # AG-4c：本机回环受控审计只读接口 GET /api/promise/audit?limit=50&status=all
                if raw_path == "/api/promise/audit":
                    if not self._check_pet_token():
                        return
                    bridge = bridge_provider() if bridge_provider else None
                    if bridge is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "message": "bridge not ready"})
                        return
                    qs = parse_qs(parsed_url.query)
                    try:
                        lim = int((qs.get("limit") or ["50"])[0])
                    except ValueError:
                        lim = 50
                    st = str((qs.get("status") or ["all"])[0] or "all")
                    self._send_json(HTTPStatus.OK, bridge.get_promise_audit_logs(limit=lim, status=st))
                    return
                prefix = f"/{token}/"
                if not raw_path.startswith(prefix):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                rel_str = unquote(raw_path[len(prefix):])
                if rel_str.startswith("ui/"):
                    root, sub = ui_root, rel_str[3:]
                elif rel_str.startswith("skins/"):
                    root, sub = skins_root, rel_str[6:]
                elif rel_str.startswith("bundled_skins/"):
                    root, sub = bundled_root, rel_str[14:]
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                try:
                    target = (root / sub).resolve()
                    target.relative_to(root)
                except (ValueError, OSError):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                if not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                mime, _ = mimetypes.guess_type(target.name)
                if target.suffix.lower() == ".webp":
                    mime = "image/webp"
                if rel_str == "ui/pet.html":
                    html_text = target.read_text(encoding="utf-8")
                    bridge = bridge_provider() if bridge_provider else None
                    if bridge is not None:
                        try:
                            html_text = inject_initial_state_html(html_text, bridge.get_state())
                        except Exception:  # noqa: BLE001
                            pass
                    data = html_text.encode("utf-8")
                    mime = "text/html; charset=utf-8"
                else:
                    data = target.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_loopback_host():
                    return
                raw_path = self.path.split("?", 1)[0]
                # AG-4c：本机回环受控脱敏报告导出端点 POST /api/promise/audit/export
                if raw_path == "/api/promise/audit/export":
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > 64 * 1024:
                        self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "message": "payload too large"})
                        return
                    raw_post = self.rfile.read(length) if length > 0 else b""
                    if not self._check_pet_token():
                        return
                    bridge = bridge_provider() if bridge_provider else None
                    if bridge is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "message": "bridge not ready"})
                        return
                    body_obj: dict[str, Any] = {}
                    if raw_post:
                        try:
                            loaded = json.loads(raw_post.decode("utf-8"))
                            if isinstance(loaded, dict):
                                body_obj = loaded
                        except (ValueError, UnicodeDecodeError):
                            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": "invalid json"})
                            return
                    fmt = str(body_obj.get("format") or body_obj.get("fmt") or "md")
                    try:
                        lim = int(body_obj.get("limit") or 200)
                    except (TypeError, ValueError):
                        lim = 200
                    st = str(body_obj.get("status") or "all")
                    res = bridge.export_promise_audit_report(fmt=fmt, limit=lim, status=st)
                    code = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
                    self._send_json(code, res)
                    return
                prefix = f"/{token}/api/"
                length = int(self.headers.get("Content-Length") or 0)
                if not raw_path.startswith(prefix):
                    if 0 < length <= 64 * 1024:
                        self.rfile.read(length)
                    self._send_json(HTTPStatus.FORBIDDEN, {"__error__": "forbidden"})
                    return
                method = unquote(raw_path[len(prefix):]).strip("/")
                if method not in ALLOWED_BRIDGE_METHODS:
                    if 0 < length <= 64 * 1024:
                        self.rfile.read(length)
                    self._send_json(HTTPStatus.NOT_FOUND, {"__error__": f"unknown method: {method}"})
                    return
                bridge = bridge_provider() if bridge_provider else None
                if bridge is None:
                    if 0 < length <= 64 * 1024:
                        self.rfile.read(length)
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"__error__": "bridge not ready"})
                    return
                if length > 2 * 1024 * 1024:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"__error__": "payload too large"})
                    return
                raw_body = self.rfile.read(length) if length > 0 else b"[]"
                try:
                    args = json.loads(raw_body.decode("utf-8"))
                    if not isinstance(args, list):
                        args = [args]
                except (ValueError, UnicodeDecodeError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"__error__": "invalid json"})
                    return
                try:
                    fn = getattr(bridge, method)
                    result = fn(*args)
                    self._send_json(HTTPStatus.OK, {"result": result})
                except Exception as exc:  # noqa: BLE001
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"__error__": f"{type(exc).__name__}: {exc}"})

            def do_PUT(self) -> None:  # noqa: N802
                self._reject_method()

            def do_DELETE(self) -> None:  # noqa: N802
                self._reject_method()

            def do_PATCH(self) -> None:  # noqa: N802
                self._reject_method()

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._reject_method()

            def do_HEAD(self) -> None:  # noqa: N802
                self._reject_method()

        self._server = ThreadingHTTPServer(("127.0.0.1", self.bind_port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="ppn-asset-http",
            daemon=True,
        )
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None


def _make_tray_icon(
    alert: bool,
    *,
    base_image_path: Path | None = None,
) -> Image.Image:
    """生成 64x64 原版小狗托盘图标：正常态用 tray_base.png，告警态右下角叠带白边琥珀黄圆点（#F59E0B）。"""
    tray_path = base_image_path or resources.resource_path(Path("assets") / "icons" / "tray_base.png")
    img: Image.Image | None = None
    if tray_path.is_file():
        try:
            with Image.open(tray_path) as src:
                img = src.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
        except Exception:  # noqa: BLE001
            img = None

    if img is None:
        # 极端缺资源兜底（绝不崩溃）
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        bg = (245, 158, 11, 255) if alert else (68, 185, 120, 255)
        ring = (140, 88, 12, 255) if alert else (28, 108, 66, 255)
        draw.ellipse((4, 4, 60, 60), fill=bg, outline=ring, width=4)
        draw.ellipse((18, 22, 26, 30), fill=(35, 35, 35, 255))
        draw.ellipse((38, 22, 46, 30), fill=(35, 35, 35, 255))
        draw.arc((22, 30, 42, 46), start=15, end=165, fill=(35, 35, 35, 255), width=3)
        return img

    if alert:
        draw = ImageDraw.Draw(img)
        # 右下角叠加带白边的琥珀黄圆点（#F59E0B）
        draw.ellipse((36, 36, 62, 62), fill=(255, 255, 255, 255))
        draw.ellipse((39, 39, 59, 59), fill=(245, 158, 11, 255))
    return img


def _restore_rect(cfg: dict[str, Any], role: str, default: geo.Rect, monitors: list[geo.Rect]) -> geo.Rect:
    raw = cfg.get("window_state", {}).get(role)
    if isinstance(raw, dict):
        try:
            r = geo.Rect(int(raw["x"]), int(raw["y"]), int(raw["w"]), int(raw["h"]))
            return geo.keep_visible(r, monitors)
        except (KeyError, TypeError, ValueError):
            pass
    return geo.keep_visible(default, monitors)


def _pet_quiet_policy(hwnd: int) -> tuple[bool, str]:
    """窗口 A 的节能暂停策略。

    `SHQueryUserNotificationState` 的 QUNS_BUSY 只要前台是「最大化窗口」就会命中，
    把它当成全屏视频会让 pet.html 调 setPaused(true) 把动图冻成单帧 PNG、连气泡与弹跳
    反馈一起停掉——这正是「小狗不动了」的真凶。故 fullscreen_busy 一律不暂停；
    锁屏/屏保、窗口隐藏/最小化、独占 D3D 全屏与演示模式仍按原契约暂停。
    """
    quiet, reason = is_system_quiet_or_locked(hwnd)
    if quiet and reason == "fullscreen_busy":
        return False, "active"
    return quiet, reason


class GuiRuntime:
    """统筹双窗（A 透明桌宠 + B v2.9 完整母体与 Next 副驾抽屉）、托盘、热键与优雅退出。"""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self._boot_t0 = time.perf_counter()
        self.data_dir_resolution = paths.resolve_data_dir_with_source(cli_data_dir=data_dir)
        self.data_dir = paths.ensure_data_dir(self.data_dir_resolution.path)
        self.logger = logging_setup.setup_logging(self.data_dir)
        self.cfg_path = paths.config_path(self.data_dir)
        self.cfg = config.load_config(self.cfg_path)
        if not self.cfg_path.exists():
            config.save_config(self.cfg_path, self.cfg)

        self.monitor_infos = enumerate_monitor_infos()
        self.monitors = [m.rect for m in self.monitor_infos]
        primary = self.monitors[0]
        preset = str(self.cfg.get("pet_window", {}).get("size_preset") or DEFAULT_PET_SIZE_PRESET)
        pet_px = PET_SIZE_PRESETS.get(preset, PET_SIZE_PRESETS[DEFAULT_PET_SIZE_PRESET])
        pet_default = geo.Rect(
            primary.right - pet_px - PET_SAFE_MARGIN,
            primary.bottom - pet_px - PET_SAFE_MARGIN,
            pet_px,
            pet_px,
        )
        panel_default = geo.Rect(
            primary.x + max(40, (primary.w - DEFAULT_PANEL_SIZE[0]) // 2),
            primary.y + max(40, (primary.h - DEFAULT_PANEL_SIZE[1]) // 2),
            DEFAULT_PANEL_SIZE[0],
            DEFAULT_PANEL_SIZE[1],
        )
        win_sec = self.cfg.get("window_state", {})
        # AG-6b D10：按逻辑坐标 + 显示器标识恢复位置；副屏拔掉后自动夹取至主屏工作区
        self.pet_rect, self._pet_monitor_id = restore_rect_with_monitor(
            win_sec.get("pet"),
            pet_default,
            self.monitor_infos,
            force_size=(pet_px, pet_px),
            margin=PET_SAFE_MARGIN,
        )
        self.panel_rect, self._panel_monitor_id = restore_rect_with_monitor(
            win_sec.get("panel"),
            panel_default,
            self.monitor_infos,
        )

        skin_cfg = self.cfg.get("skin", {})
        self.bundled_skins_dir = resources.bundled_skins_dir()
        self.shell = PetShell(
            self.data_dir / "skins",
            monitors=self.monitors,
            window=self.pet_rect,
            requested_hotkey=self.cfg.get("hotkeys", {}).get("command_bar", hotkeys.DEFAULT_HOTKEY),
            hotkey_probe=probe_win32_hotkey,
            gui=probe_gui(),
            active_pack=skin_cfg.get("active_pack"),
            overrides=skin_cfg.get("overrides"),
            bundled_skins_root=self.bundled_skins_dir,
        )
        saved_form = str(skin_cfg.get("active_form") or "").strip()
        if saved_form:
            self.shell.skin.set_form(saved_form)
        self._pet_on_top = bool(self.cfg.get("pet_window", {}).get("on_top", True))

        self.bridge: PetBridge | None = None
        self._asset_server = _LocalAssetServer(
            UI_DIR,
            self.data_dir / "skins",
            bundled_skins_dir=self.bundled_skins_dir,
            bridge_provider=lambda: self.bridge,
        )
        self._legacy_host: Any = None
        self._legacy_mode = False
        self._hotkey_listener = Win32HotkeyListener()
        self._interaction_loop: PetInteractionLoop | None = None
        self._panel_icon_handle: WindowIconHandle | None = None
        self._tray = None
        self._pet_win = None
        self._panel_win = None
        self._pet_visible = True
        self._panel_visible = False
        self._exiting = False
        self._shutdown_lock = threading.Lock()
        self._asset_base_url = ""
        # 宠窗几何落盘合并器：moved 事件每帧触发，必须单线程去抖，绝不在拖拽时刷爆 UI 线程
        self._geom_lock = threading.Lock()
        self._geom_pending: tuple[int, int, int] | None = None
        self._geom_flushing: bool = False
        self._geom_last_key: tuple[int, int, int] | None = None

    # ---------- 窗口动作 ----------
    def open_panel(self, tab: str | None = None) -> None:
        win = self._panel_win
        if win is None or self._exiting:
            return
        try:
            win.show()
            win.restore()
            self._panel_visible = True
            if self._legacy_mode:
                if tab in ("today", "verify", "archaeology", "commitments", "appearance", "promise", "treppenwitz"):
                    safe_tab = json.dumps(str(tab))
                    win.evaluate_js(f"window.__ppnOpenDrawer && window.__ppnOpenDrawer({safe_tab})")
                elif tab == "chat":
                    win.evaluate_js("window.__ppnCloseDrawer && window.__ppnCloseDrawer()")
            elif tab:
                safe_tab = json.dumps(str(tab))
                win.evaluate_js(f"window.__ppnSwitchTab && window.__ppnSwitchTab({safe_tab})")
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("open_panel 失败：%s", type(exc).__name__)

    def hide_panel(self) -> None:
        win = self._panel_win
        if win is None or self._exiting:
            return
        try:
            win.hide()
            self._panel_visible = False
        except Exception:  # noqa: BLE001
            pass

    def toggle_panel(self) -> None:
        if self._panel_visible:
            self.hide_panel()
        else:
            self.open_panel("chat")

    def toggle_pet(self) -> None:
        win = self._pet_win
        if win is None or self._exiting:
            return
        try:
            if self._pet_visible:
                win.hide()
                self._pet_visible = False
            else:
                win.show()
                self._pet_visible = True
            if self._interaction_loop is not None:
                self._interaction_loop.step_once()
        except Exception:  # noqa: BLE001
            pass

    def _on_pet_pause_change(self, paused: bool, reason: str) -> None:
        self.logger.info("[ag6b] pet animation/poll paused=%s reason=%s", paused, reason)
        win = self._pet_win
        if win is None or self._exiting:
            return
        try:
            win.evaluate_js(
                f"window.__ppnSetPaused && window.__ppnSetPaused({json.dumps(bool(paused))}, {json.dumps(str(reason))})"
            )
        except Exception:  # noqa: BLE001
            pass

    def _on_pet_ui_state(
        self,
        menu_open: bool | None,
        bubble_visible: bool | None,
        dragging: bool | None,
    ) -> dict[str, Any]:
        loop = self._interaction_loop
        if loop is None:
            return {"mode": "full"}
        return loop.set_ui_state(
            menu_open=menu_open,
            bubble_visible=bubble_visible,
            dragging=dragging,
        )

    def _refresh_pet_hit_mask(self) -> None:
        loop = self._interaction_loop
        if loop is None or self.bridge is None or self._exiting:
            return
        frame = self.shell.current_frame(self.bridge.activity)
        if frame is None or not frame.is_file():
            loop.set_mask(None)
            return
        hwnd = loop.controller.hwnd
        # 必须读窗口真实物理外框：pywebview 先按「含边框 Size」建窗再切 frameless，
        # WinForms 会把外框收缩成原客户区尺寸；若用「逻辑尺寸 × DPI」推算，轮廓会整体错位，
        # 直接导致立绘右下被裁出白色锯齿、并把本体区域误判成透明穿透区。
        phys_w, phys_h = get_window_physical_size(hwnd)
        if phys_w <= 0 or phys_h <= 0:
            dpi = get_window_dpi(hwnd) if hwnd else 96
            phys_w = logical_to_physical_px(self.pet_rect.w, dpi)
            phys_h = logical_to_physical_px(self.pet_rect.h, dpi)
        mask = AlphaUnionMask.from_file(
            frame,
            phys_w,
            phys_h,
            padding_px=int(round(PET_STAGE_PAD_RATIO * phys_w)),
            shadow_pad_px=int(round(PET_SHADOW_PAD_RATIO * phys_w)),
        )
        loop.set_mask(mask)

    def _start_pet_interaction(self) -> None:
        if self._exiting or self._pet_win is None:
            return
        hwnd = get_pywebview_hwnd(self._pet_win)
        if not hwnd:
            return
        controller = Win32RegionController(hwnd)
        loop = PetInteractionLoop(
            controller,
            quiet_fn=lambda: _pet_quiet_policy(hwnd),
            visible_fn=lambda: bool(self._pet_visible),
            on_pause_change=self._on_pet_pause_change,
        )
        self._interaction_loop = loop
        self._refresh_pet_hit_mask()
        loop.start()

    def pet_bubble(self, text: str) -> None:
        """把窗口 B 的回复同步到窗口 A 桌宠短气泡。"""
        win = self._pet_win
        if win is None or self._exiting or not text:
            return
        try:
            win.evaluate_js(f"window.__ppnBubble && window.__ppnBubble({json.dumps(str(text)[:80], ensure_ascii=False)})")
        except Exception:  # noqa: BLE001
            pass

    def pet_sync_state(self, state: str) -> None:
        """把窗口 B 的思考/空闲状态同步到窗口 A 桌宠动作。"""
        if self.bridge is None or self._exiting:
            return
        low = str(state or "").strip().lower()
        kind = "working" if low in ("thinking", "working", "busy", "speaking") else "idle"
        if self.bridge.activity != kind:
            self.bridge.set_activity(kind)

    def resize_panel(self, w: int, h: int) -> dict[str, Any]:
        win = self._panel_win
        if win is None or self._exiting:
            return {"ok": False}
        nw = max(640, min(int(w or DEFAULT_PANEL_SIZE[0]), 1800))
        nh = max(480, min(int(h or DEFAULT_PANEL_SIZE[1]), 1400))
        try:
            win.resize(nw, nh)
            return {"ok": True, "w": nw, "h": nh}
        except Exception:  # noqa: BLE001
            return {"ok": False}

    def _ignore_legacy_hide_window(self) -> None:
        """AG-1D P2：窗口 B 为标准原生窗，禁止旧版 index.html 失焦/误触自动隐藏。"""
        self.logger.info("原生窗口 B 已拦截旧版 index.html 的 hide_window 自动隐藏调用（请用右上角 ×、托盘或热键隐藏）")

    def _apply_pet_client_size(self, size_px: int, *, reposition: bool = True) -> None:
        """AG-1E：仅通过 pywebview 原生 UI 线程 resize() 调整透明窗口尺寸，绝不裸调 SetWindowPos 破坏透明层。"""
        win = self._pet_win
        if win is None or self._exiting:
            return
        try:
            px = int(size_px)
            self.monitors = enumerate_monitors()
            cur_x = int(getattr(win, "x", self.pet_rect.x))
            cur_y = int(getattr(win, "y", self.pet_rect.y))
            self.pet_rect = clamp_into_workarea(geo.Rect(cur_x, cur_y, px, px), self.monitors)
            win.resize(px, px)
            if reposition:
                win.move(self.pet_rect.x, self.pet_rect.y)
            self._refresh_pet_hit_mask()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("_apply_pet_client_size 失败：%s", type(exc).__name__)

    def _force_pet_client_size(self) -> None:
        """loaded 后把宠窗对齐到档位尺寸（仅走 pywebview 原生 resize，绝不裸调 SetWindowPos）。

        pywebview 在 on_handle_created 里按「含边框 Size」建窗，随后才把 FormBorderStyle 切成
        None（frameless），WinForms 会把外框收缩成原客户区尺寸，窗口因此比档位小一圈
        （实测 150% DPI 下 180 档位只有 248x214 而非 270x270），立绘右下被窗口边界硬裁成白色锯齿。
        """
        win = self._pet_win
        if win is None or self._exiting:
            return
        try:
            hwnd = get_pywebview_hwnd(win)
            phys_w, phys_h = get_window_physical_size(hwnd)
            dpi = get_window_dpi(hwnd) if hwnd else 96
            want_w = logical_to_physical_px(self.pet_rect.w, dpi)
            want_h = logical_to_physical_px(self.pet_rect.h, dpi)
            if (phys_w, phys_h) == (want_w, want_h):
                return
            win.resize(self.pet_rect.w, self.pet_rect.h)
            self.logger.info(
                "[pet] 宠窗尺寸已对齐档位：实测 %dx%d 物理 -> 目标 %dx%d 物理",
                phys_w,
                phys_h,
                want_w,
                want_h,
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("_force_pet_client_size 失败：%s", type(exc).__name__)

    def resize_pet(self, size_px: int) -> None:
        """即时调整窗口 A 尺寸（小 180 / 中 220 / 大 280），精确落位且保持透明无白底。"""
        self._apply_pet_client_size(size_px, reposition=True)

    def set_pet_on_top(self, on_top: bool) -> None:
        """同步窗口 A 置顶属性（重启后由 user_data/config.json 自动恢复）。"""
        flag = bool(on_top)
        self._pet_on_top = flag
        win = self._pet_win
        if win is None or self._exiting:
            return
        try:
            win.on_top = flag
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("set_pet_on_top 失败：%s", type(exc).__name__)

    def webview_storage_path(self) -> Path:
        """返回并确保固定外置 WebView2 持久化目录（user_data/webview2）。"""
        return paths.webview_storage_dir(self.data_dir)

    def webview_start_kwargs(self) -> dict[str, Any]:
        """构造 webview.start 参数：显式关闭无痕模式并固定外置 storage_path。"""
        storage = self.webview_storage_path()
        return {
            "gui": "edgechromium",
            "private_mode": False,
            "storage_path": str(storage),
        }

    def reset_windows(self) -> None:
        """托盘/菜单一键把双窗重置回主屏中心安全区（防丢窗兜底）。"""
        self.monitors = enumerate_monitors()
        self.shell.on_monitors_changed(self.monitors)
        p = self.monitors[0]
        pet_w, pet_h = self.pet_rect.w, self.pet_rect.h
        pet_x = p.x + max(20, (p.w - pet_w) // 2)
        pet_y = p.y + max(20, (p.h - pet_h) // 2)
        panel_x = p.x + max(20, (p.w - DEFAULT_PANEL_SIZE[0]) // 2)
        panel_y = p.y + max(20, (p.h - DEFAULT_PANEL_SIZE[1]) // 2)
        try:
            if self._pet_win is not None:
                self._pet_win.move(pet_x, pet_y)
                self._pet_win.resize(pet_w, pet_h)
                self._pet_win.show()
                self._pet_visible = True
            if self._panel_win is not None:
                self._panel_win.move(panel_x, panel_y)
                self._panel_win.resize(*DEFAULT_PANEL_SIZE)
                self._panel_win.show()
                self._panel_visible = True
            if self.bridge is not None:
                primary_id = self.monitor_infos[0].device_id if self.monitor_infos else ""
                self.pet_rect = geo.Rect(pet_x, pet_y, pet_w, pet_h)
                self.panel_rect = geo.Rect(panel_x, panel_y, DEFAULT_PANEL_SIZE[0], DEFAULT_PANEL_SIZE[1])
                self.bridge.save_window_rect("pet", pet_x, pet_y, pet_w, pet_h, monitor_id=primary_id)
                self.bridge.save_window_rect(
                    "panel",
                    panel_x,
                    panel_y,
                    DEFAULT_PANEL_SIZE[0],
                    DEFAULT_PANEL_SIZE[1],
                    monitor_id=primary_id,
                )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("reset_windows 失败：%s", type(exc).__name__)

    def _on_skin_changed(self, state: dict[str, Any]) -> None:
        self._refresh_pet_hit_mask()
        payload = json.dumps(state, ensure_ascii=False)
        if self._pet_win is not None and not self._exiting:
            try:
                self._pet_win.evaluate_js(f"window.__ppnOnState && window.__ppnOnState({payload})")
            except Exception:  # noqa: BLE001
                pass
        if self._panel_win is not None and not self._exiting and not self._legacy_mode:
            try:
                self._panel_win.evaluate_js(f"window.__ppnOnState && window.__ppnOnState({payload})")
            except Exception:  # noqa: BLE001
                pass

    def _pick_zip_dialog(self) -> str | None:
        win = self._panel_win or self._pet_win
        if win is None:
            return None
        try:
            import webview

            selected = win.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=False,
                file_types=("交付包 (*.zip)", "所有文件 (*.*)"),
            )
            if selected:
                return str(selected[0])
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("文件选择框异常：%s", type(exc).__name__)
        return None

    def _wire_drag_drop(self, pet_win: Any) -> None:
        """为窗口 A 绑定 pywebview DOM 拖放事件：拖入 .zip 交付包直调 verifier。"""
        try:
            from webview.dom import DOMEventHandler

            def _on_drop(event: dict) -> None:
                files = (event or {}).get("dataTransfer", {}).get("files") or []
                for item in files:
                    full = item.get("pywebviewFullPath") or ""
                    if full and self.bridge is not None:
                        res = self.bridge.verify_file(full)
                        if res.get("ok"):
                            r = res["result"]
                            msg = f"验包完成：{r['verdict_label']}（L{r['level_reached']}）"
                        else:
                            msg = res.get("error", "验包失败")
                        self.pet_bubble(msg)
                        break

            pet_win.dom.document.events.drop += DOMEventHandler(_on_drop, True, True)
        except Exception as exc:  # noqa: BLE001
            self.logger.info("拖放事件挂载跳过：%s", type(exc).__name__)

    def _inject_legacy_panel_hooks(self) -> None:
        """窗口 B 加载旧版 index.html 完成后：注入会话令牌 + 零侵入挂载 Next 副驾抽屉。"""
        win = self._panel_win
        if win is None or self._exiting or self._legacy_host is None:
            return
        try:
            tok = json.dumps(self._legacy_host.api_token)
            win.evaluate_js(
                f"window.PUPPY_TOKEN = {tok}; window.__PUPPY_TOKEN__ = {tok};"
                "if (typeof window.PUPPY_TOKEN_READY === 'function') window.PUPPY_TOKEN_READY();"
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            drawer_url = f"{self._asset_base_url}/ui/panel.html?mode=drawer"
            alert = bool((self.bridge.get_health() if self.bridge else {}).get("alert", False))
            drawer_js = (UI_DIR / "next_drawer.js").read_text(encoding="utf-8")
            bootstrap = (
                f"window.__PPN_DRAWER_URL = {json.dumps(drawer_url)};\n"
                f"window.__PPN_HEALTH_ALERT = {'true' if alert else 'false'};\n"
                + drawer_js
            )
            win.evaluate_js(bootstrap)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("注入 Next 副驾抽屉脚本失败：%s", type(exc).__name__)

    # ---------- 托盘与优雅退出 ----------
    def _flush_pet_geom(self) -> None:
        """单线程去抖落盘宠窗位置：合并拖拽期间每帧触发的 moved 事件，只写最后一次坐标。"""
        while not self._exiting:
            time.sleep(PET_GEOM_SAVE_DEBOUNCE_S)
            with self._geom_lock:
                pending = self._geom_pending
                self._geom_pending = None
                if pending is None:
                    self._geom_flushing = False
                    return
            if self.bridge is None:
                continue
            x, y, px = pending
            try:
                self.monitor_infos = enumerate_monitor_infos()
                self.monitors = [m.rect for m in self.monitor_infos]
                safe = clamp_into_workarea(
                    geo.Rect(x, y, px, px), self.monitors, margin=PET_SAFE_MARGIN
                )
                mon = pick_monitor_info(safe, self.monitor_infos)
                self._pet_monitor_id = mon.device_id if mon else ""
                self.pet_rect = safe
                self.bridge.save_window_rect(
                    "pet", safe.x, safe.y, px, px, monitor_id=self._pet_monitor_id
                )
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("保存宠窗位置失败：%s", type(exc).__name__)

    def _after_start_async(self) -> None:
        """启动后后台初始化：托盘、热键、诺言只读轮询与 :7205 只读状态服务，零 UI 线程阻塞。"""
        try:
            self._start_tray()
            if self.shell.hotkey.hotkey:
                self._hotkey_listener.start(self.shell.hotkey.hotkey, self.toggle_panel)
            if self.bridge is not None:
                self.bridge.start_promise_poller()
                self.bridge.start_status_server()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("启动后后台初始化失败：%s", type(exc).__name__)

    def _start_tray(self) -> None:
        if not self.shell.gui.tray:
            return
        try:
            import pystray
        except ImportError:
            return
        health_info = self.bridge.get_health() if self.bridge else {"alert": True, "reason": "未知"}
        alert = bool(health_info.get("alert", False))
        tooltip = f"礼貌小狗 Next · {'需关注：' + str(health_info.get('reason', '')) if alert else '正常'}"

        menu = pystray.Menu(
            pystray.MenuItem("打开伴随窗（完整工作台）", lambda _i, _m: self.open_panel("chat"), default=True),
            pystray.MenuItem("打开 Next 副驾（日报/验包/双皮）", lambda _i, _m: self.open_panel("today")),
            pystray.MenuItem("打开台阶账本（Treppenwitz）", lambda _i, _m: self.open_panel("treppenwitz")),
            pystray.MenuItem("显示/隐藏桌宠", lambda _i, _m: self.toggle_pet()),
            pystray.MenuItem("重置所有窗口到主屏中心", lambda _i, _m: self.reset_windows()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", lambda _i, _m: self.shutdown()),
        )
        icon = pystray.Icon("PolitePuppyNext", _make_tray_icon(alert), tooltip, menu)
        self._tray = icon
        icon.run_detached()
        if self.shell.hotkey.degraded:
            try:
                if self.shell.hotkey.hotkey:
                    icon.notify(f"主热键被占用，已自动切换为 {self.shell.hotkey.hotkey}", "礼貌小狗热键提示")
                else:
                    icon.notify("全部候选热键均被占用，请从托盘打开伴随窗", "礼貌小狗热键提示")
            except Exception:  # noqa: BLE001
                pass

    def shutdown(self) -> None:
        """优雅退出：按序注销热键 → 停托盘 → 停旧版母体服务 → 停 Next 服务 → 销毁双窗。"""
        with self._shutdown_lock:
            if self._exiting:
                return
            self._exiting = True
        self.logger.info("GUI 正在优雅退出...")
        # 0. 先停止外置曲库播放、诺言只读轮询、:7205 只读状态服务与 30Hz 交互协调器（1s 内回收）
        loop = self._interaction_loop
        self._interaction_loop = None
        if loop is not None:
            try:
                loop.stop(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
        if self.bridge is not None:
            try:
                self.bridge.stop_song()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.bridge.stop_promise_poller(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
            try:
                self.bridge.stop_status_server(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
        # 1. 注销 Win32 热键
        try:
            self._hotkey_listener.stop()
        except Exception:  # noqa: BLE001
            pass
        # 2. 停止 pystray
        tray = self._tray
        self._tray = None
        if tray is not None:
            try:
                tray.visible = False
                tray.stop()
            except Exception:  # noqa: BLE001
                pass
        # 3. 停止 v2.9 母体服务（VoiceEngine / SpeechEngine / LocalServer）
        host = self._legacy_host
        self._legacy_host = None
        if host is not None:
            try:
                host.stop()
            except Exception:  # noqa: BLE001
                pass
        # 4. 停止 Next 本地回环服务
        self._asset_server.stop()
        # 5. 销毁双窗（先伴随窗，再桌宠本体）并释放窗口 B 图标句柄
        for win in (self._panel_win, self._pet_win):
            if win is not None:
                try:
                    win.destroy()
                except Exception:  # noqa: BLE001
                    pass
        icon_handle = self._panel_icon_handle
        self._panel_icon_handle = None
        if icon_handle is not None:
            try:
                icon_handle.destroy()
            except Exception:  # noqa: BLE001
                pass

    def _apply_panel_window_icon(self) -> None:
        """为窗口 B 绑定原版小狗标题栏/任务栏图标（兼顾开发态与冻结态，退出时 DestroyIcon 释放）。"""
        if self._exiting or self._panel_win is None:
            return
        ico_path = resources.resource_path(Path("assets") / "icons" / "polite_puppy.ico")
        hwnd = get_pywebview_hwnd(self._panel_win)
        if not hwnd or not ico_path.is_file():
            return
        old = self._panel_icon_handle
        self._panel_icon_handle = apply_window_icon(hwnd, ico_path)
        if old is not None:
            old.destroy()

    # ---------- 主启动 ----------
    def run(self) -> int:
        if self.shell.headless:
            print("[gui] 未安装 pywebview，无法启动桌面壳层（无头 CLI 照常可用）")
            return 1

        import webview

        set_app_user_model_id(APP_USER_MODEL_ID)

        server_fallback = False
        try:
            self._asset_base_url = self._asset_server.start()
        except OSError as exc:
            server_fallback = True
            self._asset_base_url = ""
            self.logger.warning("本地资源服务启动失败（%s），自动降级为内联 HTML + base64 缓存渲染", exc)

        init_ms = max(1, int((time.perf_counter() - self._boot_t0) * 1000))
        self.bridge = PetBridge(
            self.data_dir,
            shell=self.shell,
            asset_base_url=self._asset_base_url or None,
            on_open_panel=self.open_panel,
            on_hide_panel=self.hide_panel,
            on_toggle_pet=self.toggle_pet,
            on_reset_windows=self.reset_windows,
            on_quit=self.shutdown,
            on_skin_changed=self._on_skin_changed,
            on_pick_zip=self._pick_zip_dialog,
            on_pet_resize=self.resize_pet,
            on_pet_on_top=self.set_pet_on_top,
            on_pet_bubble=self.pet_bubble,
            on_pet_ui_state=self._on_pet_ui_state,
            data_dir_resolution=self.data_dir_resolution,
            init_elapsed_ms=init_ms,
            asset_server_fallback=server_fallback,
        )
        diag = self.bridge.get_diagnostics()
        self.logger.info(
            "[startup] data_dir_source=%s path=%s skin_source=%s pack=%s form=%s first_frame_url=%s onerror=%d init_ms=%d",
            diag["data_dir_source"],
            diag["data_dir_path"],
            diag["skin_source"],
            diag["active_pack"],
            diag["active_form"],
            diag["first_frame_url"],
            diag["onerror_count"],
            diag["init_elapsed_ms"],
        )

        # 优先托管 v2.9 完整母体作为窗口 B；若母体不可用则安全降级至 Next 原生 panel.html
        panel_url: str | None = f"{self._asset_base_url}/ui/panel.html" if self._asset_base_url else None
        panel_html: str | None = None if panel_url else (UI_DIR / "panel.html").read_text(encoding="utf-8")
        panel_api: Any = self.bridge
        try:
            from app.pet_shell.legacy_host import LegacyV29Host

            host = LegacyV29Host(self.data_dir)
            legacy_url = host.start()
            self._legacy_host = host
            self._legacy_mode = True
            panel_url = f"{legacy_url}/"
            panel_html = None
            panel_api = host.create_window_api(
                on_hide_window=self._ignore_legacy_hide_window,
                on_resize_window=self.resize_panel,
                on_pet_say=self.pet_bubble,
                on_pet_state=self.pet_sync_state,
                on_toggle_panel=self.toggle_panel,
            )
            self.logger.info("窗口 B 已挂载 v2.9 完整母体：%s", panel_url)
        except Exception as exc:  # noqa: BLE001 - 任何加载异常安全降级，绝不黑屏
            self.logger.warning("v2.9 完整母体加载失败，降级至 Next panel.html：%s", exc)
            self._legacy_mode = False

        # 窗口 A：透明无边框置顶桌宠本体（优先回环 URL + 内联首帧状态；端口失败时降级内联 HTML）
        pet_kwargs: dict[str, Any] = {}
        if self._asset_base_url:
            pet_kwargs["url"] = f"{self._asset_base_url}/ui/pet.html"
        else:
            raw_pet_html = (UI_DIR / "pet.html").read_text(encoding="utf-8")
            pet_kwargs["html"] = inject_initial_state_html(raw_pet_html, self.bridge.get_state())

        self._pet_win = webview.create_window(
            "礼貌小狗",
            js_api=self.bridge,
            width=self.pet_rect.w,
            height=self.pet_rect.h,
            min_size=PET_MIN_SIZE,
            x=self.pet_rect.x,
            y=self.pet_rect.y,
            frameless=True,
            transparent=True,
            on_top=self._pet_on_top,
            resizable=False,
            easy_drag=True,
            shadow=False,
            **pet_kwargs,
        )

        # 窗口 B：原生伴随工作窗（frameless=False, resizable=True，完整 v2.9 功能 + Next 副驾抽屉）
        panel_kwargs: dict[str, Any] = {"url": panel_url} if panel_url else {"html": panel_html}
        self._panel_win = webview.create_window(
            "礼貌小狗 · 完整工作台（Next）",
            js_api=panel_api,
            width=self.panel_rect.w,
            height=self.panel_rect.h,
            x=self.panel_rect.x,
            y=self.panel_rect.y,
            min_size=(640, 480),
            frameless=False,
            resizable=True,
            on_top=False,
            hidden=True,
            **panel_kwargs,
        )
        if self._legacy_host is not None:
            self._legacy_host.attach_panel_window(self._panel_win)

        def _on_panel_closing() -> bool:
            if self._exiting:
                return True
            self.hide_panel()
            return False

        def _save_panel_geom(*_args: Any) -> None:
            if self._exiting or self._panel_win is None or self.bridge is None:
                return
            try:
                self.monitor_infos = enumerate_monitor_infos()
                self.monitors = [m.rect for m in self.monitor_infos]
                r = geo.Rect(
                    int(self._panel_win.x),
                    int(self._panel_win.y),
                    int(self._panel_win.width),
                    int(self._panel_win.height),
                )
                mon = pick_monitor_info(r, self.monitor_infos)
                self._panel_monitor_id = mon.device_id if mon else ""
                self.bridge.save_window_rect(
                    "panel", r.x, r.y, r.w, r.h, monitor_id=self._panel_monitor_id
                )
            except Exception:  # noqa: BLE001
                pass

        def _save_pet_geom(*_args: Any) -> None:
            # moved 事件在拖拽期间每帧触发（easy_drag 每个 mousemove 都 SetWindowPos），
            # 这里只记最新坐标并唤醒单个后台落盘线程，绝不能每帧枚举显示器 + 读写 config.json。
            if self._exiting or self._pet_win is None or self.bridge is None:
                return
            try:
                key = (int(self._pet_win.x), int(self._pet_win.y), int(self.pet_rect.w))
            except Exception:  # noqa: BLE001
                return
            if key == self._geom_last_key:
                return
            self._geom_last_key = key
            with self._geom_lock:
                self._geom_pending = key
                if self._geom_flushing:
                    return
                self._geom_flushing = True
            threading.Thread(target=self._flush_pet_geom, name="ppn-pet-geom", daemon=True).start()

        def _on_pet_loaded() -> None:
            self._wire_drag_drop(self._pet_win)
            self._force_pet_client_size()
            self._start_pet_interaction()

        self._panel_win.events.closing += _on_panel_closing
        self._panel_win.events.moved += _save_panel_geom
        self._panel_win.events.resized += _save_panel_geom
        if self._legacy_mode:
            self._panel_win.events.loaded += self._inject_legacy_panel_hooks
        self._pet_win.events.moved += _save_pet_geom
        self._pet_win.events.loaded += _on_pet_loaded
        self._pet_win.events.closed += self.shutdown

        def _after_start() -> None:
            # UI 线程只做必须同线程的窗口 B 图标绑定；托盘/热键/诺言轮询/:7205 状态服务
            # 一律甩到后台线程，严禁在窗口 A 的消息循环里同步等数据库、端口绑定或网络。
            self._apply_panel_window_icon()
            threading.Thread(target=self._after_start_async, name="ppn-after-start", daemon=True).start()

        try:
            webview.start(_after_start, **self.webview_start_kwargs())
        finally:
            self.shutdown()
        return 0


def launch_gui(data_dir: Path | str | None = None) -> int:
    """GUI 主入口（带单实例互斥体 Global\\PolitePuppyNext.GUI，跨权限 ERROR_ACCESS_DENIED 同样拦截）。"""
    set_app_user_model_id(APP_USER_MODEL_ID)
    mutex = SingleInstanceMutex()
    if not mutex.acquire():
        reason = "检测到高权限实例正在运行（ERROR_ACCESS_DENIED）" if mutex.access_denied else "礼貌小狗 GUI 已在运行中"
        print(f"[gui] {reason}，本次启动已退出（单实例互斥体拦截）")
        try:
            from app.assistant import notify

            notify.notify("礼貌小狗已在运行", "请从桌面右下角或系统托盘唤起现有窗口。")
        except Exception:  # noqa: BLE001
            pass
        return 0
    try:
        return GuiRuntime(data_dir=data_dir).run()
    finally:
        mutex.release()
