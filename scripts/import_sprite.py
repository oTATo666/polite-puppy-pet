"""离线立绘导入：GIF 逐帧 -> rembg(isnet-anime) 去底 -> 反预乘去污染 -> 联合 bbox 裁边
-> 外扩透明画布 -> 32-bit RGBA 动画 WebP + skin.json（原子写、可插拔形态）。

运行环境：独立工具 venv（E:/polite_puppy_next_tools/.venv-sprite，含 rembg/onnxruntime/numpy/Pillow）。
主程序 venv 不装 rembg/numpy；测试通过 remove_fn 注入合成抠图器，defringe 走无 numpy 回退。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Callable

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_MODEL = "isnet-anime"
FALLBACK_MODEL = "u2net"
FORBIDDEN_MODELS = frozenset({"bria-rmbg"})

BBOX_PAD = 4
ALPHA_BBOX_THRESHOLD = 8

# 工作区布局：<workspace>/repo、<workspace>/materials、<workspace>/tools/models
WORKSPACE_ROOT = REPO_ROOT.parent
DEFAULT_MATERIALS = Path(os.environ.get("PPN_MATERIALS_DIR") or (WORKSPACE_ROOT / "materials"))
MODELS_DIR = WORKSPACE_ROOT / "tools" / "models"

# 材料包有两种合法布局：扁平（SPRITE_MAP.json 在根）与规范（在 01_新立绘原始动图/ 下）
MATERIAL_SUBDIRS = ("", "01_新立绘原始动图")


def locate_sprite_map(materials_dir: Path) -> Path:
    """定位 SPRITE_MAP.json，兼容扁平与规范两种材料包布局。"""
    for sub in MATERIAL_SUBDIRS:
        cand = (materials_dir / sub / "SPRITE_MAP.json") if sub else (materials_dir / "SPRITE_MAP.json")
        if cand.is_file():
            return cand
    raise SpriteImportError(
        f"未找到 SPRITE_MAP.json（已尝试根目录与 {'/'.join(s for s in MATERIAL_SUBDIRS if s)}）：{materials_dir}"
    )


class SpriteImportError(RuntimeError):
    pass


def resolve_data_dir() -> Path:
    env = os.environ.get("POLITE_PUPPY_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()
    sibling = REPO_ROOT.parent / "user_data"
    if sibling.is_dir():
        return sibling.resolve()
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return (base / "PolitePuppyNext").resolve()


def check_model_allowed(model: str, extra_forbidden: tuple[str, ...] = ()) -> None:
    banned = FORBIDDEN_MODELS | frozenset(extra_forbidden)
    if model in banned:
        raise SpriteImportError(f"模型 {model} 被禁止（商用受限或材料包声明禁用）；允许 isnet-anime / u2net")


def resolve_batch_model(sprite_map: dict, cli_model: str) -> str:
    """批量模式以 SPRITE_MAP.json 的 rembg_model 为准（缺省回退 CLI/默认）。

    校验与实际执行使用同一个模型，杜绝『校验 map 值、执行 CLI 值』的静默错位（P0-1）。
    CLI 模型与 map 模型都要过禁用名单（含 map 的 forbidden_models）。
    """
    extra = tuple(sprite_map.get("forbidden_models", []))
    effective = sprite_map.get("rembg_model") or cli_model
    check_model_allowed(cli_model, extra)
    check_model_allowed(effective, extra)
    return effective


def extract_gif_frames(path: Path) -> tuple[list[Image.Image], list[int]]:
    frames: list[Image.Image] = []
    durations: list[int] = []
    with Image.open(path) as im:
        for i in range(im.n_frames):
            im.seek(i)
            durations.append(int(im.info.get("duration", 100)))
            # .copy() 显式物化每帧，独立于 GIF 帧缓冲（P1-5：已实测三张均整帧重绘）
            frames.append(im.convert("RGBA").copy())
    return frames, durations


def _ensure_model_home() -> None:
    """把 U2NET_HOME 指到工作区内的权重目录，避免 rembg 去 ~/.u2net 重新下载 176MB。

    rembg 只认 U2NET_HOME（默认 ~/.u2net），不认自定义 models 目录；这里仅在
    权重确实存在时才设置，找不到就保持默认，让 rembg 自行报错而不是静默拉网。
    """
    target = MODELS_DIR / f"{DEFAULT_MODEL}.onnx"
    if target.is_file() and not os.environ.get("U2NET_HOME"):
        os.environ["U2NET_HOME"] = str(MODELS_DIR)


def make_rembg_remover(model: str = DEFAULT_MODEL) -> Callable[[Image.Image], Image.Image]:
    check_model_allowed(model)
    _ensure_model_home()
    try:
        from rembg import new_session, remove
    except ImportError as exc:
        raise SpriteImportError(
            "rembg 未安装：请在独立工具 venv (<workspace>/tools/.venv-sprite) 中运行本脚本"
        ) from exc
    session = new_session(model)

    def _remove(frame: Image.Image) -> Image.Image:
        return remove(frame, session=session).convert("RGBA")

    return _remove


def estimate_bg_color(frames: list[Image.Image]) -> tuple[int, int, int]:
    first = frames[0]
    w, h = first.size
    samples = [first.getpixel(xy)[:3] for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))]
    return tuple(sum(c[i] for c in samples) // len(samples) for i in range(3))  # type: ignore[return-value]


def _clip8(v: float) -> int:
    return max(0, min(255, int(round(v))))


def defringe(frame: Image.Image, bg_color: tuple[int, int, int]) -> Image.Image:
    """反预乘去污染：C_fg=(C-(1-a)·bg)/a，保留 alpha（P1-4）。

    只改半透明像素的 RGB 以去除纸底色渗透，软边/投影/书本边缘的 alpha 不被吃掉。
    工具 venv 有 numpy 走向量化快路径；主 venv 无 numpy 走同数学的逐像素回退。
    """
    try:
        import numpy as np
    except ImportError:
        return _defringe_fallback(frame, bg_color)

    arr = np.asarray(frame, dtype=np.float32)
    rgb = arr[..., :3]
    a = arr[..., 3:4] / 255.0
    bg = np.asarray(bg_color, dtype=np.float32)
    safe_a = np.where(a > 0, a, 1.0)
    fg = np.clip((rgb - (1.0 - a) * bg) / safe_a, 0, 255)
    semi = (arr[..., 3:4] > 0) & (arr[..., 3:4] < 255)
    out_rgb = np.where(semi, fg, rgb)
    out = np.concatenate([out_rgb, arr[..., 3:4]], axis=-1)
    return Image.fromarray(np.clip(np.rint(out), 0, 255).astype(np.uint8), "RGBA")


def _defringe_fallback(frame: Image.Image, bg_color: tuple[int, int, int]) -> Image.Image:
    out = frame.copy()
    px = out.load()
    w, h = out.size
    br, bg_, bb = bg_color
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if 0 < a < 255:
                af = a / 255.0
                px[x, y] = (
                    _clip8((r - (1 - af) * br) / af),
                    _clip8((g - (1 - af) * bg_) / af),
                    _clip8((b - (1 - af) * bb) / af),
                    a,
                )
    return out


def union_bbox(frames: list[Image.Image]) -> tuple[int, int, int, int]:
    """全帧联合非透明边界框（紧框，不含 pad）。"""
    left, top, right, bottom = None, None, None, None
    for frame in frames:
        alpha = frame.getchannel("A").point(lambda v: 255 if v > ALPHA_BBOX_THRESHOLD else 0)
        box = alpha.getbbox()
        if box is None:
            continue
        left = box[0] if left is None else min(left, box[0])
        top = box[1] if top is None else min(top, box[1])
        right = box[2] if right is None else max(right, box[2])
        bottom = box[3] if bottom is None else max(bottom, box[3])
    if left is None:
        raise SpriteImportError("所有帧全透明：抠图结果异常，拒绝导出")
    return (left, top, right, bottom)


def expand_transparent(
    frames: list[Image.Image], pad: int = BBOX_PAD
) -> list[Image.Image]:
    """外扩透明画布而非裁 pad（P0-2）：角色贴边时四角仍恒为透明，逐帧统一尺寸防重心抖动。"""
    out = []
    for frame in frames:
        w, h = frame.size
        canvas = Image.new("RGBA", (w + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
        canvas.paste(frame, (pad, pad))
        out.append(canvas)
    return out


def save_animated_webp(
    frames: list[Image.Image],
    durations: list[int],
    out_path: Path,
    *,
    lossless: bool = True,
    quality: int = 90,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(
        out_path,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        lossless=lossless,
        quality=quality,
        method=4,
        # 有损路径下 Pillow 12 默认丢 alpha 平面；allow_mixed 保留透明通道（四角 alpha==0 红线）
        allow_mixed=True,
    )


def save_transparent_gif(
    frames: list[Image.Image], durations: list[int], out_path: Path
) -> None:
    quantized = [
        f.convert("RGB").quantize(colors=255, method=Image.Quantize.MEDIANCUT)
        for f in frames
    ]
    for frame, source in zip(quantized, frames):
        alpha = source.getchannel("A")
        mask = alpha.point(lambda v: 255 if v <= 128 else 0)
        frame.paste(255, mask)
        frame.info["transparency"] = 255
    quantized[0].save(
        out_path,
        format="GIF",
        save_all=True,
        append_images=quantized[1:],
        duration=durations,
        loop=0,
        disposal=2,
        transparency=255,
    )


def import_sprite(
    src: Path,
    out_dir: Path,
    target_name: str,
    *,
    model: str = DEFAULT_MODEL,
    remove_fn: Callable[[Image.Image], Image.Image] | None = None,
    lossless: bool = True,
    also_gif: bool = False,
    expected_sha256: str | None = None,
) -> dict:
    check_model_allowed(model)
    src = Path(src)
    if expected_sha256:
        actual = hashlib.sha256(src.read_bytes()).hexdigest()
        if actual != expected_sha256:
            raise SpriteImportError(f"{src.name} SHA-256 与 SPRITE_MAP 不符，拒绝导入")
    frames, durations = extract_gif_frames(src)
    remover = remove_fn if remove_fn is not None else make_rembg_remover(model)
    cut = [remover(f) for f in frames]
    bg = estimate_bg_color(frames)
    cut = [defringe(f, bg) for f in cut]
    box = union_bbox(cut)
    cropped = [f.crop(box) for f in cut]
    padded = expand_transparent(cropped, BBOX_PAD)

    out_dir = Path(out_dir)
    webp_path = out_dir / target_name
    save_animated_webp(padded, durations, webp_path, lossless=lossless)
    if also_gif:
        save_transparent_gif(padded, durations, out_dir / (Path(target_name).stem + ".gif"))
    return {
        "source": src.name,
        "webp": target_name,
        "width": padded[0].width,
        "height": padded[0].height,
        "frames": len(padded),
        "total_ms": sum(durations),
        "bytes": webp_path.stat().st_size,
        "bbox": list(box),
        "lossless": lossless,
        "model": model if remove_fn is None else "injected",
        # 角色脚底在画布底边上方 BBOX_PAD 处（外扩透明 pad），锚点须扣掉 pad，否则贴底角色悬空
        "anchor_y": (padded[0].height - BBOX_PAD) / padded[0].height,
    }


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        import shutil

        shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_skin_json(
    pack_dir: Path,
    pack_id: str,
    display_name: str,
    form_files: dict[str, str],
    sources: dict[str, dict] | None = None,
    anchors: dict[str, float] | None = None,
) -> Path:
    """原子写（.tmp + os.replace + .bak），并合并已有形态而非清空（P1-7）。

    anchor_y 由导入方按各形态画布高度算出（扣掉底部 pad）传入，不写死 1.0。
    canvas 从实际 WebP 像素读出（文件缺席则省略，兼容存量/合并写入）；顶层声明
    anchor_convention=top_origin、render_mode=native_pixels，供 M3 壳层按原生像素绘制不缩放（T3-F C）。
    """
    manifest = pack_dir / "skin.json"
    forms: dict[str, dict] = {}
    existing_sources: dict[str, dict] = {}
    if manifest.exists():
        try:
            old = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(old.get("forms"), dict):
                forms.update(old["forms"])
            if isinstance(old.get("sources"), dict):
                existing_sources.update(old["sources"])
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
    for form, rel in form_files.items():
        anchor_y = anchors.get(form, 1.0) if anchors else 1.0
        entry = {"idle": rel, "working": rel, "scale": 1.0, "anchor_y": anchor_y}
        try:
            with Image.open(pack_dir / rel) as im:
                entry["canvas"] = list(im.size)
        except OSError:
            pass
        forms[form] = entry
    if sources:
        existing_sources.update(sources)
    data = {
        "schema_version": 1,
        "pack_id": pack_id,
        "display_name": display_name,
        "anchor_convention": "top_origin",
        "render_mode": "native_pixels",
        "forms": forms,
    }
    if existing_sources:
        data["sources"] = existing_sources
    _atomic_write_json(manifest, data)
    return manifest


def import_batch(
    materials_dir: Path,
    pack_dir: Path,
    *,
    model: str = DEFAULT_MODEL,
    lossless: bool = True,
    also_gif: bool = False,
) -> list[dict]:
    map_path = locate_sprite_map(materials_dir)
    sprite_map = json.loads(map_path.read_text(encoding="utf-8"))
    sprite_base = map_path.parent  # 素材与该 map 同目录
    effective_model = resolve_batch_model(sprite_map, model)
    results = []
    form_files: dict[str, str] = {}
    sources: dict[str, dict] = {}
    anchors: dict[str, float] = {}
    for sprite in sprite_map["sprites"]:
        info = import_sprite(
            sprite_base / sprite["file"],
            pack_dir,
            sprite["target_webp"],
            model=effective_model,
            lossless=lossless,
            also_gif=also_gif,
            expected_sha256=sprite.get("sha256"),
        )
        results.append(info)
        form_files[sprite["form_id"]] = sprite["target_webp"]
        anchors[sprite["form_id"]] = info["anchor_y"]
        sources[sprite["form_id"]] = {
            "source_file": sprite["file"],
            "sha256": sprite["sha256"],
        }
    write_skin_json(
        pack_dir,
        sprite_map["target_pack_id"],
        sprite_map.get("display_name", sprite_map["target_pack_id"]),
        form_files,
        sources,
        anchors,
    )
    return results


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="import_sprite")
    parser.add_argument("--batch", action="store_true", help="按 SPRITE_MAP.json 批量导入三形态")
    parser.add_argument("--materials", type=Path, default=DEFAULT_MATERIALS)
    parser.add_argument("--src", type=Path, help="单文件模式：输入 GIF")
    parser.add_argument("--form", help="单文件模式：形态 id")
    parser.add_argument("--pack-id", default="chibi_desk_v4")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--lossy", action="store_true", help="改用有损 quality=90（默认无损，anime 平涂防帧间闪烁）")
    parser.add_argument("--also-gif", action="store_true")
    args = parser.parse_args(argv)
    lossless = not args.lossy

    try:
        check_model_allowed(args.model)
    except SpriteImportError as exc:
        print(f"[import_sprite] FAIL: {exc}")
        return 1

    data_dir = args.data_dir if args.data_dir else resolve_data_dir()
    pack_dir = data_dir / "skins" / args.pack_id

    try:
        if args.batch:
            results = import_batch(
                args.materials, pack_dir, model=args.model,
                lossless=lossless, also_gif=args.also_gif,
            )
        elif args.src and args.form:
            target = f"{args.form}_active.webp"
            results = [import_sprite(
                args.src, pack_dir, target, model=args.model,
                lossless=lossless, also_gif=args.also_gif,
            )]
            write_skin_json(
                pack_dir, args.pack_id, args.pack_id, {args.form: target},
                anchors={args.form: results[0]["anchor_y"]},
            )
        else:
            parser.print_help()
            return 2
    except SpriteImportError as exc:
        print(f"[import_sprite] FAIL: {exc}")
        return 1

    for info in results:
        print(
            f"[import_sprite] {info['source']} -> {info['webp']} "
            f"{info['width']}x{info['height']} frames={info['frames']} "
            f"total_ms={info['total_ms']} bytes={info['bytes']} "
            f"lossless={info['lossless']} model={info['model']} "
            f"anchor_y={info['anchor_y']:.6f}"
        )
    print(f"[import_sprite] OK pack_dir={pack_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())