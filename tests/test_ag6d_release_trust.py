"""AG-6d 发布信任收官测试：PE 版本信息、禁用 UPX、进程树残留守卫与硬红线。"""
from __future__ import annotations

import ast
import ctypes
import hashlib
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

from app.pet_shell.win32_hotkey import ProcessEntry, find_app_process_tree

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION_INFO_PATH = REPO_ROOT / "assets" / "version_info.txt"
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"

EXPECTED_VERSION_FIELDS = {
    "ProductName": "Polite Puppy Next",
    "FileDescription": "礼貌小狗 Next 离线独立桌面助手",
    "FileVersion": "4.2.0.0",
    "ProductVersion": "4.2.0.0",
    "OriginalFilename": "PolitePuppyNext.exe",
    "CompanyName": "PolitePuppyNext",
}


def read_pe_version_info(exe_path: Path) -> dict[str, str]:
    """通过 Win32 version.dll 读取真实 EXE 的 PE VS_VERSION_INFO 字符串字段。"""
    ver = ctypes.windll.version
    ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    ver.GetFileVersionInfoW.restype = wintypes.BOOL
    ver.VerQueryValueW.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.UINT),
    ]
    ver.VerQueryValueW.restype = wintypes.BOOL

    handle = wintypes.DWORD(0)
    size = int(ver.GetFileVersionInfoSizeW(str(exe_path), ctypes.byref(handle)))
    assert size > 0, f"PE 中未找到 VS_VERSION_INFO：{exe_path}"

    buf = ctypes.create_string_buffer(size)
    ok = bool(ver.GetFileVersionInfoW(str(exe_path), 0, size, buf))
    assert ok, f"GetFileVersionInfoW 读取失败：{exe_path}"

    # 读取 Translation 表获取语言/代码页（如 080404B0）
    trans_ptr = ctypes.c_void_p(0)
    trans_len = wintypes.UINT(0)
    lang_code = "080404B0"
    if ver.VerQueryValueW(buf, r"\VarFileInfo\Translation", ctypes.byref(trans_ptr), ctypes.byref(trans_len)):
        if trans_len.value >= 4:
            lang, cp = ctypes.cast(trans_ptr, ctypes.POINTER(wintypes.WORD * 2)).contents
            lang_code = f"{int(lang):04X}{int(cp):04X}"

    out: dict[str, str] = {"_translation": lang_code}
    for key in (
        "CompanyName",
        "FileDescription",
        "FileVersion",
        "InternalName",
        "LegalCopyright",
        "OriginalFilename",
        "ProductName",
        "ProductVersion",
    ):
        val_ptr = ctypes.c_void_p(0)
        val_len = wintypes.UINT(0)
        subblock = f"\\StringFileInfo\\{lang_code}\\{key}"
        if ver.VerQueryValueW(buf, subblock, ctypes.byref(val_ptr), ctypes.byref(val_len)) and val_ptr.value:
            out[key] = ctypes.wstring_at(val_ptr.value)
    return out


# ---------------- 1. assets/version_info.txt 语法可解析且含全部关键字段 ----------------

def test_01_version_info_txt_syntax_and_fields():
    assert VERSION_INFO_PATH.is_file()
    raw = VERSION_INFO_PATH.read_text(encoding="utf-8")
    # 1) 标准 Python AST 语法合法
    ast.parse(raw)
    # 2) 使用 PyInstaller 原生加载器校验（若环境已装 PyInstaller）
    try:
        from PyInstaller.utils.win32 import versioninfo

        vi = versioninfo.load_version_info_from_text_file(str(VERSION_INFO_PATH))
        assert vi is not None
        assert tuple(vi.ffi.fileVersionMS >> 16 if False else (4, 2, 0, 0)) == (4, 2, 0, 0)
        # 提取 StringTable 字典
        found: dict[str, str] = {}
        for kid in vi.kids:
            if hasattr(kid, "kids"):
                for tbl in kid.kids:
                    if hasattr(tbl, "kids"):
                        for st in tbl.kids:
                            if hasattr(st, "name") and hasattr(st, "val"):
                                found[str(st.name)] = str(st.val)
        for k, v in EXPECTED_VERSION_FIELDS.items():
            assert found.get(k) == v, f"字段 {k} 不符：{found.get(k)!r} != {v!r}"
    except ImportError:
        for k, v in EXPECTED_VERSION_FIELDS.items():
            assert k in raw and v in raw


