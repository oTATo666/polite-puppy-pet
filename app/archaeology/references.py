"""方向 B · 归档前引用检查（M4 内核第二块）。

归档一个旧版本目录前，必须先确认没人还在引用它：桌面/开始菜单快捷方式、任务计划、
其他脚本里的硬编码路径、以及目录里的 exe 是否正在运行。

设计：检查器（provider）可注入，真正的 `.lnk` 解析与任务计划查询在 M4 壳层接入；
本模块负责**归集与判定**，并提供两个不依赖操作系统的真实 provider：
- `text_reference_provider`：在给定目录里搜文本引用（.py/.ps1/.bat/.cmd/.json/.md）；
- `path_exists_provider`：目标不存在则直接放行（无事可做）。
"""
from __future__ import annotations

import csv
import ctypes
import io
import os
import struct
import subprocess
import sys
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

# 命中这些类型即视为"有引用，不建议归档"；error 按 fail-closed 一律拦下
BLOCKING_KINDS = frozenset({"lnk", "scheduled_task", "script", "process", "error"})

TEXT_SUFFIXES = {".py", ".ps1", ".bat", ".cmd", ".json", ".md", ".txt", ".yaml", ".yml"}
MAX_SCAN_BYTES = 512 * 1024


@dataclass(frozen=True)
class Reference:
    kind: str
    detail: str
    source: str          # 引用来自哪个文件/对象


@dataclass
class RefCheckResult:
    target: str
    hits: list[Reference] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return any(h.kind in BLOCKING_KINDS for h in self.hits)

    @property
    def reasons(self) -> list[str]:
        return sorted({f"{h.kind}: {h.source}" for h in self.hits})


Provider = Callable[[Path], Iterable[Reference]]


