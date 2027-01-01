"""GUI Bridge API：无头可测的后端桥接层，供 pywebview 双窗 JS 调用。

职责：
- 皮肤热替换 / 单形态混搭 / 拖入导入，并原子持久化到 config.json 的 skin 段；
- 以 data: URI 或本地回环 URL 安全提供皮肤图帧（杜绝中文路径裸 file:// 问题）；
- 今日与日报（读取最新日报、置 read_in_pet=1、check_health 自监控、触发干跑预览）；
- 验收台 A（直调 verifier.verify_package 与查询历史）；
- 版本谱系 B（查询 archive_ledger 批次）；
- 承诺账本 C（查询/更新 commitments 状态）；
- 窗口显隐/重置/退出等动作通过回调注入，无头测试下安全 no-op。
"""
from __future__ import annotations

import base64
import copy
import importlib
import importlib.util
import json
import logging
import re
import sys
import time
import types
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from app.archaeology import store as arch_store
from app.assistant import health, nightly, notify as sys_notify, verifier
from app.audio.mci_player import MciSongPlayer
from app.commitments import store as commit_store
from app.core import config, db, paths, resources
from app.core.db import write_tx
from app.pet_shell import geometry as geo
from app.pet_shell.chat_engine import ChatEngine
from app.pet_shell.promise_write import (
    DEFAULT_CORE_URL as PROMISE_WRITE_DEFAULT_URL,
    PromiseWriteController,
    PromiseWriteHostError,
    sanitize_write_text,
    validate_loopback_core_url,
)
from app.pet_shell.shell import GuiProbe, PetShell
from app.pet_shell.skin_validator import validate_skin_pack
from app.pet_shell.voice_player import VoicePlayer
from app.platform_hub.connectors import (
    DEFAULT_CAMPUS_BRIDGE_URL,
    DEFAULT_OLLAMA_URL,
    DEFAULT_PROMISE_CORE_URL,
    probe_all_platforms,
    sanitize_links,
    validate_hub_link,
)
from app.platform_hub.status_server import (
    DEFAULT_STATUS_API_PORT,
    PuppyStatusServer,
    sanitize_public_status,
)
from app.promise_bridge.audit_log import PromiseWriteAuditLog
from app.promise_bridge.client import PromiseClient
from app.promise_bridge.contract import UnsafeExternalUrlError, validate_external_url
from app.promise_bridge.notify import PromiseNotifier
from app.promise_bridge.poller import PromisePoller
from app.promise_bridge.reconciler import PromiseWriteReconciler

PET_SIZE_PRESETS: dict[str, int] = {"small": 180, "medium": 220, "large": 280}
DEFAULT_PET_SIZE_PRESET = "medium"

_FORMAL_REPORT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
_PREVIEW_REPORT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_preview\.md$")
_FAILED_REPORT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_FAILED\.md$")

_MIME_BY_SUFFIX = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".gif": "image/gif",
}

FORM_LABELS = {
    "academy": "时迁（学园）",
    "miko": "玖曦（巫女）",
    "slugger": "妙然（元气）",
}


