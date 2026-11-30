"""T0-B 皮肤管线测试：合成动图 + 注入抠图器，不依赖 rembg/numpy/网络。

覆盖打回决议 P0-1/P0-2/P1-4/P1-6/P1-7/P2-8 的回归守卫。
"""
from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

import pytest
from PIL import Image

from app.pet_shell import skin_validator
from scripts import import_sprite as imp

BG = (240, 235, 225)
HALO = (230, 225, 215)
CHAR = (200, 30, 30)
SIZE = (64, 48)
N_FRAMES = 3
CHIBI_FORMS = ("academy", "miko", "slugger")


def _char_box(i: int) -> tuple[int, int, int, int]:
    x0 = 10 + 4 * i
    return (x0, 12, x0 + 20, 28)


def _halo_box(i: int) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = _char_box(i)
    return (x0 - 1, y0 - 1, x1 + 1, y1 + 1)


def _make_bg_gif(path: Path) -> Path:
    frames = []
    for i in range(N_FRAMES):
        im = Image.new("RGB", SIZE, BG)
        px = im.load()
        x0, y0, x1, y1 = _char_box(i)
        for y in range(y0 - 1, y1 + 1):
            for x in range(x0 - 1, x1 + 1):
                if x0 <= x < x1 and y0 <= y < y1:
                    px[x, y] = CHAR
                else:
                    px[x, y] = HALO
        frames.append(im)
    frames[0].save(
        path, format="GIF", save_all=True, append_images=frames[1:],
        duration=[100] * N_FRAMES, loop=0,
    )
    return path


def _synthetic_remover(frame: Image.Image) -> Image.Image:
    out = frame.convert("RGBA")
    px = out.load()
    w, h = out.size
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if (r, g, b) == BG:
                px[x, y] = (r, g, b, 0)
            elif (r, g, b) == HALO:
                px[x, y] = (r, g, b, 120)
    return out


def _expected_tight_box() -> tuple[int, int, int, int]:
    boxes = [_halo_box(i) for i in range(N_FRAMES)]
    return (
        min(b[0] for b in boxes), min(b[1] for b in boxes),
        max(b[2] for b in boxes), max(b[3] for b in boxes),
    )


def _webp_frame_durations(path: Path) -> list[int]:
    data = path.read_bytes()
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    pos, durations = 12, []
    while pos + 8 <= len(data):
        fourcc = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        payload = data[pos + 8:pos + 8 + size]
        if fourcc == b"ANMF":
            durations.append(int.from_bytes(payload[12:15], "little"))
        pos += 8 + size + (size & 1)
    return durations


def _all_corners_alpha0(im: Image.Image) -> bool:
    rgba = im.convert("RGBA")
    w, h = rgba.size
    return all(rgba.getpixel(xy)[3] == 0 for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)))


@pytest.fixture()
def src_gif(tmp_path):
    return _make_bg_gif(tmp_path / "synthetic.gif")


def _build_valid_pack(tmp_path, src_gif) -> Path:
    pack_dir = tmp_path / "skins" / "test_pack"
    imp.import_sprite(src_gif, pack_dir, "academy_active.webp", remove_fn=_synthetic_remover)
    imp.write_skin_json(
        pack_dir, "test_pack", "测试包",
        {form: "academy_active.webp" for form in CHIBI_FORMS},
    )
    return pack_dir


# ---------- 导入管线几何 / 时长 ----------

def test_pipeline_output_webp_geometry_and_durations(tmp_path, src_gif):
    pack_dir = tmp_path / "pack"
    info = imp.import_sprite(src_gif, pack_dir, "academy_active.webp", remove_fn=_synthetic_remover)
    left, top, right, bottom = _expected_tight_box()
    assert info["bbox"] == [left, top, right, bottom]
    assert (info["width"], info["height"]) == (right - left + 2 * imp.BBOX_PAD, bottom - top + 2 * imp.BBOX_PAD)
    assert info["frames"] == N_FRAMES
    assert info["total_ms"] == 100 * N_FRAMES
    assert info["lossless"] is True

    out = pack_dir / "academy_active.webp"
    assert _webp_frame_durations(out) == [100] * N_FRAMES
    with Image.open(out) as im:
        assert im.n_frames == N_FRAMES
        for i in range(im.n_frames):
            im.seek(i)
            assert im.size == (info["width"], info["height"])
            assert _all_corners_alpha0(im)


