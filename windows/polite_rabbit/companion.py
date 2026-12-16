"""WhatsApp out-of-process companion: non-activating sidebar, hover card, and status capsule."""
from __future__ import annotations

import ctypes
import math
import queue
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, replace
from typing import Callable

from .bubble_parser import MessageDirection, make_anchor, parse_bubble, should_translate
from .cache import normalize_cache_text
from .config import Config, clamp_sidebar_width
from .gemini_client import GeminiError
from .layout import (
    Rect,
    decide_monitor,
    place_capsule,
    place_hover,
    place_sidebar,
)
from .translator import TranslationCancelled
from .uia_reader import UIASnapshot, WhatsAppUIAReader

IS_WINDOWS = sys.platform == "win32"

WA_GREEN = "#25D366"
WA_GREEN_SOFT = "#E9FBF0"
BG_PANEL = "#F8FAFC"
BG_CARD = "#FFFFFF"
BORDER_SUBTLE = "#E2E8F0"
TEXT_PRIMARY = "#0F172A"
TEXT_SECONDARY = "#64748B"

_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_HWND_TOPMOST = -1
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_SWP_FRAMECHANGED = 0x0020
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001


@dataclass
class TranslateCard:
    id: str
    anchor: str
    source: str
    translation: str | None
    is_loading: bool
    note: str | None
    direction: MessageDirection
    prompt_sig: str = ""


@dataclass(frozen=True)
class HitTarget:
    id: str
    rect: Rect


def build_cards_from_snapshot(
    snap: UIASnapshot,
    *,
    read_scope: str,
    paused: bool,
    previous_cards: list[TranslateCard],
    model: str = "",
    prompt_en_to_zh: str = "",
) -> tuple[list[TranslateCard], list[HitTarget], str]:
    """Pure transformation from a UIA snapshot into ordered translation cards and hover hit boxes."""
    prompt_sig = f"{model}|{prompt_en_to_zh}"
    prev_map = {card.id: card for card in previous_cards}
    container_mid = snap.container_rect.mid_x if snap.container_rect else snap.window_rect.mid_x
    seen: dict[str, int] = {}
    cards: list[TranslateCard] = []
    hits: list[HitTarget] = []

    ordered = sorted(snap.bubbles, key=lambda b: (b.rect.top, b.rect.left))
    for bubble in ordered:
        parsed = parse_bubble(bubble.text, bubble_mid_x=bubble.rect.mid_x, container_mid_x=container_mid)
        if not should_translate(parsed.raw, parsed.body):
            continue
        if read_scope == "incoming_only" and parsed.direction == MessageDirection.OUTGOING:
            continue
        base = f"{parsed.direction.value}|{normalize_cache_text(parsed.body)}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        card_id = f"{base}#{count}"
        prev = prev_map.get(card_id)
        if prev is not None and prev.prompt_sig != prompt_sig:
            prev = None
        cards.append(
            TranslateCard(
                id=card_id,
                anchor=make_anchor(parsed.body),
                source=parsed.body,
                translation=prev.translation if prev else None,
                is_loading=(prev is None or (prev.translation is None and prev.note is None)) and not paused,
                note=prev.note if prev else None,
                direction=parsed.direction,
                prompt_sig=prompt_sig,
            )
        )
        hits.append(HitTarget(id=card_id, rect=bubble.rect))

    signature = "|".join(c.id for c in cards) + f"|{snap.chat_title}|{read_scope}|{paused}|{prompt_sig}"
    return cards, hits, signature


def get_top_hwnd(window: tk.Toplevel) -> int:
    if not IS_WINDOWS:
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = int(window.winfo_id())
        parent = user32.GetParent(hwnd)
        return int(parent or hwnd)
    except Exception:
        return 0


def apply_no_activate_style(window: tk.Toplevel, *, click_through: bool = False) -> int:
    """Apply WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST so companion chrome never steals focus."""
    if not IS_WINDOWS:
        return 0
    try:
        window.update_idletasks()
        hwnd = get_top_hwnd(window)
        if not hwnd:
            return 0
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
        get_long = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
        set_long = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
        get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        set_long.restype = ctypes.c_ssize_t

        style = get_long(hwnd, _GWL_EXSTYLE)
        style |= _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW | _WS_EX_TOPMOST
        if click_through:
            style |= _WS_EX_TRANSPARENT
        set_long(hwnd, _GWL_EXSTYLE, style)
        user32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            ctypes.c_void_p(_HWND_TOPMOST),
            0, 0, 0, 0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
        )
        return hwnd
    except Exception:
        return 0


def position_no_activate(window: tk.Toplevel, rect: Rect) -> None:
    """Move, resize, and show a floating companion window without stealing keyboard focus."""
    window.geometry(rect.as_geometry())
    if IS_WINDOWS:
        try:
            hwnd = get_top_hwnd(window)
            if hwnd:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.SetWindowPos(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_void_p(_HWND_TOPMOST),
                    int(rect.left),
                    int(rect.top),
                    max(1, int(rect.width)),
                    max(1, int(rect.height)),
                    _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
                )
                return
        except Exception:
            pass
    window.deiconify()


def get_cursor_screen_pos() -> tuple[int, int]:
    if not IS_WINDOWS:
        return (0, 0)

    class _PT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    pt = _PT()
    try:
        ctypes.WinDLL("user32", use_last_error=True).GetCursorPos(ctypes.byref(pt))
    except Exception:
        return (0, 0)
    return int(pt.x), int(pt.y)


