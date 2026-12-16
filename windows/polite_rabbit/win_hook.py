"""Windows adapter. Imports stay safe without Windows or desktop dependencies.

Clipboard formats are snapshotted in memory, never on disk. Oversized images or
unconvertible bitmap/file formats abort hotkey clipboard mutations before touching
the user's clipboard so screenshots are never lost.
"""
from __future__ import annotations

import ctypes
import inspect
import sys
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass

from .translator import should_trigger
from .uia_reader import BROWSER_TITLE_MARKERS, is_whatsapp_window

IS_WINDOWS = sys.platform == "win32"
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def scope_allows(scope: str, title: str, process_name: str = "", class_name: str = "") -> bool:
    if scope == "global":
        return True
    if scope != "whatsapp":
        return False
    cleaned = (title or "").strip()
    if not cleaned:
        return False
    lower = cleaned.casefold()
    if "礼貌兔兔" in cleaned or "politerabbit" in lower:
        return False
    if any(marker in lower for marker in BROWSER_TITLE_MARKERS):
        return False
    if process_name:
        return is_whatsapp_window(cleaned, process_name, class_name=class_name)
    return "whatsapp" in lower


class AutomationCancelled(Exception):
    pass


MEMORY_CLIPBOARD_FORMATS = frozenset({1, 7, 8, 13, 15, 16, 17})
MAX_CLIPBOARD_BYTES = 32 * 1024 * 1024


def is_copyable_clipboard_format(format_id: int) -> bool:
    return format_id in MEMORY_CLIPBOARD_FORMATS or format_id >= 0xC000


@dataclass(frozen=True)
class ClipboardBackup:
    sequence: int
    items: list[tuple[int, bytes]]
    had_content: bool
    complete: bool
    skipped_formats: tuple[int, ...] = ()


def build_clipboard_backup(items, sequence: int = 0) -> ClipboardBackup:
    """Capture copyable formats and flag incomplete backups when images/files cannot be safely preserved."""
    had_content = bool(items)
    result: list[tuple[int, bytes]] = []
    skipped: list[int] = []
    total = 0
    saw_bitmap = False
    dib_captured = False
    incomplete = False

    for format_id, data in items:
        if format_id == 2:
            saw_bitmap = True
            continue
        if not is_copyable_clipboard_format(format_id):
            skipped.append(format_id)
            incomplete = True
            continue
        if not data:
            skipped.append(format_id)
            incomplete = True
            continue
        size = len(data)
        if size <= 0 or size > MAX_CLIPBOARD_BYTES or total + size > MAX_CLIPBOARD_BYTES:
            skipped.append(format_id)
            incomplete = True
            continue
        total += size
        result.append((format_id, data))
        if format_id in (8, 17):
            dib_captured = True

    if saw_bitmap and not dib_captured:
        skipped.append(2)
        incomplete = True

    return ClipboardBackup(
        sequence=sequence,
        items=result,
        had_content=had_content,
        complete=not incomplete,
        skipped_formats=tuple(skipped),
    )