def test_union_bbox_stable_across_frames(tmp_path, src_gif):
    pack_dir = tmp_path / "pack"
    imp.import_sprite(src_gif, pack_dir, "slugger_active.webp", remove_fn=_synthetic_remover)
    with Image.open(pack_dir / "slugger_active.webp") as im:
        sizes = set()
        for i in range(im.n_frames):
            im.seek(i)
            sizes.add(im.size)
        assert len(sizes) == 1


def test_lossy_option_still_transparent(tmp_path, src_gif):
    pack_dir = tmp_path / "pack"
    info = imp.import_sprite(
        src_gif, pack_dir, "academy_active.webp", remove_fn=_synthetic_remover, lossless=False
    )
    assert info["lossless"] is False
    with Image.open(pack_dir / "academy_active.webp") as im:
        for i in range(im.n_frames):
            im.seek(i)
            assert _all_corners_alpha0(im)


# ---------- P0-2：角色贴边仍四角透明 ----------

def test_edge_touching_sprite_corners_transparent(tmp_path):
    frames = []
    for _ in range(N_FRAMES):
        im = Image.new("RGB", SIZE, BG)
        px = im.load()
        for y in range(12, 28):
            for x in range(0, 20):  # 角色紧贴左边缘 x=0
                px[x, y] = CHAR
        frames.append(im)
    src = tmp_path / "edge.gif"
    frames[0].save(src, format="GIF", save_all=True, append_images=frames[1:], duration=[100] * N_FRAMES, loop=0)

    def remover(f):
        out = f.convert("RGBA")
        px = out.load()
        for y in range(out.size[1]):
            for x in range(out.size[0]):
                r, g, b, a = px[x, y]
                px[x, y] = (r, g, b, 0 if (r, g, b) == BG else 255)
        return out

    pack_dir = tmp_path / "pack"
    imp.import_sprite(src, pack_dir, "edge.webp", remove_fn=remover)
    with Image.open(pack_dir / "edge.webp") as im:
        for i in range(im.n_frames):
            im.seek(i)
            assert _all_corners_alpha0(im), "贴边角色经外扩画布后四角仍须透明"


# ---------- P1-4：反预乘去污染保留 alpha ----------

def test_defringe_unpremultiply_preserves_alpha():
    frame = Image.new("RGBA", (3, 1))
    frame.putpixel((0, 0), (*HALO, 120))
    frame.putpixel((1, 0), (*CHAR, 255))
    frame.putpixel((2, 0), (*BG, 0))
    out = imp.defringe(frame, BG)
    af = 120 / 255.0
    expected = tuple(
        max(0, min(255, round((HALO[c] - (1 - af) * BG[c]) / af))) for c in range(3)
    )
    p0 = out.getpixel((0, 0))
    assert p0[3] == 120, "半透明软边 alpha 必须保留，不能被吃掉"
    assert p0[:3] == expected
    assert out.getpixel((1, 0)) == (*CHAR, 255), "不透明主体不变"
    assert out.getpixel((2, 0))[3] == 0


def test_defringe_keeps_soft_edge_in_pipeline(tmp_path, src_gif):
    pack_dir = tmp_path / "pack"
    imp.import_sprite(src_gif, pack_dir, "miko_reading.webp", remove_fn=_synthetic_remover)
    left, top, _, _ = _expected_tight_box()
    with Image.open(pack_dir / "miko_reading.webp") as im:
        im.seek(0)
        rgba = im.convert("RGBA")
        x0, y0, _, _ = _char_box(0)
        halo = rgba.getpixel((x0 - 1 - left + imp.BBOX_PAD, y0 - top + imp.BBOX_PAD))
        char = rgba.getpixel((x0 + 2 - left + imp.BBOX_PAD, y0 + 2 - top + imp.BBOX_PAD))
        assert halo[3] == 120, "纸色软边 alpha 保留（P1-4 不再误杀）"
        assert char[3] == 255 and char[:3] == CHAR


# ---------- P0-1：模型来源一致 + 禁用名单 ----------

def test_forbidden_model_rejected(src_gif, tmp_path):
    with pytest.raises(imp.SpriteImportError):
        imp.check_model_allowed("bria-rmbg")
    with pytest.raises(imp.SpriteImportError):
        imp.check_model_allowed("custom-x", extra_forbidden=("custom-x",))
    with pytest.raises(imp.SpriteImportError):
        imp.import_sprite(src_gif, tmp_path / "p", "x.webp", model="bria-rmbg")
    assert imp.main(["--batch", "--model", "bria-rmbg"]) == 1


