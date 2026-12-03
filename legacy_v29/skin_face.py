# -*- coding: utf-8 -*-
"""三形态面部叠层坐标校验与归一化（R6-C 共用纯函数模块，不 import main）。

供 main.py（/api/skins 服务端校验）与 scripts/calibrate_skin_face.py 共用，
确保前后端与离线工具采用同一套严格规范。
"""

from __future__ import annotations

import math
import re
from typing import Any

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# v2.9 T7：自动注视与随机眨眼默认参数（低成本 CSS transform/opacity 过渡，零 rAF）
DEFAULT_GAZE_CONFIG: dict[str, float | int] = {
    "maxOffsetX": 4.0,
    "maxOffsetY": 3.0,
    "throttleMs": 90,
}
DEFAULT_BLINK_CONFIG: dict[str, float | int] = {
    "minIntervalMs": 2800,
    "maxIntervalMs": 6200,
    "doubleChance": 0.16,
}


def _finite_pos(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f) or f <= 0:
        return None
    return f


def _check_ellipse(obj: Any, name: str, vb: float, errs: list[str]) -> dict[str, float] | None:
    if not isinstance(obj, dict):
        errs.append(f"{name} 必须是对象")
        return None
    out: dict[str, float] = {}
    for k in ("cx", "cy", "rx", "ry"):
        v = _finite_pos(obj.get(k))
        if v is None:
            errs.append(f"{name}.{k} 必须是有限正数")
            return None
        out[k] = round(v, 2)
    if out["cx"] - out["rx"] < 0 or out["cx"] + out["rx"] > vb:
        errs.append(f"{name} 水平越界 [0, {vb}]")
    if out["cy"] - out["ry"] < 0 or out["cy"] + out["ry"] > vb:
        errs.append(f"{name} 垂直越界 [0, {vb}]")
    return out


def _check_rect(obj: Any, name: str, vb: float, errs: list[str]) -> dict[str, float] | None:
    if not isinstance(obj, dict):
        errs.append(f"{name} 必须是对象")
        return None
    out: dict[str, float] = {}
    for k in ("cx", "cy", "w", "h"):
        v = _finite_pos(obj.get(k))
        if v is None:
            errs.append(f"{name}.{k} 必须是有限正数")
            return None
        out[k] = round(v, 2)
    if out["cx"] - out["w"] / 2 < 0 or out["cx"] + out["w"] / 2 > vb:
        errs.append(f"{name} 水平越界 [0, {vb}]")
    if out["cy"] - out["h"] / 2 < 0 or out["cy"] + out["h"] / 2 > vb:
        errs.append(f"{name} 垂直越界 [0, {vb}]")
    return out


def validate_face(face: Any, size: tuple[int, int] | None = None) -> tuple[bool, list[str]]:
    """校验 meta.json.face 是否合法。返回 (ok, errors)。"""
    errs: list[str] = []
    if not isinstance(face, dict):
        return False, ["face 必须是对象"]

    vb = _finite_pos(face.get("viewBox"))
    if vb is None:
        return False, ["viewBox 必须是有限正数"]
    if size is not None:
        w, h = int(size[0]), int(size[1])
        if w != h or abs(vb - w) > 1e-6:
            errs.append(f"viewBox({vb}) 与 stand.png 尺寸({w}x{h})不一致")

    le = _check_ellipse(face.get("leftEye"), "leftEye", vb, errs)
    re_ = _check_ellipse(face.get("rightEye"), "rightEye", vb, errs)
    mo = _check_rect(face.get("mouth"), "mouth", vb, errs)
    bl = _check_ellipse(face.get("blushL"), "blushL", vb, errs)
    br = _check_ellipse(face.get("blushR"), "blushR", vb, errs)

    color = face.get("lidColor")
    if not isinstance(color, str) or not _HEX_COLOR_RE.match(color):
        errs.append("lidColor 必须匹配 ^#[0-9a-fA-F]{6}$")

    if le and re_:
        if not (le["cx"] < re_["cx"]):
            errs.append("leftEye.cx 必须小于 rightEye.cx")
        # 校验两眼椭圆互不重叠（中心距大于两椭圆沿连线方向的投影半径之和）
        dx = re_["cx"] - le["cx"]
        dy = re_["cy"] - le["cy"]
        dist = math.hypot(dx, dy)
        if dist <= 1e-6:
            errs.append("左右眼中心重合")
        else:
            ux, uy = dx / dist, dy / dist
            r_left = math.hypot(le["rx"] * ux, le["ry"] * uy)
            r_right = math.hypot(re_["rx"] * ux, re_["ry"] * uy)
            if dist <= (r_left + r_right):
                errs.append("左右眼椭圆重叠")

    if le and re_ and mo:
        if not (mo["cy"] > le["cy"] and mo["cy"] > re_["cy"]):
            errs.append("mouth.cy 必须大于左右眼 cy")

    if le and bl and not (bl["cy"] > le["cy"]):
        errs.append("blushL.cy 必须大于 leftEye.cy")
    if re_ and br and not (br["cy"] > re_["cy"]):
        errs.append("blushR.cy 必须大于 rightEye.cy")

    # v2.9 T7：可选 gaze / blink 参数边界校验
    if "gaze" in face and face["gaze"] is not None:
        g = face["gaze"]
        if not isinstance(g, dict):
            errs.append("gaze 必须是对象")
        else:
            ox = _finite_pos(g.get("maxOffsetX"))
            oy = _finite_pos(g.get("maxOffsetY"))
            th = _finite_pos(g.get("throttleMs"))
            if ox is None or ox > 16.0:
                errs.append("gaze.maxOffsetX 必须在 (0, 16] 内")
            if oy is None or oy > 12.0:
                errs.append("gaze.maxOffsetY 必须在 (0, 12] 内")
            if th is None or th < 32.0 or th > 500.0:
                errs.append("gaze.throttleMs 必须在 [32, 500] 内")

    if "blink" in face and face["blink"] is not None:
        b = face["blink"]
        if not isinstance(b, dict):
            errs.append("blink 必须是对象")
        else:
            mn = _finite_pos(b.get("minIntervalMs"))
            mx = _finite_pos(b.get("maxIntervalMs"))
            dc = b.get("doubleChance")
            if mn is None or mn < 1000.0:
                errs.append("blink.minIntervalMs 必须 >= 1000")
            if mx is None or mx > 15000.0 or (mn is not None and mx <= mn):
                errs.append("blink.maxIntervalMs 必须满足 min < max <= 15000")
            if isinstance(dc, bool) or not isinstance(dc, (int, float)) or not (0.0 <= float(dc) <= 0.5):
                errs.append("blink.doubleChance 必须在 [0, 0.5] 内")

    return (len(errs) == 0), errs