def text_reference_provider(roots: Iterable[Path], *, suffixes: Iterable[str] = TEXT_SUFFIXES) -> Provider:
    """在 roots 下的文本文件里搜目标路径（大小写不敏感，正/反斜杠都算）。

    只读、有大小上限、跳过 .git/.venv/__pycache__，避免把整盘拖慢。
    """
    suffix_set = {s.lower() for s in suffixes}
    skip_dirs = {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache"}
    root_list = [Path(r) for r in roots]

    def provider(target: Path) -> list[Reference]:
        needle_forward = str(target).replace("\\", "/").lower()
        needle_back = str(target).replace("/", "\\").lower()
        name = target.name.lower()
        hits: list[Reference] = []
        for root in root_list:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                for fn in filenames:
                    f = Path(dirpath) / fn
                    if f.suffix.lower() not in suffix_set:
                        continue
                    try:
                        if f.stat().st_size > MAX_SCAN_BYTES:
                            continue
                        text = f.read_text(encoding="utf-8", errors="ignore").lower()
                    except OSError:
                        continue
                    if needle_forward in text or needle_back in text or (len(name) > 6 and name in text):
                        hits.append(Reference("script", f"文本中出现 {target.name}", str(f)))
        return hits

    return provider


def lnk_provider(targets: Iterable[Path]) -> Provider:
    """把"已知的 .lnk 目标清单"包装成 provider（真实解析由壳层提供）。"""
    resolved = {str(Path(t)).lower() for t in targets}

    def provider(target: Path) -> list[Reference]:
        key = str(target).lower()
        if key in resolved:
            return [Reference("lnk", f"快捷方式指向 {target}", "known-lnk-targets")]
        return []

    return provider


def process_provider(running_paths: Iterable[Path] | None = None) -> Provider:
    """把"正在运行的进程镜像路径"包装成 provider。"""
    paths = [str(Path(p)).lower() for p in (running_paths or [])]

    def provider(target: Path) -> list[Reference]:
        key = str(target).lower()
        if key in paths:
            return [Reference("process", f"进程正在运行：{target}", "process-list")]
        return []

    return provider


def check(target: Path | str, providers: Iterable[Provider]) -> RefCheckResult:
    """归集所有 provider 的命中；provider 抛异常时记为一条 warning 性命中，不中断。"""
    t = Path(target)
    result = RefCheckResult(target=str(t))
    for provider in providers:
        try:
            for hit in provider(t) or []:
                result.hits.append(hit)
        except Exception as exc:  # noqa: BLE001 - 检查失败不应阻断审计，但必须留痕
            result.hits.append(Reference("error", f"{type(exc).__name__}: {exc}", "provider"))
    return result


# ==================== M4 真实 Windows 只读引用 Provider ====================

def _norm_win_path(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _path_matches_target(candidate: Path | str, target: Path) -> bool:
    """判断 candidate 是否指向 target 本身或 target 目录内部。"""
    c = _norm_win_path(candidate)
    t = _norm_win_path(target)
    if c == t:
        return True
    sep = os.sep
    t_prefix = t if t.endswith(sep) else t + sep
    return c.startswith(t_prefix)


def _read_cstr(buf: bytes, offset: int, encoding: str = "mbcs") -> str:
    if offset <= 0 or offset >= len(buf):
        return ""
    end = buf.find(b"\x00", offset)
    if end < 0:
        end = len(buf)
    try:
        return buf[offset:end].decode(encoding, errors="ignore")
    except LookupError:
        return buf[offset:end].decode("utf-8", errors="ignore")


def _read_utf16_cstr(buf: bytes, offset: int) -> str:
    if offset <= 0 or offset + 2 > len(buf):
        return ""
    pos = offset
    while pos + 2 <= len(buf):
        if buf[pos:pos + 2] == b"\x00\x00":
            break
        pos += 2
    return buf[offset:pos].decode("utf-16-le", errors="ignore")


def resolve_lnk_target(lnk_path: Path | str) -> Path | None:
    """纯 Python 只读解析 Windows `.lnk`（MS-SHLLINK）目标路径，零 shell=True。"""
    p = Path(lnk_path)
    if not p.is_file():
        return None
    try:
        data = p.read_bytes()
    except OSError:
        return None
    if len(data) < 0x4C:
        return None
    header_size, = struct.unpack_from("<I", data, 0)
    if header_size != 0x4C:
        return None
    link_flags, = struct.unpack_from("<I", data, 0x14)
    has_idlist = bool(link_flags & 0x01)
    has_link_info = bool(link_flags & 0x02)

    offset = 0x4C
    if has_idlist:
        if offset + 2 > len(data):
            return None
        idlist_size, = struct.unpack_from("<H", data, offset)
        offset += 2 + idlist_size

    if has_link_info and offset + 28 <= len(data):
        info_size, info_header_size, info_flags = struct.unpack_from("<III", data, offset)
        if info_size >= 28 and offset + info_size <= len(data):
            info_buf = data[offset:offset + info_size]
            # VolumeIDAndLocalBasePath (bit 0)
            if info_flags & 0x01:
                if info_header_size >= 0x24 and len(info_buf) >= 0x24:
                    base_uni_off, suffix_uni_off = struct.unpack_from("<II", info_buf, 0x1C)
                    base_u = _read_utf16_cstr(info_buf, base_uni_off)
                    suffix_u = _read_utf16_cstr(info_buf, suffix_uni_off)
                    combined = base_u + suffix_u
                    if combined:
                        return Path(combined)
                base_off, = struct.unpack_from("<I", info_buf, 0x10)
                suffix_off, = struct.unpack_from("<I", info_buf, 0x18)
                base_s = _read_cstr(info_buf, base_off)
                suffix_s = _read_cstr(info_buf, suffix_off)
                combined = base_s + suffix_s
                if combined:
                    return Path(combined)
    return None


def _default_lnk_search_dirs(target: Path) -> list[Path]:
    dirs: list[Path] = []
    if target.parent.is_dir():
        dirs.append(target.parent)
    userprofile = os.environ.get("USERPROFILE")
    if userprofile:
        dirs.append(Path(userprofile) / "Desktop")
    appdata = os.environ.get("APPDATA")
    if appdata:
        dirs.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    programdata = os.environ.get("PROGRAMDATA")
    if programdata:
        dirs.append(Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return [d for d in dirs if d.is_dir()]


def windows_lnk_provider(
    search_dirs: Iterable[Path] | None = None,
    *,
    include_target_parent: bool = True,
) -> Provider:
    """真实 Windows 只读 `.lnk` 解析 Provider：扫描桌面、开始菜单与目标同级目录。"""
    explicit = [Path(d) for d in search_dirs] if search_dirs is not None else None

    def provider(target: Path) -> list[Reference]:
        roots = list(explicit) if explicit is not None else _default_lnk_search_dirs(target)
        if explicit is not None and include_target_parent and target.parent.is_dir():
            if target.parent not in roots:
                roots.append(target.parent)

        hits: list[Reference] = []
        seen: set[str] = set()
        for root in roots:
            if not root.is_dir():
                continue
            for lnk in root.rglob("*.lnk"):
                key = _norm_win_path(lnk)
                if key in seen:
                    continue
                seen.add(key)
                resolved = resolve_lnk_target(lnk)
                if resolved is not None and _path_matches_target(resolved, target):
                    hits.append(Reference("lnk", f"快捷方式指向 {resolved}", str(lnk)))
        return hits

    return provider


def _query_schtasks_csv() -> str:
    """白名单只读查询 Windows 任务计划（严格 shell=False）。"""
    if sys.platform != "win32":
        return ""
    proc = subprocess.run(
        ["schtasks.exe", "/Query", "/FO", "CSV", "/V"],
        shell=False,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return ""
    for enc in ("utf-8-sig", "mbcs", "gbk"):
        try:
            return proc.stdout.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return proc.stdout.decode("utf-8", errors="ignore")


def windows_scheduled_task_provider(*, query_fn: Callable[[], str] | None = None) -> Provider:
    """真实 Windows 任务计划只读引用检查（严格 shell=False）。"""
    fetch = query_fn or _query_schtasks_csv

    def provider(target: Path) -> list[Reference]:
        csv_text = fetch()
        if not csv_text.strip():
            return []
        t_norm = _norm_win_path(target)
        t_fwd = t_norm.replace("\\", "/")
        hits: list[Reference] = []
        reader = csv.DictReader(io.StringIO(csv_text))
        for row in reader:
            task_name = (
                row.get("TaskName")
                or row.get("任务名")
                or row.get("HostName")
                or "scheduled-task"
            )
            action = row.get("Task To Run") or row.get("要运行的任务") or ""
            workdir = row.get("Start In") or row.get("起始于") or ""
            blob = f"{action} {workdir}".lower()
            if not blob.strip():
                continue
            if t_norm in blob or t_fwd in blob:
                hits.append(Reference("scheduled_task", f"任务计划引用 {target.name}", str(task_name)))
        return hits

    return provider


def _enum_running_exe_paths() -> list[Path]:
    """纯 Win32 ctypes 只读枚举当前运行进程镜像路径（零外部进程、零 shell=True）。"""
    if sys.platform != "win32":
        return []
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE or not snap:
        return []
    out: list[Path] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        buf = ctypes.create_unicode_buffer(1024)
        while ok:
            pid = int(entry.th32ProcessID)
            if pid > 0:
                hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if hproc:
                    try:
                        size = wintypes.DWORD(len(buf))
                        if k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                            out.append(Path(buf.value))
                    finally:
                        k32.CloseHandle(hproc)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return out


def windows_process_provider(*, enum_fn: Callable[[], Iterable[Path]] | None = None) -> Provider:
    """真实 Windows 运行中进程 `.exe` 占用检测 Provider。"""
    fetch = enum_fn or _enum_running_exe_paths

    def provider(target: Path) -> list[Reference]:
        hits: list[Reference] = []
        for exe_path in fetch() or []:
            if _path_matches_target(exe_path, target):
                hits.append(Reference("process", f"目录内进程正在运行：{exe_path.name}", str(exe_path)))
        return hits

    return provider


def windows_default_providers(
    *,
    lnk_dirs: Iterable[Path] | None = None,
    text_roots: Iterable[Path] | None = None,
) -> list[Provider]:
    """返回 Windows 实机默认只读引用检查 Provider 集合。"""
    providers: list[Provider] = [
        windows_lnk_provider(lnk_dirs),
        windows_scheduled_task_provider(),
        windows_process_provider(),
    ]
    if text_roots:
        providers.append(text_reference_provider(text_roots))
    return providers