def test_resolve_batch_model_authoritative():
    assert imp.resolve_batch_model({"rembg_model": "u2net"}, "isnet-anime") == "u2net"
    assert imp.resolve_batch_model({}, "isnet-anime") == "isnet-anime"
    with pytest.raises(imp.SpriteImportError):
        imp.resolve_batch_model({"rembg_model": "bria-rmbg"}, "isnet-anime")
    with pytest.raises(imp.SpriteImportError):
        imp.resolve_batch_model({"rembg_model": "u2net", "forbidden_models": ["u2net"]}, "isnet-anime")


# ---------- 哈希 / 全透明 / 路径 ----------

def test_sha_mismatch_rejected(tmp_path, src_gif):
    with pytest.raises(imp.SpriteImportError, match="SHA-256"):
        imp.import_sprite(src_gif, tmp_path / "p", "x.webp", remove_fn=_synthetic_remover, expected_sha256="0" * 64)
    actual = hashlib.sha256(src_gif.read_bytes()).hexdigest()
    info = imp.import_sprite(src_gif, tmp_path / "p", "x.webp", remove_fn=_synthetic_remover, expected_sha256=actual)
    assert info["frames"] == N_FRAMES


def test_all_transparent_frames_rejected():
    blank = [Image.new("RGBA", SIZE, (0, 0, 0, 0)) for _ in range(2)]
    with pytest.raises(imp.SpriteImportError, match="全透明"):
        imp.union_bbox(blank)


def test_data_dir_env_priority(tmp_path, monkeypatch):
    target = tmp_path / "custom_data"
    monkeypatch.setenv("POLITE_PUPPY_DATA_DIR", str(target))
    assert imp.resolve_data_dir() == target.resolve()


def test_also_gif_export_transparent(tmp_path, src_gif):
    pack_dir = tmp_path / "pack"
    imp.import_sprite(src_gif, pack_dir, "academy_active.webp", remove_fn=_synthetic_remover, also_gif=True)
    gif = pack_dir / "academy_active.gif"
    assert gif.exists()
    with Image.open(gif) as im:
        assert "transparency" in im.info
        assert im.convert("RGBA").getpixel((0, 0))[3] == 0


# ---------- P1-7：原子写 + 形态合并 ----------

def test_write_skin_json_atomic_and_merge(tmp_path):
    pack_dir = tmp_path / "skins" / "merge_pack"
    imp.write_skin_json(pack_dir, "merge_pack", "合并包", {"academy": "a.webp"})
    manifest = pack_dir / "skin.json"
    assert not manifest.with_name("skin.json.bak").exists()
    first = manifest.read_text(encoding="utf-8")

    imp.write_skin_json(pack_dir, "merge_pack", "合并包", {"miko": "m.webp"})
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert set(data["forms"]) == {"academy", "miko"}, "单形态写入不得清空其它形态"
    bak = manifest.with_name("skin.json.bak")
    assert bak.exists() and bak.read_text(encoding="utf-8") == first
    assert not manifest.with_name("skin.json.tmp").exists()


# ---------- anchor_y：扣掉底部 pad，不写死 1.0 ----------

def test_anchor_y_compensates_bottom_pad(tmp_path, src_gif):
    pack_dir = tmp_path / "pack"
    info = imp.import_sprite(src_gif, pack_dir, "academy_active.webp", remove_fn=_synthetic_remover)
    h = info["height"]
    expected = (h - imp.BBOX_PAD) / h
    assert info["anchor_y"] == pytest.approx(expected)
    assert info["anchor_y"] < 1.0, "贴底角色锚点须扣掉底部 pad，不能写死 1.0"
    imp.write_skin_json(
        pack_dir, "p", "p", {"academy": "academy_active.webp"},
        anchors={"academy": info["anchor_y"]},
    )
    data = json.loads((pack_dir / "skin.json").read_text(encoding="utf-8"))
    assert data["forms"]["academy"]["anchor_y"] == pytest.approx(expected)


# ---------- 校验器 ----------

def test_validator_accepts_valid_pack(tmp_path, src_gif):
    result = skin_validator.validate_skin_pack(_build_valid_pack(tmp_path, src_gif))
    assert result.ok, result.errors
    assert result.pack_id == "test_pack"


