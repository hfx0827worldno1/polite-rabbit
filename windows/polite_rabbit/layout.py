"""Companion layout geometry and monitor policy for Windows (top-left origin, DPI-aware)."""
from __future__ import annotations

from dataclasses import dataclass

from .config import SIDEBAR_MAX_WIDTH, SIDEBAR_MIN_WIDTH, clamp_sidebar_width

SIDEBAR_GAP = 2
HOVER_MARGIN = 10
CAPSULE_GAP = 6


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def x(self) -> int:
        return self.left

    @property
    def y(self) -> int:
        return self.top

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def mid_x(self) -> float:
        return (self.left + self.right) / 2.0

    @property
    def mid_y(self) -> float:
        return (self.top + self.bottom) / 2.0

    def contains(self, px: int | float, py: int | float) -> bool:
        return self.left <= px <= self.right and self.top <= py <= self.bottom

    def intersection_area(self, other: "Rect") -> int:
        ix = max(0, min(self.right, other.right) - max(self.left, other.left))
        iy = max(0, min(self.bottom, other.bottom) - max(self.top, other.top))
        return ix * iy

    def intersection_height(self, other: "Rect") -> int:
        return max(0, min(self.bottom, other.bottom) - max(self.top, other.top))

    @classmethod
    def from_xywh(cls, x: int, y: int, width: int, height: int) -> "Rect":
        return cls(int(x), int(y), int(x) + max(0, int(width)), int(y) + max(0, int(height)))

    def as_geometry(self) -> str:
        return f"{self.width}x{self.height}+{self.left}+{self.top}"


@dataclass(frozen=True)
class SidebarPlacement:
    rect: Rect
    side: str  # "right" | "inside_right"


@dataclass(frozen=True)
class MonitorDecision:
    should_poll: bool
    should_show_chrome: bool


def place_sidebar(window: Rect, work_area: Rect, width: int = 320) -> SidebarPlacement:
    """Dock seamlessly to the right of WhatsApp; fold inside-right when near screen edge."""
    preferred = clamp_sidebar_width(width)
    top = max(work_area.top, min(window.top, work_area.bottom - 120))
    bottom = min(work_area.bottom, max(top + 120, window.bottom))
    height = max(120, bottom - top)

    avail_right = work_area.right - (window.right + SIDEBAR_GAP)
    if avail_right >= preferred:
        return SidebarPlacement(
            rect=Rect.from_xywh(window.right + SIDEBAR_GAP, top, preferred, height),
            side="right",
        )
    if avail_right >= 240:
        return SidebarPlacement(
            rect=Rect.from_xywh(window.right + SIDEBAR_GAP, top, avail_right, height),
            side="right",
        )
    inner_w = min(preferred, 300, max(200, work_area.width - 8))
    x = max(
        work_area.left + 4,
        max(window.left, min(window.right - inner_w - 8, work_area.right - inner_w - 4)),
    )
    return SidebarPlacement(
        rect=Rect.from_xywh(x, top, inner_w, height),
        side="inside_right",
    )


def place_hover(bubble: Rect, panel_width: int, panel_height: int, work_area: Rect) -> Rect:
    """Place hover card to the right, else above, else below the bubble without overlapping it."""
    width = min(300, max(180, int(panel_width)), max(180, work_area.width - 16))
    height = max(60, int(panel_height))

    room_right = work_area.right - (bubble.right + HOVER_MARGIN)
    if room_right >= min(260, width):
        actual_w = min(width, room_right)
        x = bubble.right + HOVER_MARGIN
        y = int(round(bubble.mid_y - height / 2.0))
        y = min(max(y, work_area.top + 4), max(work_area.top + 4, work_area.bottom - height - 4))
        return Rect.from_xywh(x, y, actual_w, height)

    x = min(max(work_area.left + 8, bubble.left), max(work_area.left + 8, work_area.right - width - 8))
    above_y = bubble.top - height - 8
    if above_y >= work_area.top + 4:
        return Rect.from_xywh(x, above_y, width, height)

    below_y = min(bubble.bottom + 8, max(work_area.top + 4, work_area.bottom - height - 4))
    return Rect.from_xywh(x, below_y, width, height)


def place_capsule(composer: Rect, panel_width: int, panel_height: int, work_area: Rect) -> Rect:
    """Place lightweight translation status capsule just above the WhatsApp composer box."""
    width = max(180, min(460, int(panel_width), max(180, work_area.width - 16)))
    height = max(26, int(panel_height))
    x = min(max(work_area.left + 8, composer.left + 8), max(work_area.left + 8, work_area.right - width - 8))
    above_y = composer.top - height - CAPSULE_GAP
    if above_y >= work_area.top + 4:
        y = above_y
    else:
        y = min(composer.bottom + CAPSULE_GAP, max(work_area.top + 4, work_area.bottom - height - 4))
    return Rect.from_xywh(x, y, width, height)


def decide_monitor(
    *,
    foreground_hwnd: int | None,
    whatsapp_hwnd: int | None,
    own_hwnds: set[int] | frozenset[int] = frozenset(),
    minimized: bool = False,
    has_window: bool = False,
) -> MonitorDecision:
    if not has_window or not whatsapp_hwnd or minimized:
        return MonitorDecision(should_poll=False, should_show_chrome=False)
    is_front = foreground_hwnd == whatsapp_hwnd or (foreground_hwnd in own_hwnds)
    return MonitorDecision(should_poll=is_front, should_show_chrome=is_front)


__all__ = [
    "SIDEBAR_MIN_WIDTH",
    "SIDEBAR_MAX_WIDTH",
    "Rect",
    "SidebarPlacement",
    "MonitorDecision",
    "place_sidebar",
    "place_hover",
    "place_capsule",
    "decide_monitor",
]
