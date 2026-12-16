"""Windows adapter. Imports stay safe without Windows or desktop dependencies.

Clipboard formats are snapshotted in memory, never on disk. Bitmap handles and
other formats that cannot be locked are skipped so a leftover screenshot does
not block the hotkey.
"""
from __future__ import annotations

import ctypes
import sys
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes

from .translator import should_trigger

IS_WINDOWS = sys.platform == "win32"


def scope_allows(scope: str, title: str) -> bool:
    return scope == "global" or (scope == "whatsapp" and "whatsapp" in title.casefold())


class AutomationCancelled(Exception):
    pass


MEMORY_CLIPBOARD_FORMATS = frozenset({1, 7, 8, 13, 15, 16, 17})
MAX_CLIPBOARD_BYTES = 32 * 1024 * 1024


def is_copyable_clipboard_format(format_id: int) -> bool:
    return format_id in MEMORY_CLIPBOARD_FORMATS or format_id >= 0xC000


def collect_clipboard_snapshot(items):
    """Keep lockable memory formats. Skip bitmaps, empty handles, and oversized items."""
    result = []
    total = 0
    for format_id, data in items:
        if not is_copyable_clipboard_format(format_id) or not data:
            continue
        size = len(data)
        if size <= 0 or total + size > MAX_CLIPBOARD_BYTES:
            continue
        total += size
        result.append((format_id, data))
    return result


class NativeWindows:
    def __init__(self):
        if not IS_WINDOWS:
            raise RuntimeError("热键与剪贴板自动化仅支持 Windows。")
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        # Explicit pointer-sized signatures are essential on Windows x64.
        signatures = {
            "GetForegroundWindow": ([], wintypes.HWND),
            "GetWindowTextW": ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            "GetAsyncKeyState": ([ctypes.c_int], ctypes.c_short),
            "GetClipboardSequenceNumber": ([], wintypes.DWORD),
            "OpenClipboard": ([wintypes.HWND], wintypes.BOOL),
            "CloseClipboard": ([], wintypes.BOOL),
            "EnumClipboardFormats": ([wintypes.UINT], wintypes.UINT),
            "GetClipboardData": ([wintypes.UINT], wintypes.HANDLE),
            "EmptyClipboard": ([], wintypes.BOOL),
            "SetClipboardData": ([wintypes.UINT, wintypes.HANDLE], wintypes.HANDLE),
            "CreateWindowExW": ([wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                 wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                 wintypes.HINSTANCE, ctypes.c_void_p], wintypes.HWND),
            "DestroyWindow": ([wintypes.HWND], wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.user, name)
            function.argtypes, function.restype = args, result
        for name, args, result in (
            ("GlobalSize", [wintypes.HGLOBAL], ctypes.c_size_t),
            ("GlobalLock", [wintypes.HGLOBAL], ctypes.c_void_p),
            ("GlobalUnlock", [wintypes.HGLOBAL], wintypes.BOOL),
            ("GlobalAlloc", [wintypes.UINT, ctypes.c_size_t], wintypes.HGLOBAL),
            ("GlobalFree", [wintypes.HGLOBAL], wintypes.HGLOBAL),
        ):
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result

    def foreground(self):
        handle = self.user.GetForegroundWindow()
        title = ctypes.create_unicode_buffer(1024)
        self.user.GetWindowTextW(handle, title, len(title))
        return handle, title.value

    def down(self, vk):
        return bool(self.user.GetAsyncKeyState(vk) & 0x8000)

    def sequence(self):
        return self.user.GetClipboardSequenceNumber()

    @contextmanager
    def opened_clipboard(self):
        owner = self.user.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0,
                                          None, None, None, None)
        if not owner:
            raise AutomationCancelled("无法建立剪贴板窗口，请重试。")
        opened = False
        try:
            for _ in range(20):
                if self.user.OpenClipboard(owner):
                    opened = True
                    break
                time.sleep(0.01)
            if not opened:
                raise AutomationCancelled("剪贴板正被其他应用占用，请重试。")
            yield
        finally:
            if opened:
                self.user.CloseClipboard()
            self.user.DestroyWindow(owner)

    def snapshot(self):
        items = []
        has_bitmap = False
        has_dib = False
        with self.opened_clipboard():
            sequence = self.sequence()
            format_id = 0
            while True:
                ctypes.set_last_error(0)
                format_id = self.user.EnumClipboardFormats(format_id)
                if not format_id:
                    if ctypes.get_last_error():
                        raise AutomationCancelled("无法读取剪贴板格式，已取消。")
                    break
                if format_id == 2:
                    has_bitmap = True
                if format_id in (8, 17):
                    has_dib = True
                if not is_copyable_clipboard_format(format_id):
                    items.append((format_id, None))
                    continue
                handle = self.user.GetClipboardData(format_id)
                size = self.kernel.GlobalSize(handle) if handle else 0
                if not handle or not size or size > MAX_CLIPBOARD_BYTES:
                    items.append((format_id, None))
                    continue
                pointer = self.kernel.GlobalLock(handle)
                if not pointer:
                    items.append((format_id, None))
                    continue
                try:
                    items.append((format_id, ctypes.string_at(pointer, size)))
                finally:
                    self.kernel.GlobalUnlock(handle)
            # If the clipboard only holds a GDI CF_BITMAP (2), ask Windows to synthesize
            # a lockable CF_DIB (8) copy so screenshots survive clipboard restoration intact.
            if has_bitmap and not has_dib:
                dib_handle = self.user.GetClipboardData(8)
                dib_size = self.kernel.GlobalSize(dib_handle) if dib_handle else 0
                if dib_handle and 0 < dib_size <= MAX_CLIPBOARD_BYTES:
                    pointer = self.kernel.GlobalLock(dib_handle)
                    if pointer:
                        try:
                            items.append((8, ctypes.string_at(pointer, dib_size)))
                        finally:
                            self.kernel.GlobalUnlock(dib_handle)
        return sequence, collect_clipboard_snapshot(items)

    def restore(self, snapshot, expected_sequence):
        """Restore only if another app/user has not replaced our temporary data."""
        if not snapshot:
            with self.opened_clipboard():
                if self.sequence() != expected_sequence:
                    return False
                if not self.user.EmptyClipboard():
                    raise AutomationCancelled("无法清空临时剪贴板，请重试。")
            return True
        allocated = []
        try:
            for format_id, data in snapshot:
                handle = self.kernel.GlobalAlloc(2, len(data))  # GMEM_MOVEABLE
                if not handle:
                    raise AutomationCancelled("剪贴板还原内存不足。")
                allocated.append([format_id, handle])
                pointer = self.kernel.GlobalLock(handle)
                if not pointer:
                    raise AutomationCancelled("剪贴板还原失败。")
                try:
                    ctypes.memmove(pointer, data, len(data))
                finally:
                    self.kernel.GlobalUnlock(handle)
            with self.opened_clipboard():
                if self.sequence() != expected_sequence:
                    return False
                if not self.user.EmptyClipboard():
                    raise AutomationCancelled("无法还原剪贴板，请重试。")
                for item in allocated:
                    if not self.user.SetClipboardData(item[0], item[1]):
                        raise AutomationCancelled("部分剪贴板格式还原失败。")
                    item[1] = None  # The OS now owns this handle.
            return True
        finally:
            for _, handle in allocated:
                if handle:
                    self.kernel.GlobalFree(handle)