def test_validator_rejects_opaque_corners(tmp_path):
    pack_dir = tmp_path / "skins" / "opaque_pack"
    pack_dir.mkdir(parents=True)
    frames = [Image.new("RGBA", SIZE, (*BG, 255)) for _ in range(2)]
    frames[0].save(pack_dir / "a.webp", format="WEBP", save_all=True, append_images=frames[1:], duration=[100, 100], loop=0, lossless=True)
    imp.write_skin_json(pack_dir, "opaque_pack", "带底包", {"academy": "a.webp"})
    result = skin_validator.validate_skin_pack(pack_dir)
    assert not result.ok and any("四角" in e for e in result.errors)


def test_validator_all_frames_checked(tmp_path):
    pack_dir = tmp_path / "skins" / "mid_pack"
    pack_dir.mkdir(parents=True)
    transparent = Image.new("RGBA", SIZE, (0, 0, 0, 0))
    middle = transparent.copy()
    middle.putpixel((0, 0), (*BG, 255))  # 仅中间帧角上不透明
    frames = [transparent, middle, transparent]
    frames[0].save(pack_dir / "a.webp", format="WEBP", save_all=True, append_images=frames[1:], duration=[100] * 3, loop=0, lossless=True)
    imp.write_skin_json(pack_dir, "mid_pack", "中间帧带底", {"academy": "a.webp"})
    result = skin_validator.validate_skin_pack(pack_dir)
    assert not result.ok and any("第 1 帧" in e for e in result.errors)


def test_validator_missing_animation_file(tmp_path, src_gif):
    pack_dir = _build_valid_pack(tmp_path, src_gif)
    (pack_dir / "academy_active.webp").unlink()
    result = skin_validator.validate_skin_pack(pack_dir)
    assert not result.ok and any("缺失" in e for e in result.errors)


def test_validator_broken_json_degrades_no_crash(tmp_path, src_gif):
    pack_dir = _build_valid_pack(tmp_path, src_gif)
    (pack_dir / "skin.json").write_text("{broken json", encoding="utf-8")
    result = skin_validator.validate_skin_pack(pack_dir)
    assert not result.ok and any("解析失败" in e for e in result.errors)


def test_validator_missing_manifest(tmp_path):
    empty = tmp_path / "skins" / "empty"
    empty.mkdir(parents=True)
    result = skin_validator.validate_skin_pack(empty)
    assert not result.ok and any("skin.json 缺失" in e for e in result.errors)


def test_validator_empty_forms_rejected(tmp_path):
    pack_dir = tmp_path / "skins" / "noforms"
    pack_dir.mkdir(parents=True)
    imp.write_skin_json(pack_dir, "noforms", "空形态", {})
    result = skin_validator.validate_skin_pack(pack_dir)
    assert not result.ok and any("forms" in e for e in result.errors)


def test_validator_single_form_pluggable(tmp_path, src_gif):
    pack_dir = tmp_path / "skins" / "solo"
    imp.import_sprite(src_gif, pack_dir, "solo.webp", remove_fn=_synthetic_remover)
    imp.write_skin_json(pack_dir, "solo", "单形态包", {"custom_form": "solo.webp"})
    result = skin_validator.validate_skin_pack(pack_dir)
    assert result.ok, f"可插拔单形态包应通过（P1-6）: {result.errors}"


def test_validator_pack_id_dir_mismatch_warns(tmp_path, src_gif):
    pack_dir = _build_valid_pack(tmp_path, src_gif)
    manifest = pack_dir / "skin.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["pack_id"] = "other_id"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    result = skin_validator.validate_skin_pack(pack_dir)
    assert result.warnings and any("不一致" in w for w in result.warnings)


# ---------- T3-F C：skin.json 契约字段 canvas / anchor_convention / render_mode ----------

def test_skin_json_declares_canvas_and_anchor_convention(tmp_path, src_gif):
    pack_dir = tmp_path / "skins" / "contract_pack"
    info = imp.import_sprite(src_gif, pack_dir, "academy_active.webp", remove_fn=_synthetic_remover)
    imp.write_skin_json(
        pack_dir, "contract_pack", "契约包", {"academy": "academy_active.webp"},
        anchors={"academy": info["anchor_y"]},
    )
    data = json.loads((pack_dir / "skin.json").read_text(encoding="utf-8"))
    assert data["schema_version"] == 1, "纯新增字段，schema_version 不变"
    assert data["anchor_convention"] == "top_origin"
    assert data["render_mode"] == "native_pixels"
    assert data["forms"]["academy"]["canvas"] == [info["width"], info["height"]]
    assert skin_validator.validate_skin_pack(pack_dir).ok
    # canvas 与实物不符必须 error（M3 接壳防 fit-to-box 跳变）
    data["forms"]["academy"]["canvas"] = [info["width"] + 1, info["height"]]
    (pack_dir / "skin.json").write_text(json.dumps(data), encoding="utf-8")
    bad = skin_validator.validate_skin_pack(pack_dir)
    assert not bad.ok and any("canvas" in e and "不符" in e for e in bad.errors)


