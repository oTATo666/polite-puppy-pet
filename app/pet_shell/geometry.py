"""宠窗几何：八向缩放、最小尺寸、跨屏可见性纠正、屏幕选择。

纯函数、零 GUI 依赖——这是 M3 里最容易被"手拖一下看着还行"糊弄过去的部分，
所以全部落成可断言的数学，不依赖人眼。
"""
from __future__ import annotations

from dataclasses import dataclass

MIN_WIDTH = 240
MIN_HEIGHT = 240
# 窗口至少要有这么多像素留在某块屏内，否则判定为"丢窗"
MIN_VISIBLE = 64

EDGES = frozenset({"n", "s", "e", "w", "ne", "nw", "se", "sw"})


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)


def resize(rect: Rect, edge: str, dx: int, dy: int, *, min_size: tuple[int, int] = (MIN_WIDTH, MIN_HEIGHT)) -> Rect:
    """按拖拽方向缩放矩形。

    edge 取 n/s/e/w 及其组合（ne/nw/se/sw）。拖上/左边时同步移动原点，
    保证"被拖的那条边跟着鼠标走、对边不动"，并守住最小尺寸。
    """
    if edge not in EDGES:
        raise ValueError(f"非法拖拽边：{edge!r}（允许 {sorted(EDGES)}）")
    min_w, min_h = min_size
    x, y, w, h = rect.x, rect.y, rect.w, rect.h

    if "w" in edge:
        new_w = max(min_w, w - dx)
        x += w - new_w          # 左边跟手：原点右移 (w - new_w)
        w = new_w
    if "e" in edge:
        w = max(min_w, w + dx)
    if "n" in edge:
        new_h = max(min_h, h - dy)
        y += h - new_h
        h = new_h
    if "s" in edge:
        h = max(min_h, h + dy)
    return Rect(x, y, w, h)


def _overlap(a: Rect, b: Rect) -> tuple[int, int]:
    ox = max(0, min(a.right, b.right) - max(a.x, b.x))
    oy = max(0, min(a.bottom, b.bottom) - max(a.y, b.y))
    return ox, oy


def is_visible(rect: Rect, monitors: list[Rect], *, min_visible: int = MIN_VISIBLE) -> bool:
    """是否存在某块屏，与窗口有足够的可见交集。"""
    for m in monitors:
        ox, oy = _overlap(rect, m)
        if ox >= min_visible and oy >= min_visible:
            return True
    return False


def keep_visible(rect: Rect, monitors: list[Rect], *, min_visible: int = MIN_VISIBLE) -> Rect:
    """把跑到屏幕外的窗口拉回来（双屏热插拔 / 分辨率变化后必用）。

    已经可见则原样返回；否则移到重叠最大的那块屏，并保证至少 min_visible 像素在内。
    """
    if not monitors:
        return rect
    if is_visible(rect, monitors, min_visible=min_visible):
        return rect

    best = max(monitors, key=lambda m: _overlap(rect, m)[0] * _overlap(rect, m)[1])
    # 先保证左上角落在屏内，再保证右下角不越界（窗口比屏大时以左上为准）
    x = min(max(rect.x, best.x), best.right - min_visible)
    y = min(max(rect.y, best.y), best.bottom - min_visible)
    if rect.right > best.right + min_visible:
        x = max(best.x, best.right - min_visible)
    if rect.bottom > best.bottom + min_visible:
        y = max(best.y, best.bottom - min_visible)
    return Rect(x, y, rect.w, rect.h)


def pick_monitor(rect: Rect, monitors: list[Rect]) -> int:
    """返回窗口主要所在的屏索引（按交集面积最大）。无交集时取第 0 块。"""
    if not monitors:
        return 0
    areas = [(lambda o: o[0] * o[1])(_overlap(rect, m)) for m in monitors]
    best = max(range(len(monitors)), key=lambda i: areas[i])
    return best if areas[best] > 0 else 0


def clamp_size(rect: Rect, max_size: tuple[int, int], *, min_size: tuple[int, int] = (MIN_WIDTH, MIN_HEIGHT)) -> Rect:
    """把尺寸夹到 [min, max]，用于原生缩放窗口给出离谱尺寸时兜底。"""
    w = max(min_size[0], min(rect.w, max_size[0]))
    h = max(min_size[1], min(rect.h, max_size[1]))
    return Rect(rect.x, rect.y, w, h)


def clamp_to_monitor(rect: Rect, monitor: Rect, *, margin: int = 4) -> Rect:
    """将窗口完整夹取进指定显示器的可见工作区（逻辑坐标），防掉出屏外或任务栏后。"""
    w = min(rect.w, max(1, monitor.w - 2 * margin)) if monitor.w > 2 * margin else rect.w
    h = min(rect.h, max(1, monitor.h - 2 * margin)) if monitor.h > 2 * margin else rect.h
    max_x = max(monitor.x, monitor.right - w - margin)
    max_y = max(monitor.y, monitor.bottom - h - margin)
    min_x = min(monitor.x + margin, max_x)
    min_y = min(monitor.y + margin, max_y)
    x = min(max(rect.x, min_x), max_x)
    y = min(max(rect.y, min_y), max_y)
    return Rect(int(x), int(y), int(w), int(h))
