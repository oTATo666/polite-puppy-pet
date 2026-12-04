"""AG-6c 原版图标五处统一、托盘双态、桌面捷径与全量 .ps1 编码/语法验收测试。"""
from __future__ import annotations

import ctypes
import hashlib
import io
import json
import struct
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageChops, ImageStat

from app.pet_shell.runtime import _make_tray_icon
from app.pet_shell.win32_hotkey import (
    APP_USER_MODEL_ID,
    ICON_BIG,
    ICON_SMALL,
    SM_CXICON,
    SM_CXSMICON,
    SM_CYICON,
    SM_CYSMICON,
    WM_SETICON,
    apply_window_icon,
    set_app_user_model_id,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ICONS_DIR = REPO_ROOT / "assets" / "icons"
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"
EXPECTED_ICO_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def read_ico_sizes(ico_path: Path) -> list[tuple[int, int]]:
    raw = ico_path.read_bytes()
    _resv, img_type, count = struct.unpack_from("<HHH", raw, 0)
    assert img_type == 1, "必须是标准 ICO 文件"
    out: list[tuple[int, int]] = []
    for i in range(count):
        w, h = struct.unpack_from("<BB", raw, 6 + i * 16)
        out.append((w or 256, h or 256))
    return sorted(out)


def inspect_exe_icon_group(exe_path: Path) -> tuple[list[tuple[int, int]], bytes]:
    """用 Win32 LoadLibraryExW(LOAD_LIBRARY_AS_DATAFILE) 读取 PE 内真实 RT_GROUP_ICON 尺寸与最高层数据。"""
    k32 = ctypes.windll.kernel32
    k32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    k32.LoadLibraryExW.restype = wintypes.HMODULE
    k32.FreeLibrary.argtypes = [wintypes.HMODULE]
    k32.FreeLibrary.restype = wintypes.BOOL
    EnumResProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPARAM)
    k32.EnumResourceNamesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, EnumResProc, wintypes.LPARAM]
    k32.EnumResourceNamesW.restype = wintypes.BOOL
    k32.FindResourceW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p]
    k32.FindResourceW.restype = wintypes.HRSRC
    k32.SizeofResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    k32.SizeofResource.restype = wintypes.DWORD
    k32.LoadResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    k32.LoadResource.restype = wintypes.HGLOBAL
    k32.LockResource.argtypes = [wintypes.HGLOBAL]
    k32.LockResource.restype = ctypes.c_void_p

    hmod = k32.LoadLibraryExW(str(exe_path), None, 0x00000002)
    assert hmod, f"LoadLibraryExW 打开失败：{exe_path}"
    try:
        groups: list[int] = []

        def _cb(_hm, _tp, name, _lp):
            groups.append(int(name))
            return True

        k32.EnumResourceNamesW(hmod, 14, EnumResProc(_cb), 0)
        assert groups, f"PE 中未找到 RT_GROUP_ICON 资源：{exe_path}"
        hr = k32.FindResourceW(hmod, groups[0], 14)
        sz = k32.SizeofResource(hmod, hr)
        raw = ctypes.string_at(k32.LockResource(k32.LoadResource(hmod, hr)), sz)
        _r, _t, count = struct.unpack_from("<HHH", raw, 0)
        entries: list[tuple[int, int, int]] = []
        for i in range(count):
            w, h, _cc, _res, _planes, _bpp, _bytes, n_id = struct.unpack_from("<BBBBHHIH", raw, 6 + i * 14)
            entries.append((w or 256, h or 256, n_id))
        sizes = sorted((w, h) for w, h, _ in entries)
        top_id = max(entries, key=lambda e: e[0])[2]
        hri = k32.FindResourceW(hmod, top_id, 3)
        szi = k32.SizeofResource(hmod, hri)
        top_bytes = ctypes.string_at(k32.LockResource(k32.LoadResource(hmod, hri)), szi)
        return sizes, top_bytes
    finally:
        k32.FreeLibrary(hmod)


# ---------------- 1. 多分辨率 .ico（7 档）+ tray_base.png + 像素一致性 + README SHA ----------------

