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
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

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
    "textblock", "messagebubbleitem", "chatbubble",
})
KNOWN_COMPOSER_IDS = frozenset({
    "inputbartextbox", "messageinput", "chatbar_composertextview",
    "composertextbox", "composer", "textinput",
})
KNOWN_HEADER_IDS = frozenset({
    "titlebutton", "conversationtitle", "navigationbar_headerviewbutton",
    "chatheader", "headertitle",
})
COMPOSER_HINTS = ("撰写消息", "输入消息", "type a message", "write a message")

WHATSAPP_PROCESS_NAMES = frozenset({"whatsapp.exe", "applicationframehost.exe"})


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
    # Never latch onto our own windows.
    if "礼貌兔兔" in cleaned_title or "politerabbit" in cleaned_title.casefold():
        return False
    override = host_title_override if host_title_override is not None else os.environ.get("POLITE_RABBIT_HOST_TITLE", "")
    if override:
        return override.casefold() in cleaned_title.casefold()
    proc = _proc_basename(process_name)
    if proc == "whatsapp.exe":
        return True
    if "whatsapp" not in cleaned_title.casefold():
        return False
    if proc in ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe"):
        return False
    if proc == "applicationframehost.exe":
        return True
    if class_name in ("ApplicationFrameWindow", "WinUIDesktopWin32WindowClass"):
        return True
    return proc == "" or proc in WHATSAPP_PROCESS_NAMES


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
    aid = node.automation_id.casefold()
    if aid in KNOWN_COMPOSER_IDS:
        return True
    if node.control_type not in (UIA_EDIT, UIA_DOCUMENT):
        return False
    blob = f"{node.name} {node.automation_id} {node.class_name}".casefold()
    if any(hint in blob for hint in COMPOSER_HINTS):
        return True
    # Positional heuristic: bottom 28% of window, reasonably wide, not tiny search box in top-left.
    if window_rect.height > 0 and window_rect.width > 0:
        in_bottom = node.rect.top >= window_rect.top + int(window_rect.height * 0.68)
        wide_enough = node.rect.width >= max(120, int(window_rect.width * 0.22))
        in_chat_pane = node.rect.mid_x >= window_rect.left + window_rect.width * 0.25
        if in_bottom and wide_enough and in_chat_pane:
            return True
    return False


def _find_heuristic_container(
    nodes: list[UIANode],
    children_map: dict[int, list[UIANode]],
    window_rect: Rect,
) -> tuple[UIANode | None, Rect]:
    """Locate the main chat message list container by geometry and child density."""
    best_node: UIANode | None = None
    best_score = -1.0
    win_area = max(1, window_rect.width * window_rect.height)
    for node in nodes:
        if node.is_offscreen or node.rect.width < 160 or node.rect.height < 100:
            continue
        if node.control_type not in (UIA_LIST, UIA_PANE, UIA_GROUP, UIA_CUSTOM):
            continue
        # Exclude the left-hand chat sidebar when window is wide enough for split view.
        if window_rect.width >= 640 and node.rect.right <= window_rect.left + int(window_rect.width * 0.42):
            continue
        direct_children = children_map.get(node.index, [])
        list_items = sum(
            1 for ch in direct_children
            if not ch.is_offscreen and ch.control_type in (UIA_LIST_ITEM, UIA_GROUP, UIA_TEXT, UIA_CUSTOM)
        )
        if node.control_type == UIA_LIST:
            type_bonus = 2.0
        elif list_items >= 2:
            type_bonus = 1.0
        else:
            continue
        area_ratio = (node.rect.width * node.rect.height) / win_area
        right_bias = 1.2 if node.rect.mid_x >= window_rect.mid_x else 0.7
        score = type_bonus * (1.0 + min(list_items, 20) * 0.35) * (0.5 + area_ratio) * right_bias
        if score > best_score:
            best_score = score
            best_node = node
    if best_node is not None:
        return best_node, best_node.rect
    # Fallback synthetic chat region: exclude window titlebar + chat header bar (~78px)
    # and left conversation sidebar (~24% on split-view windows >= 560px wide).
    left_edge = (
        window_rect.left + int(window_rect.width * 0.24)
        if window_rect.width >= 560
        else window_rect.left + 8
    )
    fallback = Rect(
        left=left_edge,
        top=window_rect.top + 78,
        right=window_rect.right - 8,
        bottom=max(window_rect.top + 150, window_rect.bottom - 72),
    )
    return None, fallback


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
    """Dual-engine extraction (known AutomationIds + heuristic list bubbles)."""
    by_index: dict[int, UIANode] = {node.index: node for node in nodes}
    children_map: dict[int, list[UIANode]] = {}
    for node in nodes:
        if node.parent_index is not None:
            children_map.setdefault(node.parent_index, []).append(node)

    # 1. Header title
    header_node = next(
        (n for n in nodes if n.automation_id.casefold() in KNOWN_HEADER_IDS and not n.is_offscreen),
        None,
    )
    chat_title = _node_text(header_node, children_map) if header_node else ""

    # 2. Composer
    composer_node = next(
        (n for n in nodes if n.automation_id.casefold() in KNOWN_COMPOSER_IDS and not n.is_offscreen),
        None,
    )
    if composer_node is None:
        composer_node = next((n for n in nodes if not n.is_offscreen and _looks_like_composer(n, window.rect)), None)
    composer_rect = composer_node.rect if composer_node and composer_node.rect.width > 0 else None
    composer_focused = bool(composer_node.has_focus) if composer_node else False
    composer_text = ""
    if composer_node is not None:
        raw_text = composer_node.value or composer_node.name
        composer_text = meaningful_composer_text(raw_text, placeholder=composer_node.name, description=composer_node.name)

    # 3. Engine 1: Known AutomationId container & bubbles
    known_container = next(
        (n for n in nodes if n.automation_id.casefold() in KNOWN_CONTAINER_IDS and not n.is_offscreen),
        None,
    )
    container_rect = known_container.rect if known_container and known_container.rect.width > 0 else None
    bubbles: list[UIABubble] = []
    engine_used = "none"

    known_bubble_nodes = [
        n for n in nodes
        if not n.is_offscreen
        and n.rect.width >= 20
        and n.rect.height >= 12
        and (
            n.automation_id.casefold() in KNOWN_BUBBLE_IDS
            or (
                known_container is not None
                and n.control_type == UIA_LIST_ITEM
                and _is_descendant_of(n, known_container.index, by_index)
            )
        )
    ]
    for node in known_bubble_nodes:
        if container_rect is not None and node.rect.intersection_height(container_rect) < 8:
            continue
        if composer_node is not None and node.index == composer_node.index:
            continue
        text = _node_text(node, children_map)
        if text:
            bubbles.append(UIABubble(text=text, rect=node.rect, engine="known"))

    if bubbles:
        engine_used = "known"
    else:
        # 4. Engine 2: Heuristic list & bubble recognition (resilient to WhatsApp UI updates)
        heur_container, heur_rect = _find_heuristic_container(nodes, children_map, window.rect)
        if container_rect is None:
            container_rect = heur_rect
        candidate_nodes: list[UIANode] = []
        if heur_container is not None:
            direct = [
                ch for ch in children_map.get(heur_container.index, [])
                if not ch.is_offscreen
                and ch.control_type in (UIA_LIST_ITEM, UIA_GROUP, UIA_TEXT, UIA_CUSTOM)
                and ch.rect.width >= 24
                and ch.rect.height >= 14
            ]
            candidate_nodes = direct
        if not candidate_nodes:
            candidate_nodes = [
                n for n in nodes
                if not n.is_offscreen
                and n.control_type in (UIA_LIST_ITEM, UIA_TEXT)
                and n.rect.width >= 24
                and 14 <= n.rect.height <= max(400, int(container_rect.height * 0.85))
                and n.rect.intersection_height(container_rect) >= 10
                and n.rect.mid_x >= container_rect.left
                and n.rect.mid_x <= container_rect.right
            ]
        for node in candidate_nodes:
            if composer_node is not None and (
                node.index == composer_node.index or _is_descendant_of(node, composer_node.index, by_index)
            ):
                continue
            if composer_rect is not None and node.rect.top >= composer_rect.top - 2:
                continue
            if header_node is not None and node.index == header_node.index:
                continue
            text = _node_text(node, children_map)
            if text:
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


