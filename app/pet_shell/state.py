"""皮肤会话状态：整套热替换、单形态混搭、缺损降级、拖入导入。

设计约束（来自 M3 DoD）：
- 切换皮肤包**不重启**进程即可生效 —— 所以这里只改状态，不碰任何全局句柄；
- 支持「单形态混搭」（例如 idle 用 miko，working 用 slugger）；
- 任何缺损（skin.json 坏、文件缺失、形态不全）都降级为 warning 并回退，
  **绝不抛异常让桌宠黑屏**。

纯标准库实现（不依赖 PIL），真正的像素级校验仍由 skin_validator 负责。
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PACK = "chibi_desk_v4"
REQUIRED_FORMS = ("academy", "miko", "slugger")
# AG-1：.png 与 .webp/.gif 并列（旧皮 classic_v29 为静态透明 PNG）；透明门禁由 skin_validator 统一执行
ANIMATION_SUFFIXES = {".webp", ".gif", ".png"}


@dataclass(frozen=True)
class FormSpec:
    form: str
    idle: str | None
    working: str | None
    scale: float = 1.0
    anchor_y: float = 1.0
    canvas: tuple[int, int] | None = None


@dataclass(frozen=True)
class PackInfo:
    pack_id: str
    dir: Path
    display_name: str
    forms: dict[str, FormSpec]
    anchor_convention: str = "top_origin"
    render_mode: str = "native_pixels"


def _parse_forms(raw: object) -> dict[str, FormSpec]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, FormSpec] = {}
    for form, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        canvas = spec.get("canvas")
        out[str(form)] = FormSpec(
            form=str(form),
            idle=spec.get("idle") if isinstance(spec.get("idle"), str) else None,
            working=spec.get("working") if isinstance(spec.get("working"), str) else None,
            scale=float(spec.get("scale", 1.0) or 1.0),
            anchor_y=float(spec.get("anchor_y", 1.0) or 1.0),
            canvas=(int(canvas[0]), int(canvas[1])) if isinstance(canvas, (list, tuple)) and len(canvas) == 2 else None,
        )
    return out


@dataclass
class SkinSession:
    """一次运行期的皮肤状态。所有操作都不抛异常，失败一律记账到 warnings。"""

    skins_root: Path
    packs: dict[str, PackInfo] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    active_pack: str | None = None
    active_form: str | None = None
    overrides: dict[str, str] = field(default_factory=dict)

    # ---------- 装载 ----------
    @classmethod
    def load(cls, skins_root: Path | str, *, default_pack: str = DEFAULT_PACK) -> "SkinSession":
        session = cls(skins_root=Path(skins_root))
        session.scan()
        if default_pack in session.packs:
            session.active_pack = default_pack
        elif session.packs:
            session.active_pack = next(iter(session.packs))
            session.warnings.append(f"默认皮肤包 {default_pack} 不存在，已回退 {session.active_pack}")
        else:
            session.warnings.append("未发现任何可用皮肤包，壳层应使用内置默认形态")
        if session.active_pack:
            forms = session.packs[session.active_pack].forms
            session.active_form = next(iter(forms), None)
        return session

    def scan(self) -> None:
        self.packs.clear()
        if not self.skins_root.is_dir():
            self.warnings.append(f"皮肤根目录不存在：{self.skins_root}")
            return
        for pack_dir in sorted(p for p in self.skins_root.iterdir() if p.is_dir()):
            manifest = pack_dir / "skin.json"
            if not manifest.is_file():
                continue
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
                self.warnings.append(f"{pack_dir.name}: skin.json 不可读（{type(exc).__name__}），已跳过")
                continue
            if not isinstance(data, dict):
                self.warnings.append(f"{pack_dir.name}: skin.json 顶层不是对象，已跳过")
                continue
            forms = _parse_forms(data.get("forms"))
            if not forms:
                self.warnings.append(f"{pack_dir.name}: 无有效形态，已跳过")
                continue
            pack_id = data.get("pack_id") if isinstance(data.get("pack_id"), str) else pack_dir.name
            self.packs[pack_id] = PackInfo(
                pack_id=pack_id,
                dir=pack_dir,
                display_name=str(data.get("display_name") or pack_id),
                forms=forms,
                anchor_convention=str(data.get("anchor_convention") or "top_origin"),
                render_mode=str(data.get("render_mode") or "native_pixels"),
            )

    # ---------- 切换 / 混搭 ----------
    def switch_pack(self, pack_id: str) -> bool:
        """整套热替换：只改引用，调用方下一帧重绘即生效（无需重启）。"""
        if pack_id not in self.packs:
            self.warnings.append(f"切换失败：皮肤包 {pack_id} 未装载")
            return False
        self.active_pack = pack_id
        self.overrides.clear()          # 换整套时清掉混搭，避免"新包配旧形态"的诡异效果
        forms = self.packs[pack_id].forms
        if self.active_form not in forms:
            self.active_form = next(iter(forms), None)
        return True

    def set_form(self, form: str) -> bool:
        if self.active_pack and form in self.packs[self.active_pack].forms:
            self.active_form = form
            return True
        self.warnings.append(f"形态 {form} 不在当前皮肤包内")
        return False

    def mix(self, form: str, pack_id: str) -> bool:
        """单形态混搭：仅该形态改用另一个包，其余保持。"""
        if pack_id not in self.packs:
            self.warnings.append(f"混搭失败：皮肤包 {pack_id} 未装载")
            return False
        if form not in self.packs[pack_id].forms:
            self.warnings.append(f"混搭失败：{pack_id} 没有形态 {form}")
            return False
        self.overrides[form] = pack_id
        return True

    def clear_mix(self, form: str) -> None:
        self.overrides.pop(form, None)

    # ---------- 解析 ----------
    def form_pack(self, form: str) -> str | None:
        if form in self.overrides and self.overrides[form] in self.packs:
            return self.overrides[form]
        return self.active_pack

    def resolve(self, form: str | None = None, kind: str = "idle") -> Path | None:
        """返回该形态当前应显示的动画文件；缺损时逐级回退，最终返回 None 表示用内置默认形态。"""
        form = form or self.active_form
        if form is None or kind not in ("idle", "working"):
            return None
        pack_id = self.form_pack(form)
        if pack_id is None:
            return None
        rel = getattr(self.packs[pack_id].forms.get(form), kind, None)
        candidate = self.packs[pack_id].dir / rel if rel else None
        if candidate and candidate.is_file() and candidate.suffix.lower() in ANIMATION_SUFFIXES:
            return candidate

        self.warnings.append(f"{pack_id}/{form}.{kind} 缺失或格式不支持，已回退")
        # 回退一：同一形态的另一种状态
        other = "working" if kind == "idle" else "idle"
        rel2 = getattr(self.packs[pack_id].forms.get(form), other, None)
        if rel2:
            alt = self.packs[pack_id].dir / rel2
            if alt.is_file():
                return alt
        # 回退二：默认包的同形态
        if pack_id != DEFAULT_PACK and DEFAULT_PACK in self.packs:
            spec = self.packs[DEFAULT_PACK].forms.get(form)
            rel3 = getattr(spec, kind, None) if spec else None
            if rel3:
                alt = self.packs[DEFAULT_PACK].dir / rel3
                if alt.is_file():
                    self.warnings.append(f"已回退到默认包 {DEFAULT_PACK}/{form}")
                    return alt
        # 回退三：交给壳层内置默认形态
        return None

    # ---------- 拖入导入 ----------
    def import_pack(self, src_dir: Path | str, *, replace: bool = False) -> str | None:
        """把用户拖进来的皮肤目录导入 user_data/skins/。

        只接受含合法 skin.json 的目录；同名包已存在时默认拒绝（replace=True 才覆盖）。
        """
        src = Path(src_dir)
        manifest = src / "skin.json"
        if not manifest.is_file():
            self.warnings.append(f"导入失败：{src.name} 内没有 skin.json")
            return None
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            self.warnings.append(f"导入失败：skin.json 不可读（{type(exc).__name__}）")
            return None
        if not isinstance(data, dict) or not _parse_forms(data.get("forms")):
            self.warnings.append("导入失败：skin.json 无有效形态")
            return None

        pack_id = str(data.get("pack_id") or src.name)
        dest = self.skins_root / pack_id
        if dest.exists() and not replace:
            self.warnings.append(f"导入失败：{pack_id} 已存在（需要覆盖请显式 replace）")
            return None
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(src, dest)
        self.scan()
        return pack_id

    # ---------- 持久化（config.json 的 skin 段） ----------
    def restore(self, active_pack: str | None, overrides: dict | None) -> None:
        """按 config.json 恢复上次选择；不存在的包/形态静默跳过并记 warning，绝不抛异常。"""
        if active_pack and active_pack != self.active_pack:
            if active_pack in self.packs:
                self.switch_pack(active_pack)
            else:
                self.warnings.append(f"配置中的皮肤包 {active_pack} 未装载，保持 {self.active_pack}")
        if isinstance(overrides, dict):
            for form, pack_id in overrides.items():
                if isinstance(form, str) and isinstance(pack_id, str):
                    self.mix(form, pack_id)

    def export_config(self) -> dict:
        """导出可写回 config.json 的 skin 段子集。"""
        return {"active_pack": self.active_pack, "overrides": dict(self.overrides)}

    # ---------- 汇总 ----------
    def summary(self) -> dict:
        return {
            "packs": sorted(self.packs),
            "active_pack": self.active_pack,
            "active_form": self.active_form,
            "overrides": dict(self.overrides),
            "warnings": list(self.warnings),
        }
