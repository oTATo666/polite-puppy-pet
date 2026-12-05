# -*- coding: utf-8 -*-
"""礼貌小狗 v2.4 · 睡眠成果体检、电脑控制可行性、VoiceStudio 探测与低耗内存管理
==============================================================================

独立顶层模块（零修改 safety.py，不触碰 puppy_agent/ 皮肤隔离红线）：
  1. check_voicestudio(base_url)：快速探测本地 VoiceStudio（默认 http://127.0.0.1:3900）
     OpenAI 兼容接口（/v1/audio/speech），支持一键切换且离线时无缝回落小狗语音包；
  2. sleep_plan_report(...)：汇总睡眠整理成果（last_digest、记忆库条数/体积、
     历史快照备份数、以及待去重/水词干跑预览）；
  3. pc_feasibility_matrix(...)：逐项评估 8 项电脑控制工具的真实可行性
     （操作系统、依赖、开关、权限级别、急停与持久约束）；
  4. perf_status() / perf_reclaim()：读取进程真实 RSS 内存（MB）与线程数，
     提供一键 gc.collect() 与 SQLite 缓存收缩，降低常驻内存与 CPU/GPU 占用。
"""

from __future__ import annotations

import gc
import importlib.util
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

VOICESTUDIO_DEFAULT_BASE = "http://127.0.0.1:3900"
VOICESTUDIO_SPEECH_PATH = "/v1/audio/speech"


def normalize_voicestudio_urls(raw_url: str = "") -> tuple[str, str]:
    """把用户输入的 VoiceStudio 地址规范化为 (base_url, speech_url)。"""
    u = str(raw_url or "").strip() or VOICESTUDIO_DEFAULT_BASE
    u = u.rstrip("/")
    if u.endswith(VOICESTUDIO_SPEECH_PATH):
        base = u[: -len(VOICESTUDIO_SPEECH_PATH)]
        return base or VOICESTUDIO_DEFAULT_BASE, u
    if u.endswith("/v1"):
        base = u[:-3]
        return base or VOICESTUDIO_DEFAULT_BASE, u + "/audio/speech"
    return u, u + VOICESTUDIO_SPEECH_PATH