def collect_clipboard_snapshot(items):
    """Keep lockable memory formats. Skip bitmaps, empty handles, and oversized items."""
    return build_clipboard_backup(items).items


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
            "GetClassNameW": ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            "GetWindowThreadProcessId": ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            "GetAsyncKeyState": ([ctypes.c_int], ctypes.c_short),
            "GetClipboardSequenceNumber": ([], wintypes.DWORD),
            "GetClipboardOwner": ([], wintypes.HWND),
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
            ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
            ("QueryFullProcessImageNameW", [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ):
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result

    def _process_name_for_pid(self, pid_value: int) -> str:
        if not pid_value:
            return "<unknown>"
        proc = self.kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid_value)
        if not proc:
            return "<unknown>"
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if self.kernel.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                return buf.value or "<unknown>"
            return "<unknown>"
        finally:
            self.kernel.CloseHandle(proc)

    def window_pid(self, handle) -> int:
        if not handle:
            return 0
        pid = wintypes.DWORD(0)
        self.user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        return int(pid.value)

    def clipboard_owner_pid(self) -> int:
        owner = self.user.GetClipboardOwner()
        if not owner:
            return 0
        return self.window_pid(owner)

    def _process_name_for_hwnd(self, handle) -> str:
        if not handle:
            return "<unknown>"
        return self._process_name_for_pid(self.window_pid(handle))

    def foreground(self):
        handle = self.user.GetForegroundWindow()
        title = ctypes.create_unicode_buffer(1024)
        self.user.GetWindowTextW(handle, title, len(title))
        return handle, title.value

    def foreground_details(self):
        handle, title = self.foreground()
        cls_buf = ctypes.create_unicode_buffer(256)
        if handle:
            self.user.GetClassNameW(handle, cls_buf, len(cls_buf))
        return handle, title, self._process_name_for_hwnd(handle), cls_buf.value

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

    def snapshot(self) -> ClipboardBackup:
        items = []
        has_bitmap = False
        dib_captured = False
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
                    raw_bytes = ctypes.string_at(pointer, size)
                    items.append((format_id, raw_bytes))
                    if format_id in (8, 17) and raw_bytes:
                        dib_captured = True
                finally:
                    self.kernel.GlobalUnlock(handle)
            # If the clipboard holds a GDI CF_BITMAP (2) without an already-captured DIB,
            # ask Windows to synthesize a lockable CF_DIB (8) or CF_DIBV5 (17) copy.
            if has_bitmap and not dib_captured:
                for synth_fmt in (8, 17):
                    dib_handle = self.user.GetClipboardData(synth_fmt)
                    dib_size = self.kernel.GlobalSize(dib_handle) if dib_handle else 0
                    if dib_handle and 0 < dib_size <= MAX_CLIPBOARD_BYTES:
                        pointer = self.kernel.GlobalLock(dib_handle)
                        if pointer:
                            try:
                                raw_bytes = ctypes.string_at(pointer, dib_size)
                                if raw_bytes:
                                    items.append((synth_fmt, raw_bytes))
                                    dib_captured = True
                                    break
                            finally:
                                self.kernel.GlobalUnlock(dib_handle)
        return build_clipboard_backup(items, sequence=sequence)

    def restore(self, snapshot, expected_sequence):
        """Restore only if backup is safe and another app/user has not replaced our temporary data."""
        if isinstance(snapshot, ClipboardBackup):
            if not snapshot.complete:
                return False
            if snapshot.had_content and not snapshot.items:
                return False
            items = snapshot.items
            originally_empty = not snapshot.had_content
        else:
            items = list(snapshot) if snapshot else []
            originally_empty = not items

        if originally_empty:
            with self.opened_clipboard():
                if self.sequence() != expected_sequence:
                    return False
                if not self.user.EmptyClipboard():
                    raise AutomationCancelled("无法清空临时剪贴板，请重试。")
            return True
        allocated = []
        try:
            for format_id, data in items:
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

    def _alloc_global_bytes(self, data: bytes, alloc_err: str, lock_err: str):
        if not data:
            raise AutomationCancelled(alloc_err)
        handle = self.kernel.GlobalAlloc(2, len(data))  # GMEM_MOVEABLE
        if not handle:
            raise AutomationCancelled(alloc_err)
        pointer = self.kernel.GlobalLock(handle)
        if not pointer:
            self.kernel.GlobalFree(handle)
            raise AutomationCancelled(lock_err)
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            self.kernel.GlobalUnlock(handle)
        return handle

    def _verify_restored_in_lock(self, backup_items: list[tuple[int, bytes]]) -> bool:
        for format_id, expected_bytes in backup_items:
            handle = self.user.GetClipboardData(format_id)
            size = self.kernel.GlobalSize(handle) if handle else 0
            if not handle or size < len(expected_bytes):
                return False
            pointer = self.kernel.GlobalLock(handle)
            if not pointer:
                return False
            try:
                actual_bytes = ctypes.string_at(pointer, len(expected_bytes))
            finally:
                self.kernel.GlobalUnlock(handle)
            if actual_bytes != expected_bytes:
                return False
        return True

    def write_text_if_sequence(self, value: str, expected_sequence: int, backup=None) -> int:
        """Atomically verify clipboard sequence, write UTF-16 text, and restore backup in-lock on write failure."""
        has_backup = backup is not None
        backup_items: list[tuple[int, bytes]] = []
        originally_empty = False
        if has_backup:
            if isinstance(backup, ClipboardBackup):
                if not backup.complete or (backup.had_content and not backup.items):
                    raise AutomationCancelled("剪贴板包含大图或暂无法完整备份的内容，已取消粘贴以防丢失原内容。")
                backup_items = list(backup.items)
                originally_empty = not backup.had_content
            else:
                backup_items = list(backup)
                originally_empty = not backup_items

        encoded = (value + "\x00").encode("utf-16-le")
        handle = None
        restore_allocated: list[list] = []
        try:
            handle = self._alloc_global_bytes(encoded, "剪贴板写入内存不足。", "剪贴板写入失败。")
            for format_id, data in backup_items:
                r_handle = self._alloc_global_bytes(data, "剪贴板还原内存不足。", "剪贴板还原失败。")
                restore_allocated.append([format_id, r_handle])

            with self.opened_clipboard():
                if self.sequence() != expected_sequence:
                    raise AutomationCancelled("粘贴前剪贴板已被其他程序更新，已取消粘贴。")
                if not self.user.EmptyClipboard():
                    raise AutomationCancelled("无法更新临时剪贴板，请重试。")
                write_ok = False
                try:
                    write_ok = bool(self.user.SetClipboardData(13, handle))  # CF_UNICODETEXT
                except Exception:
                    write_ok = False
                if write_ok:
                    handle = None  # OS now owns the handle.
                    return self.sequence()

                # EmptyClipboard already succeeded while SetClipboardData failed:
                # restore the verified backup immediately inside the same exclusive lock.
                if not has_backup:
                    raise AutomationCancelled("剪贴板写入失败，且无可用备份可供恢复，原剪贴板内容可能已丢失。")
                if originally_empty:
                    if self.user.EnumClipboardFormats(0) != 0:
                        raise AutomationCancelled("剪贴板写入失败，且原空剪贴板状态核对异常，请手动检查剪贴板。")
                    raise AutomationCancelled("剪贴板写入失败，已保持原空剪贴板并取消粘贴。")

                restore_ok = True
                try:
                    for item in restore_allocated:
                        if not self.user.SetClipboardData(item[0], item[1]):
                            restore_ok = False
                        else:
                            item[1] = None  # OS now owns this restored handle.
                    if restore_ok:
                        restore_ok = self._verify_restored_in_lock(backup_items)
                except Exception:
                    restore_ok = False

                if restore_ok:
                    raise AutomationCancelled("剪贴板写入失败，已自动恢复原剪贴板内容并取消粘贴。")
                raise AutomationCancelled("剪贴板写入失败，且原剪贴板恢复失败，请注意原剪贴板内容可能已丢失。")
        finally:
            if handle:
                self.kernel.GlobalFree(handle)
            for _, r_handle in restore_allocated:
                if r_handle:
                    self.kernel.GlobalFree(r_handle)