class PetBridge:
    """暴露给 pywebview `js_api` 的桥接对象，所有方法返回纯 JSON 可序列化数据。"""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        *,
        shell: PetShell | None = None,
        asset_base_url: str | None = None,
        on_open_panel: Callable[[str | None], None] | None = None,
        on_hide_panel: Callable[[], None] | None = None,
        on_toggle_pet: Callable[[], None] | None = None,
        on_reset_windows: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
        on_skin_changed: Callable[[dict[str, Any]], None] | None = None,
        on_pick_zip: Callable[[], str | None] | None = None,
        on_pet_resize: Callable[[int], None] | None = None,
        on_pet_on_top: Callable[[bool], None] | None = None,
        on_pet_bubble: Callable[[str], None] | None = None,
        on_open_url: Callable[[str], bool] | None = None,
        on_pet_ui_state: Callable[[bool | None, bool | None, bool | None], dict[str, Any]] | None = None,
        chat_engine: ChatEngine | None = None,
        voice_player: VoicePlayer | None = None,
        audio_player: MciSongPlayer | None = None,
        promise_poller: PromisePoller | None = None,
        data_dir_resolution: paths.DataDirResolution | None = None,
        init_elapsed_ms: int = 0,
        asset_server_fallback: bool = False,
    ) -> None:
        t0 = time.perf_counter()
        if data_dir_resolution is not None:
            self._data_dir_resolution = data_dir_resolution
        else:
            self._data_dir_resolution = paths.resolve_data_dir_with_source(
                cli_data_dir=data_dir
            )
        self.data_dir = paths.ensure_data_dir(self._data_dir_resolution.path)
        self.cfg_path = paths.config_path(self.data_dir)
        self.db_file = paths.db_path(self.data_dir)
        self._cfg_cache_sig: tuple[int, int] | None = None
        self._cfg_cache_val: dict[str, Any] | None = None
        self.cfg = self._load_cfg()
        self.asset_base_url = asset_base_url.rstrip("/") if asset_base_url else None
        self._logger = logging.getLogger("ppn.bridge")
        self._data_uri_cache: dict[tuple[str, int, int], str] = {}
        self._diag_onerror_count: int = 0
        self._diag_last_error: str = ""
        self._diag_server_fallback: bool = bool(asset_server_fallback)

        skin_cfg = self.cfg.get("skin", {})
        if shell is not None:
            self.shell = shell
        else:
            self.shell = PetShell(
                self.data_dir / "skins",
                requested_hotkey=self.cfg.get("hotkeys", {}).get("command_bar"),
                active_pack=skin_cfg.get("active_pack"),
                overrides=skin_cfg.get("overrides"),
                gui=GuiProbe(webview=False, tray=False),
                bundled_skins_root=resources.bundled_skins_dir(),
            )
        saved_form = str(skin_cfg.get("active_form") or "").strip()
        if saved_form:
            self.shell.skin.set_form(saved_form)

        self.activity: str = "idle"
        self._on_open_panel = on_open_panel
        self._on_hide_panel = on_hide_panel
        self._on_toggle_pet = on_toggle_pet
        self._on_reset_windows = on_reset_windows
        self._on_quit = on_quit
        self._on_skin_changed = on_skin_changed
        self._on_pick_zip = on_pick_zip
        self._on_pet_resize = on_pet_resize
        self._on_pet_on_top = on_pet_on_top
        self._on_pet_bubble = on_pet_bubble
        self._on_open_url = on_open_url
        self._on_pet_ui_state = on_pet_ui_state

        # 确保数据库已初始化
        conn = db.init_db(self.db_file)
        conn.close()

        self.chat = chat_engine or ChatEngine(self.data_dir)
        voice_cfg = self.cfg.get("voice", {}) if isinstance(self.cfg.get("voice"), dict) else {}
        voice_muted = bool(voice_cfg.get("muted", False))
        voice_nfe = int(voice_cfg.get("nfe_step", 12) or 12)
        voice_speed = float(voice_cfg.get("speed", 1.15) or 1.15)
        self.voice = voice_player or VoicePlayer(
            self.data_dir,
            muted=voice_muted,
            nfe_step=voice_nfe,
            speed=voice_speed,
        )
        self.audio = audio_player or MciSongPlayer(self.data_dir)
        # AG-4a：promise.enabled 默认 False，构造时不启线程不发网络请求
        self._promise_poller: PromisePoller | None = promise_poller
        # AG-4b + AG-4c：受控写操作 + 外置 JSONL 审计闭环 + 超时自动对账
        self._promise_audit = PromiseWriteAuditLog(self.data_dir)
        self._promise_reconciler = PromiseWriteReconciler(audit_log=self._promise_audit)
        self._promise_write = PromiseWriteController(
            audit_log=self._promise_audit,
            reconciler=self._promise_reconciler,
        )
        # AG-5：platform_hub.expose_status_api 默认 False，构造时不绑端口不启线程
        self._status_server: PuppyStatusServer | None = None
        self._last_hub_probe: dict[str, Any] | None = None
        # P4-B：上次已用气泡提示过的「可批准 shadow 规则数」，只在数量增加时提示一次，不刷屏
        self._tw_last_ready_notified: int | None = None
        self._diag_init_ms: int = (
            int(init_elapsed_ms)
            if init_elapsed_ms > 0
            else max(1, int((time.perf_counter() - t0) * 1000))
        )

    # ---------- 内部辅助 ----------
    def _load_cfg(self) -> dict[str, Any]:
        if self.cfg_path.is_file():
            try:
                st = self.cfg_path.stat()
                sig = (int(st.st_mtime_ns), int(st.st_size))
                if self._cfg_cache_val is not None and self._cfg_cache_sig == sig:
                    return copy.deepcopy(self._cfg_cache_val)
            except OSError:
                sig = None
            cfg = config.load_config(self.cfg_path)
            self._cfg_cache_sig = sig
            self._cfg_cache_val = copy.deepcopy(cfg)
            return cfg
        cfg = config.load_config(self.cfg_path)
        config.save_config(self.cfg_path, cfg)
        try:
            st = self.cfg_path.stat()
            self._cfg_cache_sig = (int(st.st_mtime_ns), int(st.st_size))
            self._cfg_cache_val = copy.deepcopy(cfg)
        except OSError:
            self._cfg_cache_sig = None
            self._cfg_cache_val = None
        return cfg

    def _persist_skin_cfg(self) -> None:
        self.cfg = self._load_cfg()
        skin_sec = self.cfg.setdefault("skin", {})
        exported = self.shell.skin.export_config()
        if exported.get("active_pack"):
            skin_sec["active_pack"] = exported["active_pack"]
        skin_sec["overrides"] = exported.get("overrides", {})
        config.save_config(self.cfg_path, self.cfg)

    def _frame_url_or_data_uri(self, path: Path | None) -> str:
        if path is None or not path.is_file():
            return ""
        # 优先走本地回环静态路由（外置 skins/ 与内置 bundled_skins/）；无静态路由时降级为缓存 data: URI
        if self.asset_base_url:
            resolved = path.resolve()
            try:
                rel = resolved.relative_to((self.data_dir / "skins").resolve())
                encoded = "/".join(quote(part) for part in rel.parts)
                return f"{self.asset_base_url}/skins/{encoded}"
            except ValueError:
                pass
            bundled_root = getattr(self.shell, "bundled_skins_root", None)
            if bundled_root is not None:
                try:
                    rel = resolved.relative_to(Path(bundled_root).resolve())
                    encoded = "/".join(quote(part) for part in rel.parts)
                    return f"{self.asset_base_url}/bundled_skins/{encoded}"
                except ValueError:
                    pass
        return self.encode_data_uri_cached(path)

    @staticmethod
    def encode_data_uri(path: Path) -> str:
        mime = _MIME_BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream")
        raw = path.read_bytes()
        b64 = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{b64}"

    def encode_data_uri_cached(self, path: Path) -> str:
        """base64 回退读取一次即缓存（按路径+mtime+size 校验防过期）。"""
        resolved = path.resolve()
        try:
            st = resolved.stat()
            cache_key = (str(resolved), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return ""
        cached = self._data_uri_cache.get(cache_key)
        if cached is not None:
            return cached
        uri = self.encode_data_uri(resolved)
        self._data_uri_cache[cache_key] = uri
        return uri

    def _notify_skin_changed(self) -> None:
        if self._on_skin_changed:
            try:
                self._on_skin_changed(self.get_state())
            except Exception:  # noqa: BLE001
                pass

    # ---------- 外观与状态 ----------
    def get_state(self) -> dict[str, Any]:
        """返回当前皮肤、形态、帧资源地址（本地回环 URL 或 data: URI）、热键与健康状态。"""
        frame_path = self.shell.current_frame(self.activity)
        form = self.shell.skin.active_form or "academy"
        pack_id = self.shell.skin.form_pack(form)
        spec = None
        if pack_id and pack_id in self.shell.skin.packs:
            spec = self.shell.skin.packs[pack_id].forms.get(form)
        preset = str(self.cfg.get("pet_window", {}).get("size_preset") or DEFAULT_PET_SIZE_PRESET)
        if preset not in PET_SIZE_PRESETS:
            preset = DEFAULT_PET_SIZE_PRESET
        frame_src = self._frame_url_or_data_uri(frame_path)
        skin_source = self.shell.skin.frame_source(frame_path)
        return {
            "active_pack": self.shell.skin.active_pack,
            "active_form": form,
            "activity": self.activity,
            "effective_pack": pack_id,
            "skin_source": skin_source,
            "overrides": dict(self.shell.skin.overrides),
            "frame_src": frame_src,
            "frame_name": frame_path.name if frame_path else "",
            "canvas": list(spec.canvas) if spec and spec.canvas else None,
            "scale": spec.scale if spec else 1.0,
            "anchor_y": spec.anchor_y if spec else 1.0,
            "hotkey": self.shell.hotkey.hotkey,
            "hotkey_degraded": self.shell.hotkey.degraded,
            "pet_size_preset": preset,
            "pet_size_px": PET_SIZE_PRESETS[preset],
            "pet_size_presets": dict(PET_SIZE_PRESETS),
            "pet_on_top": bool(self.cfg.get("pet_window", {}).get("on_top", True)),
            "voice": self.voice.info(),
            "role_name": self.chat.role_profile(form).get("name", form),
            "warnings": list(self.shell.skin.warnings[-5:]),
            "health": self.get_health(),
            "data_dir_source": self._data_dir_resolution.label,
        }

    def get_frame_data_uri(self, form: str | None = None, kind: str | None = None) -> str:
        """显式返回缓存的 data: URI（不依赖裸 file://，中文路径 100% 兼容）。"""
        path = self.shell.skin.resolve(form=form, kind=kind or self.activity)
        if path is None or not path.is_file():
            return ""
        return self.encode_data_uri_cached(path)

    def report_pet_diagnostic(
        self, event: str, detail: str = "", init_ms: int | None = None
    ) -> dict[str, Any]:
        """接收前端 pet.html 上报的加载诊断（onerror 次数 / 首帧渲染耗时）。"""
        ev = str(event or "").strip().lower()
        clean_detail = str(detail or "").strip()[:160]
        if ev == "onerror":
            self._diag_onerror_count += 1
            if clean_detail:
                self._diag_last_error = clean_detail
            self._logger.warning(
                "[diag] pet img onerror count=%d detail=%s",
                self._diag_onerror_count,
                clean_detail,
            )
        elif ev == "loaded":
            if init_ms is not None:
                try:
                    self._diag_init_ms = max(0, int(init_ms))
                except (TypeError, ValueError):
                    pass
            self._logger.info(
                "[diag] pet img loaded init_ms=%d onerror_count=%d detail=%s",
                self._diag_init_ms,
                self._diag_onerror_count,
                clean_detail,
            )
        return self.get_diagnostics()

    def get_diagnostics(self) -> dict[str, Any]:
        """返回供日志与 Next 抽屉展示的启动与皮肤诊断摘要（AG-6a）。"""
        frame_path = self.shell.current_frame(self.activity)
        frame_src = self._frame_url_or_data_uri(frame_path)
        if frame_src.startswith("data:"):
            display_url = f"{frame_src.split(',', 1)[0]},<cached_base64 len={len(frame_src)}>"
        else:
            display_url = frame_src
        return {
            "data_dir_level": self._data_dir_resolution.level,
            "data_dir_source": self._data_dir_resolution.label,
            "data_dir_path": str(self.data_dir),
            "skin_source": self.shell.skin.frame_source(frame_path),
            "active_pack": self.shell.skin.active_pack or "",
            "active_form": self.shell.skin.active_form or "",
            "first_frame_url": display_url,
            "frame_ok": bool(frame_path is not None and frame_path.is_file()),
            "onerror_count": self._diag_onerror_count,
            "last_error": self._diag_last_error,
            "init_elapsed_ms": self._diag_init_ms,
            "asset_server_ok": bool(self.asset_base_url) and not self._diag_server_fallback,
            "warnings": list(self.shell.skin.warnings[-8:]),
        }

    def list_skins(self) -> dict[str, Any]:
        """列出全部已装载皮肤包及其形态，供外观页展示与切换。"""
        packs_out = []
        for pid, info in sorted(self.shell.skin.packs.items()):
            packs_out.append({
                "pack_id": pid,
                "display_name": info.display_name,
                "forms": sorted(info.forms.keys()),
                "render_mode": info.render_mode,
            })
        return {
            "packs": packs_out,
            "active_pack": self.shell.skin.active_pack,
            "active_form": self.shell.skin.active_form,
            "overrides": dict(self.shell.skin.overrides),
            "form_labels": dict(FORM_LABELS),
        }

    def switch_skin(self, pack_id: str) -> dict[str, Any]:
        ok = self.shell.switch_skin(str(pack_id))
        if ok:
            self._persist_skin_cfg()
            self._notify_skin_changed()
        return {"ok": ok, "state": self.get_state()}

    def set_form(self, form: str) -> dict[str, Any]:
        ok = self.shell.skin.set_form(str(form))
        if ok:
            self.cfg = self._load_cfg()
            self.cfg.setdefault("skin", {})["active_form"] = str(self.shell.skin.active_form or form)
            config.save_config(self.cfg_path, self.cfg)
            self._notify_skin_changed()
        return {"ok": ok, "state": self.get_state()}

    def set_activity(self, kind: str) -> dict[str, Any]:
        if kind not in ("idle", "working"):
            return {"ok": False, "error": f"非法动作状态：{kind}"}
        self.activity = kind
        self._notify_skin_changed()
        return {"ok": True, "state": self.get_state()}

    def mix_form(self, form: str, pack_id: str) -> dict[str, Any]:
        ok = self.shell.mix_form(str(form), str(pack_id))
        if ok:
            self._persist_skin_cfg()
            self._notify_skin_changed()
        return {"ok": ok, "state": self.get_state()}

    def clear_mix(self, form: str) -> dict[str, Any]:
        self.shell.skin.clear_mix(str(form))
        self._persist_skin_cfg()
        self._notify_skin_changed()
        return {"ok": True, "state": self.get_state()}

    def import_skin_dir(self, dir_path: str, replace: bool = False) -> dict[str, Any]:
        src = Path(dir_path)
        val = validate_skin_pack(src)
        if not val.ok:
            return {"ok": False, "errors": val.errors, "warnings": val.warnings}
        pack_id = self.shell.skin.import_pack(src, replace=replace)
        if not pack_id:
            return {"ok": False, "errors": self.shell.skin.warnings[-2:]}
        return {"ok": True, "pack_id": pack_id, "skins": self.list_skins()}

    # ---------- 今日与日报 ----------
    def get_health(self) -> dict[str, Any]:
        conn = db.init_db(self.db_file)
        try:
            return health.check_health(conn, self.cfg)
        finally:
            conn.close()

    def list_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        reports_dir = self.data_dir / "reports"
        if not reports_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(reports_dir.glob("*.md"), reverse=True):
            kind = "other"
            date_str = p.stem
            if m := _FORMAL_REPORT_RE.match(p.name):
                kind, date_str = "formal", m.group(1)
            elif m := _PREVIEW_REPORT_RE.match(p.name):
                kind, date_str = "preview", m.group(1)
            elif m := _FAILED_REPORT_RE.match(p.name):
                kind, date_str = "failed", m.group(1)
            items.append({
                "name": p.name,
                "date": date_str,
                "kind": kind,
                "size": p.stat().st_size,
            })
            if len(items) >= limit:
                break
        return items

    def get_latest_report(self, mark_read: bool = True) -> dict[str, Any]:
        """读取最新正式日报（无正式日报时回退最新预览）；正式日报置 read_in_pet=1。"""
        items = self.list_reports(limit=50)
        chosen = next((i for i in items if i["kind"] == "formal"), None) or (items[0] if items else None)
        if not chosen:
            return {
                "found": False,
                "name": "",
                "date": "",
                "kind": "none",
                "content": "暂无日报记录，可点击「生成干跑预览」立即体验。",
                "read_marked": False,
                "health": self.get_health(),
            }
        md_file = self.data_dir / "reports" / chosen["name"]
        content = md_file.read_text(encoding="utf-8", errors="replace")
        read_marked = False
        if mark_read and chosen["kind"] == "formal":
            conn = db.init_db(self.db_file)
            try:
                with write_tx(conn):
                    cur = conn.execute(
                        "UPDATE daily_reports SET read_in_pet=1, updated_at=? WHERE report_date=?",
                        (datetime.now().isoformat(timespec="seconds"), chosen["date"]),
                    )
                    read_marked = cur.rowcount > 0
            finally:
                conn.close()
        return {
            "found": True,
            "name": chosen["name"],
            "date": chosen["date"],
            "kind": chosen["kind"],
            "content": content,
            "read_marked": read_marked,
            "health": self.get_health(),
        }

    def run_dry_preview(self) -> dict[str, Any]:
        """触发一次只读干跑预览（不发信、不写正式状态、不静音死人开关）。"""
        self.cfg = self._load_cfg()
        res = nightly.run_nightly(self.cfg, self.data_dir, dry_run=True)
        return {
            "ok": not res.get("failed"),
            "report_date": res.get("report_date", ""),
            "subject": res.get("subject", ""),
            "markdown": res.get("markdown", ""),
            "preview_path": res.get("preview_path", ""),
            "health": self.get_health(),
        }

    # ---------- 验收台（A） ----------
    def verify_file(self, file_path: str, profile: str = "promise_style") -> dict[str, Any]:
        """对指定 .zip 交付包执行方向 A 只读流式验包（供拖放与验收台调用）。"""
        target = Path(str(file_path).strip().strip('"'))
        if not target.is_file():
            return {"ok": False, "error": f"文件不存在：{target.name}"}
        if target.suffix.lower() != ".zip":
            return {"ok": False, "error": f"仅支持 .zip 交付包（当前：{target.suffix or '无后缀'}）"}
        self.cfg = self._load_cfg()
        res = verifier.verify_package(
            target, self.cfg, profile_name=profile, data_dir=self.data_dir
        )
        return {"ok": True, "result": res}

    def pick_and_verify_zip(self) -> dict[str, Any]:
        """弹出系统文件选择框选 .zip 并验包（需要 GUI 回调支持）。"""
        if not self._on_pick_zip:
            return {"ok": False, "cancelled": True, "error": "当前为无头模式，请直接传入文件路径"}
        chosen = self._on_pick_zip()
        if not chosen:
            return {"ok": False, "cancelled": True}
        return self.verify_file(chosen)

    def list_verifications(self, limit: int = 20) -> list[dict[str, Any]]:
        conn = db.init_db(self.db_file)
        try:
            rows = conn.execute(
                "SELECT id, package_path_tail, profile_id, verdict, level_reached,"
                " differences_json, verified_at"
                " FROM package_verifications ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                try:
                    diffs = json.loads(item.pop("differences_json") or "[]")
                except json.JSONDecodeError:
                    diffs = []
                item["diff_count"] = len(diffs)
                item["verdict_label"] = verifier.VERDICT_LABELS.get(item["verdict"], item["verdict"])
                out.append(item)
            return out
        finally:
            conn.close()

    # ---------- 版本谱系（B） ----------
    def list_archaeology(self, limit: int = 15) -> dict[str, Any]:
        conn = db.init_db(self.db_file)
        try:
            batch_ids = arch_store.recent_batches(conn, limit=int(limit))
            batches = [
                {"batch_id": bid, "entries": arch_store.fetch_batch(conn, bid)}
                for bid in batch_ids
            ]
            return {
                "batches": batches,
                "archive_root": self.cfg.get("archaeology", {}).get("archive_root", ""),
                "min_age_days": self.cfg.get("archaeology", {}).get("min_age_days", 30),
                "cross_drive": self.cfg.get("archaeology", {}).get("cross_drive", "block"),
            }
        finally:
            conn.close()

    # ---------- 承诺账本（C） ----------
    def list_commitments(self, limit: int = 30) -> dict[str, Any]:
        conn = db.init_db(self.db_file)
        try:
            now_iso = datetime.now().isoformat(timespec="seconds")
            return {
                "open": commit_store.list_open(conn, now_iso=now_iso, limit=int(limit)),
                "counts": commit_store.count_by_status(conn),
            }
        finally:
            conn.close()

    def set_commitment_status(self, cid: int, status: str) -> dict[str, Any]:
        conn = db.init_db(self.db_file)
        try:
            updated = commit_store.set_status(conn, int(cid), str(status))
            return {"ok": updated > 0, "updated": updated}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            conn.close()

    # ---------- 窗口几何记忆与控制 ----------
    def save_window_rect(
        self,
        role: str,
        x: int,
        y: int,
        w: int,
        h: int,
        *,
        monitor_id: str | None = None,
    ) -> dict[str, Any]:
        """记忆宠窗/伴随窗安全逻辑坐标与显示器标识到 config.json（经 geometry.keep_visible 兜底）。"""
        if role not in ("pet", "panel"):
            return {"ok": False, "error": f"非法窗口角色：{role}"}
        rect = geo.keep_visible(geo.Rect(int(x), int(y), max(160, int(w)), max(160, int(h))), self.shell.monitors)
        self.cfg = self._load_cfg()
        win_sec = self.cfg.setdefault("window_state", {})
        entry: dict[str, Any] = {
            "x": rect.x,
            "y": rect.y,
            "w": rect.w,
            "h": rect.h,
            "coord_space": "logical",
        }
        if monitor_id:
            entry["monitor_id"] = str(monitor_id)
        win_sec[role] = entry
        config.save_config(self.cfg_path, self.cfg)
        return {"ok": True, "rect": rect.as_tuple(), "monitor_id": entry.get("monitor_id", "")}

    def pet_ui_state(
        self,
        menu_open: bool | None = None,
        bubble_visible: bool | None = None,
        dragging: bool | None = None,
    ) -> dict[str, Any]:
        """接收前端 pet.html 上报的菜单/气泡/拖拽交互态，联动点击穿透安全兜底。"""
        if self._on_pet_ui_state is not None:
            try:
                st = self._on_pet_ui_state(menu_open, bubble_visible, dragging)
                return {"ok": True, "state": st}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": type(exc).__name__}
        return {"ok": True, "state": {"mode": "full"}}

    def open_panel(self, tab: str | None = None) -> dict[str, Any]:
        if self._on_open_panel:
            self._on_open_panel(tab)
        return {"ok": True, "tab": tab or "chat"}

    def hide_panel(self) -> dict[str, Any]:
        if self._on_hide_panel:
            self._on_hide_panel()
        return {"ok": True}

    def toggle_pet(self) -> dict[str, Any]:
        if self._on_toggle_pet:
            self._on_toggle_pet()
        return {"ok": True}

    def reset_windows(self) -> dict[str, Any]:
        if self._on_reset_windows:
            self._on_reset_windows()
        return {"ok": True}

    def quit_app(self) -> dict[str, Any]:
        if self._on_quit:
            self._on_quit()
        return {"ok": True}

    # ---------- 桌宠尺寸档位与语音静音 ----------
    def set_pet_size(self, preset: str) -> dict[str, Any]:
        """切换窗口 A 尺寸档位（small 180 / medium 220 / large 280），即时生效并持久化。"""
        key = str(preset or "").strip().lower()
        if key not in PET_SIZE_PRESETS:
            return {"ok": False, "error": f"非法尺寸档位：{preset}（可选 small / medium / large）"}
        size_px = PET_SIZE_PRESETS[key]
        self.cfg = self._load_cfg()
        self.cfg.setdefault("pet_window", {})["size_preset"] = key
        # 同步更新已保存的 pet 窗口宽高，避免重启读到旧的大尺寸
        win_sec = self.cfg.setdefault("window_state", {})
        if isinstance(win_sec.get("pet"), dict):
            win_sec["pet"]["w"] = size_px
            win_sec["pet"]["h"] = size_px
        config.save_config(self.cfg_path, self.cfg)
        if self._on_pet_resize:
            try:
                self._on_pet_resize(size_px)
            except Exception:  # noqa: BLE001
                pass
        self._notify_skin_changed()
        return {"ok": True, "preset": key, "size_px": size_px, "state": self.get_state()}

    def set_pet_on_top(self, on_top: bool) -> dict[str, Any]:
        """切换窗口 A 置顶状态并原子持久化到外置 user_data/config.json。"""
        flag = bool(on_top)
        self.cfg = self._load_cfg()
        self.cfg.setdefault("pet_window", {})["on_top"] = flag
        config.save_config(self.cfg_path, self.cfg)
        if self._on_pet_on_top:
            try:
                self._on_pet_on_top(flag)
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "on_top": flag, "state": self.get_state()}

    def set_voice_muted(self, muted: bool) -> dict[str, Any]:
        flag = bool(muted)
        self.voice.set_muted(flag)
        self.cfg = self._load_cfg()
        self.cfg.setdefault("voice", {})["muted"] = flag
        config.save_config(self.cfg_path, self.cfg)
        return {"ok": True, "muted": flag, "voice": self.voice.info()}

    def set_voice_nfe_step(self, nfe_step: int) -> dict[str, Any]:
        """设置本地 F5 推理步数档位（极速 12 / 标准 16），即时生效并持久化至 config.json。"""
        val = self.voice.set_nfe_step(int(nfe_step))
        self.cfg = self._load_cfg()
        self.cfg.setdefault("voice", {})["nfe_step"] = val
        config.save_config(self.cfg_path, self.cfg)
        return {"ok": True, "nfe_step": val, "voice": self.voice.info()}

    def stop_voice(self) -> dict[str, Any]:
        """即时打断当前小狗语音播报并清空待合成/待播放队列（Barge-in）。"""
        return self.voice.stop_speaking()

    def pet_bark(self, bucket: str = "click") -> dict[str, Any]:
        """0ms 播放外置 user_data/voices/profiles/小狗/ 的真小狗原声短句（遵循静音开关）。"""
        return self.voice.play_pet_click(bucket=str(bucket or "click"))

    def voice_metrics(self) -> dict[str, Any]:
        """返回非敏感语音预热耗时与高频短句缓存命中指标（AG-7）。"""
        return {"ok": True, "metrics": self.voice.metrics()}

    # ---------- M6 外置曲库播放（user_data/songs/，零重依赖） ----------
    def list_songs(self) -> dict[str, Any]:
        return self.audio.status()

    def audio_status(self) -> dict[str, Any]:
        return self.audio.status()

    def play_song(self, track_id: str) -> dict[str, Any]:
        res = self.audio.play(str(track_id))
        if res.get("ok") and self._on_pet_bubble:
            try:
                self._on_pet_bubble(f"♪ 正在唱：{res.get('title') or track_id}")
            except Exception:  # noqa: BLE001
                pass
        return res

    def pause_song(self) -> dict[str, Any]:
        return self.audio.pause()

    def resume_song(self) -> dict[str, Any]:
        return self.audio.resume()

    def stop_song(self) -> dict[str, Any]:
        res = self.audio.stop()
        if self._on_pet_bubble:
            try:
                self._on_pet_bubble("已停止播放")
            except Exception:  # noqa: BLE001
                pass
        return res

    # ---------- AG-4a 诺言只读协同桥（enabled 默认 False，零线程零网络） ----------
    def _build_promise_poller(self) -> PromisePoller:
        p_cfg = self.cfg.get("promise", {})
        client = PromiseClient(
            base_url=str(p_cfg.get("base_url") or "http://127.0.0.1:7100"),
            connect_timeout_s=float(p_cfg.get("connect_timeout_s", 1.5)),
            read_timeout_s=float(p_cfg.get("read_timeout_s", 3.0)),
        )
        notifier = PromiseNotifier(
            merge_window_s=float(p_cfg.get("notify_merge_s", 10)),
            cooldown_s=float(p_cfg.get("notify_cooldown_s", 300)),
            daily_cap=int(p_cfg.get("notify_daily_cap", 20)),
            respect_fullscreen=bool(p_cfg.get("respect_fullscreen", True)),
            on_bubble=self._on_pet_bubble,
            on_toast=sys_notify.notify,
        )
        return PromisePoller(
            client,
            notifier=notifier,
            active_interval_s=float(p_cfg.get("poll_active_s", 8)),
            idle_interval_s=float(p_cfg.get("poll_idle_s", 30)),
        )

    def start_promise_poller(self) -> bool:
        """仅当 config.json -> promise.enabled 为 True 时启动只读轮询线程。"""
        self.cfg = self._load_cfg()
        if not bool(self.cfg.get("promise", {}).get("enabled", False)):
            return False
        if self._promise_poller is None:
            self._promise_poller = self._build_promise_poller()
        return self._promise_poller.start()

    def stop_promise_poller(self, timeout: float = 1.0) -> bool:
        poller = self._promise_poller
        if poller is None:
            return True
        return poller.stop(timeout=timeout)

    def promise_status(self) -> dict[str, Any]:
        self.cfg = self._load_cfg()
        p_cfg = self.cfg.get("promise", {})
        enabled = bool(p_cfg.get("enabled", False))
        web_url = str(p_cfg.get("web_url") or "https://37nbt48zmo8efo7jnqv.traesite.cn/")
        base_url = str(p_cfg.get("base_url") or "http://127.0.0.1:7100")
        if not enabled or self._promise_poller is None:
            return {
                "enabled": enabled,
                "running": False,
                "state": "disabled" if not enabled else "offline",
                "base_url": base_url,
                "web_url": web_url,
                "snapshot": None,
            }
        st = self._promise_poller.status_dict()
        st["enabled"] = enabled
        st["web_url"] = web_url
        return st

    def promise_snapshot(self) -> dict[str, Any] | None:
        return self.promise_status().get("snapshot")

    def promise_refresh(self) -> dict[str, Any]:
        self.cfg = self._load_cfg()
        if not bool(self.cfg.get("promise", {}).get("enabled", False)):
            return {"ok": False, "reason": "disabled", "status": self.promise_status()}
        if self._promise_poller is None:
            self._promise_poller = self._build_promise_poller()
        self._promise_poller.trigger_refresh()
        return {"ok": True, "status": self.promise_status()}

    def promise_set_enabled(self, enabled: bool) -> dict[str, Any]:
        flag = bool(enabled)
        self.cfg = self._load_cfg()
        self.cfg.setdefault("promise", {})["enabled"] = flag
        config.save_config(self.cfg_path, self.cfg)
        if flag:
            self.start_promise_poller()
        else:
            self.stop_promise_poller(timeout=1.0)
        return {"ok": True, "enabled": flag, "status": self.promise_status()}

    def promise_open_workbench(self, url: str | None = None) -> dict[str, Any]:
        self.cfg = self._load_cfg()
        target = str(url) if url else str(self.cfg.get("promise", {}).get("web_url") or "")
        try:
            safe_url = validate_external_url(target)
        except UnsafeExternalUrlError as exc:
            return {"ok": False, "error": str(exc)}
        opener = self._on_open_url or webbrowser.open
        opener(safe_url)
        return {"ok": True, "url": safe_url}

    # ---------- AG-4b 诺言受控写操作与人工二次确认（默认锁定） ----------
    def get_promise_write_state(self) -> dict[str, Any]:
        """返回受控写操作解锁状态、回环连接状态与脱敏待确认项摘要。"""
        self.cfg = self._load_cfg()
        p_cfg = self.cfg.get("promise", {})
        write_enabled = bool(p_cfg.get("promise_write_enabled", False))
        base_url = str(p_cfg.get("base_url") or PROMISE_WRITE_DEFAULT_URL)
        loopback_ok = True
        loopback_error = ""
        normalized_url = base_url
        try:
            _h, _p, normalized_url = validate_loopback_core_url(base_url)
        except PromiseWriteHostError as exc:
            loopback_ok = False
            loopback_error = sanitize_write_text(str(exc))

        read_status = self.promise_status()
        snap = read_status.get("snapshot") if isinstance(read_status, dict) else None
        raw_cards = (snap.get("pending_cards") or []) if isinstance(snap, dict) else []
        pending_summary: list[dict[str, Any]] = []
        for card in raw_cards[:20]:
            if not isinstance(card, dict):
                continue
            pending_summary.append(
                {
                    "confirm_id": sanitize_write_text(card.get("confirm_id") or "", max_chars=64),
                    "title": sanitize_write_text(card.get("action") or "待确认操作", max_chars=120),
                    "target": sanitize_write_text(card.get("target_display") or "", max_chars=160),
                    "risk_label": sanitize_write_text(card.get("risk_label") or "R2", max_chars=24),
                    "expires_at": sanitize_write_text(card.get("expires_at") or "", max_chars=48),
                    "status": sanitize_write_text(card.get("status") or "pending", max_chars=24),
                }
            )

        return {
            "ok": True,
            "promise_write_enabled": write_enabled,
            "mode_label": "已解锁受控写操作" if write_enabled else "当前为只读安全模式",
            "loopback_ok": loopback_ok,
            "loopback_error": loopback_error,
            "base_url": normalized_url,
            "online": bool(snap and snap.get("online")),
            "state": str(read_status.get("state") or "disabled"),
            "pending_count": len(pending_summary),
            "pending_confirms": pending_summary,
        }

    def set_promise_write_enabled(self, enabled: bool) -> dict[str, Any]:
        """显式切换受控写操作总开关并原子持久化至外置 user_data/config.json。"""
        flag = bool(enabled)
        self.cfg = self._load_cfg()
        self.cfg.setdefault("promise", {})["promise_write_enabled"] = flag
        config.save_config(self.cfg_path, self.cfg)
        st = self.get_promise_write_state()
        return {
            "ok": True,
            "promise_write_enabled": flag,
            "message": "已解锁受控写操作（仍须人工二次确认）" if flag else "已锁定为只读安全模式",
            "state": st,
        }

    def submit_promise_confirmation(
        self,
        confirm_id: str,
        decision: str,
        reason: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """受控白名单写操作：带开关校验、参数校验、脱敏与 5 秒防重复提交保护，转发至本机 Promise Core。"""
        self.cfg = self._load_cfg()
        p_cfg = self.cfg.get("promise", {})
        write_enabled = bool(p_cfg.get("promise_write_enabled", False))
        base_url = str(p_cfg.get("base_url") or PROMISE_WRITE_DEFAULT_URL)
        try:
            res = self._promise_write.submit_confirmation(
                confirm_id=confirm_id,
                decision=decision,
                reason=reason,
                idempotency_key=idempotency_key,
                write_enabled=write_enabled,
                base_url=base_url,
            )
        except Exception as exc:  # noqa: BLE001 - 绝不向 UI 抛出未捕获异常
            res = {
                "ok": False,
                "code": "INTERNAL_ERROR",
                "message": sanitize_write_text(f"提交审批异常：{type(exc).__name__}"),
            }
        res["write_state"] = self.get_promise_write_state()
        return res

    # ---------- AG-4c 写操作审计记录查询与脱敏报告导出 ----------
    def get_promise_audit_logs(self, limit: int = 50, status: str = "all") -> dict[str, Any]:
        """倒序返回外置 user_data/logs/promise_write_audit.jsonl 脱敏记录与异常计数。"""
        try:
            return self._promise_audit.read_records(limit=limit, status=status)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "items": [],
                "total": 0,
                "anomaly_count": 0,
                "latest_status": "none",
                "chain_ok": False,
                "message": sanitize_write_text(f"读取审计日志失败：{type(exc).__name__}"),
            }

    def export_promise_audit_report(
        self,
        fmt: str = "md",
        limit: int = 200,
        status: str = "all",
    ) -> dict[str, Any]:
        """生成脱敏报告至 user_data/logs/exports/ 并记入审计日志，仅返回脱敏文件名摘要。"""
        try:
            return self._promise_audit.export_report(fmt=fmt, limit=limit, status=status, actor="human_ui")
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "code": "EXPORT_FAILED",
                "message": sanitize_write_text(f"导出审计报告失败：{type(exc).__name__}"),
            }

    # ---------- AG-5 多平台互联中枢（只读探测 + 可选 :7205 最小状态桥） ----------
    def _build_public_puppy_status(self) -> dict[str, Any]:
        """构造供 :7205 /api/puppy/status 对外返回的最小只读元数据（零正文/零路径/零凭据）。"""
        from app import main as app_main

        form = self.shell.skin.active_form or "academy"
        skin = self.shell.skin.active_pack or "unknown"
        health_info = self.get_health()
        health_ok = not bool(health_info.get("alert", True))

        reports = self.list_reports(limit=20)
        chosen = next((r for r in reports if r.get("kind") == "formal"), None) or (
            reports[0] if reports else None
        )
        latest_report_date = str(chosen.get("date") or "") if chosen else ""

        open_count = 0
        conn = db.init_db(self.db_file)
        try:
            counts = commit_store.count_by_status(conn)
            open_count = int(counts.get("candidate", 0)) + int(counts.get("confirmed", 0))
        finally:
            conn.close()

        return sanitize_public_status({
            "version": getattr(app_main, "__version__", "unknown"),
            "active_form": form,
            "active_skin": skin,
            "health_ok": health_ok,
            "latest_report_date": latest_report_date,
            "open_commitments_count": open_count,
        })

    def start_status_server(self) -> bool:
        """仅当 platform_hub.expose_status_api 为 True 时启动 127.0.0.1:7205 只读状态服务。"""
        self.cfg = self._load_cfg()
        hub_cfg = self.cfg.get("platform_hub", {})
        if not bool(hub_cfg.get("expose_status_api", False)):
            return False
        port = int(hub_cfg.get("status_api_port", DEFAULT_STATUS_API_PORT))
        if self._status_server is not None and self._status_server.port != port:
            self._status_server.stop(timeout=1.0)
            self._status_server = None
        if self._status_server is None:
            from app import main as app_main

            self._status_server = PuppyStatusServer(
                self._build_public_puppy_status,
                port=port,
                version=getattr(app_main, "__version__", "unknown"),
            )
        return self._status_server.start()

    def stop_status_server(self, timeout: float = 1.0) -> bool:
        srv = self._status_server
        if srv is None:
            return True
        return srv.stop(timeout=timeout)

    def hub_status(self, *, refresh: bool = False) -> dict[str, Any]:
        """返回多平台互联中枢状态、3 路只读探测结果、白名单快捷链接与 :7205 服务态。"""
        self.cfg = self._load_cfg()
        hub_cfg = self.cfg.get("platform_hub", {})
        p_cfg = self.cfg.get("promise", {})

        promise_url = str(p_cfg.get("base_url") or DEFAULT_PROMISE_CORE_URL)
        campus_url = str(hub_cfg.get("campus_bridge_url") or DEFAULT_CAMPUS_BRIDGE_URL)
        ollama_url = str(hub_cfg.get("ollama_url") or DEFAULT_OLLAMA_URL)

        if refresh:
            self._last_hub_probe = probe_all_platforms(
                promise_url=promise_url,
                campus_url=campus_url,
                ollama_url=ollama_url,
                existing_promise_snapshot=self.promise_snapshot(),
                probe_promise_live=True,
                connect_timeout_s=float(p_cfg.get("connect_timeout_s", 1.5)),
                read_timeout_s=float(p_cfg.get("read_timeout_s", 3.0)),
            )

        platforms = self._last_hub_probe
        if platforms is None:
            promise_snap = self.promise_snapshot()
            p_online = bool(isinstance(promise_snap, dict) and promise_snap.get("online"))
            platforms = {
                "promise_core": {
                    "id": "promise_core",
                    "name": "诺言 Core",
                    "url": promise_url,
                    "online": p_online,
                    "status": "online" if p_online else "offline",
                    "detail": "在线" if p_online else "未探测（点击刷新）",
                },
                "campus_bridge": {
                    "id": "campus_bridge",
                    "name": "校园伴读桥",
                    "url": campus_url,
                    "audit_url": f"{campus_url.rstrip('/')}/audit",
                    "online": False,
                    "status": "offline",
                    "pending_audit_count": 0,
                    "detail": "未探测（点击刷新）",
                },
                "ollama": {
                    "id": "ollama",
                    "name": "Ollama 本地模型",
                    "url": ollama_url,
                    "online": False,
                    "status": "offline",
                    "models": [],
                    "model_count": 0,
                    "detail": "未探测（点击刷新）",
                },
                "online_count": 1 if p_online else 0,
                "total_count": 3,
                "checked_at": "",
            }
            platforms["services"] = [
                platforms["promise_core"],
                platforms["campus_bridge"],
                platforms["ollama"],
            ]

        safe_links, rejected_links = sanitize_links(
            hub_cfg.get("links", []),
            campus_bridge_url=campus_url,
            include_local_audit=True,
        )
        expose = bool(hub_cfg.get("expose_status_api", False))
        cfg_port = int(hub_cfg.get("status_api_port", DEFAULT_STATUS_API_PORT))
        srv_running = bool(self._status_server and self._status_server.running)
        srv_port = self._status_server.port if (self._status_server and srv_running) else cfg_port
        return {
            "platforms": platforms,
            "links": safe_links,
            "rejected_links_count": len(rejected_links),
            "status_api": {
                "enabled": expose,
                "running": srv_running,
                "host": "127.0.0.1",
                "port": srv_port,
                "base_url": f"http://127.0.0.1:{srv_port}",
                "endpoints": ["/healthz", "/api/puppy/status"],
                "last_error": self._status_server.last_error if self._status_server else "",
            },
        }

    def hub_refresh(self) -> dict[str, Any]:
        return {"ok": True, "hub": self.hub_status(refresh=True)}

    def hub_set_status_api_enabled(self, enabled: bool) -> dict[str, Any]:
        flag = bool(enabled)
        self.cfg = self._load_cfg()
        self.cfg.setdefault("platform_hub", {})["expose_status_api"] = flag
        config.save_config(self.cfg_path, self.cfg)
        ok = True
        err = ""
        if flag:
            ok = self.start_status_server()
            if not ok and self._status_server is not None:
                err = self._status_server.last_error
        else:
            self.stop_status_server(timeout=1.0)
        return {
            "ok": ok,
            "enabled": flag,
            "running": bool(self._status_server and self._status_server.running),
            "error": err,
            "hub": self.hub_status(refresh=False),
        }

    def hub_open_link(self, url: str) -> dict[str, Any]:
        try:
            safe_url = validate_hub_link(str(url or ""))
        except UnsafeExternalUrlError as exc:
            return {"ok": False, "error": str(exc)}
        opener = self._on_open_url or webbrowser.open
        opener(safe_url)
        return {"ok": True, "url": safe_url}

    # ---------- Treppenwitz 外挂（P4-B：只走 tw CLI 子进程，绝不直写 tw.db） ----------
    def _tw_bubble(self, text: str) -> None:
        if not self._on_pet_bubble:
            return
        try:
            self._on_pet_bubble(text)
        except Exception:  # noqa: BLE001 - 气泡失败绝不影响账本操作结果
            pass

    def _tw_cfg(self) -> dict[str, Any] | None:
        sub = self.cfg.get("treppenwitz") if isinstance(self.cfg, dict) else None
        return sub if isinstance(sub, dict) else None

    @staticmethod
    def _load_tw_module():
        """加载磁盘单源 treppenwitz 插件模块，避免 PyInstaller PYZ 双副本遮蔽。"""
        mod_name = "puppy_agent.plugins.treppenwitz"
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        try:
            return importlib.import_module(mod_name)
        except ModuleNotFoundError:
            plugin_file = resources.resource_path(Path("puppy_agent") / "plugins" / "treppenwitz.py")
            if not plugin_file.is_file():
                raise
            if "puppy_agent.plugins" not in sys.modules:
                pkg = types.ModuleType("puppy_agent.plugins")
                pkg.__path__ = [str(plugin_file.parent)]
                pkg.__package__ = "puppy_agent.plugins"
                pkg.__file__ = str(plugin_file.parent / "__init__.py")
                sys.modules["puppy_agent.plugins"] = pkg
                if "puppy_agent" in sys.modules:
                    setattr(sys.modules["puppy_agent"], "plugins", pkg)
            spec = importlib.util.spec_from_file_location(mod_name, str(plugin_file))
            if spec is None or spec.loader is None:
                raise ImportError(f"无法加载插件模块：{plugin_file}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            return mod

    def tw_status(self) -> dict[str, Any]:
        """读取 Treppenwitz 状态摘要；可批准规则数比上次增加时给一次克制的桌宠气泡提示。"""
        tw_mod = self._load_tw_module()
        res = tw_mod.tw_status(cfg=self._tw_cfg())
        if res.get("ok"):
            try:
                ready = int(res.get("shadow_ready") or 0)
            except (TypeError, ValueError):
                ready = 0
            if ready > 0 and (self._tw_last_ready_notified is None or ready > self._tw_last_ready_notified):
                self._tw_bubble("台阶温室里有 %d 条规则养好了，可以去看看～" % ready)
            self._tw_last_ready_notified = ready
        return res

    def tw_log(self, text: str) -> dict[str, Any]:
        """倾诉一句挫败（tw log --source puppy）；仅限用户在面板主动输入的内容。"""
        tw_mod = self._load_tw_module()
        res = tw_mod.tw_log(text, cfg=self._tw_cfg())
        if res.get("ok"):
            self._tw_bubble("已记下这次挫折")
        return res

    def tw_spark(self, text: str) -> dict[str, Any]:
        """记下一句灵感（tw spark --source puppy）；仅限用户在面板主动输入的内容。"""
        tw_mod = self._load_tw_module()
        res = tw_mod.tw_spark(text, cfg=self._tw_cfg())
        if res.get("ok"):
            self._tw_bubble("灵感已收进温室")
        return res

    def tw_approve_list(self) -> dict[str, Any]:
        """只读列出全部待审 shadow 规则（含白话摘要、版本差异、影子统计）。"""
        tw_mod = self._load_tw_module()
        return tw_mod.tw_approve_list(cfg=self._tw_cfg())

    def tw_approve_action(self, rule_id: int, action: str, force: bool = False, reason: str | None = None) -> dict[str, Any]:
        """非交互批准 / 拒绝一条 shadow 规则（action=approve|reject，不读 stdin）。"""
        tw_mod = self._load_tw_module()
        res = tw_mod.tw_approve_action(rule_id, action, force=force, reason=reason, cfg=self._tw_cfg())
        if res.get("ok"):
            # 以 tw 服务端返回的 action 为权威；缺失或非标准值时才回退解析调用参数
            srv_action = res.get("action")
            if srv_action in ("approved", "rejected"):
                is_approved = srv_action == "approved"
            else:
                is_approved = str(action or "").strip().lower() == "approve"
            label = "已批准" if is_approved else "已拒绝"
            self._tw_bubble("%s规则 #%s" % (label, res.get("rule_id", rule_id)))
        return res

    def tw_undo(self, event_id: int | None = None) -> dict[str, Any]:
        """撤销一条可撤销的 fired 备份事件（默认最近一条）。"""
        tw_mod = self._load_tw_module()
        res = tw_mod.tw_undo(event_id, cfg=self._tw_cfg())
        if res.get("ok"):
            undone_id = res.get("undone_event_id")
            if undone_id is None:
                undone_id = event_id
            if undone_id is not None:
                self._tw_bubble("已撤销事件 #%s" % undone_id)
            else:
                self._tw_bubble("已撤销最近一次备份")
        return res

    # ---------- 对话聊天（千逐三态灵魂 + 技能 + 语音） ----------
    def chat_bootstrap(self, session_id: int | None = None) -> dict[str, Any]:
        form = self.shell.skin.active_form or "academy"
        sessions = self.chat.list_sessions(limit=30)
        if not sessions:
            first = self.chat.create_session(title="新对话", form=form)
            sessions = [first]
        active_sid = int(session_id) if session_id else sessions[0]["id"]
        msgs = self.chat.get_messages(active_sid, limit=100)
        prof = self.chat.role_profile(form)
        return {
            "sessions": sessions,
            "active_session_id": active_sid,
            "messages": msgs,
            "form": form,
            "role_name": prof.get("name", form),
            "role_tier": prof.get("tier", "local"),
            "cloud_allowed": bool(prof.get("cloud_allowed", False)),
            "model_status": self.chat.model_status(),
            "commands": self.chat.list_slash_commands(form),
            "voice": self.voice.info(),
        }

    def chat_new_session(self) -> dict[str, Any]:
        form = self.shell.skin.active_form or "academy"
        created = self.chat.create_session(title="新对话", form=form)
        return self.chat_bootstrap(session_id=created["id"])

    def chat_load_session(self, session_id: int) -> dict[str, Any]:
        return self.chat_bootstrap(session_id=int(session_id))

    def chat_send(self, text: str, session_id: int | None = None) -> dict[str, Any]:
        raw = str(text or "").strip()
        if not raw:
            return {"ok": False, "error": "消息不能为空"}
        form = self.shell.skin.active_form or "academy"

        # 内置快捷指令：/日报 /验包 /切换形态（离线也 100% 可用）
        if raw == "/日报" or raw.startswith("/日报 "):
            rep = self.get_latest_report(mark_read=True)
            self.open_panel("today")
            bubbles = ["好", f"已为你打开最新日报：{rep['name'] or '暂无'}"]
            played = self.voice.play_for_reply(bubbles)
            return {"ok": True, "action": "open_tab", "tab": "today", "bubbles": bubbles,
                    "badge": "本地指令", "route": "local", "tier": "T0", "voice_played": played}

        if raw == "/验包" or raw.startswith("/验包 "):
            self.open_panel("verify")
            bubbles = ["好", "已切到验收台（A），选包或直接把 .zip 拖到我身上都行"]
            played = self.voice.play_for_reply(bubbles)
            return {"ok": True, "action": "open_tab", "tab": "verify", "bubbles": bubbles,
                    "badge": "本地指令", "route": "local", "tier": "T0", "voice_played": played}

        if raw == "/切换形态" or raw.startswith("/切换形态 "):
            parts = raw.split(None, 1)
            order = ("academy", "miko", "slugger")
            target = parts[1].strip().lower() if len(parts) > 1 else order[(order.index(form) + 1) % len(order) if form in order else 0]
            if target not in order:
                target = "academy"
            self.set_form(target)
            prof = self.chat.role_profile(target)
            bubbles = ["行", f"已切换为 {prof.get('name', target)}（{target}）"]
            played = self.voice.play_for_reply(bubbles)
            return {"ok": True, "action": "form_switched", "form": target, "bubbles": bubbles,
                    "badge": "本地指令", "route": "local", "tier": "T0", "voice_played": played,
                    "state": self.get_state()}

        # 即时打断（Barge-in）：新对话到达立刻停掉上一轮旧语音并清空队列
        self.voice.interrupt()

        stream_sess = None
        if not self.voice.muted and self.voice.can_stream_synthesize():
            stream_sess = self.voice.start_stream_session()

        try:
            res = self.chat.send(
                raw,
                form=form,
                session_id=session_id,
                on_delta=(stream_sess.push_text_delta if stream_sess is not None else None),
            )
        finally:
            if stream_sess is not None:
                stream_sess.finish()

        if res.get("ok"):
            if stream_sess is not None and stream_sess.enqueued_count > 0:
                res["voice_played"] = "stream_pipeline"
            else:
                res["voice_played"] = self.voice.play_for_reply(res.get("bubbles", []))
            res["sessions"] = self.chat.list_sessions(limit=30)
        return res