def test_01_ico_seven_sizes_tray_base_and_pixel_consistency():
    ico_path = ICONS_DIR / "polite_puppy.ico"
    tray_path = ICONS_DIR / "tray_base.png"
    readme_path = ICONS_DIR / "README.md"
    assert ico_path.is_file() and tray_path.is_file() and readme_path.is_file()

    assert read_ico_sizes(ico_path) == EXPECTED_ICO_SIZES

    with Image.open(tray_path) as tray_im:
        assert tray_im.size == (128, 128) and tray_im.mode == "RGBA"
        tray_64 = tray_im.resize((64, 64), Image.Resampling.LANCZOS)

    with Image.open(ico_path) as ico_im:
        ico_64 = ico_im.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)

    mean_diff = ImageStat.Stat(ImageChops.difference(ico_64, tray_64)).mean
    assert all(ch < 5.0 for ch in mean_diff), f"ico 与 tray_base 缩略像素差异过大：{mean_diff}"

    ico_sha = hashlib.sha256(ico_path.read_bytes()).hexdigest()
    tray_sha = hashlib.sha256(tray_path.read_bytes()).hexdigest()
    readme = readme_path.read_text(encoding="utf-8")
    assert ico_sha in readme
    assert tray_sha in readme
    assert "dog_girl.ico" in readme


# ---------------- 2. 系统托盘双态渲染（正常原版小狗 vs 告警态右下角白边琥珀黄圆点） ----------------

def test_02_tray_dual_state_icon_normal_vs_amber_alert_dot():
    normal = _make_tray_icon(alert=False)
    alert = _make_tray_icon(alert=True)
    assert normal.size == (64, 64) and normal.mode == "RGBA"
    assert alert.size == (64, 64) and alert.mode == "RGBA"

    # 左上主体保持完全一致（均为原版 tray_base.png）
    tl_diff = ImageStat.Stat(
        ImageChops.difference(normal.crop((0, 0, 32, 32)), alert.crop((0, 0, 32, 32)))
    ).mean
    assert tl_diff == [0.0, 0.0, 0.0, 0.0]

    # 右下角告警圆点中心必须为琥珀黄 #F59E0B (245, 158, 11, 255)，边缘为白边 (255, 255, 255, 255)
    assert alert.getpixel((49, 49)) == (245, 158, 11, 255)
    assert alert.getpixel((49, 37)) == (255, 255, 255, 255)
    assert normal.getpixel((49, 49)) != (245, 158, 11, 255)


# ---------------- 3. AppUserModelID + 高 DPI GetSystemMetrics 窗口 B 图标绑定与 DestroyIcon 释放 ----------------