def _accepts_backup_arg(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return (
        "backup" in sig.parameters
        or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    )


def _coerce_backup(raw) -> ClipboardBackup:
    if isinstance(raw, ClipboardBackup):
        return raw
    sequence, items = raw
    return ClipboardBackup(
        sequence=sequence,
        items=list(items),
        had_content=bool(items),
        complete=True,
    )


class HotkeyService:
    def __init__(self, get_config, translator, on_result, on_error, *,
                 on_status=None, composer_checker=None,
                 native=None, clipboard=None, controller=None, keyboard=None):
        self.get_config = get_config
        self.translator = translator
        self.on_result = on_result
        self.on_error = on_error
        self.on_status = on_status
        self.composer_checker = composer_checker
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

    def _foreground_info(self) -> tuple[int, str, str, str]:
        if hasattr(self.native, "foreground_details"):
            return self.native.foreground_details()
        handle, title = self.native.foreground()
        return handle, title, "", ""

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
        handle, title, proc, cls = self._foreground_info()
        if not scope_allows(config.scope, title, process_name=proc, class_name=cls):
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

    def _verify_foreground(self, handle, config, revision=None) -> tuple[str, str]:
        current, title, proc, cls = self._foreground_info()
        if (
            self._stopped.is_set()
            or current != handle
            or config != self.get_config()
            or not scope_allows(config.scope, title, process_name=proc, class_name=cls)
            or (revision is not None and revision != self._physical_events)
        ):
            raise AutomationCancelled("窗口、输入或设置已变化，已取消自动替换；请重新触发。")
        return proc, cls

    def _guard(
        self,
        handle,
        config,
        revision=None,
        *,
        require_composer: bool = False,
        expected_context: str | None = None,
    ) -> str | None:
        self._verify_foreground(handle, config, revision)
        if require_composer and config.scope == "whatsapp" and self.composer_checker is not None:
            res = self.composer_checker(handle)
            if isinstance(res, tuple):
                ok, ctx = bool(res[0]), str(res[1]).strip()
                if not ok or not ctx:
                    raise AutomationCancelled("无法确认当前 WhatsApp 聊天会话身份或输入框焦点，已取消自动替换。")
            else:
                ok, ctx = bool(res), ""
                if not ok:
                    raise AutomationCancelled("当前焦点不在 WhatsApp 消息输入框，已取消自动替换。")
            if expected_context is not None and ctx != expected_context:
                raise AutomationCancelled("当前聊天会话或输入框已切换，已取消自动替换。")
            # Re-verify foreground & physical input AFTER UIA read to close the final-check focus race.
            self._verify_foreground(handle, config, revision)
            return ctx if isinstance(res, tuple) else None
        return None

    def _verify_copy_owner(self, handle, target_proc: str) -> None:
        if not (hasattr(self.native, "clipboard_owner_pid") and hasattr(self.native, "window_pid")):
            return
        owner_pid = self.native.clipboard_owner_pid()
        target_pid = self.native.window_pid(handle)
        if not owner_pid or not target_pid:
            raise AutomationCancelled("剪贴板复制来源无法确认，已取消本次读取。")
        if owner_pid == target_pid:
            return
        # Allow UWP ApplicationFrameHost -> packaged WhatsApp.exe child ownership pair.
        owner_proc = ""
        if hasattr(self.native, "_process_name_for_pid"):
            owner_proc = self.native._process_name_for_pid(owner_pid)
        t_base = (target_proc or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        o_base = (owner_proc or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if t_base == "applicationframehost.exe" and o_base == "whatsapp.exe":
            return
        raise AutomationCancelled("剪贴板内容来自其他程序，已取消本次读取。")

    def _chord(self, key):
        with self.controller.pressed(self.keyboard.Key.ctrl):
            self.controller.press(key)
            self.controller.release(key)

    def _copy(
        self,
        handle,
        config,
        select_all,
        *,
        revision=None,
        require_composer: bool = False,
        expected_context: str | None = None,
    ):
        self._guard(
            handle, config, revision,
            require_composer=require_composer, expected_context=expected_context,
        )
        raw_snap = self.native.snapshot()
        backup = _coerce_backup(raw_snap)
        if not backup.complete:
            raise AutomationCancelled("剪贴板包含大图或暂无法完整备份的内容，已取消本次热键以防丢失原内容。")
        sequence = backup.sequence
        restore_arg = backup if isinstance(raw_snap, ClipboardBackup) else backup.items
        copied_sequence = None
        try:
            if select_all:
                self._chord("a")
                time.sleep(0.04)
            target_proc, _ = self._verify_foreground(handle, config, revision)
            self._guard(
                handle, config, revision,
                require_composer=require_composer, expected_context=expected_context,
            )
            if self.native.sequence() != sequence:
                raise AutomationCancelled("复制前剪贴板已被其他程序修改，已取消。")
            self._chord("c")
            for _ in range(60):
                cur_seq = self.native.sequence()
                if cur_seq != sequence:
                    copied_sequence = cur_seq
                    break
                time.sleep(0.01)
            if copied_sequence is None:
                return ""
            try:
                self._verify_copy_owner(handle, target_proc)
            except AutomationCancelled:
                copied_sequence = None
                raise
            self._guard(
                handle, config, revision,
                require_composer=require_composer, expected_context=expected_context,
            )
            if self.native.sequence() != copied_sequence:
                copied_sequence = None
                raise AutomationCancelled("剪贴板已被其他操作改变，已取消。")
            value = self.clipboard.paste()
            if self.native.sequence() != copied_sequence:
                copied_sequence = None
                raise AutomationCancelled("读取剪贴板期间内容已被其他程序改变，已取消。")
            try:
                self._verify_copy_owner(handle, target_proc)
            except AutomationCancelled:
                copied_sequence = None
                raise
            return value
        finally:
            if copied_sequence is not None and self.native.sequence() == copied_sequence:
                self.native.restore(restore_arg, copied_sequence)

    def _paste(
        self,
        value,
        handle,
        config,
        revision,
        *,
        require_composer: bool = False,
        expected_context: str | None = None,
    ):
        self._guard(
            handle, config, revision,
            require_composer=require_composer, expected_context=expected_context,
        )
        raw_snap = self.native.snapshot()
        backup = _coerce_backup(raw_snap)
        if not backup.complete:
            raise AutomationCancelled("剪贴板包含大图或暂无法完整备份的内容，已取消粘贴以防丢失原内容。")
        restore_arg = backup if isinstance(raw_snap, ClipboardBackup) else backup.items
        backup_sequence = backup.sequence
        sequence = None
        try:
            if hasattr(self.native, "write_text_if_sequence"):
                write_fn = self.native.write_text_if_sequence
                if _accepts_backup_arg(write_fn):
                    sequence = write_fn(value, backup_sequence, backup=restore_arg)
                else:
                    sequence = write_fn(value, backup_sequence)
            elif hasattr(self.native, "opened_clipboard"):
                with self.native.opened_clipboard():
                    if self.native.sequence() != backup_sequence:
                        raise AutomationCancelled("粘贴前剪贴板已被其他程序更新，已取消粘贴。")
                    self.clipboard.copy(value)
                    sequence = self.native.sequence()
            else:
                if self.native.sequence() != backup_sequence:
                    raise AutomationCancelled("粘贴前剪贴板已被其他程序更新，已取消粘贴。")
                self.clipboard.copy(value)
                sequence = self.native.sequence()
            self._guard(
                handle, config, revision,
                require_composer=require_composer, expected_context=expected_context,
            )
            if self.native.sequence() != sequence:
                sequence = None
                raise AutomationCancelled("粘贴前剪贴板已被其他程序修改，已取消粘贴。")
            actual = self.clipboard.paste()
            if self.native.sequence() != sequence or actual != value:
                sequence = None
                raise AutomationCancelled("粘贴校验期间剪贴板已被其他程序修改，已取消粘贴。")
            self._verify_foreground(handle, config, revision)
            self._chord("v")  # NEVER inject Enter, even for Alt+Enter.
            # Give the target desktop editor time to consume clipboard data before restoring.
            time.sleep(0.35)
        finally:
            if sequence is not None and self.native.sequence() == sequence:
                self.native.restore(restore_arg, sequence)

    def _run(self, action, handle, vk, config):
        require_composer = action != "read"
        try:
            # Wait for physical Alt/trigger release; otherwise Ctrl+C becomes Alt+Ctrl+C.
            deadline = time.monotonic() + 2
            while self.native.down(0x12) or vk in self._suppressed:
                if time.monotonic() > deadline or self._stopped.is_set():
                    raise AutomationCancelled("请松开热键后再试。")
                time.sleep(0.01)
            revision = self._physical_events
            expected_context = self._guard(handle, config, revision, require_composer=require_composer)
            text = self._copy(
                handle, config, action != "read",
                revision=revision, require_composer=require_composer, expected_context=expected_context,
            )
            if action != "read" and not should_trigger(text, config.hotkey):
                self._guard(
                    handle, config, revision,
                    require_composer=require_composer, expected_context=expected_context,
                )
                if action == "tab":
                    # Ctrl+A was a probe: collapse the probe selection, then forward Tab.
                    self.controller.tap(self.keyboard.Key.right)
                    self.controller.tap(self.keyboard.Key.tab)
                return
            if not text.strip():
                raise AutomationCancelled("没有复制到选中文字，请先选中文字再按 Alt+Q。")
            if action != "read":
                self._emit_status("working", "正在转为美式口语…")
            result = self.translator.translate(text, config, "en-zh" if action == "read" else "zh-en")
            if action == "read":
                self._guard(handle, config, revision)
                self.on_result(result, text)
                return
            self._guard(
                handle, config, revision,
                require_composer=True, expected_context=expected_context,
            )
            current = self._copy(
                handle, config, True,
                revision=revision, require_composer=True, expected_context=expected_context,
            )
            self._guard(
                handle, config, revision,
                require_composer=True, expected_context=expected_context,
            )
            if current != text:
                raise AutomationCancelled("输入框内容已变化，已取消自动替换。")
            self._paste(
                result, handle, config, revision,
                require_composer=True, expected_context=expected_context,
            )
            self._emit_status("success", "已替换为美式英文 · 回车发送 / Ctrl+Z 撤回")
        except Exception as error:
            from .gemini_client import GeminiError
            message = str(error) if isinstance(error, (AutomationCancelled, GeminiError)) else "操作失败，请检查输入框、剪贴板和 API 设置。"
            if action != "read":
                self._emit_status("failure", message)
            self.on_error(message)
        finally:
            self._busy.release()
