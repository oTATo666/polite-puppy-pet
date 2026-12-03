"""AG-1 · 把旧立绘 materials/classic_v29/ 只读迁入 user_data/skins/classic_v29/。

- 原件只读：只复制，不改动 materials/ 下任何文件；复制后逐个比对 SHA-256。
- 每个形态取 front.png 作 idle、side.png 作 working（均为透明 RGBA，四角 alpha==0）。
- 写出规范 skin.json（schema_version=1 / top_origin / native_pixels / canvas = PNG 实际尺寸）。
- 最后用 app.pet_shell.skin_validator 门禁复验，不通过则退出码 1。
- 零绝对路径（ADR-002）：默认路径全部由 paths.program_root() / resolve_data_dir() 推导。

用法（仓库根目录）：
    .venv\\Scripts\\python.exe scripts\\migrate_classic_v29.py [--src DIR] [--dest-root DIR] [--replace]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image  # noqa: E402

from app.core import paths  # noqa: E402
from app.pet_shell.skin_validator import validate_skin_pack  # noqa: E402

PACK_ID = "classic_v29"
FORMS = ("academy", "miko", "slugger")
IDLE_FILE = "front.png"
WORKING_FILE = "side.png"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def migrate(src: Path, dest_root: Path, *, replace: bool = False) -> dict:
    src = Path(src)
    dest = Path(dest_root) / PACK_ID
    if not src.is_dir():
        raise SystemExit(f"[migrate] 源目录不存在：{src}")
    if dest.exists():
        if not replace:
            raise SystemExit(f"[migrate] 目标已存在：{dest}（需要覆盖请加 --replace）")
        shutil.rmtree(dest)
    dest.mkdir(parents=True)

    manifest_src = src / "manifest.json"
    upstream = json.loads(manifest_src.read_text(encoding="utf-8")) if manifest_src.is_file() else {}

    forms: dict[str, dict] = {}
    sources: dict[str, dict] = {}
    for form in FORMS:
        entry: dict = {}
        for kind, name in (("idle", IDLE_FILE), ("working", WORKING_FILE)):
            s = src / form / name
            if not s.is_file():
                raise SystemExit(f"[migrate] 缺少原件：{form}/{name}")
            out_name = f"{form}_{Path(name).stem}.png"
            d = dest / out_name
            shutil.copy2(s, d)
            if _sha256(s) != _sha256(d):
                raise SystemExit(f"[migrate] 复制后哈希不一致：{out_name}")
            entry[kind] = out_name
            sources.setdefault(form, {})[out_name] = {
                "source_file": f"{form}/{name}",
                "sha256": _sha256(s),
                "upstream_sha256": upstream.get("skins", {}).get(form, {}).get("files", {}).get(name, {}).get("sha256"),
            }
        with Image.open(dest / entry["idle"]) as im:
            w, h = im.size
        entry.update({"scale": 1.0, "anchor_y": 1.0, "canvas": [w, h]})
        forms[form] = entry

    skin = {
        "schema_version": 1,
        "pack_id": PACK_ID,
        "display_name": "经典三形态（v29 立绘）",
        "anchor_convention": "top_origin",
        "render_mode": "native_pixels",
        "forms": forms,
        "sources": sources,
    }
    tmp = dest / "skin.json.tmp"
    tmp.write_text(json.dumps(skin, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(dest / "skin.json")

    result = validate_skin_pack(dest)
    return {"dest": str(dest), "ok": result.ok, "errors": result.errors, "warnings": result.warnings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="迁入旧立绘 classic_v29")
    parser.add_argument("--src", type=Path, default=paths.program_root().parent / "materials" / "classic_v29")
    parser.add_argument("--dest-root", type=Path, default=None, help="默认 <data_dir>/skins")
    parser.add_argument("--replace", action="store_true")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    dest_root = args.dest_root or (paths.ensure_data_dir() / "skins")
    res = migrate(args.src, dest_root, replace=args.replace)
    print(f"[migrate] {PACK_ID} → {res['dest']} ok={res['ok']}")
    for e in res["errors"]:
        print(f"[migrate]   ERROR {e}")
    for w in res["warnings"]:
        print(f"[migrate]   WARN  {w}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
