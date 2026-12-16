"""Out-of-process native Win32 mock WhatsApp desktop host for CI UIA integration tests."""
from __future__ import annotations

import ctypes
import os
import sys
import threading
from ctypes import wintypes

if sys.platform != "win32":
    raise SystemExit("Windows only")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROCTYPE = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
WS_BORDER = 0x00800000
ES_LEFT = 0x0000
ES_AUTOHSCROLL = 0x0080
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
SW_SHOW = 5
SW_MINIMIZE = 6
SW_RESTORE = 9


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROCTYPE),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.UpdateWindow.restype = wintypes.BOOL
user32.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL]
user32.MoveWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def main() -> None:
    title = sys.argv[1] if len(sys.argv) > 1 else "WhatsApp - Mock Host"
    x = int(sys.argv[2]) if len(sys.argv) > 2 else 80
    y = int(sys.argv[3]) if len(sys.argv) > 3 else 80
    w = int(sys.argv[4]) if len(sys.argv) > 4 else 880
    h = int(sys.argv[5]) if len(sys.argv) > 5 else 620

    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass

    hinstance = kernel32.GetModuleHandleW(None)
    class_name = f"PoliteRabbitMockWA_{os.getpid()}"

    @WNDPROCTYPE
    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wc = WNDCLASSW()
    wc.lpfnWndProc = wnd_proc
    wc.hInstance = hinstance
    wc.hbrBackground = ctypes.c_void_p(6)  # COLOR_WINDOW + 1
    wc.lpszClassName = class_name
    if not user32.RegisterClassW(ctypes.byref(wc)):
        raise RuntimeError(f"RegisterClassW failed: {ctypes.get_last_error()}")

    hwnd = user32.CreateWindowExW(
        0, class_name, title, WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        x, y, w, h, None, None, hinstance, None,
    )
    if not hwnd:
        raise RuntimeError(f"CreateWindowExW failed: {ctypes.get_last_error()}")

    # Left chat sidebar dummy item (should be excluded by right chat region heuristics)
    user32.CreateWindowExW(
        0, "STATIC", "Chats Sidebar", WS_CHILD | WS_VISIBLE,
        16, 20, 200, 32, hwnd, None, hinstance, None,
    )
    # Chat header
    user32.CreateWindowExW(
        0, "STATIC", "Alex Creator", WS_CHILD | WS_VISIBLE,
        300, 14, 300, 28, hwnd, None, hinstance, None,
    )
    # Incoming bubbles on the left side of the chat pane (x=310..560)
    user32.CreateWindowExW(
        0, "STATIC", "Hey! Can you ship the griddle sample by Thursday? 10:24 AM",
        WS_CHILD | WS_VISIBLE | WS_BORDER,
        310, 72, 270, 44, hwnd, None, hinstance, None,
    )
    user32.CreateWindowExW(
        0, "STATIC", "Also do you have the TikTok Shop link?",
        WS_CHILD | WS_VISIBLE | WS_BORDER,
        310, 132, 260, 40, hwnd, None, hinstance, None,
    )
    # Outgoing bubble on the right side of the chat pane (x=590..840)
    user32.CreateWindowExW(
        0, "STATIC", "Your message, For sure! We can ship it tomorrow., Read, 10:26 AM",
        WS_CHILD | WS_VISIBLE | WS_BORDER,
        590, 190, 250, 44, hwnd, None, hinstance, None,
    )
    # Noise bubbles that must be filtered out
    user32.CreateWindowExW(
        0, "STATIC", "https://tiktok.com/shop/griddle",
        WS_CHILD | WS_VISIBLE,
        310, 250, 240, 28, hwnd, None, hinstance, None,
    )
    user32.CreateWindowExW(
        0, "STATIC", "Photo, 10:27 AM",
        WS_CHILD | WS_VISIBLE,
        310, 288, 180, 28, hwnd, None, hinstance, None,
    )
    # Bottom composer EDIT box
    user32.CreateWindowExW(
        0, "EDIT", "Type a message",
        WS_CHILD | WS_VISIBLE | WS_BORDER | ES_LEFT | ES_AUTOHSCROLL,
        310, 490, 520, 44, hwnd, None, hinstance, None,
    )

    user32.ShowWindow(hwnd, SW_SHOW)
    user32.UpdateWindow(hwnd)
    user32.SetForegroundWindow(hwnd)

    def command_loop():
        for raw_line in sys.stdin:
            parts = raw_line.strip().split()
            if not parts:
                continue
            cmd = parts[0].upper()
            if cmd == "MOVE" and len(parts) == 5:
                nx, ny, nw, nh = (int(v) for v in parts[1:])
                user32.MoveWindow(hwnd, nx, ny, nw, nh, True)
                print("MOVED", flush=True)
            elif cmd == "FOREGROUND":
                user32.SetForegroundWindow(hwnd)
                print("FG", flush=True)
            elif cmd == "MINIMIZE":
                user32.ShowWindow(hwnd, SW_MINIMIZE)
                print("MINIMIZED", flush=True)
            elif cmd == "RESTORE":
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
                print("RESTORED", flush=True)
            elif cmd == "QUIT":
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                print("BYE", flush=True)
                break

    threading.Thread(target=command_loop, daemon=True).start()
    print(f"READY {int(hwnd)} {os.getpid()}", flush=True)

    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


if __name__ == "__main__":
    main()
