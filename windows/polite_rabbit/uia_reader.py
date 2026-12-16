"""Windows native UI Automation (COM) + heuristic dual-engine WhatsApp reader.

Read-only out-of-process inspection: never injects DLLs, never hooks target
processes, never embeds a browser login shell. Pure stdlib ctypes COM bindings
keep PyInstaller single-file builds small and free of typelib cache issues.
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import os
import platform
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .bubble_parser import meaningful_composer_text, parse_bubble, redact_summary
from .config import diagnostics_dir
from .layout import Rect

IS_WINDOWS = sys.platform == "win32"

# Standard UI Automation ControlType IDs
UIA_BUTTON = 50000
UIA_EDIT = 50004
UIA_LIST_ITEM = 50007
UIA_LIST = 50008
UIA_TEXT = 50020
UIA_CUSTOM = 50025
UIA_GROUP = 50026
UIA_DOCUMENT = 50030
UIA_WINDOW = 50032
UIA_PANE = 50033

UIA_VALUE_PATTERN_ID = 10002

CONTROL_TYPE_NAMES = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}

# Known WinUI3 / UWP / Desktop WhatsApp AutomationId candidates
KNOWN_CONTAINER_IDS = frozenset({
    "messageslist", "messagelist", "messageslistview", "chatmessagestableview",
    "conversationmessageslist", "messages_list",
})
KNOWN_BUBBLE_IDS = frozenset({
    "bubblelistitem", "messagebubble", "wamessagebubbletableviewcell",
    "messagebubbleitem", "chatbubble",
})
KNOWN_COMPOSER_IDS = frozenset({
    "inputbartextbox", "messageinput", "chatbar_composertextview",
    "composertextbox", "composer", "textinput",
})
KNOWN_HEADER_IDS = frozenset({
    "titlebutton", "conversationtitle", "navigationbar_headerviewbutton",
    "chatheader", "headertitle",
})
KNOWN_SIDEBAR_IDS = frozenset({
    "chatlist", "chatslist", "conversationlist", "conversationslist",
    "sidebar", "navigationpane", "chatlistcontainer", "leftsidebar",
})
KNOWN_SEARCH_IDS = frozenset({
    "search", "searchbox", "searchinput", "chatsearchbox",
    "filterinput", "searchtextbox", "searchbar",
})
COMPOSER_HINTS = ("撰写消息", "输入消息", "type a message", "write a message")
SEARCH_HINTS = ("search", "搜索", "查找", "筛选", "filter chats")

WHATSAPP_PROCESS_NAMES = frozenset({"whatsapp.exe", "applicationframehost.exe"})
BROWSER_PROCESS_NAMES = frozenset({
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
    "opera.exe", "vivaldi.exe", "arc.exe", "iexplore.exe",
})
BROWSER_TITLE_MARKERS = (
    "google chrome", "microsoft edge", "mozilla firefox",
    "brave", "opera", "vivaldi", "safari",
)
SAFE_DIAG_IDS = (
    KNOWN_CONTAINER_IDS
    | KNOWN_BUBBLE_IDS
    | KNOWN_COMPOSER_IDS
    | KNOWN_HEADER_IDS
    | KNOWN_SIDEBAR_IDS
    | KNOWN_SEARCH_IDS
    | frozenset({"textblock", "scrollviewer", "listview", "listbox", "edit", "richeditbox"})
)
SAFE_DIAG_CLASSES = frozenset({
    "applicationframewindow", "winuidesktopwin32windowclass",
    "windows.ui.core.corewindow", "desktopwindowxamlsource",
    "listview", "listviewitem", "listbox", "scrollviewer",
    "textblock", "textbox", "richeditbox", "edit", "static",
    "button", "tk", "tkchild", "tktoplevel", "frame", "scrollbar",
    "winui", "customhost", "chatarea",
})


@dataclass(frozen=True)
class UIANode:
    depth: int
    control_type: int
    name: str
    automation_id: str
    class_name: str
    value: str
    rect: Rect
    is_offscreen: bool = False
    has_focus: bool = False
    index: int = 0
    parent_index: int | None = None

    @property
    def control_type_name(self) -> str:
        return CONTROL_TYPE_NAMES.get(self.control_type, str(self.control_type))


@dataclass(frozen=True)
class UIABubble:
    text: str
    rect: Rect
    engine: str = "known"  # "known" | "heuristic"


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    process_name: str
    class_name: str
    rect: Rect
    minimized: bool
    visible: bool = True


@dataclass(frozen=True)
class UIASnapshot:
    hwnd: int
    window_title: str
    process_name: str
    window_rect: Rect
    minimized: bool
    chat_title: str
    container_rect: Rect | None
    bubbles: list[UIABubble] = field(default_factory=list)
    composer_rect: Rect | None = None
    composer_focused: bool = False
    composer_text: str = ""
    engine_used: str = "none"
    walk_ms: float = 0.0
    node_count: int = 0


def _proc_basename(process_name: str) -> str:
    if not process_name:
        return ""
    return process_name.replace("\\", "/").rsplit("/", 1)[-1].casefold()


def is_whatsapp_window(
    title: str,
    process_name: str = "",
    *,
    class_name: str = "",
    host_title_override: str | None = None,
) -> bool:
    """Identify official Microsoft Store WhatsApp desktop (or test host when overridden)."""
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        return False
    lower_title = cleaned_title.casefold()
    # Never latch onto our own windows.
    if "礼貌兔兔" in cleaned_title or "politerabbit" in lower_title:
        return False
    override = host_title_override if host_title_override is not None else os.environ.get("POLITE_RABBIT_HOST_TITLE", "")
    if override:
        return override.casefold() in lower_title
    proc = _proc_basename(process_name)
    if proc in BROWSER_PROCESS_NAMES:
        return False
    if any(marker in lower_title for marker in BROWSER_TITLE_MARKERS):
        return False
    if proc == "whatsapp.exe":
        return True
    if "whatsapp" not in lower_title:
        return False
    if proc == "applicationframehost.exe":
        return (not class_name) or class_name in ("ApplicationFrameWindow", "WinUIDesktopWin32WindowClass")
    return False


def is_search_box(node: UIANode, window_rect: Rect) -> bool:
    """Identify WhatsApp search/filter inputs so hotkeys never paste into them."""
    if node.control_type not in (UIA_EDIT, UIA_DOCUMENT):
        return False
    aid = (node.automation_id or "").casefold()
    if aid in KNOWN_SEARCH_IDS or "search" in aid or "filter" in aid:
        return True
    blob = f"{node.name} {node.automation_id} {node.class_name}".casefold()
    if any(hint in blob for hint in SEARCH_HINTS):
        return True
    if window_rect.height > 0 and window_rect.width > 0:
        if node.rect.top < window_rect.top + int(window_rect.height * 0.35):
            return True
        if window_rect.width >= 560 and node.rect.right <= window_rect.left + int(window_rect.width * 0.42):
            return True
    return False


def _node_text(node: UIANode, children_map: dict[int, list[UIANode]]) -> str:
    """Collect best descriptive text from a node or its descendant text nodes."""
    candidates: list[str] = []
    for raw in (node.name, node.value):
        cleaned = (raw or "").strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    if not candidates or len(max(candidates, key=len)) < 3:
        stack = list(children_map.get(node.index, ()))
        visited = 0
        sub_parts: list[str] = []
        while stack and visited < 64:
            child = stack.pop(0)
            visited += 1
            for raw in (child.name, child.value):
                cleaned = (raw or "").strip()
                if cleaned and cleaned not in sub_parts:
                    sub_parts.append(cleaned)
            stack.extend(children_map.get(child.index, ()))
        if sub_parts:
            joined = " ".join(sub_parts).strip()
            if joined and joined not in candidates:
                candidates.append(joined)
    if not candidates:
        return ""
    for item in candidates:
        if parse_bubble(item).direction.value != "unknown":
            return item
    return max(candidates, key=len)


def _looks_like_composer(node: UIANode, window_rect: Rect) -> bool:
    if is_search_box(node, window_rect):
        return False
    aid = node.automation_id.casefold()
    if aid in KNOWN_COMPOSER_IDS:
        return True
    if node.control_type not in (UIA_EDIT, UIA_DOCUMENT):
        return False
    blob = f"{node.name} {node.automation_id} {node.class_name}".casefold()
    if any(hint in blob for hint in COMPOSER_HINTS):
        return True
    # Positional heuristic: bottom 32% of window, reasonably wide, in right chat pane.
    if window_rect.height > 0 and window_rect.width > 0:
        in_bottom = node.rect.top >= window_rect.top + int(window_rect.height * 0.68)
        wide_enough = node.rect.width >= max(120, int(window_rect.width * 0.22))
        in_chat_pane = node.rect.mid_x >= window_rect.left + window_rect.width * 0.25
        if in_bottom and wide_enough and in_chat_pane:
            return True
    return False


def _rect_inside_region(rect: Rect, region: Rect) -> bool:
    """Strict 2D containment test so left-sidebar previews or headers never leak into message pane."""
    if rect.intersection_height(region) < 8:
        return False
    if rect.mid_x < region.left or rect.mid_x > region.right:
        return False
    if rect.left < region.left - 8 or rect.right > region.right + 8:
        return False
    if rect.mid_y < region.top or rect.mid_y > region.bottom:
        return False
    return True


def _horizontal_overlap(a: Rect, b: Rect) -> int:
    return max(0, min(a.right, b.right) - max(a.left, b.left))


def _detect_sidebar_nodes(
    nodes: list[UIANode],
    window_rect: Rect,
    composer_rect: Rect | None = None,
    by_index: dict[int, UIANode] | None = None,
) -> list[UIANode]:
    """Identify left conversation list sidebar containers so their previews are never translated."""
    result: list[UIANode] = []
    seen: set[int] = set()
    by_idx = by_index or {n.index: n for n in nodes}
    tall_containers = [
        n for n in nodes
        if not n.is_offscreen
        and n.control_type in (UIA_LIST, UIA_PANE, UIA_GROUP, UIA_CUSTOM)
        and n.rect.width >= 80
        and n.rect.height >= 100
        and n.automation_id.casefold() not in KNOWN_CONTAINER_IDS
    ]
    for node in nodes:
        if node.is_offscreen:
            continue
        aid = node.automation_id.casefold()
        if aid in KNOWN_SIDEBAR_IDS:
            result.append(node)
            seen.add(node.index)
            continue
        if node not in tall_containers:
            continue
        # Rule 1: Strictly left of the confirmed chat composer (works at any split width, e.g. 540/260, 620/280).
        if composer_rect is not None and composer_rect.left > window_rect.left + 60:
            if node.rect.right <= composer_rect.left + 12:
                result.append(node)
                seen.add(node.index)
                continue
        # Rule 2: Side-by-side two-column layout where another peer container sits cleanly to its right.
        if node.rect.left < window_rect.mid_x:
            has_right_peer = any(
                other.index != node.index
                and other.rect.width >= 120
                and node.rect.right <= other.rect.left + 24
                and node.rect.intersection_height(other.rect) >= 80
                and not _is_descendant_of(other, node.index, by_idx)
                and not _is_descendant_of(node, other.index, by_idx)
                for other in tall_containers
            )
            if has_right_peer:
                result.append(node)
                seen.add(node.index)
                continue
        # Rule 3: Fallback geometry when no composer or peer container is visible.
        if (
            composer_rect is None
            and window_rect.width >= 560
            and node.control_type in (UIA_LIST, UIA_PANE, UIA_GROUP)
            and node.rect.height >= 120
            and node.rect.right <= window_rect.left + int(window_rect.width * 0.42)
        ):
            result.append(node)
            seen.add(node.index)
    return result


def _has_multiple_leaf_bubbles(node: UIANode, children_map: dict[int, list[UIANode]]) -> bool:
    """Return True if a wrapper Group/Custom contains >= 2 distinct ListItem/Text bubble children."""
    count = 0
    stack = list(children_map.get(node.index, ()))
    visited = 0
    while stack and visited < 64:
        ch = stack.pop(0)
        visited += 1
        if ch.is_offscreen:
            continue
        if ch.control_type in (UIA_LIST_ITEM, UIA_TEXT) and ch.rect.width >= 20 and ch.rect.height >= 12:
            count += 1
            if count >= 2:
                return True
            if ch.control_type == UIA_LIST_ITEM:
                continue
        stack.extend(children_map.get(ch.index, ()))
    return False


def _find_heuristic_container(
    nodes: list[UIANode],
    children_map: dict[int, list[UIANode]],
    window_rect: Rect,
    sidebar_indices: set[int],
    by_index: dict[int, UIANode],
    composer_rect: Rect | None = None,
    sidebar_right: int | None = None,
) -> tuple[UIANode | None, Rect | None]:
    """Locate the main chat message list container anchored by composer ownership, never item count alone."""
    best_node: UIANode | None = None
    best_score = -1.0
    win_area = max(1, window_rect.width * window_rect.height)
    sb_right = sidebar_right if sidebar_right is not None else window_rect.left
    # Require a confirmed ownership anchor: composer column alignment OR detected two-column sidebar.
    # Never infer message ownership from an isolated full-width list with no known container,
    # no composer, and no confirmed two-column relationship.
    if composer_rect is None and not sidebar_indices:
        return None, None
    for node in nodes:
        if node.is_offscreen or node.rect.width < 120 or node.rect.height < 80:
            continue
        if node.control_type not in (UIA_LIST, UIA_PANE, UIA_GROUP, UIA_CUSTOM):
            continue
        if node.index in sidebar_indices or any(_is_descendant_of(node, s, by_index) for s in sidebar_indices):
            continue
        if composer_rect is not None:
            # Must horizontally align with the confirmed active chat composer and sit above it.
            overlap = _horizontal_overlap(node.rect, composer_rect)
            min_overlap = min(80, max(40, int(composer_rect.width * 0.5)))
            if overlap < min_overlap:
                continue
            if node.rect.left < composer_rect.left - 24:
                continue
            if node.rect.top >= composer_rect.top - 10:
                continue
        else:
            # Two-column layout without composer: must sit cleanly in the right column beyond sidebar.
            if node.rect.left < sb_right - 16:
                continue
            if node.rect.mid_x < window_rect.mid_x:
                continue

        direct_children = children_map.get(node.index, [])
        list_items = sum(
            1 for ch in direct_children
            if not ch.is_offscreen and ch.control_type in (UIA_LIST_ITEM, UIA_GROUP, UIA_TEXT, UIA_CUSTOM)
        )
        if node.control_type == UIA_LIST:
            type_bonus = 2.5
        elif (composer_rect is not None or sidebar_indices) and list_items >= 1:
            type_bonus = 1.5
        elif list_items >= 2:
            type_bonus = 1.0
        else:
            continue

        area_ratio = (node.rect.width * node.rect.height) / win_area
        if composer_rect is not None:
            align_penalty = (abs(node.rect.left - composer_rect.left) + abs(node.rect.right - composer_rect.right)) / max(1.0, float(window_rect.width))
            align_bonus = max(0.3, 1.5 - align_penalty)
        else:
            align_bonus = 1.2 if node.rect.mid_x >= window_rect.mid_x else 0.5
        # Cap item-count contribution tightly so sidebar preview volume can never override column ownership.
        item_factor = 1.0 + min(list_items, 4) * 0.1
        score = type_bonus * align_bonus * item_factor * (0.5 + area_ratio)
        if score > best_score:
            best_score = score
            best_node = node
    if best_node is not None:
        return best_node, best_node.rect
    if composer_rect is not None:
        left_edge = max(sb_right, composer_rect.left - 8)
        right_edge = min(window_rect.right - 4, composer_rect.right + 16)
        if right_edge - left_edge >= 80:
            fallback = Rect(
                left=left_edge,
                top=window_rect.top + 78,
                right=right_edge,
                bottom=max(window_rect.top + 150, composer_rect.top - 2),
            )
            return None, fallback
    # Ambiguous layout with neither confirmed container nor composer: stop translating (0 bubbles).
    return None, None


def _is_descendant_of(node: UIANode, ancestor_index: int, by_index: dict[int, UIANode]) -> bool:
    cur = node.parent_index
    hops = 0
    while cur is not None and hops < 32:
        if cur == ancestor_index:
            return True
        parent = by_index.get(cur)
        cur = parent.parent_index if parent is not None else None
        hops += 1
    return False


def _dedupe_and_sort_bubbles(bubbles: list[UIABubble]) -> list[UIABubble]:
    deduped: list[UIABubble] = []
    seen: set[tuple[str, int, int]] = set()
    ordered = sorted(bubbles, key=lambda b: (b.rect.top, b.rect.left))
    for item in ordered:
        sig = (" ".join(item.text.split()), item.rect.top // 6, item.rect.left // 12)
        if sig in seen:
            continue
        seen.add(sig)
        deduped.append(item)
    return deduped


def extract_snapshot_from_nodes(
    *,
    window: WindowInfo,
    nodes: list[UIANode],
    walk_ms: float = 0.0,
) -> UIASnapshot:
    """Dual-engine extraction (known AutomationIds + heuristic list bubbles) with strict region ownership."""
    by_index: dict[int, UIANode] = {node.index: node for node in nodes}
    children_map: dict[int, list[UIANode]] = {}
    for node in nodes:
        if node.parent_index is not None:
            children_map.setdefault(node.parent_index, []).append(node)

    # 1. Identify known sidebars first so composer lookup never latches onto a sidebar edit box.
    known_sidebar_indices = {
        n.index for n in nodes if not n.is_offscreen and n.automation_id.casefold() in KNOWN_SIDEBAR_IDS
    }

    def _in_known_sidebar(node: UIANode) -> bool:
        return node.index in known_sidebar_indices or any(
            _is_descendant_of(node, sid, by_index) for sid in known_sidebar_indices
        )

    # 2. Composer (strictly excluding search boxes & known sidebars) — anchors active chat column.
    composer_node = next(
        (
            n for n in nodes
            if n.automation_id.casefold() in KNOWN_COMPOSER_IDS
            and not n.is_offscreen
            and not _in_known_sidebar(n)
            and not is_search_box(n, window.rect)
        ),
        None,
    )
    if composer_node is None:
        composer_node = next(
            (
                n for n in nodes
                if not n.is_offscreen
                and not _in_known_sidebar(n)
                and _looks_like_composer(n, window.rect)
            ),
            None,
        )
    composer_rect = composer_node.rect if composer_node and composer_node.rect.width > 0 else None
    composer_focused = bool(composer_node.has_focus) if composer_node else False
    composer_text = ""
    if composer_node is not None:
        raw_text = composer_node.value or composer_node.name
        composer_text = meaningful_composer_text(raw_text, placeholder=composer_node.name, description=composer_node.name)

    sidebar_nodes = _detect_sidebar_nodes(nodes, window.rect, composer_rect=composer_rect, by_index=by_index)
    sidebar_indices = {n.index for n in sidebar_nodes}
    sidebar_right = max((n.rect.right for n in sidebar_nodes), default=window.rect.left)

    def _in_sidebar(node: UIANode) -> bool:
        if node.index in sidebar_indices:
            return True
        if any(_is_descendant_of(node, sid, by_index) for sid in sidebar_indices):
            return True
        if sidebar_nodes and node.rect.left < sidebar_right - 4 and node.rect.mid_x < sidebar_right:
            return True
        return False

    # 3. Header title
    header_node = next(
        (n for n in nodes if n.automation_id.casefold() in KNOWN_HEADER_IDS and not n.is_offscreen and not _in_sidebar(n)),
        None,
    )
    chat_title = _node_text(header_node, children_map) if header_node else ""

    def _is_excluded_chrome(node: UIANode) -> bool:
        if _in_sidebar(node) or is_search_box(node, window.rect):
            return True
        if composer_node is not None and (
            node.index == composer_node.index or _is_descendant_of(node, composer_node.index, by_index)
        ):
            return True
        if composer_rect is not None and node.rect.top >= composer_rect.top - 2:
            return True
        if header_node is not None and (
            node.index == header_node.index or _is_descendant_of(node, header_node.index, by_index)
        ):
            return True
        if header_node is not None and node.rect.bottom <= header_node.rect.bottom + 2:
            return True
        return False

    # 3. Engine 1: Known AutomationId container & bubbles (strict container & 2D region ownership)
    known_container = next(
        (
            n for n in nodes
            if n.automation_id.casefold() in KNOWN_CONTAINER_IDS
            and not n.is_offscreen
            and not _in_sidebar(n)
        ),
        None,
    )
    container_rect = known_container.rect if known_container and known_container.rect.width > 0 else None
    top_bound = header_node.rect.bottom if header_node is not None else window.rect.top + 36
    bottom_bound = composer_rect.top - 2 if composer_rect is not None else window.rect.bottom - 12
    default_left = max(
        sidebar_right,
        window.rect.left + (int(window.rect.width * 0.24) if window.rect.width >= 560 else 4),
    )
    chat_region = Rect(
        left=default_left,
        top=top_bound,
        right=window.rect.right - 4,
        bottom=max(top_bound + 40, bottom_bound),
    )

    bubbles: list[UIABubble] = []
    engine_used = "none"

    if known_container is not None and container_rect is not None:
        known_candidates = [
            n for n in nodes
            if not n.is_offscreen
            and n.rect.width >= 20
            and n.rect.height >= 12
            and _is_descendant_of(n, known_container.index, by_index)
            and (
                n.automation_id.casefold() in KNOWN_BUBBLE_IDS
                or n.control_type in (UIA_LIST_ITEM, UIA_TEXT)
            )
            and _rect_inside_region(n.rect, container_rect)
            and not _is_excluded_chrome(n)
        ]
    else:
        known_candidates = [
            n for n in nodes
            if not n.is_offscreen
            and n.rect.width >= 20
            and n.rect.height >= 12
            and n.automation_id.casefold() in KNOWN_BUBBLE_IDS
            and _rect_inside_region(n.rect, chat_region)
            and not _is_excluded_chrome(n)
        ]

    selected_known_indices: set[int] = set()
    # Select higher-level bubble/ListItem nodes before standalone Text nodes so child Text isn't duplicated.
    for node in sorted(
        known_candidates,
        key=lambda n: (0 if (n.automation_id.casefold() in KNOWN_BUBBLE_IDS or n.control_type == UIA_LIST_ITEM) else 1, n.depth, n.index),
    ):
        if any(_is_descendant_of(node, idx, by_index) for idx in selected_known_indices):
            continue
        text = _node_text(node, children_map)
        if text:
            selected_known_indices.add(node.index)
            bubbles.append(UIABubble(text=text, rect=node.rect, engine="known"))

    if bubbles:
        if known_container is None:
            supp_left = max(chat_region.left, composer_rect.left - 8) if composer_rect is not None else chat_region.left
            supp_right = min(chat_region.right, composer_rect.right + 16) if composer_rect is not None else chat_region.right
            supp_region = Rect(left=supp_left, top=chat_region.top, right=supp_right, bottom=chat_region.bottom)
            for node in sorted(nodes, key=lambda n: (n.depth, n.index)):
                if node.index in selected_known_indices or node.is_offscreen:
                    continue
                if node.control_type not in (UIA_LIST_ITEM, UIA_TEXT):
                    continue
                if node.rect.width < 20 or node.rect.height < 12:
                    continue
                if not _rect_inside_region(node.rect, supp_region) or _is_excluded_chrome(node):
                    continue
                if any(
                    _is_descendant_of(node, idx, by_index) or _is_descendant_of(by_index[idx], node.index, by_index)
                    for idx in selected_known_indices
                    if idx in by_index
                ):
                    continue
                text = _node_text(node, children_map)
                if text:
                    selected_known_indices.add(node.index)
                    bubbles.append(UIABubble(text=text, rect=node.rect, engine="known"))
        engine_used = "known"
    else:
        # 4. Engine 2: Heuristic list & bubble recognition (resilient to WhatsApp UI updates)
        heur_container, heur_rect = _find_heuristic_container(
            nodes,
            children_map,
            window.rect,
            sidebar_indices,
            by_index,
            composer_rect=composer_rect,
            sidebar_right=sidebar_right,
        )
        effective_rect = container_rect or heur_rect
        if effective_rect is not None:
            if sidebar_right > effective_rect.left:
                effective_rect = Rect(
                    left=sidebar_right,
                    top=effective_rect.top,
                    right=effective_rect.right,
                    bottom=effective_rect.bottom,
                )
            container_rect = effective_rect
            candidate_nodes: list[UIANode] = []
            if heur_container is not None:
                direct = [
                    ch for ch in children_map.get(heur_container.index, [])
                    if not ch.is_offscreen
                    and ch.control_type in (UIA_LIST_ITEM, UIA_GROUP, UIA_TEXT, UIA_CUSTOM)
                    and ch.rect.width >= 20
                    and ch.rect.height >= 12
                    and _rect_inside_region(ch.rect, effective_rect)
                    and not (
                        ch.control_type in (UIA_GROUP, UIA_CUSTOM)
                        and _has_multiple_leaf_bubbles(ch, children_map)
                    )
                ]
                nested_leaves = [
                    n for n in nodes
                    if not n.is_offscreen
                    and n.index != heur_container.index
                    and _is_descendant_of(n, heur_container.index, by_index)
                    and n.control_type in (UIA_LIST_ITEM, UIA_TEXT)
                    and n.rect.width >= 20
                    and 12 <= n.rect.height <= max(400, int(effective_rect.height * 0.85))
                    and _rect_inside_region(n.rect, effective_rect)
                ]
                seen_cand: set[int] = set()
                for n in direct + nested_leaves:
                    if n.index not in seen_cand:
                        seen_cand.add(n.index)
                        candidate_nodes.append(n)
            if not candidate_nodes:
                candidate_nodes = [
                    n for n in nodes
                    if not n.is_offscreen
                    and n.control_type in (UIA_LIST_ITEM, UIA_TEXT)
                    and n.rect.width >= 20
                    and 12 <= n.rect.height <= max(400, int(effective_rect.height * 0.85))
                    and _rect_inside_region(n.rect, effective_rect)
                ]
            selected_heur_indices: set[int] = set()
            for node in sorted(
                candidate_nodes,
                key=lambda n: (0 if n.control_type == UIA_LIST_ITEM else (1 if n.control_type in (UIA_GROUP, UIA_CUSTOM) else 2), n.depth, n.index),
            ):
                if _is_excluded_chrome(node):
                    continue
                if any(_is_descendant_of(node, idx, by_index) for idx in selected_heur_indices):
                    continue
                text = _node_text(node, children_map)
                if text:
                    selected_heur_indices.add(node.index)
                    bubbles.append(UIABubble(text=text, rect=node.rect, engine="heuristic"))
            if bubbles:
                engine_used = "heuristic"

    final_bubbles = _dedupe_and_sort_bubbles(bubbles)
    return UIASnapshot(
        hwnd=window.hwnd,
        window_title=window.title,
        process_name=window.process_name,
        window_rect=window.rect,
        minimized=window.minimized,
        chat_title=chat_title,
        container_rect=container_rect,
        bubbles=final_bubbles,
        composer_rect=composer_rect,
        composer_focused=composer_focused,
        composer_text=composer_text,
        engine_used=engine_used,
        walk_ms=walk_ms,
        node_count=len(nodes),
    )


def _safe_diag_id(raw_id: str) -> str:
    cleaned = (raw_id or "").strip()
    if not cleaned:
        return "-"
    return cleaned if cleaned.casefold() in SAFE_DIAG_IDS else "custom_id"


def _safe_diag_class(raw_cls: str) -> str:
    cleaned = (raw_cls or "").strip()
    if not cleaned:
        return "-"
    return cleaned if cleaned.casefold() in SAFE_DIAG_CLASSES else "custom_cls"


def format_diagnostics_report(
    *,
    window: WindowInfo | None,
    nodes: list[UIANode],
    snapshot: UIASnapshot | None,
    note: str = "",
) -> str:
    """Build a privacy-safe, key-free, whitelisted UIA diagnostic report for troubleshooting."""
    lines = [
        "=== PoliteRabbit Windows UIA Diagnostics ===",
        f"version={__version__}",
        f"timestamp={_dt.datetime.now().isoformat(timespec='seconds')}",
        f"platform={platform.platform()}",
        f"python={sys.version.split()[0]}",
    ]
    if note:
        lines.append(f"note={note}")
    if window is None:
        lines.append("whatsapp_window=NOT_FOUND")
        return "\n".join(lines) + "\n"

    lines.extend([
        f"window_hwnd=0x{window.hwnd:X}",
        f"window_process={_proc_basename(window.process_name) or '-'}",
        f"window_class={_safe_diag_class(window.class_name)}",
        f"window_title_summary={redact_summary(window.title)}",
        f"window_rect=({window.rect.left},{window.rect.top},{window.rect.right},{window.rect.bottom}) {window.rect.width}x{window.rect.height}",
        f"window_minimized={window.minimized}",
    ])
    if snapshot is not None:
        lines.extend([
            f"walk_ms={snapshot.walk_ms:.2f}",
            f"node_count={snapshot.node_count}",
            f"engine_used={snapshot.engine_used}",
            f"bubbles_found={len(snapshot.bubbles)}",
            f"container_rect={snapshot.container_rect}",
            f"composer_rect={snapshot.composer_rect}",
            f"composer_focused={snapshot.composer_focused}",
        ])

    type_counts: dict[str, int] = {}
    aid_counts: dict[str, int] = {}
    for node in nodes:
        type_counts[node.control_type_name] = type_counts.get(node.control_type_name, 0) + 1
        if node.automation_id:
            safe_aid = _safe_diag_id(node.automation_id)
            aid_counts[safe_aid] = aid_counts.get(safe_aid, 0) + 1
    lines.append(
        "control_types=" + ",".join(f"{k}:{v}" for k, v in sorted(type_counts.items()))
    )
    lines.append(
        "automation_ids=" + ",".join(f"{k}:{v}" for k, v in sorted(aid_counts.items())[:80])
    )
    lines.append("--- tree (max 250 nodes, text & unknown IDs/classes redacted) ---")
    for node in nodes[:250]:
        indent = "  " * min(node.depth, 16)
        r = node.rect
        lines.append(
            f"{indent}[{node.index}] {node.control_type_name} id={_safe_diag_id(node.automation_id)} "
            f"cls={_safe_diag_class(node.class_name)} rect=({r.left},{r.top},{r.width}x{r.height}) "
            f"off={int(node.is_offscreen)} foc={int(node.has_focus)} "
            f"name=({redact_summary(node.name)}) val=({redact_summary(node.value)})"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Windows native COM IUIAutomation + Win32 window enumeration backend
# ---------------------------------------------------------------------------

if IS_WINDOWS:
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, text: str) -> "_GUID":
            parsed = uuid.UUID(text)
            data4 = (ctypes.c_ubyte * 8)(*parsed.bytes[8:])
            return cls(parsed.time_low, parsed.time_mid, parsed.time_hi_version, data4)

    class _WIN_RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    _CLSID_CUIAutomation = _GUID.from_str("ff48dba4-60ef-4201-aa87-54103eef594e")
    _IID_IUIAutomation = _GUID.from_str("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee")
    _IID_IUIAutomationValuePattern = _GUID.from_str("a94cd8b1-0844-4cd6-9d2d-640537ab39e9")

    _COINIT_APARTMENTTHREADED = 0x2
    _COINIT_MULTITHREADED = 0x0
    _CLSCTX_INPROC_SERVER = 0x1
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def _vtable_func(ptr: ctypes.c_void_p, slot: int, restype, *argtypes):
        vtable_ptr = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        func_addr = vtable_ptr[slot]
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        return proto(func_addr)

    def _com_release(ptr: ctypes.c_void_p | None) -> None:
        if ptr and ptr.value:
            try:
                _vtable_func(ptr, 2, ctypes.c_ulong)(ptr)
            except Exception:
                pass


class WindowsUIABackend:
    """Zero-dependency native Windows UIA COM + Win32 window reader on a dedicated COM thread."""

    def __init__(self):
        if not IS_WINDOWS:
            raise RuntimeError("WindowsUIABackend 仅支持 Windows。")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        self._oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)
        self._setup_win32_signatures()
        self._uia_ptr: ctypes.c_void_p | None = None
        self._walker_ptr: ctypes.c_void_p | None = None
        self._closed = False
        self._com_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._com_thread = threading.Thread(
            target=self._com_worker_loop, name="PoliteRabbitUIA", daemon=True
        )
        self._com_thread.start()

    def _setup_win32_signatures(self) -> None:
        from ctypes import wintypes

        self._user32.GetForegroundWindow.argtypes = []
        self._user32.GetForegroundWindow.restype = wintypes.HWND
        self._user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self._user32.GetWindowTextW.restype = ctypes.c_int
        self._user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self._user32.GetClassNameW.restype = ctypes.c_int
        self._user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_WIN_RECT)]
        self._user32.GetWindowRect.restype = wintypes.BOOL
        self._user32.IsIconic.argtypes = [wintypes.HWND]
        self._user32.IsIconic.restype = wintypes.BOOL
        self._user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self._user32.IsWindowVisible.restype = wintypes.BOOL
        self._user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self._user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        self._kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        self._kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

        self._ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        self._ole32.CoInitializeEx.restype = ctypes.c_long
        self._ole32.CoUninitialize.argtypes = []
        self._ole32.CoUninitialize.restype = None
        self._ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        self._ole32.CoCreateInstance.restype = ctypes.c_long
        self._oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
        self._oleaut32.SysFreeString.restype = None

    def _com_worker_loop(self) -> None:
        did_coinit = False
        hr = self._ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        if hr >= 0:
            did_coinit = True
        elif hr != -2147417850:  # RPC_E_CHANGED_MODE
            hr2 = self._ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
            if hr2 >= 0:
                did_coinit = True
        try:
            while True:
                item = self._com_queue.get()
                if item is None:
                    break
                fn, done, box = item
                try:
                    box["value"] = fn()
                except BaseException as exc:
                    box["error"] = exc
                finally:
                    done.set()
        finally:
            _com_release(self._walker_ptr)
            _com_release(self._uia_ptr)
            self._walker_ptr = None
            self._uia_ptr = None
            if did_coinit:
                try:
                    self._ole32.CoUninitialize()
                except Exception:
                    pass

    def _run_on_com_thread(self, fn, timeout: float = 5.0):
        if self._closed or not self._com_thread.is_alive():
            return None
        done = threading.Event()
        box: dict = {}
        self._com_queue.put((fn, done, box))
        if not done.wait(timeout=timeout):
            return None
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _ensure_uia_on_worker(self) -> bool:
        if self._uia_ptr and self._uia_ptr.value and self._walker_ptr and self._walker_ptr.value:
            return True
        uia = ctypes.c_void_p()
        hr = self._ole32.CoCreateInstance(
            ctypes.byref(_CLSID_CUIAutomation),
            None,
            _CLSCTX_INPROC_SERVER,
            ctypes.byref(_IID_IUIAutomation),
            ctypes.byref(uia),
        )
        if hr < 0 or not uia.value:
            return False
        walker = ctypes.c_void_p()
        # IUIAutomation::get_ControlViewWalker is slot 14
        get_walker = _vtable_func(uia, 14, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
        hr = get_walker(uia, ctypes.byref(walker))
        if hr < 0 or not walker.value:
            _com_release(uia)
            return False
        self._uia_ptr = uia
        self._walker_ptr = walker
        return True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._com_queue.put(None)
        if self._com_thread.is_alive() and threading.current_thread() is not self._com_thread:
            self._com_thread.join(timeout=2.0)

    def foreground_hwnd(self) -> int:
        return int(self._user32.GetForegroundWindow() or 0)

    def _process_name_for_hwnd(self, hwnd: int) -> str:
        from ctypes import wintypes

        pid = wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        handle = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if self._kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            self._kernel32.CloseHandle(handle)

    def window_info(self, hwnd: int) -> WindowInfo | None:
        if not hwnd:
            return None
        title_buf = ctypes.create_unicode_buffer(512)
        self._user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
        cls_buf = ctypes.create_unicode_buffer(256)
        self._user32.GetClassNameW(hwnd, cls_buf, len(cls_buf))
        rect = _WIN_RECT()
        if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        return WindowInfo(
            hwnd=int(hwnd),
            title=title_buf.value,
            process_name=self._process_name_for_hwnd(hwnd),
            class_name=cls_buf.value,
            rect=Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
            minimized=bool(self._user32.IsIconic(hwnd)),
            visible=bool(self._user32.IsWindowVisible(hwnd)),
        )

    def find_whatsapp_window(self, host_title_override: str | None = None) -> WindowInfo | None:
        from ctypes import wintypes

        matches: list[WindowInfo] = []
        fg = self.foreground_hwnd()
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            if not self._user32.IsWindowVisible(hwnd):
                return True
            info = self.window_info(int(hwnd))
            if info is None:
                return True
            if is_whatsapp_window(
                info.title,
                info.process_name,
                class_name=info.class_name,
                host_title_override=host_title_override,
            ):
                matches.append(info)
            return True

        self._user32.EnumWindows(enum_proc(callback), 0)
        if not matches:
            return None
        # Prefer foreground window, then largest visible window.
        for item in matches:
            if item.hwnd == fg:
                return item
        matches.sort(key=lambda w: w.rect.width * w.rect.height, reverse=True)
        return matches[0]

    def _read_bstr_prop(self, elem: ctypes.c_void_p, slot: int) -> str:
        bstr = ctypes.c_void_p()
        hr = _vtable_func(elem, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(elem, ctypes.byref(bstr))
        if hr < 0 or not bstr.value:
            return ""
        try:
            return ctypes.wstring_at(bstr.value)
        finally:
            self._oleaut32.SysFreeString(bstr)

    def _read_value_pattern(self, elem: ctypes.c_void_p) -> str:
        unk = ctypes.c_void_p()
        # IUIAutomationElement::GetCurrentPattern slot 16
        hr = _vtable_func(elem, 16, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
            elem, UIA_VALUE_PATTERN_ID, ctypes.byref(unk)
        )
        if hr < 0 or not unk.value:
            return ""
        val_pat = ctypes.c_void_p()
        try:
            # IUnknown::QueryInterface slot 0
            hr2 = _vtable_func(
                unk, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
            )(unk, ctypes.byref(_IID_IUIAutomationValuePattern), ctypes.byref(val_pat))
            if hr2 < 0 or not val_pat.value:
                return ""
            # IUIAutomationValuePattern::get_CurrentValue slot 4
            return self._read_bstr_prop(val_pat, 4)
        finally:
            _com_release(val_pat)
            _com_release(unk)

    def _read_node(self, elem: ctypes.c_void_p, depth: int, index: int, parent_index: int | None) -> UIANode:
        ctrl_type = ctypes.c_int(0)
        _vtable_func(elem, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(elem, ctypes.byref(ctrl_type))
        name = self._read_bstr_prop(elem, 23)
        has_focus = ctypes.c_int(0)
        _vtable_func(elem, 26, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(elem, ctypes.byref(has_focus))
        aid = self._read_bstr_prop(elem, 29)
        cls = self._read_bstr_prop(elem, 30)
        is_off = ctypes.c_int(0)
        _vtable_func(elem, 38, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(elem, ctypes.byref(is_off))
        rect = _WIN_RECT()
        _vtable_func(elem, 43, ctypes.c_long, ctypes.POINTER(_WIN_RECT))(elem, ctypes.byref(rect))
        value = ""
        if ctrl_type.value in (UIA_EDIT, UIA_DOCUMENT, UIA_TEXT, UIA_LIST_ITEM):
            value = self._read_value_pattern(elem)
        return UIANode(
            depth=depth,
            control_type=int(ctrl_type.value),
            name=name,
            automation_id=aid,
            class_name=cls,
            value=value,
            rect=Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
            is_offscreen=bool(is_off.value),
            has_focus=bool(has_focus.value),
            index=index,
            parent_index=parent_index,
        )

    def walk_window_nodes(self, hwnd: int, *, max_nodes: int = 1200, max_depth: int = 16) -> tuple[list[UIANode], float]:
        result = self._run_on_com_thread(
            lambda: self._walk_window_nodes_on_worker(hwnd, max_nodes=max_nodes, max_depth=max_depth)
        )
        if result is None:
            return [], 0.0
        return result

    def _walk_window_nodes_on_worker(
        self, hwnd: int, *, max_nodes: int = 1200, max_depth: int = 16
    ) -> tuple[list[UIANode], float]:
        if not self._ensure_uia_on_worker():
            return [], 0.0
        start = time.perf_counter()
        root = ctypes.c_void_p()
        # IUIAutomation::ElementFromHandle slot 6
        hr = _vtable_func(self._uia_ptr, 6, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            self._uia_ptr, ctypes.c_void_p(hwnd), ctypes.byref(root)
        )
        if hr < 0 or not root.value:
            return [], (time.perf_counter() - start) * 1000.0

        nodes: list[UIANode] = []
        get_first_child = _vtable_func(
            self._walker_ptr, 4, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )
        get_next_sibling = _vtable_func(
            self._walker_ptr, 6, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )

        def visit(elem: ctypes.c_void_p, depth: int, parent_idx: int | None) -> None:
            if len(nodes) >= max_nodes or depth > max_depth:
                return
            my_idx = len(nodes)
            nodes.append(self._read_node(elem, depth, my_idx, parent_idx))
            if len(nodes) >= max_nodes or depth == max_depth:
                return
            child = ctypes.c_void_p()
            if get_first_child(self._walker_ptr, elem, ctypes.byref(child)) >= 0 and child.value:
                current: ctypes.c_void_p | None = child
                try:
                    while current and current.value and len(nodes) < max_nodes:
                        visit(current, depth + 1, my_idx)
                        nxt = ctypes.c_void_p()
                        ok = get_next_sibling(self._walker_ptr, current, ctypes.byref(nxt)) >= 0 and bool(nxt.value)
                        _com_release(current)
                        current = nxt if ok else None
                finally:
                    if current and current.value:
                        _com_release(current)

        try:
            visit(root, 0, None)
        finally:
            _com_release(root)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return nodes, elapsed_ms


class WhatsAppUIAReader:
    """High-level reader combining native Windows UIA COM and dual-engine extraction."""

    def __init__(self, backend=None, *, host_title_override: str | None = None):
        self._backend = backend
        self.host_title_override = host_title_override

    def _get_backend(self):
        if self._backend is not None:
            return self._backend
        if not IS_WINDOWS:
            return None
        self._backend = WindowsUIABackend()
        return self._backend

    def close(self) -> None:
        if self._backend is not None and hasattr(self._backend, "close"):
            self._backend.close()

    def foreground_hwnd(self) -> int | None:
        backend = self._get_backend()
        if backend is None:
            return None
        return backend.foreground_hwnd()

    def find_window(self) -> WindowInfo | None:
        backend = self._get_backend()
        if backend is None:
            return None
        return backend.find_whatsapp_window(host_title_override=self.host_title_override)

    def composer_context(self, hwnd: int | None = None) -> tuple[bool, str]:
        """Verify foreground + composer focus + identifiable chat session before/after UIA walk."""
        fg_before = self.foreground_hwnd()
        if hwnd is not None and fg_before is not None and fg_before != hwnd:
            return False, ""
        snap = self.snapshot(max_nodes=800)
        fg_after = self.foreground_hwnd()
        if hwnd is not None and fg_after is not None and fg_after != hwnd:
            return False, ""
        if snap is None or snap.minimized:
            return False, ""
        if hwnd is not None and snap.hwnd != hwnd:
            return False, ""
        if not snap.composer_focused or snap.composer_rect is None:
            return False, ""
        title_id = (snap.chat_title or "").strip()
        anchors = "|".join(b.text.strip()[:40] for b in snap.bubbles[-3:] if b.text and b.text.strip())
        # Never treat identical composer coordinates alone as proof of the same chat session.
        if not title_id and not anchors:
            return False, ""
        rect = snap.composer_rect
        token = f"{snap.hwnd}|t:{title_id}|a:{anchors}|r:{rect.left},{rect.top},{rect.right},{rect.bottom}"
        return True, token

    def is_composer_focused(self, hwnd: int | None = None) -> bool:
        """Return True only when the official WhatsApp message composer (not search box) holds focus."""
        ok, _ = self.composer_context(hwnd)
        return ok

    def snapshot(self, *, max_nodes: int = 1200) -> UIASnapshot | None:
        backend = self._get_backend()
        if backend is None:
            return None
        window = backend.find_whatsapp_window(host_title_override=self.host_title_override)
        if window is None:
            return None
        if window.minimized:
            return UIASnapshot(
                hwnd=window.hwnd,
                window_title=window.title,
                process_name=window.process_name,
                window_rect=window.rect,
                minimized=True,
                chat_title="",
                container_rect=None,
                bubbles=[],
            )
        nodes, walk_ms = backend.walk_window_nodes(window.hwnd, max_nodes=max_nodes)
        return extract_snapshot_from_nodes(window=window, nodes=nodes, walk_ms=walk_ms)

    def export_diagnostics(self, output_path: Path | str | None = None, *, max_nodes: int = 1500) -> Path:
        backend = self._get_backend()
        window = backend.find_whatsapp_window(host_title_override=self.host_title_override) if backend else None
        nodes: list[UIANode] = []
        snap: UIASnapshot | None = None
        note = ""
        if backend is None:
            note = "non-windows runtime"
        elif window is not None and not window.minimized:
            nodes, walk_ms = backend.walk_window_nodes(window.hwnd, max_nodes=max_nodes)
            snap = extract_snapshot_from_nodes(window=window, nodes=nodes, walk_ms=walk_ms)
        report = format_diagnostics_report(window=window, nodes=nodes, snapshot=snap, note=note)
        if output_path is None:
            folder = diagnostics_dir()
            folder.mkdir(parents=True, exist_ok=True)
            stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            target = folder / f"uia_diag_{stamp}.txt"
        else:
            target = Path(output_path)
            target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(report, encoding="utf-8")
        return target