def normalize_face(face: dict[str, Any]) -> dict[str, Any]:
    """返回只包含规范字段的干净副本（避免泄露无关字段）。"""
    vb = int(round(float(face["viewBox"])))

    def _ell(d: dict[str, Any]) -> dict[str, float]:
        return {k: round(float(d[k]), 2) for k in ("cx", "cy", "rx", "ry")}

    def _rect(d: dict[str, Any]) -> dict[str, float]:
        return {k: round(float(d[k]), 2) for k in ("cx", "cy", "w", "h")}

    g_in = face.get("gaze") if isinstance(face.get("gaze"), dict) else {}
    gaze = {
        "maxOffsetX": round(min(16.0, max(0.5, float(g_in.get("maxOffsetX", DEFAULT_GAZE_CONFIG["maxOffsetX"])))), 2),
        "maxOffsetY": round(min(12.0, max(0.5, float(g_in.get("maxOffsetY", DEFAULT_GAZE_CONFIG["maxOffsetY"])))), 2),
        "throttleMs": int(round(min(500.0, max(32.0, float(g_in.get("throttleMs", DEFAULT_GAZE_CONFIG["throttleMs"])))))),
    }
    b_in = face.get("blink") if isinstance(face.get("blink"), dict) else {}
    b_min = int(round(max(1000.0, float(b_in.get("minIntervalMs", DEFAULT_BLINK_CONFIG["minIntervalMs"])))))
    b_max = int(round(min(15000.0, max(float(b_min + 200), float(b_in.get("maxIntervalMs", DEFAULT_BLINK_CONFIG["maxIntervalMs"]))))))
    blink = {
        "minIntervalMs": b_min,
        "maxIntervalMs": b_max,
        "doubleChance": round(min(0.5, max(0.0, float(b_in.get("doubleChance", DEFAULT_BLINK_CONFIG["doubleChance"])))), 3),
    }

    return {
        "viewBox": vb,
        "leftEye": _ell(face["leftEye"]),
        "rightEye": _ell(face["rightEye"]),
        "mouth": _rect(face["mouth"]),
        "blushL": _ell(face["blushL"]),
        "blushR": _ell(face["blushR"]),
        "lidColor": str(face["lidColor"]).lower(),
        "gaze": gaze,
        "blink": blink,
    }


def compute_gaze_offset(
    dx_norm: float,
    dy_norm: float,
    gaze_cfg: dict[str, Any] | None = None,
    *,
    sleeping: bool = False,
    hidden: bool = False,
    reduced: bool = False,
) -> tuple[float, float]:
    """T7 纯函数：计算受限眼部注视偏移（睡眠/隐藏/减弱动效一律归零，零动画开销）。"""
    if sleeping or hidden or reduced:
        return (0.0, 0.0)
    cfg = gaze_cfg if isinstance(gaze_cfg, dict) else DEFAULT_GAZE_CONFIG
    max_x = min(16.0, max(0.0, float(cfg.get("maxOffsetX", DEFAULT_GAZE_CONFIG["maxOffsetX"]))))
    max_y = min(12.0, max(0.0, float(cfg.get("maxOffsetY", DEFAULT_GAZE_CONFIG["maxOffsetY"]))))
    nx = max(-1.0, min(1.0, float(dx_norm)))
    ny = max(-1.0, min(1.0, float(dy_norm)))
    return (round(nx * max_x, 2), round(ny * max_y, 2))