def format_diagnostics_report(
    *,
    window: WindowInfo | None,
    nodes: list[UIANode],
    snapshot: UIASnapshot | None,
    note: str = "",
) -> str:
    """Build a privacy-safe, key-free UIA diagnostic report for troubleshooting."""
    lines = [
        "=== PoliteRabbit Windows UIA Diagnostics ===",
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
        f"window_class={window.class_name or '-'}",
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
            aid_counts[node.automation_id] = aid_counts.get(node.automation_id, 0) + 1
    lines.append(
        "control_types=" + ",".join(f"{k}:{v}" for k, v in sorted(type_counts.items()))
    )
    lines.append(
        "automation_ids=" + ",".join(f"{k}:{v}" for k, v in sorted(aid_counts.items())[:80])
    )
    lines.append("--- tree (max 250 nodes, text redacted) ---")
    for node in nodes[:250]:
        indent = "  " * min(node.depth, 16)
        r = node.rect
        lines.append(
            f"{indent}[{node.index}] {node.control_type_name} id={node.automation_id or '-'} "
            f"cls={node.class_name or '-'} rect=({r.left},{r.top},{r.width}x{r.height}) "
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
    """Zero-dependency native Windows UIA COM + Win32 window reader."""

    def __init__(self):
        if not IS_WINDOWS:
            raise RuntimeError("WindowsUIABackend 仅支持 Windows。")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        self._oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)
        self._setup_win32_signatures()
        self._com_initialized = False
        self._uia_ptr: ctypes.c_void_p | None = None
        self._walker_ptr: ctypes.c_void_p | None = None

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
        self._ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        self._ole32.CoCreateInstance.restype = ctypes.c_long
        self._oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
        self._oleaut32.SysFreeString.restype = None

    def _ensure_uia(self) -> bool:
        if self._uia_ptr and self._uia_ptr.value and self._walker_ptr and self._walker_ptr.value:
            return True
        if not self._com_initialized:
            hr = self._ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
            if hr < 0 and hr != -2147417850:  # RPC_E_CHANGED_MODE is fine (already initialized STA)
                self._ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
            self._com_initialized = True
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
        _com_release(self._walker_ptr)
        _com_release(self._uia_ptr)
        self._walker_ptr = None
        self._uia_ptr = None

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
        if not self._ensure_uia():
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
                current = child
                while current and current.value and len(nodes) < max_nodes:
                    visit(current, depth + 1, my_idx)
                    nxt = ctypes.c_void_p()
                    ok = get_next_sibling(self._walker_ptr, current, ctypes.byref(nxt)) >= 0 and bool(nxt.value)
                    _com_release(current)
                    current = nxt if ok else None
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