def test_03_app_user_model_id_and_high_dpi_window_b_icon_lifecycle():
    class _FakeShell32:
        def __init__(self) -> None:
            self.ids: list[str] = []

        def SetCurrentProcessExplicitAppUserModelID(self, app_id: str) -> int:
            self.ids.append(app_id)
            return 0

    class _FakeUser32:
        def __init__(self) -> None:
            self.metrics = {SM_CXSMICON: 24, SM_CYSMICON: 24, SM_CXICON: 48, SM_CYICON: 48}
            self.loaded: list[tuple[str, int, int]] = []
            self.messages: list[tuple[int, int, int, int]] = []
            self.destroyed: list[int] = []
            self._next = 500

        def GetSystemMetrics(self, idx: int) -> int:
            return self.metrics[idx]

        def LoadImageW(self, _hinst, name: str, _itype: int, cx: int, cy: int, _flags: int) -> int:
            self._next += 1
            self.loaded.append((name, cx, cy))
            return self._next

        def SendMessageW(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            self.messages.append((hwnd, msg, wparam, lparam))
            return 0

        def DestroyIcon(self, hicon: int) -> int:
            self.destroyed.append(hicon)
            return 1

    s32 = _FakeShell32()
    assert set_app_user_model_id(APP_USER_MODEL_ID, shell32=s32) is True
    assert s32.ids == ["PolitePuppyNext.DesktopApp"]

    u32 = _FakeUser32()
    ico_path = ICONS_DIR / "polite_puppy.ico"
    handle = apply_window_icon(0x8888, ico_path, user32=u32)
    assert handle.active is True
    assert handle.small_size == (24, 24) and handle.big_size == (48, 48)
    assert [(cx, cy) for _, cx, cy in u32.loaded] == [(24, 24), (48, 48)]
    assert (0x8888, WM_SETICON, ICON_SMALL, handle.small_hicon) in u32.messages
    assert (0x8888, WM_SETICON, ICON_BIG, handle.big_hicon) in u32.messages

    # 退出释放句柄（幂等，不重复销毁）
    expected_handles = [handle.small_hicon, handle.big_hicon]
    assert handle.destroy() == 2
    assert u32.destroyed == expected_handles
    assert handle.active is False
    assert handle.destroy() == 0


# ---------------- 4. create_shortcut.ps1 真实生成 .lnk 并回读 TargetPath / Arguments / IconLocation ----------------

@pytest.mark.skipif(sys.platform != "win32", reason="Windows WScript.Shell .lnk 测试仅限 win32")
def test_04_create_shortcut_ps1_generates_real_lnk_with_icon_and_args(tmp_path):
    fake_exe = tmp_path / "app" / "PolitePuppyNext.exe"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_bytes(b"MZ_TEST")
    fake_data = tmp_path / "custom_data"
    out_dir = tmp_path / "shortcut_out"

    script = REPO_ROOT / "scripts" / "create_shortcut.ps1"
    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-TargetExe",
            str(fake_exe),
            "-DataDir",
            str(fake_data),
            "-OutPath",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    lnk = out_dir / "礼貌小狗 Next.lnk"
    assert lnk.is_file()

    # 使用 WScript.Shell 回读真实 .lnk 属性（通过环境变量传路径，免疫用户名含单引号/空格/中文）
    inspect_cmd = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:PPN_TEST_LNK);"
        "@{TargetPath=$s.TargetPath; Arguments=$s.Arguments; WorkingDirectory=$s.WorkingDirectory; IconLocation=$s.IconLocation} | ConvertTo-Json -Compress"
    )
    import os

    env = dict(os.environ)
    env["PPN_TEST_LNK"] = str(lnk)
    read_proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", inspect_cmd],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert read_proc.returncode == 0, read_proc.stderr
    info: dict[str, Any] = json.loads(read_proc.stdout.strip())
    assert Path(info["TargetPath"]).resolve() == fake_exe.resolve()
    assert "--data-dir" in info["Arguments"] and str(fake_data) in info["Arguments"]
    assert Path(info["WorkingDirectory"]).resolve() == fake_exe.parent.resolve()
    assert info["IconLocation"].lower().endswith("polite_puppy.ico,0")


# ---------------- 5. 全量 scripts/*.ps1 BOM + LF + PS 5.1 0 解析错 + build_exe 注入 + safety.py 冻结 ----------------

def test_05_all_ps1_bom_lf_ps51_parse_and_build_script_icon_wiring():
    ps_files = sorted((REPO_ROOT / "scripts").glob("*.ps1"))
    assert len(ps_files) >= 5
    for ps in ps_files:
        raw = ps.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), f"{ps.name} 必须以 UTF-8 with BOM 保存"
        assert b"\r" not in raw, f"{ps.name} 必须使用 LF 换行"

    if sys.platform == "win32":
        check_cmd = (
            f"Get-ChildItem '{REPO_ROOT / 'scripts'}' -Filter '*.ps1' | ForEach-Object {{"
            "$t=$null;$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName,[ref]$t,[ref]$e);"
            "if($e.Count -gt 0){ Write-Output ($_.Name + ':' + $e.Count) }}"
        )
        p = subprocess.run(["powershell", "-NoProfile", "-Command", check_cmd], capture_output=True, text=True, check=False)
        assert p.returncode == 0 and p.stdout.strip() == "", f"PS 5.1 解析失败：{p.stdout} {p.stderr}"

    build_ps = (REPO_ROOT / "scripts" / "build_exe.ps1").read_text(encoding="utf-8-sig")
    assert "'--icon', $iconFile" in build_ps
    assert "polite_puppy.ico" in build_ps
    assert "assets\\icons" in build_ps

    digest = hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
    assert digest == FROZEN_SAFETY_SHA