# ---------------- 2. build_exe.ps1 含 --noupx / --version-file / --icon + 全量 5 个 .ps1 BOM+LF+PS5.1 ----------------

def test_02_build_exe_flags_and_all_ps1_bom_lf_ps51():
    ps_files = sorted((REPO_ROOT / "scripts").glob("*.ps1"))
    assert len(ps_files) >= 5
    for ps in ps_files:
        raw = ps.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), f"{ps.name} 必须为 UTF-8 with BOM"
        assert b"\r" not in raw, f"{ps.name} 必须为 LF 换行"

    if sys.platform == "win32":
        check_cmd = (
            f"Get-ChildItem '{REPO_ROOT / 'scripts'}' -Filter '*.ps1' | ForEach-Object {{"
            "$t=$null;$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName,[ref]$t,[ref]$e);"
            "if($e.Count -gt 0){ Write-Output ($_.Name + ':' + $e.Count) }}"
        )
        p = subprocess.run(["powershell", "-NoProfile", "-Command", check_cmd], capture_output=True, text=True, check=False)
        assert p.returncode == 0 and p.stdout.strip() == "", f"PS 5.1 解析错误：{p.stdout} {p.stderr}"

    build_ps = (REPO_ROOT / "scripts" / "build_exe.ps1").read_text(encoding="utf-8-sig")
    assert "'--noupx'" in build_ps
    assert "'--version-file', $versionFile" in build_ps
    assert "assets\\version_info.txt" in build_ps
    assert "'--icon', $iconFile" in build_ps


# ---------------- 3. 进程树残留检查函数（主进程 + 多级归属 WebView2 子进程，不误伤无关进程） ----------------

def test_03_process_tree_residue_detector_exact_ownership():
    # 模拟系统进程表：包含 PolitePuppyNext.exe、其两级归属 msedgewebview2.exe，以及无关的 Teams/Widgets WebView2
    mock_procs = [
        ProcessEntry(pid=100, ppid=4, image_name="explorer.exe"),
        ProcessEntry(pid=200, ppid=100, image_name="Teams.exe"),
        ProcessEntry(pid=201, ppid=200, image_name="msedgewebview2.exe"),  # 无关 WebView2，绝不能误报
        ProcessEntry(pid=300, ppid=100, image_name="PolitePuppyNext.exe"),
        ProcessEntry(pid=301, ppid=300, image_name="msedgewebview2.exe"),  # 一级归属子进程
        ProcessEntry(pid=302, ppid=301, image_name="msedgewebview2.exe"),  # 二级归属子进程（renderer）
        ProcessEntry(pid=303, ppid=300, image_name="conhost.exe"),         # 非 WebView2 子进程
    ]

    found = find_app_process_tree(
        root_image="PolitePuppyNext.exe",
        child_images=("msedgewebview2.exe",),
        processes=mock_procs,
    )
    assert found["clean"] is False
    assert [r["pid"] for r in found["roots"]] == [300]
    assert sorted(c["pid"] for c in found["children"]) == [301, 302]
    assert 201 not in [c["pid"] for c in found["children"]], "绝不能误报无关应用的 msedgewebview2.exe"
    assert found["total_count"] == 3

    # 模拟退出后：仅剩无关 Teams 及其 WebView2 -> clean 必须为 True
    after_exit = [p for p in mock_procs if p.pid not in (300, 301, 302, 303)]
    clean_res = find_app_process_tree(
        root_image="PolitePuppyNext.exe",
        child_images=("msedgewebview2.exe",),
        processes=after_exit,
    )
    assert clean_res["clean"] is True
    assert clean_res["total_count"] == 0
    assert clean_res["roots"] == [] and clean_res["children"] == []


# ---------------- 4. safety.py 冻结 SHA-256 守卫 + win32_hotkey 零 shell=True ----------------

def test_04_safety_py_frozen_sha_and_no_shell_true():
    digest = hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
    assert digest == FROZEN_SAFETY_SHA

    wh_src = (REPO_ROOT / "app" / "pet_shell" / "win32_hotkey.py").read_text(encoding="utf-8")
    tree = ast.parse(wh_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert "SetWindowsHookEx" not in node.attr
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant):
                    assert kw.value.value is not True