def monitor_work_area_for_rect(rect: Rect) -> Rect:
    """Return the work area (excluding taskbar) of the monitor containing rect."""
    if IS_WINDOWS:
        try:
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)

            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long),
                ]

            class _MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_ulong), ("rcMonitor", _RECT),
                    ("rcWork", _RECT), ("dwFlags", ctypes.c_ulong),
                ]

            user32.MonitorFromRect.argtypes = [ctypes.POINTER(_RECT), ctypes.c_ulong]
            user32.MonitorFromRect.restype = ctypes.c_void_p
            user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
            user32.GetMonitorInfoW.restype = wintypes.BOOL
            r = _RECT(rect.left, rect.top, rect.right, rect.bottom)
            mon = user32.MonitorFromRect(ctypes.byref(r), 2)
            if mon:
                info = _MONITORINFO()
                info.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(mon, ctypes.byref(info)):
                    w = info.rcWork
                    return Rect(int(w.left), int(w.top), int(w.right), int(w.bottom))
        except Exception:
            pass
    return Rect(0, 0, 1920, 1040)


class SidebarWindow:
    """Non-activating right-docked companion sidebar matching Mac WA-Companion design."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        on_scope: Callable[[str], None],
        on_mode: Callable[[str], None],
        on_pause: Callable[[], None],
        on_settings: Callable[[], None],
        on_width: Callable[[int], None],
        on_copy: Callable[[str], None],
        on_speak: Callable[[str], None],
    ):
        self.root = root
        self.on_scope = on_scope
        self.on_mode = on_mode
        self.on_pause = on_pause
        self.on_settings = on_settings
        self.on_width = on_width
        self.on_copy = on_copy
        self.on_speak = on_speak

        self.window = tk.Toplevel(root)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.configure(bg=BORDER_SUBTLE)
        self.window.withdraw()
        self.visible = False
        self.last_rect: Rect | None = None
        self.dock_side = "right"
        self._drag_origin: tuple[int, int] | None = None
        self.hwnd = apply_no_activate_style(self.window, click_through=False)

        self._shell = tk.Frame(self.window, bg=BG_PANEL)
        self._shell.pack(fill="both", expand=True, padx=1, pady=1)

        # Header
        header = tk.Frame(self._shell, bg=BG_PANEL, padx=12, pady=10)
        header.pack(fill="x")

        top_row = tk.Frame(header, bg=BG_PANEL)
        top_row.pack(fill="x")
        tk.Label(top_row, text="●", fg=WA_GREEN, bg=BG_PANEL, font=("Segoe UI", 10, "bold")).pack(side="left")
        tk.Label(
            top_row, text="礼貌兔兔", fg=TEXT_PRIMARY, bg=BG_PANEL,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side="left", padx=(6, 0))

        self._settings_btn = tk.Button(
            top_row, text="设置", relief="flat", bd=0, bg=BG_PANEL, fg=TEXT_SECONDARY,
            activebackground=BORDER_SUBTLE, font=("Microsoft YaHei UI", 9),
            cursor="hand2", command=self.on_settings,
        )
        self._settings_btn.pack(side="right")
        self._pause_btn = tk.Button(
            top_row, text="暂停", relief="flat", bd=0, bg=BG_PANEL, fg=TEXT_SECONDARY,
            activebackground=BORDER_SUBTLE, font=("Microsoft YaHei UI", 9),
            cursor="hand2", command=self.on_pause,
        )
        self._pause_btn.pack(side="right", padx=(0, 6))

        # Toggle pills row
        toggle_row = tk.Frame(header, bg=BG_PANEL)
        toggle_row.pack(fill="x", pady=(8, 0))

        scope_box = tk.Frame(toggle_row, bg="#E9EEF5", padx=2, pady=2)
        scope_box.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._btn_incoming = tk.Button(
            scope_box, text="仅对方", relief="flat", bd=0, cursor="hand2",
            font=("Microsoft YaHei UI", 9), command=lambda: self.on_scope("incoming_only"),
        )
        self._btn_incoming.pack(side="left", fill="x", expand=True)
        self._btn_both = tk.Button(
            scope_box, text="双向", relief="flat", bd=0, cursor="hand2",
            font=("Microsoft YaHei UI", 9), command=lambda: self.on_scope("both"),
        )
        self._btn_both.pack(side="left", fill="x", expand=True)

        mode_box = tk.Frame(toggle_row, bg="#E9EEF5", padx=2, pady=2)
        mode_box.pack(side="left", fill="x", expand=True)
        self._btn_sidebar = tk.Button(
            mode_box, text="侧栏", relief="flat", bd=0, cursor="hand2",
            font=("Microsoft YaHei UI", 9), command=lambda: self.on_mode("sidebar"),
        )
        self._btn_sidebar.pack(side="left", fill="x", expand=True)
        self._btn_hover = tk.Button(
            mode_box, text="悬停", relief="flat", bd=0, cursor="hand2",
            font=("Microsoft YaHei UI", 9), command=lambda: self.on_mode("hover"),
        )
        self._btn_hover.pack(side="left", fill="x", expand=True)

        # Banner
        self._banner = tk.Label(
            self._shell, text="", bg=WA_GREEN_SOFT, fg=TEXT_PRIMARY,
            font=("Microsoft YaHei UI", 9), anchor="w", justify="left", padx=12, pady=5, wraplength=280,
        )

        # Scrollable cards canvas
        list_wrap = tk.Frame(self._shell, bg=BG_PANEL)
        list_wrap.pack(fill="both", expand=True)
        self._canvas = tk.Canvas(list_wrap, bg=BG_PANEL, highlightthickness=0, bd=0)
        self._scrollbar = tk.Scrollbar(list_wrap, orient="vertical", command=self._canvas.yview)
        self._cards_frame = tk.Frame(self._canvas, bg=BG_PANEL)
        self._cards_window = self._canvas.create_window((0, 0), window=self._cards_frame, anchor="nw")
        self._canvas.configure(yscrollcommand=self._scrollbar.set)
        self._canvas.pack(side="left", fill="both", expand=True)
        self._scrollbar.pack(side="right", fill="y")

        self._cards_frame.bind("<Configure>", self._on_cards_configure)
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        self._canvas.bind("<MouseWheel>", self._on_mousewheel)

        # Footer + resize grip
        footer_bar = tk.Frame(self._shell, bg=BG_PANEL, padx=12, pady=6)
        footer_bar.pack(fill="x", side="bottom")
        self._footer_label = tk.Label(
            footer_bar, text="", fg=TEXT_SECONDARY, bg=BG_PANEL,
            font=("Microsoft YaHei UI", 8), anchor="w",
        )
        self._footer_label.pack(side="left", fill="x", expand=True)
        self._resize_grip = tk.Label(
            footer_bar, text="↔", fg=TEXT_SECONDARY, bg=BG_PANEL,
            font=("Segoe UI", 9), cursor="sb_h_double_arrow",
        )
        self._resize_grip.pack(side="right")
        self._resize_grip.bind("<ButtonPress-1>", self._start_resize)
        self._resize_grip.bind("<B1-Motion>", self._do_resize)
        self._resize_grip.bind("<ButtonRelease-1>", self._end_resize)

        self._render_key = None

    def _on_cards_configure(self, _event=None) -> None:
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self._canvas.itemconfigure(self._cards_window, width=event.width)

    def _on_mousewheel(self, event) -> None:
        delta = -1 if event.delta > 0 else 1
        self._canvas.yview_scroll(delta * 2, "units")

    def _start_resize(self, event) -> None:
        width = self.last_rect.width if self.last_rect else 320
        self._drag_origin = (event.x_root, width)

    def _do_resize(self, event) -> None:
        if self._drag_origin is None:
            return
        start_x, start_w = self._drag_origin
        delta = event.x_root - start_x
        new_width = clamp_sidebar_width(start_w + (delta if self.dock_side == "right" else -delta))
        self.on_width(new_width)

    def _end_resize(self, _event) -> None:
        self._drag_origin = None

    def show_at(self, rect: Rect, dock_side: str) -> None:
        self.dock_side = dock_side
        if self.last_rect != rect or not self.visible:
            self.last_rect = rect
            position_no_activate(self.window, rect)
            self.hwnd = apply_no_activate_style(self.window, click_through=False)
            self.visible = True

    def hide(self) -> None:
        if self.visible:
            self.window.withdraw()
            self.visible = False

    def destroy(self) -> None:
        try:
            self.window.destroy()
        except Exception:
            pass

    def update_view(
        self,
        *,
        cards: list[TranslateCard],
        highlighted_id: str | None,
        banner: str | None,
        footer: str,
        read_scope: str,
        display_mode: str,
        paused: bool,
    ) -> None:
        self._pause_btn.configure(text="继续" if paused else "暂停")
        self._footer_label.configure(text=footer)

        def _paint_pill(btn: tk.Button, active: bool) -> None:
            btn.configure(
                bg=BG_CARD if active else "#E9EEF5",
                fg=TEXT_PRIMARY if active else TEXT_SECONDARY,
                font=("Microsoft YaHei UI", 9, "bold" if active else "normal"),
            )

        _paint_pill(self._btn_incoming, read_scope == "incoming_only")
        _paint_pill(self._btn_both, read_scope == "both")
        _paint_pill(self._btn_sidebar, display_mode == "sidebar")
        _paint_pill(self._btn_hover, display_mode == "hover")

        if banner:
            self._banner.configure(text=banner)
            if not self._banner.winfo_ismapped():
                self._banner.pack(fill="x", before=self._canvas.master)
        elif self._banner.winfo_ismapped():
            self._banner.pack_forget()

        state_key = (
            tuple((c.id, c.translation, c.is_loading, c.note) for c in cards),
            highlighted_id,
            paused,
            self.last_rect.width if self.last_rect else 320,
        )
        if state_key == self._render_key:
            return
        self._render_key = state_key

        for child in self._cards_frame.winfo_children():
            child.destroy()

        wrap_px = max(180, (self.last_rect.width if self.last_rect else 320) - 56)
        if not cards:
            tk.Label(
                self._cards_frame,
                text="已暂停" if paused else "这一屏没有要翻译的英文",
                fg=TEXT_SECONDARY,
                bg=BG_PANEL,
                font=("Microsoft YaHei UI", 9),
                anchor="w",
                padx=12,
                pady=12,
            ).pack(fill="x")
            return

        for card in cards:
            highlighted = card.id == highlighted_id
            outer = tk.Frame(
                self._cards_frame,
                bg=WA_GREEN if highlighted else BORDER_SUBTLE,
                padx=1,
                pady=1,
            )
            outer.pack(fill="x", padx=10, pady=5)
            inner_bg = WA_GREEN_SOFT if highlighted else BG_CARD
            row = tk.Frame(outer, bg=inner_bg)
            row.pack(fill="x")
            stripe = tk.Frame(row, bg=WA_GREEN if highlighted else inner_bg, width=3)
            stripe.pack(side="left", fill="y")
            body = tk.Frame(row, bg=inner_bg, padx=8, pady=7)
            body.pack(side="left", fill="both", expand=True)

            head = tk.Frame(body, bg=inner_bg)
            head.pack(fill="x")
            tk.Label(
                head, text=f"“ {card.anchor}", fg=TEXT_SECONDARY, bg=inner_bg,
                font=("Segoe UI", 8), anchor="w",
            ).pack(side="left", fill="x", expand=True)
            if card.translation:
                tk.Button(
                    head, text="复制", relief="flat", bd=0, bg=inner_bg, fg=TEXT_SECONDARY,
                    activebackground=BORDER_SUBTLE, font=("Microsoft YaHei UI", 8), cursor="hand2",
                    command=lambda t=card.translation: self.on_copy(t),
                ).pack(side="right")
                tk.Button(
                    head, text="读", relief="flat", bd=0, bg=inner_bg, fg=TEXT_SECONDARY,
                    activebackground=BORDER_SUBTLE, font=("Microsoft YaHei UI", 8), cursor="hand2",
                    command=lambda t=card.translation: self.on_speak(t),
                ).pack(side="right", padx=(0, 4))

            if card.translation is not None:
                msg_text, msg_color = card.translation, TEXT_PRIMARY
            elif card.is_loading:
                msg_text, msg_color = "翻译中…", TEXT_SECONDARY
            else:
                msg_text, msg_color = card.note or " ", TEXT_SECONDARY
            tk.Label(
                body, text=msg_text, fg=msg_color, bg=inner_bg,
                font=("Microsoft YaHei UI", 10), justify="left", anchor="w", wraplength=wrap_px,
            ).pack(fill="x", pady=(3, 0))

        self.root.after(10, lambda: self._canvas.yview_moveto(1.0))


class HoverCardWindow:
    """Floating Chinese tooltip shown on 150ms hover over an English WhatsApp bubble."""

    def __init__(self, root: tk.Tk, *, on_copy: Callable[[str], None], on_speak: Callable[[str], None]):
        self.root = root
        self.on_copy = on_copy
        self.on_speak = on_speak
        self.window = tk.Toplevel(root)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.configure(bg=BORDER_SUBTLE)
        self.window.withdraw()
        self.visible = False
        self.last_rect: Rect | None = None
        self._text = ""
        self.hwnd = apply_no_activate_style(self.window, click_through=False)

        shell = tk.Frame(self.window, bg=BG_CARD, padx=12, pady=10)
        shell.pack(fill="both", expand=True, padx=1, pady=1)

        head = tk.Frame(shell, bg=BG_CARD)
        head.pack(fill="x")
        tk.Label(head, text="●", fg=WA_GREEN, bg=BG_CARD, font=("Segoe UI", 9, "bold")).pack(side="left")
        tk.Label(
            head, text="礼貌兔兔 · 悬停翻译", fg=TEXT_PRIMARY, bg=BG_CARD,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left", padx=(5, 0))
        self._copy_btn = tk.Button(
            head, text="复制", relief="flat", bd=0, bg=BG_CARD, fg=TEXT_SECONDARY,
            activebackground=BORDER_SUBTLE, font=("Microsoft YaHei UI", 8), cursor="hand2",
            command=self._handle_copy,
        )
        self._copy_btn.pack(side="right")
        self._speak_btn = tk.Button(
            head, text="朗读", relief="flat", bd=0, bg=BG_CARD, fg=TEXT_SECONDARY,
            activebackground=BORDER_SUBTLE, font=("Microsoft YaHei UI", 8), cursor="hand2",
            command=lambda: self.on_speak(self._text),
        )
        self._speak_btn.pack(side="right", padx=(0, 6))

        body_wrap = tk.Frame(shell, bg=BG_CARD)
        body_wrap.pack(fill="both", expand=True, pady=(6, 0))
        self._body = tk.Text(
            body_wrap,
            fg=TEXT_PRIMARY,
            bg=BG_CARD,
            font=("Microsoft YaHei UI", 10),
            wrap="word",
            bd=0,
            highlightthickness=0,
            relief="flat",
            cursor="arrow",
            height=3,
        )
        self._body_scroll = tk.Scrollbar(body_wrap, orient="vertical", command=self._body.yview)
        self._body.configure(yscrollcommand=self._body_scroll.set, state="disabled")
        self._body.pack(side="left", fill="both", expand=True)

    def _handle_copy(self) -> None:
        if not self._text:
            return
        self.on_copy(self._text)
        self._copy_btn.configure(text="已复制", fg=WA_GREEN)
        self.window.after(1200, lambda: self._copy_btn.configure(text="复制", fg=TEXT_SECONDARY) if self.window.winfo_exists() else None)

    def show(self, text: str, bubble_rect: Rect, work_area: Rect) -> Rect | None:
        self._text = text or "翻译中…"
        self._body.configure(state="normal")
        self._body.delete("1.0", "end")
        self._body.insert("1.0", self._text)
        self._body.configure(state="disabled")
        lines = min(8, max(2, int(math.ceil(max(len(self._text), 8) / 16.0))))
        desired_h = 56 + lines * 22
        rect = place_hover(bubble_rect, 280, desired_h, work_area)
        if rect is None:
            self.last_rect = None
            self.hide()
            return None
        if rect.height < desired_h or len(self._text) > 120:
            if not self._body_scroll.winfo_ismapped():
                self._body_scroll.pack(side="right", fill="y")
        elif self._body_scroll.winfo_ismapped():
            self._body_scroll.pack_forget()
        self.last_rect = rect
        position_no_activate(self.window, rect)
        self.hwnd = apply_no_activate_style(self.window, click_through=False)
        self.visible = True
        return rect

    def hide(self) -> None:
        if self.visible:
            self.window.withdraw()
            self.visible = False

    def contains_point(self, px: int, py: int) -> bool:
        return self.visible and self.last_rect is not None and self.last_rect.contains(px, py)

    def destroy(self) -> None:
        try:
            self.window.destroy()
        except Exception:
            pass


class StatusCapsuleWindow:
    """Click-through lightweight translation status pill anchored above WhatsApp composer."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.window = tk.Toplevel(root)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.configure(bg=BORDER_SUBTLE)
        self.window.withdraw()
        self.visible = False
        self.last_rect: Rect | None = None
        self._text = ""
        self.hwnd = apply_no_activate_style(self.window, click_through=True)

        inner = tk.Frame(self.window, bg="#FFFFFF", padx=10, pady=4)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        self._dot = tk.Label(inner, text="●", fg=WA_GREEN, bg="#FFFFFF", font=("Segoe UI", 8))
        self._dot.pack(side="left", padx=(0, 5))
        self._label = tk.Label(
            inner, text="", fg=TEXT_SECONDARY, bg="#FFFFFF",
            font=("Microsoft YaHei UI", 8), anchor="w",
        )
        self._label.pack(side="left")

    def show(self, text: str, state: str, composer_rect: Rect, work_area: Rect) -> Rect:
        self._text = text
        color = TEXT_SECONDARY
        dot_color = WA_GREEN
        if state == "working":
            color = TEXT_PRIMARY
            dot_color = "#F59E0B"
        elif state == "success":
            color = "#15803D"
            dot_color = WA_GREEN
        elif state == "failure":
            color = "#B91C1C"
            dot_color = "#EF4444"
        self._dot.configure(fg=dot_color)
        self._label.configure(text=text, fg=color)
        est_width = max(188, min(440, 44 + len(text) * 11))
        rect = place_capsule(composer_rect, est_width, 28, work_area)
        self.last_rect = rect
        position_no_activate(self.window, rect)
        self.hwnd = apply_no_activate_style(self.window, click_through=True)
        self.visible = True
        return rect

    def hide(self) -> None:
        if self.visible:
            self.window.withdraw()
            self.visible = False

    def destroy(self) -> None:
        try:
            self.window.destroy()
        except Exception:
            pass