class HotkeyService:
    def __init__(self, get_config, translator, on_result, on_error, *,
                 on_status=None, native=None, clipboard=None, controller=None, keyboard=None):
        self.get_config = get_config
        self.translator = translator
        self.on_result = on_result
        self.on_error = on_error
        self.on_status = on_status
        self.native = native
        self.clipboard = clipboard
        self.controller = controller
        self.keyboard = keyboard
        self.listener = self.mouse_listener = None
        self._busy = threading.Lock()
        self._stopped = threading.Event()
        self._physical_events = 0
        self._suppressed = set()

    def _emit_status(self, state: str, message: str = "") -> None:
        if self.on_status is not None:
            try:
                self.on_status(state, message)
            except Exception:
                pass

    def start(self):
        if not IS_WINDOWS:
            return False
        from pynput import keyboard, mouse
        import pyperclip

        self.native = NativeWindows()
        self.keyboard, self.clipboard = keyboard, pyperclip
        self.controller = keyboard.Controller()
        self.listener = keyboard.Listener(win32_event_filter=self._filter)
        self.mouse_listener = mouse.Listener(win32_event_filter=self._mouse_filter)
        self.listener.start()
        self.listener.wait()
        self.mouse_listener.start()
        self.mouse_listener.wait()
        return True

    def stop(self):
        self._stopped.set()
        for listener in (self.listener, self.mouse_listener):
            if listener:
                listener.stop()

    def _mouse_filter(self, msg, data):
        # Mouse moves are harmless; clicks and scrolling invalidate a pending paste.
        if msg != 0x0200 and not data.flags & 1:
            self._physical_events += 1
        return True

    def _filter(self, msg, data):
        if data.flags & 0x10:  # LLKHF_INJECTED: never process our Ctrl+C/V/Tab.
            return True
        self._physical_events += 1
        vk = data.vkCode
        down = msg in (0x0100, 0x0104)
        if vk in self._suppressed:
            if not down:
                self._suppressed.discard(vk)
            self.listener.suppress_event()
        if not down or self._stopped.is_set():
            return True
        config = self.get_config()
        handle, title = self.native.foreground()
        if not scope_allows(config.scope, title):
            return True
        alt = self.native.down(0x12)
        modified = any(self.native.down(v) for v in (0x10, 0x11, 0x5B, 0x5C))
        action = None
        if alt and not modified:
            if vk == 0x51:
                action = "read"
            elif (config.hotkey, vk) in (("Alt+Enter", 0x0D), ("Alt+T", 0x54)):
                action = "rewrite"
        elif config.hotkey == "smartTab" and vk == 0x09 and not alt and not modified:
            action = "tab"
        if action:
            self._suppressed.add(vk)
            if self._busy.acquire(blocking=False):
                threading.Thread(target=self._run, args=(action, handle, vk, config), daemon=True).start()
            self.listener.suppress_event()
        return True

    def _guard(self, handle, config, revision=None):
        current, title = self.native.foreground()
        if (self._stopped.is_set() or current != handle or config != self.get_config() or
                not scope_allows(config.scope, title) or
                (revision is not None and revision != self._physical_events)):
            raise AutomationCancelled("窗口、输入或设置已变化，已取消自动替换；请重新触发。")

    def _chord(self, key):
        with self.controller.pressed(self.keyboard.Key.ctrl):
            self.controller.press(key)
            self.controller.release(key)

    def _copy(self, handle, config, select_all):
        self._guard(handle, config)
        sequence, snapshot = self.native.snapshot()
        copied_sequence = None
        try:
            if select_all:
                self._chord("a")
                time.sleep(0.04)
            self._guard(handle, config)
            self._chord("c")
            for _ in range(60):
                if self.native.sequence() != sequence:
                    copied_sequence = self.native.sequence()
                    break
                time.sleep(0.01)
            if copied_sequence is None:
                return ""
            self._guard(handle, config)
            value = self.clipboard.paste()
            if self.native.sequence() != copied_sequence:
                raise AutomationCancelled("剪贴板已被其他操作改变，已取消。")
            return value
        finally:
            if copied_sequence is not None:
                self.native.restore(snapshot, copied_sequence)

    def _paste(self, value, handle, config, revision):
        self._guard(handle, config, revision)
        _, snapshot = self.native.snapshot()
        sequence = None
        try:
            self.clipboard.copy(value)
            sequence = self.native.sequence()
            self._guard(handle, config, revision)
            self._chord("v")  # NEVER inject Enter, even for Alt+Enter.
            # Give the target desktop editor time to consume clipboard data before restoring.
            time.sleep(0.35)
        finally:
            if sequence is not None:
                self.native.restore(snapshot, sequence)

    def _run(self, action, handle, vk, config):
        try:
            # Wait for physical Alt/trigger release; otherwise Ctrl+C becomes Alt+Ctrl+C.
            deadline = time.monotonic() + 2
            while self.native.down(0x12) or vk in self._suppressed:
                if time.monotonic() > deadline or self._stopped.is_set():
                    raise AutomationCancelled("请松开热键后再试。")
                time.sleep(0.01)
            self._guard(handle, config)
            text = self._copy(handle, config, action != "read")
            if action != "read" and not should_trigger(text, config.hotkey):
                self._guard(handle, config)
                if action == "tab":
                    # Ctrl+A was a probe: collapse the probe selection, then forward Tab.
                    self.controller.tap(self.keyboard.Key.right)
                    self.controller.tap(self.keyboard.Key.tab)
                return
            if not text.strip():
                raise AutomationCancelled("没有复制到选中文字，请先选中文字再按 Alt+Q。")
            revision = self._physical_events
            if action != "read":
                self._emit_status("working", "正在转为美式口语…")
            result = self.translator.translate(text, config, "en-zh" if action == "read" else "zh-en")
            if action == "read":
                self._guard(handle, config)
                self.on_result(result, text)
                return
            self._guard(handle, config, revision)
            current = self._copy(handle, config, True)
            self._guard(handle, config, revision)
            if current != text:
                raise AutomationCancelled("输入框内容已变化，已取消自动替换。")
            self._paste(result, handle, config, revision)
            self._emit_status("success", "已替换为美式英文 · 回车发送 / Ctrl+Z 撤回")
        except Exception as error:
            from .gemini_client import GeminiError
            message = str(error) if isinstance(error, (AutomationCancelled, GeminiError)) else "操作失败，请检查输入框、剪贴板和 API 设置。"
            if action != "read":
                self._emit_status("failure", message)
            self.on_error(message)
        finally:
            self._busy.release()
