"""M3 壳层内核测试：八向缩放几何、双屏不丢窗、热键回退、皮肤热替换/混搭/降级。

这些都是"手拖一下看着还行"最容易漏掉的逻辑，因此全部落成断言，不依赖人眼与 GUI 依赖。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.pet_shell import geometry as geo
from app.pet_shell import hotkeys
from app.pet_shell.state import SkinSession

# ---------------- 几何：八向缩放 ----------------

def test_resize_east_only_changes_width():
    r = geo.Rect(100, 100, 300, 300)
    assert geo.resize(r, "e", 50, 999).as_tuple() == (100, 100, 350, 300)


def test_resize_west_keeps_right_edge_fixed():
    r = geo.Rect(100, 100, 300, 300)
    out = geo.resize(r, "w", -50, 0)   # 向左拖 50：变宽
    assert out.right == r.right, "拖左边时右边必须不动"
    assert out.w == 350 and out.x == 50


def test_resize_north_keeps_bottom_edge_fixed():
    r = geo.Rect(100, 100, 300, 300)
    out = geo.resize(r, "n", 0, -40)   # 向上拖 40：变高
    assert out.bottom == r.bottom, "拖上边时下边必须不动"
    assert out.h == 340 and out.y == 60


def test_resize_south_grows_downwards():
    r = geo.Rect(100, 100, 300, 300)
    assert geo.resize(r, "s", 0, 40).as_tuple() == (100, 100, 300, 340)


def test_resize_corners_move_both_axes():
    r = geo.Rect(100, 100, 300, 300)
    out = geo.resize(r, "nw", -20, -20)
    assert out.as_tuple() == (80, 80, 320, 320)


@pytest.mark.parametrize("edge", ["e", "w", "n", "s", "ne", "nw", "se", "sw"])
def test_every_edge_respects_min_size(edge):
    r = geo.Rect(500, 500, 300, 300)
    out = geo.resize(r, edge, -10000, -10000)
    assert out.w >= geo.MIN_WIDTH and out.h >= geo.MIN_HEIGHT


def test_resize_rejects_bad_edge():
    with pytest.raises(ValueError):
        geo.resize(geo.Rect(0, 0, 300, 300), "x", 1, 1)


# ---------------- 几何：双屏不丢窗 ----------------

PRIMARY = geo.Rect(0, 0, 1920, 1080)
SECOND = geo.Rect(1920, 0, 1280, 1024)


def test_window_inside_primary_is_untouched():
    r = geo.Rect(100, 100, 300, 300)
    assert geo.keep_visible(r, [PRIMARY]) == r


def test_window_off_screen_is_pulled_back():
    r = geo.Rect(-5000, -5000, 300, 300)
    out = geo.keep_visible(r, [PRIMARY])
    assert geo.is_visible(out, [PRIMARY]), "丢到屏幕外必须被拉回可见区"
    assert out.w == 300 and out.h == 300, "拉回不应改变尺寸"


def test_window_straddling_edge_is_untouched():
    r = geo.Rect(-100, 500, 300, 300)   # 左边缘外露 100px，仍可见
    assert geo.keep_visible(r, [PRIMARY, SECOND]) == r


def test_window_on_second_monitor_is_untouched():
    r = geo.Rect(2000, 100, 300, 300)
    assert geo.keep_visible(r, [PRIMARY, SECOND]) == r


def test_window_lost_after_monitor_unplugged_is_rescued():
    r = geo.Rect(2200, 100, 300, 300)   # 原先在副屏上
    out = geo.keep_visible(r, [PRIMARY])  # 副屏拔掉
    assert geo.is_visible(out, [PRIMARY])


def test_pick_monitor_returns_majority_screen():
    assert geo.pick_monitor(geo.Rect(2000, 100, 300, 300), [PRIMARY, SECOND]) == 1
    assert geo.pick_monitor(geo.Rect(100, 100, 300, 300), [PRIMARY, SECOND]) == 0


def test_clamp_size_bounds():
    out = geo.clamp_size(geo.Rect(0, 0, 99999, 10), (1920, 1080))
    assert out.w == 1920 and out.h == geo.MIN_HEIGHT


# ---------------- 热键回退 ----------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("ctrl+alt+space", "Ctrl+Alt+Space"),
        ("CTRL + ALT + SPACE", "Ctrl+Alt+Space"),
        ("shift+ctrl+p", "Ctrl+Shift+P"),
        ("alt+`", "Alt+`"),
    ],
)
def test_hotkey_normalize(raw, expected):
    assert hotkeys.normalize(raw) == expected


@pytest.mark.parametrize("bad", ["", "space", "Ctrl", "Ctrl+A+B"])
def test_hotkey_normalize_rejects_invalid(bad):
    with pytest.raises(ValueError):
        hotkeys.normalize(bad)


def test_hotkey_uses_requested_when_available():
    res = hotkeys.resolve("Ctrl+Alt+Space", lambda c: True)
    assert res.hotkey == "Ctrl+Alt+Space" and res.degraded is False and res.ok


def test_hotkey_falls_back_when_taken():
    taken = {"Ctrl+Alt+Space"}
    res = hotkeys.resolve("Ctrl+Alt+Space", lambda c: c not in taken)
    assert res.hotkey == "Ctrl+Shift+Space", "默认键被占用必须按候选顺序降级"
    assert res.degraded is True
    assert res.tried[:2] == ["Ctrl+Alt+Space", "Ctrl+Shift+Space"]


def test_hotkey_all_taken_returns_none_not_crash():
    res = hotkeys.resolve(None, lambda c: False)
    assert res.hotkey is None and res.ok is False


def test_hotkey_probe_exception_counts_as_unavailable():
    def boom(combo):
        raise OSError("RegisterHotKey failed")
    res = hotkeys.resolve("Ctrl+Alt+Space", boom)
    assert res.hotkey is None


# ---------------- 皮肤会话：热替换 / 混搭 / 降级 ----------------

def _make_pack(root: Path, pack_id: str, forms: dict[str, tuple[str, str]]) -> Path:
    d = root / pack_id
    d.mkdir(parents=True)
    (d / "skin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pack_id": pack_id,
                "display_name": pack_id,
                "anchor_convention": "top_origin",
                "render_mode": "native_pixels",
                "forms": {
                    f: {"idle": i, "working": w, "scale": 1.0, "anchor_y": 0.99, "canvas": [400, 360]}
                    for f, (i, w) in forms.items()
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for _, (i, w) in forms.items():
        for name in (i, w):
            (d / name).write_bytes(b"RIFF0000WEBP")   # 只需存在且后缀合法
    return d


@pytest.fixture()
def skins(tmp_path):
    root = tmp_path / "skins"
    _make_pack(root, "chibi_desk_v4", {
        "academy": ("academy_active.webp", "academy_active.webp"),
        "miko": ("miko_reading.webp", "miko_reading.webp"),
        "slugger": ("slugger_active.webp", "slugger_active.webp"),
    })
    _make_pack(root, "classic_v29", {
        "academy": ("a_idle.webp", "a_work.webp"),
        "miko": ("m_idle.webp", "m_work.webp"),
        "slugger": ("s_idle.webp", "s_work.webp"),
    })
    return root


def test_session_loads_all_packs(skins):
    s = SkinSession.load(skins)
    assert set(s.packs) == {"chibi_desk_v4", "classic_v29"}
    assert s.active_pack == "chibi_desk_v4" and s.active_form


def test_hot_swap_takes_effect_without_restart(skins):
    """整套热替换：同一个会话对象，切换后 resolve 立即指向新包（模拟下一帧重绘）。"""
    s = SkinSession.load(skins)
    before = s.resolve("academy")
    assert before.name == "academy_active.webp"
    assert s.switch_pack("classic_v29") is True
    after = s.resolve("academy")
    assert after.name == "a_idle.webp" and after.parent.name == "classic_v29"
    assert s.warnings == [], "正常切换不应产生告警"


def test_switch_to_unknown_pack_keeps_current(skins):
    s = SkinSession.load(skins)
    assert s.switch_pack("nope") is False
    assert s.active_pack == "chibi_desk_v4"
    assert any("未装载" in w for w in s.warnings)


def test_mix_single_form_only(skins):
    """单形态混搭：只把 miko 换成旧皮，其余仍是新皮。"""
    s = SkinSession.load(skins)
    assert s.mix("miko", "classic_v29") is True
    assert s.resolve("miko").parent.name == "classic_v29"
    assert s.resolve("academy").parent.name == "chibi_desk_v4"
    s.clear_mix("miko")
    assert s.resolve("miko").parent.name == "chibi_desk_v4"


def test_mix_rejects_form_missing_in_target(skins):
    s = SkinSession.load(skins)
    assert s.mix("unknown_form", "classic_v29") is False
    assert s.overrides == {}


def test_missing_asset_degrades_to_other_state(skins):
    s = SkinSession.load(skins)
    (skins / "chibi_desk_v4" / "academy_active.webp").unlink()
    out = s.resolve("academy", "idle")
    assert out is None or out.is_file()
    assert any("缺失" in w for w in s.warnings), "缺文件必须记账并降级，不能静默"


def test_broken_json_is_skipped_not_fatal(tmp_path):
    root = tmp_path / "skins"
    bad = root / "broken"
    bad.mkdir(parents=True)
    (bad / "skin.json").write_text("{ this is not json", encoding="utf-8")
    _make_pack(root, "chibi_desk_v4", {"miko": ("m.webp", "m.webp")})
    s = SkinSession.load(root)
    assert "broken" not in s.packs
    assert s.active_pack == "chibi_desk_v4"
    assert any("不可读" in w for w in s.warnings)


def test_empty_root_degrades_to_builtin(tmp_path):
    s = SkinSession.load(tmp_path / "nothing_here")
    assert s.active_pack is None and s.resolve("academy") is None
    assert s.warnings, "无皮肤时必须留下告警，供壳层回退内置形态"


def test_import_pack_accepts_valid_dir(skins, tmp_path):
    src = _make_pack(tmp_path / "incoming", "new_pack", {"miko": ("x.webp", "y.webp")})
    s = SkinSession.load(skins)
    assert s.import_pack(src) == "new_pack"
    assert "new_pack" in s.packs


def test_import_pack_refuses_existing_without_replace(skins, tmp_path):
    src = _make_pack(tmp_path / "incoming", "chibi_desk_v4", {"miko": ("x.webp", "y.webp")})
    s = SkinSession.load(skins)
    assert s.import_pack(src) is None
    assert any("已存在" in w for w in s.warnings)


def test_import_pack_rejects_dir_without_manifest(skins, tmp_path):
    src = tmp_path / "junk"
    src.mkdir()
    (src / "readme.txt").write_text("nope", encoding="utf-8")
    s = SkinSession.load(skins)
    assert s.import_pack(src) is None


# ---------------- 壳层骨架（无 GUI 依赖也能跑） ----------------

from app.pet_shell.shell import GuiProbe, PetShell  # noqa: E402


def test_shell_degrades_headless_without_gui(skins):
    s = PetShell(skins, gui=GuiProbe(webview=False, tray=False))
    assert s.headless is True
    info = s.start()
    assert info["started"] is False and info["degraded"] is True
    assert "pywebview" in info["reason"]
    assert s.current_frame() is not None, "无头模式下皮肤状态仍应可用"


def test_shell_starts_when_gui_present(skins):
    s = PetShell(skins, gui=GuiProbe(webview=True, tray=True))
    assert s.headless is False
    info = s.start()
    assert info["started"] is True and len(info["window"]) == 4


def test_shell_drag_respects_min_size_and_screen(skins):
    s = PetShell(skins, gui=GuiProbe(False, False), window=geo.Rect(100, 100, 400, 400))
    out = s.on_drag("nw", 9999, 9999)
    assert out.w >= geo.MIN_WIDTH and out.h >= geo.MIN_HEIGHT
    assert geo.is_visible(out, s.monitors)


def test_shell_rescues_window_after_monitor_removed(skins):
    dual = [geo.Rect(0, 0, 1920, 1080), geo.Rect(1920, 0, 1280, 1024)]
    s = PetShell(skins, gui=GuiProbe(False, False), monitors=dual, window=geo.Rect(2200, 200, 400, 400))
    assert geo.pick_monitor(s.window, dual) == 1
    s.on_monitors_changed([geo.Rect(0, 0, 1920, 1080)])
    assert geo.is_visible(s.window, s.monitors), "副屏拔掉后窗口必须被拉回主屏"


def test_shell_drop_pack_and_switch(skins, tmp_path):
    src = _make_pack(tmp_path / "incoming", "dropped_pack", {"miko": ("m.webp", "m.webp")})
    s = PetShell(skins, gui=GuiProbe(False, False))
    assert s.on_drop_pack(src) == "dropped_pack"
    assert s.switch_skin("dropped_pack") is True
    assert s.skin.active_pack == "dropped_pack"


def test_shell_describe_reports_hotkey_degradation(skins):
    s = PetShell(skins, gui=GuiProbe(False, False), hotkey_probe=lambda c: c != hotkeys.DEFAULT_HOTKEY)
    info = s.describe()
    assert info["hotkey"] == "Ctrl+Shift+Space" and info["hotkey_degraded"] is True
    assert info["skin"]["active_pack"] == "chibi_desk_v4"


# ---------------- 壳层骨架（无 GUI 依赖也能跑） ----------------

from app.pet_shell.shell import GuiProbe, PetShell  # noqa: E402


def test_shell_degrades_headless_without_gui(skins):
    s = PetShell(skins, gui=GuiProbe(webview=False, tray=False))
    assert s.headless is True
    info = s.start()
    assert info["started"] is False and info["degraded"] is True
    assert "pywebview" in info["reason"]
    assert s.current_frame() is not None, "无头模式下皮肤状态仍应可用"


def test_shell_starts_when_gui_present(skins):
    s = PetShell(skins, gui=GuiProbe(webview=True, tray=True))
    assert s.headless is False
    info = s.start()
    assert info["started"] is True and len(info["window"]) == 4


def test_shell_drag_respects_min_size_and_screen(skins):
    s = PetShell(skins, gui=GuiProbe(False, False), window=geo.Rect(100, 100, 400, 400))
    out = s.on_drag("nw", 9999, 9999)
    assert out.w >= geo.MIN_WIDTH and out.h >= geo.MIN_HEIGHT
    assert geo.is_visible(out, s.monitors)


def test_shell_rescues_window_after_monitor_removed(skins):
    dual = [geo.Rect(0, 0, 1920, 1080), geo.Rect(1920, 0, 1280, 1024)]
    s = PetShell(skins, gui=GuiProbe(False, False), monitors=dual, window=geo.Rect(2200, 200, 400, 400))
    assert geo.pick_monitor(s.window, dual) == 1
    s.on_monitors_changed([geo.Rect(0, 0, 1920, 1080)])
    assert geo.is_visible(s.window, s.monitors), "副屏拔掉后窗口必须被拉回主屏"


def test_shell_drop_pack_and_switch(skins, tmp_path):
    src = _make_pack(tmp_path / "incoming", "dropped_pack", {"miko": ("m.webp", "m.webp")})
    s = PetShell(skins, gui=GuiProbe(False, False))
    assert s.on_drop_pack(src) == "dropped_pack"
    assert s.switch_skin("dropped_pack") is True
    assert s.skin.active_pack == "dropped_pack"


def test_shell_describe_reports_hotkey_degradation(skins):
    s = PetShell(skins, gui=GuiProbe(False, False), hotkey_probe=lambda c: c != hotkeys.DEFAULT_HOTKEY)
    info = s.describe()
    assert info["hotkey"] == "Ctrl+Shift+Space" and info["hotkey_degraded"] is True
    assert info["skin"]["active_pack"] == "chibi_desk_v4"