def check_voicestudio(raw_url: str = "", timeout: float = 0.8) -> dict[str, Any]:
    """轻量探测本地 VoiceStudio 是否在线（超时 <= 0.8s，绝不卡主线程）。"""
    base, speech_url = normalize_voicestudio_urls(raw_url)
    t0 = time.monotonic()
    reachable = False
    status_code = 0
    detail = ""
    for probe in (base + "/v1/models", base + "/health", base + "/"):
        try:
            req = urllib.request.Request(
                probe,
                headers={"User-Agent": "PolitePuppy-VoiceStudio/2.4"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=max(0.2, min(2.0, float(timeout)))) as resp:
                status_code = int(getattr(resp, "status", 200) or 200)
                if 200 <= status_code < 500:
                    reachable = True
                    detail = f"已连通 {probe} (HTTP {status_code})"
                    break
        except urllib.error.HTTPError as he:
            # 401/404/405 也说明本地端口有 HTTP 服务在监听
            status_code = int(getattr(he, "code", 0) or 0)
            if 200 <= status_code < 500:
                reachable = True
                detail = f"服务在线 {probe} (HTTP {status_code})"
                break
        except Exception as exc:  # noqa: BLE001
            detail = str(exc)[:100]
            continue
    ms = int((time.monotonic() - t0) * 1000)
    return {
        "ok": True,
        "reachable": reachable,
        "base_url": base,
        "speech_url": speech_url,
        "status_code": status_code,
        "ms": ms,
        "tip": (
            f"VoiceStudio 本地服务在线（{ms}ms），对话将直接使用快速克隆语音"
            if reachable
            else f"未检测到 VoiceStudio 运行在 {base}：对话会自动回落到本机「小狗」语音包，绝不静音"
        ),
        "detail": detail,
    }


def sleep_plan_report(
    memory_db: Path,
    backup_dir: Path,
    sleep_state: dict[str, Any],
    sleep_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """汇总睡眠计划成果：记忆库规模、去重候选、备份快照与上次整理摘要。"""
    db_path = Path(memory_db)
    bdir = Path(backup_dir)
    facts_total = 0
    messages_total = 0
    dup_groups = 0
    db_kb = 0.0
    if db_path.is_file():
        try:
            db_kb = round(db_path.stat().st_size / 1024.0, 1)
            conn = sqlite3.connect(str(db_path), timeout=2.0)
            try:
                cur = conn.cursor()
                tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "facts" in tables:
                    facts_total = int(cur.execute("SELECT COUNT(*) FROM facts").fetchone()[0] or 0)
                    try:
                        dup_groups = int(
                            cur.execute(
                                "SELECT COUNT(*) FROM (SELECT content FROM facts GROUP BY content HAVING COUNT(*) > 1)"
                            ).fetchone()[0]
                            or 0
                        )
                    except sqlite3.Error:
                        dup_groups = 0
                if "messages" in tables:
                    messages_total = int(cur.execute("SELECT COUNT(*) FROM messages").fetchone()[0] or 0)
            finally:
                conn.close()
        except (OSError, sqlite3.Error):
            pass

    backups: list[str] = []
    if bdir.is_dir():
        backups = sorted([p.name for p in bdir.glob("memory-*.db")], reverse=True)

    st = dict(sleep_state or {})
    digest = st.get("last_digest") if isinstance(st.get("last_digest"), dict) else None
    cfg = dict(sleep_cfg or {})
    summary_parts = [
        f"记忆事实 {facts_total} 条",
        f"对话记录 {messages_total} 条",
        f"库体积 {db_kb} KB",
        f"安全快照 {len(backups)} 份",
    ]
    if dup_groups > 0:
        summary_parts.append(f"待去重重复组 {dup_groups} 组")
    else:
        summary_parts.append("当前无重复记忆堆积")

    return {
        "ok": True,
        "sleeping": bool(st.get("sleeping")),
        "phase": str(st.get("phase") or "idle"),
        "inbox_count": int(st.get("inbox_count") or 0),
        "last_error": str(st.get("last_error") or ""),
        "last_backup_name": str(st.get("last_backup_name") or (backups[0] if backups else "")),
        "backup_count": len(backups),
        "facts_total": facts_total,
        "messages_total": messages_total,
        "dup_groups": dup_groups,
        "db_kb": db_kb,
        "dedup_first": bool(cfg.get("sleep_dedup_first", True)),
        "noise_filter": bool(cfg.get("sleep_noise_filter", True)),
        "last_digest": digest,
        "summary": " ｜ ".join(summary_parts),
    }


def pc_feasibility_matrix(
    tool_specs: list[dict[str, Any]],
    tool_cfg: dict[str, Any],
    pc_killswitch: bool = False,
    persistent_constraints: list[str] | None = None,
    strict_safety_mode: bool = False,
) -> dict[str, Any]:
    """逐项体检电脑控制工具在当前环境与两级权限下的真实可行性。"""
    is_win = sys.platform == "win32"
    has_pil = importlib.util.find_spec("PIL") is not None
    cfg = dict(tool_cfg or {})
    enabled = bool(cfg.get("enabled", True))
    levels = cfg.get("levels") if isinstance(cfg.get("levels"), dict) else {}
    confirm_level = int(cfg.get("confirm_level", 2))
    allow_apps = list(cfg.get("allow_apps") or [])
    tool_switches = cfg.get("tool_switches") if isinstance(cfg.get("tool_switches"), dict) else {}
    c_list = [str(c or "").strip().lower() for c in (persistent_constraints or []) if str(c or "").strip()]
    readonly_on = any(k in c for c in c_list for k in ("只读不改", "只起草不发送", "只看不改", "readonly"))

    win_only_tools = {"sys_info", "volume", "clipboard_read", "lock_screen", "open_app"}
    items: list[dict[str, Any]] = []
    ready_cnt = 0
    confirm_cnt = 0
    blocked_cnt = 0

    for sp in (tool_specs or []):
        name = str(sp.get("name") or "")
        label = str(sp.get("label") or name)
        lv = int(sp.get("level", 1))
        status = "ready"
        reason = "可直接对话触发"

        tier = str(sp.get("tier") or ("high" if lv >= confirm_level else "ordinary"))
        switched = bool(tool_switches.get(name, tier == "ordinary"))

        if strict_safety_mode and not bool(sp.get("readonly", False)):
            status = "blocked"
            reason = "严格安全保护模式已开启（只读锁）"
        elif pc_killswitch:
            status = "blocked"
            reason = "已开启电脑控制熔断（Alt+K）"
        elif not enabled:
            status = "blocked"
            reason = "电脑控制总开关已关闭"
        elif not switched:
            status = "blocked"
            reason = "独立能力开关未开启"
        elif not levels.get(str(lv), False):
            status = "blocked"
            reason = f"L{lv} 权限级别未开启"
        elif readonly_on and lv > 0:
            status = "blocked"
            reason = "受「只读不改」持久约束限制"
        elif name in win_only_tools and not is_win:
            status = "win_only"
            reason = "需在 Windows 本机运行（当前为非 Windows 环境）"
        elif name == "screenshot" and not has_pil:
            status = "blocked"
            reason = "缺少 Pillow（PIL）截图依赖"
        elif lv >= confirm_level:
            status = "confirm"
            reason = f"可行（L{lv}，执行前弹窗征求你确认）"
        else:
            status = "ready"
            reason = f"可行（L{lv}，低风险直通）"

        if status == "ready":
            ready_cnt += 1
        elif status == "confirm":
            confirm_cnt += 1
        else:
            blocked_cnt += 1

        items.append({
            "name": name,
            "label": label,
            "level": lv,
            "tier": tier,
            "status": status,
            "reason": reason,
        })

    return {
        "ok": True,
        "platform": sys.platform,
        "is_windows": is_win,
        "pc_enabled": enabled,
        "pc_killswitch": bool(pc_killswitch),
        "strict_safety_mode": bool(strict_safety_mode),
        "confirm_level": confirm_level,
        "allow_apps": allow_apps,
        "counts": {"ready": ready_cnt, "confirm": confirm_cnt, "other": blocked_cnt, "total": len(items)},
        "items": items,
        "summary": f"共 {len(items)} 项：直通 {ready_cnt} ｜ 确认后可用 {confirm_cnt} ｜ 受限/仅Win {blocked_cnt}",
    }


def _process_rss_mb() -> float:
    """读取当前进程常驻物理内存（MB），跨平台零外部依赖。"""
    try:
        import psutil

        value = float(psutil.Process(os.getpid()).memory_info().rss) / (1024.0 * 1024.0)
        if value > 0:
            return round(value, 1)
    except (ImportError, OSError, ValueError):
        pass
    # Linux /proc/self/status
    try:
        st = Path("/proc/self/status")
        if st.is_file():
            for line in st.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    kb = float(line.split()[1])
                    return round(kb / 1024.0, 1)
    except (OSError, ValueError, IndexError):
        pass
    # Windows GetProcessMemoryInfo
    if sys.platform == "win32":
        try:
            import ctypes
            import ctypes.wintypes as wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            h = kernel32.GetCurrentProcess()
            fn = getattr(ctypes.windll.psapi, "GetProcessMemoryInfo", None)
            if fn is None:
                fn = getattr(kernel32, "K32GetProcessMemoryInfo", None)
            if fn is None:
                return 0.0
            fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
            fn.restype = wintypes.BOOL
            if fn(h, ctypes.byref(pmc), pmc.cb):
                return round(float(pmc.WorkingSetSize) / (1024.0 * 1024.0), 1)
        except Exception:  # noqa: BLE001
            pass
    return 0.0


def perf_status(power_save: bool = False) -> dict[str, Any]:
    """返回当前后端进程内存、线程与低耗模式状态。"""
    rss_mb = _process_rss_mb()
    threads = threading.active_count()
    try:
        import psutil

        proc_threads = int(psutil.Process(os.getpid()).num_threads())
        if proc_threads > 0:
            threads = proc_threads
    except (ImportError, OSError, ValueError):
        pass
    return {
        "ok": True,
        "rss_mb": rss_mb,
        "threads": threads,
        "power_save": bool(power_save),
        "tip": f"当前内存约 {rss_mb} MB ｜ 活跃线程 {threads} 个 ｜ {'极简低耗模式已开启' if power_save else '标准流畅模式'}",
    }


def perf_reclaim(sqlite_paths: list[Path] | None = None) -> dict[str, Any]:
    """主动触发 Python 垃圾回收并收缩 SQLite 缓存，返回回收前后内存对比。"""
    before = _process_rss_mb()
    collected = gc.collect()
    for p in (sqlite_paths or []):
        try:
            pp = Path(p)
            if pp.is_file():
                conn = sqlite3.connect(str(pp), timeout=1.5)
                try:
                    conn.execute("PRAGMA shrink_memory")
                finally:
                    conn.close()
        except (OSError, sqlite3.Error):
            pass
    after = _process_rss_mb()
    saved = round(max(0.0, before - after), 1)
    return {
        "ok": True,
        "before_mb": before,
        "after_mb": after,
        "saved_mb": saved,
        "gc_collected": int(collected),
        "message": f"已完成内存清理（回收对象 {collected} 个，当前约 {after} MB）",
    }
