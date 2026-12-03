"""AG-1 · M3 真 GUI 桥接层、PNG 皮肤校验、持久化切换与无头 CLI 隔离测试。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

from PIL import Image

from app.commitments import extract as c_extract
from app.commitments import store as c_store
from app.core import config, db, paths
from app.pet_shell import hotkeys
from app.pet_shell.bridge import PetBridge
from app.pet_shell.skin_validator import validate_skin_pack
from app.pet_shell.win32_hotkey import SingleInstanceMutex, parse_win32_hotkey


def _make_transparent_png(path: Path, size: tuple[int, int] = (32, 32), color=(40, 120, 220, 255)) -> None:
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    for x in range(8, size[0] - 8):
        for y in range(8, size[1] - 8):
            im.putpixel((x, y), color)
    im.save(path, format="PNG")


def _make_transparent_webp(path: Path, size: tuple[int, int] = (32, 32), color=(220, 90, 60, 255)) -> None:
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    for x in range(8, size[0] - 8):
        for y in range(8, size[1] - 8):
            im.putpixel((x, y), color)
    im.save(path, format="WEBP", lossless=True)


def _setup_two_packs(data_dir: Path) -> None:
    skins = data_dir / "skins"
    # 1. 新皮 chibi_desk_v4 (.webp)
    new_dir = skins / "chibi_desk_v4"
    new_dir.mkdir(parents=True, exist_ok=True)
    new_forms = {}
    for form in ("academy", "miko", "slugger"):
        fn = f"{form}_active.webp"
        _make_transparent_webp(new_dir / fn)
        new_forms[form] = {"idle": fn, "working": fn, "scale": 1.0, "anchor_y": 1.0, "canvas": [32, 32]}
    (new_dir / "skin.json").write_text(
        json.dumps({
            "schema_version": 1,
            "pack_id": "chibi_desk_v4",
            "display_name": "新动图",
            "anchor_convention": "top_origin",
            "render_mode": "native_pixels",
            "forms": new_forms,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 2. 旧皮 classic_v29 (.png)
    old_dir = skins / "classic_v29"
    old_dir.mkdir(parents=True, exist_ok=True)
    old_forms = {}
    for form in ("academy", "miko", "slugger"):
        fn_idle = f"{form}_front.png"
        fn_work = f"{form}_side.png"
        _make_transparent_png(old_dir / fn_idle)
        _make_transparent_png(old_dir / fn_work)
        old_forms[form] = {"idle": fn_idle, "working": fn_work, "scale": 1.0, "anchor_y": 1.0, "canvas": [32, 32]}
    (old_dir / "skin.json").write_text(
        json.dumps({
            "schema_version": 1,
            "pack_id": "classic_v29",
            "display_name": "经典三形态",
            "anchor_convention": "top_origin",
            "render_mode": "native_pixels",
            "forms": old_forms,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ---------------- 1. PNG 皮肤校验与透明门禁不放宽 ----------------

def test_png_pack_validated_and_opaque_png_rejected(tmp_path):
    _setup_two_packs(tmp_path)
    assert validate_skin_pack(tmp_path / "skins" / "classic_v29").ok is True
    assert validate_skin_pack(tmp_path / "skins" / "chibi_desk_v4").ok is True

    # 四角不透明的 PNG 仍必须被拒绝，绝不放宽门禁
    bad = tmp_path / "skins" / "bad_png"
    bad.mkdir(parents=True)
    Image.new("RGBA", (32, 32), (200, 200, 200, 255)).save(bad / "a.png", format="PNG")
    (bad / "skin.json").write_text(
        json.dumps({
            "schema_version": 1,
            "pack_id": "bad_png",
            "display_name": "带底色PNG",
            "anchor_convention": "top_origin",
            "render_mode": "native_pixels",
            "forms": {"academy": {"idle": "a.png", "working": "a.png", "canvas": [32, 32]}},
        }),
        encoding="utf-8",
    )
    res = validate_skin_pack(bad)
    assert res.ok is False
    assert any("不透明像素" in e for e in res.errors)


# ---------------- 2. 双皮肤切换 + 单形态混搭 + config.json 持久化重启恢复 ----------------

def test_skin_switch_mix_persists_across_restart_and_uses_data_uri(tmp_path):
    # 使用含中文目录名验证中文路径下无 file:// 依赖
    data_dir = tmp_path / "中文数据目录"
    _setup_two_packs(data_dir)

    b1 = PetBridge(data_dir)
    assert b1.get_state()["active_pack"] == "chibi_desk_v4"
    assert b1.get_state()["frame_src"].startswith("data:image/webp;base64,")

    # 整套切到 classic_v29
    r1 = b1.switch_skin("classic_v29")
    assert r1["ok"] is True
    assert r1["state"]["active_pack"] == "classic_v29"
    assert r1["state"]["frame_src"].startswith("data:image/png;base64,")
    assert not r1["state"]["frame_src"].startswith("file://")

    # 切回 chibi_desk_v4，再把 miko 单形态混搭为 classic_v29
    assert b1.switch_skin("chibi_desk_v4")["ok"] is True
    r_mix = b1.mix_form("miko", "classic_v29")
    assert r_mix["ok"] is True
    assert r_mix["state"]["overrides"] == {"miko": "classic_v29"}

    # 检查 config.json 已原子持久化
    persisted = config.load_config(paths.config_path(data_dir))
    assert persisted["skin"]["active_pack"] == "chibi_desk_v4"
    assert persisted["skin"]["overrides"] == {"miko": "classic_v29"}

    # 模拟进程重启：新建 PetBridge 应自动恢复主包与单形态混搭
    b2 = PetBridge(data_dir)
    st2 = b2.get_state()
    assert st2["active_pack"] == "chibi_desk_v4"
    assert st2["overrides"] == {"miko": "classic_v29"}
    assert b2.get_frame_data_uri("miko", "idle").startswith("data:image/png;base64,")
    assert b2.get_frame_data_uri("academy", "idle").startswith("data:image/webp;base64,")


# ---------------- 3. GUI Bridge：日报读取 / read_in_pet / 干跑预览 / 验包 / 承诺 ----------------

def test_bridge_report_read_mark_and_dry_preview(tmp_path):
    data_dir = tmp_path / "ud"
    _setup_two_packs(data_dir)
    bridge = PetBridge(data_dir)

    # 先写入一条正式日报记录与文件
    reports_dir = data_dir / "reports"
    (reports_dir / "2026-12-02.md").write_text("# 2026-12-02 正式日报\n\n一切正常。\n", encoding="utf-8")
    conn = db.init_db(paths.db_path(data_dir))
    try:
        with db.write_tx(conn):
            conn.execute(
                "INSERT INTO daily_reports(report_date, status, read_in_pet) VALUES('2026-12-02', 'generated', 0)"
            )
    finally:
        conn.close()

    rep = bridge.get_latest_report(mark_read=True)
    assert rep["found"] is True
    assert rep["kind"] == "formal"
    assert rep["read_marked"] is True
    assert "一切正常" in rep["content"]

    conn = db.init_db(paths.db_path(data_dir))
    try:
        row = conn.execute("SELECT read_in_pet FROM daily_reports WHERE report_date='2026-12-02'").fetchone()
        assert row["read_in_pet"] == 1
    finally:
        conn.close()

    # 干跑预览不静音死人开关
    prev = bridge.run_dry_preview()
    assert prev["ok"] is True
    assert prev["health"]["alert"] is True


def test_bridge_verify_zip_and_commitments_and_window_rect(tmp_path):
    data_dir = tmp_path / "ud"
    _setup_two_packs(data_dir)
    bridge = PetBridge(data_dir)

    # 构造一个最小无 evidence 的 .zip 交付包 → 应安全判定 undetermined 并入库
    sample_zip = tmp_path / "demo_pkg.zip"
    with zipfile.ZipFile(sample_zip, "w") as zf:
        zf.writestr("hello.txt", "world")

    vres = bridge.verify_file(str(sample_zip))
    assert vres["ok"] is True
    assert vres["result"]["verdict"] == "undetermined"
    assert len(bridge.list_verifications()) == 1

    # 非 .zip 文件应被安全拒绝
    txt = tmp_path / "not_zip.txt"
    txt.write_text("hi", encoding="utf-8")
    bad_v = bridge.verify_file(str(txt))
    assert bad_v["ok"] is False

    # 承诺账本读写
    conn = db.init_db(paths.db_path(data_dir))
    try:
        c_store.upsert(
            conn,
            c_extract.Commitment(
                summary="周五前发送报价单",
                due_at="2026-12-05",
                due_basis="周五前",
                source_date="2026-12-02",
                confidence=0.9,
                message_id="<msg-1@example.com>",
            ),
        )
    finally:
        conn.close()
    cm = bridge.list_commitments()
    assert len(cm["open"]) == 1
    cid = cm["open"][0]["id"]
    assert bridge.set_commitment_status(cid, "done")["ok"] is True
    assert len(bridge.list_commitments()["open"]) == 0

    # 窗口坐标记忆（跑出屏幕外会被 keep_visible 拉回）
    saved = bridge.save_window_rect("panel", -5000, -5000, 900, 600)
    assert saved["ok"] is True
    assert saved["rect"][0] >= 0 and saved["rect"][1] >= 0


# ---------------- 4. Win32 热键解析、单实例互斥体与无头 CLI 隔离 ----------------

def test_win32_hotkey_parse_all_candidates_and_mutex():
    for combo in hotkeys.CANDIDATES:
        mods, vk = parse_win32_hotkey(combo)
        assert mods > 0 and vk > 0

    name = r"Local\PolitePuppyNext.TestMutex." + hashlib.md5(b"ag1").hexdigest()[:8]
    m1 = SingleInstanceMutex(name)
    m2 = SingleInstanceMutex(name)
    try:
        assert m1.acquire() is True
        if sys.platform == "win32":
            assert m2.acquire() is False
            assert m2.already_running is True
    finally:
        m2.release()
        m1.release()


def test_headless_cli_does_not_import_gui_deps(tmp_path):
    """无头 CLI 绝不能因引入 pywebview/pystray 而加载 GUI 模块。"""
    repo = Path(__file__).resolve().parents[1]
    code = (
        "import sys; from app import main; "
        "rc = main.main(['--version']); "
        "assert rc == 0; "
        "assert 'webview' not in sys.modules and 'pystray' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