def test_validator_anchor_and_render_mode_contract(tmp_path, src_gif):
    pack_dir = _build_valid_pack(tmp_path, src_gif)
    manifest = pack_dir / "skin.json"
    base = json.loads(manifest.read_text(encoding="utf-8"))
    # anchor_convention 缺失 → warning 不 error（存量包兼容）
    d = dict(base); d.pop("anchor_convention")
    manifest.write_text(json.dumps(d), encoding="utf-8")
    r = skin_validator.validate_skin_pack(pack_dir)
    assert r.ok and any("anchor_convention" in w for w in r.warnings)
    # anchor_convention 存在但非 top_origin → error
    d = dict(base); d["anchor_convention"] = "bottom_origin"
    manifest.write_text(json.dumps(d), encoding="utf-8")
    r = skin_validator.validate_skin_pack(pack_dir)
    assert not r.ok and any("anchor_convention" in e for e in r.errors)
    # render_mode 非 native_pixels → warning
    d = dict(base); d["render_mode"] = "fit_to_box"
    manifest.write_text(json.dumps(d), encoding="utf-8")
    r = skin_validator.validate_skin_pack(pack_dir)
    assert r.ok and any("render_mode" in w for w in r.warnings)


# ---------- 红线：puppy_agent 零污染 ----------

def test_import_does_not_touch_puppy_agent(tmp_path, src_gif):
    agent_dir = imp.REPO_ROOT / "puppy_agent"
    before = {str(p.relative_to(agent_dir)): hashlib.sha256(p.read_bytes()).hexdigest() for p in agent_dir.rglob("*") if p.is_file()}
    _build_valid_pack(tmp_path, src_gif)
    after = {str(p.relative_to(agent_dir)): hashlib.sha256(p.read_bytes()).hexdigest() for p in agent_dir.rglob("*") if p.is_file()}
    assert before == after

# ---------- 材料包布局兼容（扁平 / 规范） ----------

def test_locate_sprite_map_accepts_both_layouts(tmp_path):
    """材料包有两种合法布局：SPRITE_MAP.json 在根目录，或在 01_新立绘原始动图/ 下。

    导入器必须都能找到，否则用户按材料包 README 的规范结构解压后，批量导入直接报错。
    """
    flat = tmp_path / "flat"
    flat.mkdir()
    (flat / "SPRITE_MAP.json").write_text('{"sprites": []}', encoding="utf-8")
    assert imp.locate_sprite_map(flat) == flat / "SPRITE_MAP.json"

    nested = tmp_path / "nested"
    (nested / "01_新立绘原始动图").mkdir(parents=True)
    (nested / "01_新立绘原始动图" / "SPRITE_MAP.json").write_text('{"sprites": []}', encoding="utf-8")
    assert imp.locate_sprite_map(nested) == nested / "01_新立绘原始动图" / "SPRITE_MAP.json"

    with pytest.raises(imp.SpriteImportError):
        imp.locate_sprite_map(tmp_path / "empty")


# ---------- 材料包布局兼容（扁平 / 规范） ----------

def test_locate_sprite_map_accepts_both_layouts(tmp_path):
    """材料包有两种合法布局：SPRITE_MAP.json 在根目录，或在 01_新立绘原始动图/ 下。

    导入器必须都能找到，否则用户按材料包 README 的规范结构解压后，批量导入直接报错。
    """
    flat = tmp_path / "flat"
    flat.mkdir()
    (flat / "SPRITE_MAP.json").write_text('{"sprites": []}', encoding="utf-8")
    assert imp.locate_sprite_map(flat) == flat / "SPRITE_MAP.json"

    nested = tmp_path / "nested"
    (nested / "01_新立绘原始动图").mkdir(parents=True)
    (nested / "01_新立绘原始动图" / "SPRITE_MAP.json").write_text('{"sprites": []}', encoding="utf-8")
    assert imp.locate_sprite_map(nested) == nested / "01_新立绘原始动图" / "SPRITE_MAP.json"

    with pytest.raises(imp.SpriteImportError):
        imp.locate_sprite_map(tmp_path / "empty")