class CompanionController:
    """Coordinates UIA polling, background translation, sidebar docking, hover card, and capsule."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        get_config: Callable[[], Config],
        update_config: Callable[[Config], None],
        translator,
        open_settings: Callable[[], None],
        on_copy: Callable[[str], None],
        on_speak: Callable[[str], None],
        reader: WhatsAppUIAReader | None = None,
        work_area_provider: Callable[[Rect], Rect] = monitor_work_area_for_rect,
        cursor_provider: Callable[[], tuple[int, int]] = get_cursor_screen_pos,
        cache_status_provider: Callable[[], str] | None = None,
    ):
        self.root = root
        self.get_config = get_config
        self.update_config = update_config
        self.translator = translator
        self.open_settings = open_settings
        self.on_copy = on_copy
        self.on_speak = on_speak
        self.reader = reader or WhatsAppUIAReader()
        self.work_area_provider = work_area_provider
        self.cursor_provider = cursor_provider
        self.cache_status_provider = cache_status_provider

        self.sidebar = SidebarWindow(
            root,
            on_scope=self.set_read_scope,
            on_mode=self.set_display_mode,
            on_pause=self.toggle_pause,
            on_settings=open_settings,
            on_width=self.set_sidebar_width,
            on_copy=on_copy,
            on_speak=on_speak,
        )
        self.hover = HoverCardWindow(root, on_copy=on_copy, on_speak=on_speak)
        self.capsule = StatusCapsuleWindow(root)

        self.cards: list[TranslateCard] = []
        self.hits: list[HitTarget] = []
        self.highlighted_id: str | None = None
        self.banner: str | None = None
        self._signature = ""
        self._running = False
        self._active_session = False
        self._active_hwnd: int | None = None
        self._chat_session_id = ""
        self._capsule_epoch = 0
        self._poll_job = None
        self._mouse_job = None
        self._hover_candidate_id: str | None = None
        self._active_hover_card_id: str | None = None
        self._hover_since = 0.0
        self._leave_since = 0.0
        self._capsule_state = "idle"
        self._capsule_text = get_config().idle_capsule_text
        self._capsule_reset_job = None
        self._last_composer_rect: Rect | None = None
        self._last_work_area: Rect | None = None
        self._rate_limited_until: float | None = None
        self._generation = 0
        self._cancel_event = threading.Event()
        self._ui_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._queue_job = None

    def _post_ui(self, fn: Callable[[], None]) -> None:
        """Thread-safe delivery to the Tk main thread without calling root.after() off-thread."""
        self._ui_queue.put(fn)

    def drain_ui_queue(self) -> int:
        processed = 0
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            try:
                fn()
            except Exception:
                pass
        return processed

    def own_hwnds(self) -> frozenset[int]:
        handles = {
            h for h in (self.sidebar.hwnd, self.hover.hwnd, self.capsule.hwnd) if h
        }
        return frozenset(handles)

    def _is_session_still_foreground(self) -> bool:
        if not self._active_session or self._active_hwnd is None:
            return False
        try:
            fg = self.reader.foreground_hwnd()
        except Exception:
            return False
        if fg is None:
            return False
        return fg == self._active_hwnd or (fg in self.own_hwnds())

    def _cancel_pending_translations(self) -> None:
        self._generation += 1
        self._cancel_event.set()
        self._cancel_event = threading.Event()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._schedule_queue(40)
        self._schedule_poll(50)
        self._schedule_mouse(80)

    def stop(self) -> None:
        self._running = False
        for job_attr in ("_queue_job", "_poll_job", "_mouse_job", "_capsule_reset_job"):
            job = getattr(self, job_attr, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
                setattr(self, job_attr, None)
        self.hide_chrome()
        self.sidebar.destroy()
        self.hover.destroy()
        self.capsule.destroy()
        self.reader.close()

    def _schedule_queue(self, delay_ms: int) -> None:
        if not self._running:
            return
        self._queue_job = self.root.after(delay_ms, self._queue_step)

    def _queue_step(self) -> None:
        self._queue_job = None
        if not self._running:
            return
        self.drain_ui_queue()
        self._schedule_queue(40)

    def refresh_settings(self) -> None:
        config = self.get_config()
        if self._capsule_state == "idle":
            self._capsule_text = config.idle_capsule_text
        self._signature = ""
        if config.paused:
            self._cancel_pending_translations()
            for card in self.cards:
                if card.translation is None:
                    card.is_loading = False
        if config.display_mode == "hover":
            self.sidebar.hide()
        else:
            self.hover.hide()
        self._repaint_sidebar()

    def set_read_scope(self, scope: str) -> None:
        self.update_config(replace(self.get_config(), read_scope=scope))
        self.refresh_settings()

    def set_display_mode(self, mode: str) -> None:
        self.update_config(replace(self.get_config(), display_mode=mode))
        self.refresh_settings()

    def toggle_pause(self) -> None:
        cfg = self.get_config()
        new_paused = not cfg.paused
        if new_paused:
            self._cancel_pending_translations()
            self.hover.hide()
        self.update_config(replace(cfg, paused=new_paused))
        self.refresh_settings()

    def set_sidebar_width(self, width: int) -> None:
        clamped = clamp_sidebar_width(width)
        cfg = self.get_config()
        if cfg.sidebar_width != clamped:
            self.update_config(replace(cfg, sidebar_width=clamped))

    def set_capsule_status(self, state: str, message: str = "") -> None:
        if not self._active_session or self._active_hwnd is None:
            return
        epoch = self._capsule_epoch
        hwnd = self._active_hwnd
        chat_id = self._chat_session_id
        self._post_ui(lambda: self._apply_capsule_status(state, message, epoch, hwnd, chat_id))

    def _apply_capsule_status(
        self,
        state: str,
        message: str,
        epoch: int | None = None,
        hwnd: int | None = None,
        chat_id: str | None = None,
    ) -> None:
        if epoch is not None and (
            epoch != self._capsule_epoch
            or hwnd != self._active_hwnd
            or chat_id != self._chat_session_id
        ):
            return
        if not self._is_session_still_foreground():
            self.hide_chrome()
            return
        if self._capsule_reset_job is not None:
            try:
                self.root.after_cancel(self._capsule_reset_job)
            except Exception:
                pass
            self._capsule_reset_job = None
        self._capsule_state = state
        self._capsule_text = message or self.get_config().idle_capsule_text
        if self._last_composer_rect is not None and self._last_work_area is not None:
            self.capsule.show(self._capsule_text, self._capsule_state, self._last_composer_rect, self._last_work_area)
        cb_epoch = self._capsule_epoch
        cb_hwnd = self._active_hwnd
        cb_chat = self._chat_session_id
        if state == "success":
            self._capsule_reset_job = self.root.after(
                1500, lambda: self._reset_capsule_idle(cb_epoch, cb_hwnd, cb_chat)
            )
        elif state == "failure":
            self._capsule_reset_job = self.root.after(
                2200, lambda: self._reset_capsule_idle(cb_epoch, cb_hwnd, cb_chat)
            )

    def _reset_capsule_idle(
        self,
        epoch: int | None = None,
        hwnd: int | None = None,
        chat_id: str | None = None,
    ) -> None:
        self._capsule_reset_job = None
        if epoch is not None and (
            epoch != self._capsule_epoch
            or hwnd != self._active_hwnd
            or chat_id != self._chat_session_id
        ):
            return
        self._capsule_state = "idle"
        self._capsule_text = self.get_config().idle_capsule_text
        if not self._is_session_still_foreground():
            self.hide_chrome()
            return
        if self._last_composer_rect is not None and self._last_work_area is not None and self.capsule.visible:
            self.capsule.show(self._capsule_text, "idle", self._last_composer_rect, self._last_work_area)

    def hide_chrome(self) -> None:
        self._active_session = False
        self._active_hwnd = None
        self._chat_session_id = ""
        self._capsule_epoch += 1
        self._capsule_state = "idle"
        self._capsule_text = self.get_config().idle_capsule_text
        if self._capsule_reset_job is not None:
            try:
                self.root.after_cancel(self._capsule_reset_job)
            except Exception:
                pass
            self._capsule_reset_job = None
        self._cancel_pending_translations()
        self.sidebar.hide()
        self.hover.hide()
        self.capsule.hide()
        self.hits = []
        self.highlighted_id = None
        self._hover_candidate_id = None
        self._active_hover_card_id = None
        self._hover_since = 0.0
        self._leave_since = 0.0
        self._last_composer_rect = None
        self._last_work_area = None
        self._signature = ""

    def _schedule_poll(self, delay_ms: int) -> None:
        if not self._running:
            return
        self._poll_job = self.root.after(delay_ms, self._poll_step)

    def _poll_step(self) -> None:
        self._poll_job = None
        if not self._running:
            return
        try:
            self.tick_once()
        except Exception:
            pass
        self._schedule_poll(250)

    def _schedule_mouse(self, delay_ms: int) -> None:
        if not self._running:
            return
        self._mouse_job = self.root.after(delay_ms, self._mouse_step)

    def _mouse_step(self) -> None:
        self._mouse_job = None
        if not self._running:
            return
        try:
            self.mouse_tick()
        except Exception:
            pass
        self._schedule_mouse(60)

    def tick_once(self) -> UIASnapshot | None:
        """Run one synchronous poll cycle (also directly callable from automated integration tests)."""
        self.drain_ui_queue()
        snap = self.reader.snapshot()
        fg = self.reader.foreground_hwnd()
        decision = decide_monitor(
            foreground_hwnd=fg,
            whatsapp_hwnd=snap.hwnd if snap else None,
            own_hwnds=self.own_hwnds(),
            minimized=snap.minimized if snap else False,
            has_window=snap is not None,
        )
        if not decision.should_show_chrome or snap is None:
            self.hide_chrome()
            return snap

        prev_hwnd = self._active_hwnd
        prev_chat_id = self._chat_session_id
        prev_ids = {h.id for h in self.hits}
        self._active_session = True
        self._active_hwnd = snap.hwnd
        config = self.get_config()
        work_area = self.work_area_provider(snap.window_rect)
        self._last_work_area = work_area

        cards, hits, next_sig = build_cards_from_snapshot(
            snap,
            read_scope=config.read_scope,
            paused=config.paused,
            previous_cards=self.cards,
            model=config.model,
            prompt_en_to_zh=config.prompt_en_to_zh,
        )
        new_chat_id = f"{snap.hwnd}|{snap.chat_title}"
        next_ids = {h.id for h in hits}
        chat_switched = (
            (prev_hwnd is not None and prev_hwnd != snap.hwnd)
            or (bool(prev_chat_id) and prev_chat_id != new_chat_id)
            or (bool(prev_ids) and not next_ids)
            or (bool(prev_ids) and bool(next_ids) and prev_ids.isdisjoint(next_ids))
        )
        self._chat_session_id = new_chat_id
        if chat_switched:
            self._cancel_pending_translations()
            self.hover.hide()
            self._active_hover_card_id = None
            self._hover_candidate_id = None
            self._hover_since = 0.0
            self._leave_since = 0.0
            self.highlighted_id = None
            if self._capsule_reset_job is not None:
                try:
                    self.root.after_cancel(self._capsule_reset_job)
                except Exception:
                    pass
                self._capsule_reset_job = None
            self._capsule_state = "idle"
            self._capsule_text = config.idle_capsule_text
            self._capsule_epoch += 1
        elif self.hover.visible and (
            self._active_hover_card_id is None or self._active_hover_card_id not in next_ids
        ):
            self.hover.hide()
            self._active_hover_card_id = None
            self._hover_candidate_id = None

        if config.display_mode == "sidebar":
            placement = place_sidebar(snap.window_rect, work_area, config.sidebar_width)
            self.sidebar.show_at(placement.rect, placement.side)
            self.hover.hide()
            self._active_hover_card_id = None
        else:
            self.sidebar.hide()

        if snap.composer_rect is not None:
            self._last_composer_rect = snap.composer_rect
            text = self._capsule_text if self._capsule_state != "idle" else config.idle_capsule_text
            self.capsule.show(text, self._capsule_state, snap.composer_rect, work_area)
        else:
            self._last_composer_rect = None
            self.capsule.hide()

        # Auto-recover after 60s rate-limit cooldown expires.
        if self._rate_limited_until is not None and time.monotonic() >= self._rate_limited_until:
            self._rate_limited_until = None
            if self.banner == "免费额度暂时限流，稍后自动恢复":
                self.banner = None
            for card in cards:
                if card.translation is None:
                    card.note = None
                    card.is_loading = not config.paused
            self._signature = ""

        self.cards = cards
        self.hits = hits

        cache_err = ""
        if self.cache_status_provider is not None:
            try:
                cache_err = self.cache_status_provider() or ""
            except Exception:
                cache_err = ""
        if not cache_err:
            cache_err = getattr(self.translator, "persistent_cache_error", "") or ""

        if config.paused:
            self.banner = "已暂停"
        elif self.banner == "已暂停":
            self.banner = cache_err or None
        elif cache_err and not self.banner:
            self.banner = cache_err
        elif not cache_err and self.banner and self.banner.startswith("本地译文缓存"):
            self.banner = None

        self._repaint_sidebar()
        if next_sig != self._signature:
            self._signature = next_sig
            self._cancel_pending_translations()
            if not config.paused:
                self._dispatch_translations(cards, config, next_sig)
        return snap

    def _repaint_sidebar(self) -> None:
        config = self.get_config()
        self.sidebar.update_view(
            cards=self.cards,
            highlighted_id=self.highlighted_id,
            banner=self.banner,
            footer=config.footer_text,
            read_scope=config.read_scope,
            display_mode=config.display_mode,
            paused=config.paused,
        )

    def _dispatch_translations(self, cards: list[TranslateCard], config: Config, signature: str) -> None:
        self._cancel_pending_translations()
        pending = [c for c in cards if c.translation is None]
        if not pending:
            return
        if not config.api_key.strip():
            self.banner = "未配置 API Key，请先在设置中填写"
            for card in pending:
                card.is_loading = False
                card.note = "需要 API Key"
            self._repaint_sidebar()
            return
        now = time.monotonic()
        if self._rate_limited_until is not None and now < self._rate_limited_until:
            self.banner = "免费额度暂时限流，稍后自动恢复"
            self._repaint_sidebar()
            return

        gen = self._generation
        batch_cancel = self._cancel_event
        jobs = [(c.id, c.source) for c in pending]

        def should_cancel() -> bool:
            return batch_cancel.is_set() or self.get_config().paused or not self._active_session

        def worker(card_id: str, source: str) -> None:
            try:
                translated = self.translator.translate(
                    source, config, "en-zh", should_cancel=should_cancel
                )
                self._post_ui(lambda cid=card_id, val=translated: self._on_card_translated(gen, signature, cid, val))
            except TranslationCancelled:
                return
            except GeminiError as error:
                self._post_ui(lambda cid=card_id, err=error: self._on_card_failed(gen, signature, cid, err))
            except Exception:
                self._post_ui(lambda cid=card_id: self._on_card_failed(gen, signature, cid, None))

        for cid, src in jobs:
            threading.Thread(target=worker, args=(cid, src), daemon=True).start()

    def _on_card_translated(self, generation: int, signature: str, card_id: str, translated: str) -> None:
        if generation != self._generation or signature != self._signature:
            return
        if not self._is_session_still_foreground():
            self.hide_chrome()
            return
        for card in self.cards:
            if card.id == card_id:
                card.translation = translated
                card.is_loading = False
                card.note = None
                break
        if self.banner in ("未配置 API Key，请先在设置中填写", "免费额度暂时限流，稍后自动恢复"):
            self.banner = None
        self._repaint_sidebar()
        if self.hover.visible and self._hover_candidate_id == card_id:
            self._present_hover(card_id)

    def _on_card_failed(self, generation: int, signature: str, card_id: str, error: GeminiError | None) -> None:
        if generation != self._generation or signature != self._signature:
            return
        if not self._is_session_still_foreground():
            self.hide_chrome()
            return
        note = str(error) if error is not None else "这条暂时没翻译成"
        if error is not None and error.code == "rate_limited":
            self._rate_limited_until = time.monotonic() + 60.0
            self.banner = "免费额度暂时限流，稍后自动恢复"
        elif error is not None:
            self.banner = note
        for card in self.cards:
            if card.id == card_id:
                card.is_loading = False
                card.note = note
                break
        self._repaint_sidebar()

    def mouse_tick(self) -> None:
        if not self._active_session or not self._is_session_still_foreground():
            self.hide_chrome()
            return
        if not self.hits:
            self.hover.hide()
            self._active_hover_card_id = None
            self._hover_candidate_id = None
            self._hover_since = 0.0
            self._leave_since = 0.0
            if self.highlighted_id is not None:
                self.highlighted_id = None
                self._repaint_sidebar()
            return
        if self.hover.visible and (
            self._active_hover_card_id is None
            or not any(h.id == self._active_hover_card_id for h in self.hits)
        ):
            self.hover.hide()
            self._active_hover_card_id = None
            self._hover_candidate_id = None
        px, py = self.cursor_provider()
        if self.hover.contains_point(px, py):
            self._leave_since = 0.0
            return
        hit = next((h for h in self.hits if h.rect.contains(px, py)), None)
        config = self.get_config()
        if config.display_mode == "sidebar":
            new_hl = hit.id if hit else None
            if new_hl != self.highlighted_id:
                self.highlighted_id = new_hl
                self._repaint_sidebar()
            return

        now = time.monotonic()
        if hit is None or config.paused:
            self._hover_candidate_id = None
            if self.hover.visible:
                if self._leave_since == 0.0:
                    self._leave_since = now
                elif now - self._leave_since >= 0.12:
                    self.hover.hide()
                    self._active_hover_card_id = None
                    self._leave_since = 0.0
            return

        self._leave_since = 0.0
        if self._hover_candidate_id != hit.id:
            self.hover.hide()
            self._active_hover_card_id = None
            self._hover_candidate_id = hit.id
            self._hover_since = now
            return
        if not self.hover.visible and now - self._hover_since >= 0.15:
            self._present_hover(hit.id)

    def _present_hover(self, card_id: str) -> None:
        if not self._is_session_still_foreground():
            self.hide_chrome()
            return
        config = self.get_config()
        if config.display_mode != "hover" or config.paused:
            self.hover.hide()
            self._active_hover_card_id = None
            return
        card = next((c for c in self.cards if c.id == card_id), None)
        hit = next((h for h in self.hits if h.id == card_id), None)
        if card is None or hit is None:
            self.hover.hide()
            self._active_hover_card_id = None
            return
        px, py = self.cursor_provider()
        if not (hit.rect.contains(px, py) or self.hover.contains_point(px, py)):
            self.hover.hide()
            self._active_hover_card_id = None
            return
        text = card.translation or card.note or "翻译中…"
        work_area = self.work_area_provider(hit.rect)
        rect = self.hover.show(text, hit.rect, work_area)
        self._active_hover_card_id = card_id if rect is not None else None