# ---- v2.7 P1：20 款多模态表情状态机与三角色待机微动作（§9.1 & §9.2） ----
EMOTION_STICKER_MAP: dict[str, list[str]] = {
    "待机": ["19_好的"],
    "聆听": ["15_想"],
    "思考": ["15_想", "07_无语"],
    "执行": ["19_好的"],
    "成功": ["02_开心", "18_庆祝", "17_鼓掌"],
    "被夸": ["03_得意", "16_害羞"],
    "被拒": ["10_委屈", "12_生气"],
    "犯错": ["11_哭", "10_委屈"],
    "困倦": ["08_困", "09_睡"],
    "惊讶": ["06_震惊"],
    "开心": ["02_开心", "01_笑哭"],
    "无语": ["07_无语"],
    "害羞": ["16_害羞"],
}

IDLE_ACTIONS: dict[str, list[dict[str, str]]] = {
    "academy": [
        {"id": "flip_book", "label": "翻了翻手边的书页", "anim": "pat"},
        {"id": "sort_notes", "label": "把便签理齐成一叠", "anim": "pat"},
        {"id": "think_gaze", "label": "微微偏头整理思路", "anim": "poke"},
    ],
    "miko": [
        {"id": "fold_arms", "label": "抱臂静静看着屏幕", "anim": "poke"},
        {"id": "touch_katana", "label": "指尖轻抚腰侧太刀", "anim": "pat"},
        {"id": "calm_blink", "label": "慢眨了一下眼", "anim": "pat"},
    ],
    "slugger": [
        {"id": "wag_tail", "label": "蓬松尾巴轻轻晃了晃", "anim": "pat"},
        {"id": "stretch", "label": "元气地伸了个懒腰", "anim": "poke"},
        {"id": "pat_sleeve", "label": "拍拍棒球夹克袖口", "anim": "pat"},
    ],
}


class EmotionStateMachine:
    """根据状态与角色选择官方 20 款表情编号与不连播待机微动作。"""

    def __init__(self):
        self.state: str = "待机"
        self.sticker: str = "19_好的"
        self._last_idle_id: dict[str, str] = {}
        self._idx: int = 0

    def transition(self, state: str, *, role_id: str = "slugger", fatigue: float = 0.0) -> dict[str, str]:
        st = str(state or "待机").strip()
        if fatigue >= 0.75 and st in ("待机", "聆听"):
            st = "困倦"
        if st == "被拒" and role_id == "miko":
            # 玖曦偏冷：被拒/越界优先 07_无语
            chosen = "07_无语"
        else:
            cands = EMOTION_STICKER_MAP.get(st) or EMOTION_STICKER_MAP["待机"]
            chosen = cands[self._idx % len(cands)]
            self._idx += 1
        self.state = st
        self.sticker = chosen
        return {"state": self.state, "sticker": self.sticker, "role_id": role_id}

    def next_idle_action(self, role_id: str = "slugger") -> dict[str, str]:
        rid = role_id if role_id in IDLE_ACTIONS else "slugger"
        acts = IDLE_ACTIONS[rid]
        prev = self._last_idle_id.get(rid, "")
        for a in acts:
            if a["id"] != prev:
                self._last_idle_id[rid] = a["id"]
                return dict(a)
        self._last_idle_id[rid] = acts[0]["id"]
        return dict(acts[0])


def lazy_asset_manifest(
    role_id: str = "academy",
    *,
    sleeping: bool = False,
    eco: bool = False,
    visible: bool = True,
) -> dict[str, Any]:
    """P2-1 懒加载清单：只返回当前激活形态的静态资源；睡眠态强制使用静帧 sleep_poster.png，不解码视频。"""
    rid = role_id if role_id in ("academy", "miko", "slugger") else "academy"
    if sleeping:
        return {
            "role": rid,
            "mode": "sleep_static",
            "poster": "skins/_shared/sleep_poster.png",
            "video": "",
            "preload_video": False,
            "paused": True,
        }
    return {
        "role": rid,
        "mode": "eco_static" if (eco or not visible) else "lazy_active",
        "poster": f"skins/{rid}/stand.png",
        "video": "" if (eco or not visible) else f"skins/{rid}/idle_loop.mp4",
        "preload_video": False,
        "paused": bool(eco or not visible),
    }
