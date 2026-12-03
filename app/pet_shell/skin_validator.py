"""皮肤包校验：skin.json 合法性、动画存在性、全帧四角 alpha==0。

形态集从 skin.json 的 forms 键推导（可插拔，不写死 academy/miko/slugger，P1-6）。
缺损一律降级为 errors/warnings 结果（绝不抛异常崩溃），供壳层回退默认形态。
所有逻辑仅涉及 app/pet_shell/ 与 user_data/skins/，不向 puppy_agent/ 写任何 token。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

ANIMATION_SUFFIXES = {".webp", ".gif", ".png"}  # AG-1：.png 同样逐帧校验四角 alpha==0，不放宽门禁
CORNER_ALPHA_MAX = 0


@dataclass
class SkinValidation:
    pack_dir: Path
    pack_id: str | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _corners_transparent(im: Image.Image) -> bool:
    rgba = im.convert("RGBA")
    w, h = rgba.size
    for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
        if rgba.getpixel(xy)[3] > CORNER_ALPHA_MAX:
            return False
    return True


def _check_animation(result: SkinValidation, pack_dir: Path, rel: str, label: str) -> None:
    file = pack_dir / rel
    if not file.is_file():
        result.errors.append(f"{label}: 动画文件缺失 {rel}")
        return
    if file.suffix.lower() not in ANIMATION_SUFFIXES:
        result.errors.append(f"{label}: 不支持的动画格式 {rel}")
        return
    try:
        with Image.open(file) as im:
            frames = getattr(im, "n_frames", 1)
            # 全帧检查（P0-2）：中间帧手臂甩到角上也能查出，不止首末帧
            for i in range(frames):
                im.seek(i)
                if not _corners_transparent(im):
                    result.errors.append(
                        f"{label}: {rel} 第 {i} 帧四角存在不透明像素（疑似带背景）"
                    )
                    return
    except Exception as exc:  # noqa: BLE001 - 缺损降级，不崩溃
        result.errors.append(f"{label}: 动画无法读取 {rel} ({type(exc).__name__})")


def validate_skin_pack(pack_dir: Path) -> SkinValidation:
    pack_dir = Path(pack_dir)
    result = SkinValidation(pack_dir=pack_dir)
    manifest = pack_dir / "skin.json"
    if not manifest.is_file():
        result.errors.append("skin.json 缺失")
        return result
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        result.errors.append(f"skin.json 解析失败 ({type(exc).__name__})")
        return result
    if not isinstance(data, dict):
        result.errors.append("skin.json 顶层必须是 JSON 对象")
        return result

    if data.get("schema_version") != 1:
        result.errors.append(f"schema_version 必须为 1，实际 {data.get('schema_version')!r}")
    pack_id = data.get("pack_id")
    if not isinstance(pack_id, str) or not pack_id:
        result.errors.append("pack_id 缺失或非法")
    else:
        result.pack_id = pack_id
        if pack_id != pack_dir.name:
            result.warnings.append(f"pack_id '{pack_id}' 与目录名 '{pack_dir.name}' 不一致")
    if not data.get("display_name"):
        result.warnings.append("display_name 缺失")

    ac = data.get("anchor_convention")
    if ac is None:
        result.warnings.append("anchor_convention 缺失（存量包兼容；建议 top_origin）")
    elif ac != "top_origin":
        result.errors.append(f"anchor_convention 非法 {ac!r}（仅支持 top_origin）")
    if data.get("render_mode") != "native_pixels":
        result.warnings.append(f"render_mode {data.get('render_mode')!r} 非 native_pixels（禁止缩放适配）")

    forms = data.get("forms")
    if not isinstance(forms, dict) or not forms:
        result.errors.append("forms 缺失、非法或为空（至少声明一个形态）")
        return result
    for form, spec in forms.items():
        if not isinstance(spec, dict):
            result.errors.append(f"形态 {form} 声明非法")
            continue
        for key in ("idle", "working"):
            rel = spec.get(key)
            if not isinstance(rel, str) or not rel:
                result.errors.append(f"形态 {form}.{key} 缺失")
                continue
            _check_animation(result, pack_dir, rel, f"{form}.{key}")
        for key, default in (("scale", 1.0), ("anchor_y", 1.0)):
            value = spec.get(key, default)
            if not isinstance(value, (int, float)) or not 0 < value <= 8:
                result.warnings.append(f"{form}.{key} 值 {value!r} 异常，回退默认 {default}")
        canvas = spec.get("canvas")
        idle_rel = spec.get("idle")
        if canvas is None:
            result.warnings.append(f"{form}.canvas 缺失（建议声明实际 WebP 像素尺寸）")
        elif isinstance(idle_rel, str) and (pack_dir / idle_rel).is_file():
            try:
                with Image.open(pack_dir / idle_rel) as im:
                    actual = list(im.size)
            except OSError:
                actual = None
            if actual is not None and (not isinstance(canvas, list) or canvas != actual):
                result.errors.append(f"{form}.canvas {canvas!r} 与 WebP 实际尺寸 {actual} 不符")
    return result