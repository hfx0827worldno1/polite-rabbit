"""托盘、设置窗、划词浮窗与 WhatsApp 窗外伴读总入口。热键依赖只在 Windows 启动时导入。"""
from __future__ import annotations

import ctypes
import queue
import sys
import threading
import tkinter as tk
from ctypes import wintypes
from dataclasses import replace
from pathlib import Path
from tkinter import ttk

from . import __version__
from .autostart import is_autostart_enabled, read_autostart_command, set_autostart
from .cache import PersistentTranslationCache
from .companion import CompanionController
from .config import (
    DEFAULT_MODEL,
    DISPLAY_MODES,
    HOTKEYS,
    READ_SCOPES,
    SCOPES,
    TONE_LABELS,
    Config,
    apply_tone,
    config_from_form,
    has_legacy_plaintext_key,
    load_config,
    migrate_legacy_plaintext_key,
    save_config,
)
from .gemini_client import GeminiClient, GeminiError
from .speech import is_speaking, speak, stop_speaking
from .translator import Translator, contains_chinese
from .uia_reader import WhatsAppUIAReader
from .win_hook import IS_WINDOWS, HotkeyService

_MUTEX_HANDLE = None
_POPUP_TONES = (
    ("california", "加州自然"),
    ("business", "商务标准"),
    ("support", "温和客服"),
)
POPUP_MARGIN = 12


class AppState:
    def __init__(self):
        self._lock = threading.Lock()
        self.boot_error = ""
        self.boot_notice = ""
        try:
            config = load_config()
        except ValueError as error:
            config = Config()
            self.boot_error = str(error)
        else:
            if has_legacy_plaintext_key():
                try:
                    migrated = migrate_legacy_plaintext_key()
                    if migrated:
                        self.boot_notice = "已自动将旧版明文 API Key 安全迁移至系统凭据管理器。"
                except OSError:
                    self.boot_notice = "系统凭据管理器暂不可用，旧配置已原样保留。"
        self._config = config

    def get(self) -> Config:
        with self._lock:
            return self._config

    def replace(self, config: Config) -> None:
        config.validate()
        save_config(config)
        with self._lock:
            self._config = config


def resource_path(rel_path: str) -> str:
    """源码运行用项目目录；PyInstaller 单文件用解压目录。"""
    base = getattr(sys, "_MEIPASS", None)
    root = Path(base) if base else Path(__file__).resolve().parent.parent
    return str(root / rel_path)


def _enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_int
        if shcore.SetProcessDpiAwareness(2) == 0:
            return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_int
        if shcore.SetProcessDpiAwareness(1) == 0:
            return
    except Exception:
        pass
    try:
        ctypes.WinDLL("user32", use_last_error=True).SetProcessDPIAware()
    except Exception:
        pass


def acquire_single_instance() -> bool:
    """Windows 下只允许一个进程抢键盘钩子。创建失败或已存在均阻止启动。"""
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MessageBoxW.restype = ctypes.c_int
    ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, "Local\\PoliteRabbitWinSingleton")
    if not handle:
        user32.MessageBoxW(None, "无法创建单实例锁，请关闭冲突实例或稍后重试。", "礼貌兔兔", 0x00000010)
        return False
    _MUTEX_HANDLE = handle
    if ctypes.get_last_error() == 183:
        user32.MessageBoxW(None, "礼貌兔兔已经在后台运行啦，请看右下角托盘图标", "礼貌兔兔", 0x00000040)
        return False
    return True


def should_close_popup(pinned: bool, focus_inside: bool) -> bool:
    """钉住时不关；焦点还在浮窗或其子控件上时也不关。"""
    if pinned or focus_inside:
        return False
    return True


def clamp_popup_position(cursor_x, cursor_y, width, height, work_area) -> tuple[int, int]:
    """把浮窗左上角夹进工作区，四周留 12 像素，避免飞出屏幕或被任务栏挡住。"""
    left, top, right, bottom = work_area
    min_x = int(left) + POPUP_MARGIN
    min_y = int(top) + POPUP_MARGIN
    max_x = int(right) - int(width) - POPUP_MARGIN
    max_y = int(bottom) - int(height) - POPUP_MARGIN
    if max_x < min_x:
        max_x = min_x
    if max_y < min_y:
        max_y = min_y
    x = min(max(int(cursor_x), min_x), max_x)
    y = min(max(int(cursor_y), min_y), max_y)
    return x, y


def monitor_work_area(x: int, y: int):
    """鼠标所在显示器的工作区 (left, top, right, bottom)。非 Windows 返回 None。"""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", RECT),
                        ("rcWork", RECT), ("dwFlags", ctypes.c_ulong)]

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        user32.MonitorFromPoint.argtypes = [POINT, ctypes.c_ulong]
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        monitor = user32.MonitorFromPoint(POINT(int(x), int(y)), 2)
        if not monitor:
            return None
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        work = info.rcWork
        return (int(work.left), int(work.top), int(work.right), int(work.bottom))
    except Exception:
        return None


def _apply_window_icon(window) -> None:
    if sys.platform != "win32":
        return
    icon = resource_path("assets/polite_rabbit.ico")
    if not Path(icon).is_file():
        return
    try:
        window.iconbitmap(icon)
    except Exception:
        pass


def _cursor_position() -> tuple[int, int]:
    if sys.platform != "win32":
        return 120, 120

    class Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    point = Point()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
    return point.x + 16, point.y + 16


def _tray_image():
    from PIL import Image, ImageDraw

    icon = Path(resource_path("assets/polite_rabbit_64.png"))
    if icon.is_file():
        return Image.open(icon)
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    green = (37, 211, 102, 255)
    draw.ellipse((16, 4, 28, 24), fill=green)
    draw.ellipse((36, 4, 48, 24), fill=green)
    draw.ellipse((8, 18, 56, 60), fill=green)
    draw.ellipse((24, 34, 30, 40), fill=(20, 50, 28, 255))
    draw.ellipse((34, 34, 40, 40), fill=(20, 50, 28, 255))
    return image


class RabbitApp:
    def __init__(self, root: tk.Tk, *, reader: WhatsAppUIAReader | None = None):
        self.root = root
        self.state = AppState()
        self.persistent_cache: PersistentTranslationCache | None = None
        self.cache_degraded_reason: str = ""
        try:
            self.persistent_cache = PersistentTranslationCache()
        except Exception as error:
            self.persistent_cache = None
            self.cache_degraded_reason = f"本地译文缓存不可用（已降级仅内存）：{error}"
        self.client = GeminiClient()
        self.translator = Translator(
            client=self.client,
            persistent_cache=self.persistent_cache,
            throttle_seconds=0.35,
        )
        self.reader = reader or WhatsAppUIAReader()
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._closing = threading.Event()
        self._ui_queue_job = None
        self.companion = CompanionController(
            root,
            get_config=self.state.get,
            update_config=self._update_config_safe,
            translator=self.translator,
            open_settings=self.open_settings,
            on_copy=self.copy_text,
            on_speak=self.speak_background,
            reader=self.reader,
            cache_status_provider=self._cache_status_text,
        )
        self.hotkeys: HotkeyService | None = None
        self.icon = None
        self.settings: tk.Toplevel | None = None
        self.popup: tk.Toplevel | None = None
        self.status_var = tk.StringVar()
        self._speak_button = None
        self._speak_token = None
        root.title(f"礼貌兔兔 v{__version__}")
        _apply_window_icon(root)
        root.protocol("WM_DELETE_WINDOW", self.quit)
        self._schedule_ui_queue(40)

    def _post_ui(self, fn) -> None:
        """Thread-safe delivery to the Tk main thread without calling root.after() off-thread."""
        if self._closing.is_set():
            return
        self._ui_queue.put(fn)

    def drain_ui_queue(self) -> int:
        if self._closing.is_set():
            return 0
        processed = 0
        while not self._closing.is_set():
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

    def _schedule_ui_queue(self, delay_ms: int) -> None:
        if self._closing.is_set():
            return
        try:
            self._ui_queue_job = self.root.after(delay_ms, self._ui_queue_step)
        except Exception:
            self._ui_queue_job = None

    def _ui_queue_step(self) -> None:
        self._ui_queue_job = None
        if self._closing.is_set():
            return
        self.drain_ui_queue()
        self._schedule_ui_queue(40)

    def _cache_status_text(self) -> str:
        return self.cache_degraded_reason or self.translator.persistent_cache_error

    def retry_persistent_cache(self) -> bool:
        try:
            if self.persistent_cache is not None:
                try:
                    self.persistent_cache.close()
                except Exception:
                    pass
            cache = PersistentTranslationCache()
            _ = cache.count()
        except Exception as error:
            self.persistent_cache = None
            self.translator.persistent_cache = None
            self.cache_degraded_reason = f"本地译文缓存不可用（已降级仅内存）：{error}"
            self.status_var.set("重试连接缓存失败，请检查目录权限")
            return False
        self.persistent_cache = cache
        self.translator.persistent_cache = cache
        self.translator.persistent_cache_error = ""
        self.cache_degraded_reason = ""
        self.status_var.set("本机译文缓存已恢复连接")
        return True

    def _update_config_safe(self, config: Config) -> None:
        try:
            self.state.replace(config)
        except (ValueError, OSError) as error:
            self.status_var.set(str(error) if isinstance(error, ValueError) else "配置保存失败")
            return
        self._refresh_tray()

    def _refresh_tray(self) -> None:
        if self.icon is not None:
            try:
                self.icon.update_menu()
            except Exception:
                pass

    def start_hotkeys(self) -> bool:
        service = HotkeyService(
            self.state.get,
            self.translator,
            self.show_translation,
            self.show_error,
            on_status=self.companion.set_capsule_status,
            composer_checker=self.reader.composer_context,
        )
        if not service.start():
            return False
        self.hotkeys = service
        return True

    def start_companion(self) -> None:
        self.companion.start()

    def copy_text(self, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(cleaned)
            self.root.update()
        except Exception:
            pass

    def speak_background(self, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        stop_speaking()
        threading.Thread(target=lambda: speak(cleaned), daemon=True).start()

    def set_display_mode(self, mode: str) -> None:
        if mode not in DISPLAY_MODES:
            return
        self.companion.set_display_mode(mode)
        self._refresh_tray()

    def set_read_scope(self, scope: str) -> None:
        if scope not in READ_SCOPES:
            return
        self.companion.set_read_scope(scope)
        self._refresh_tray()

    def toggle_pause(self) -> None:
        self.companion.toggle_pause()
        self._refresh_tray()

    def toggle_autostart(self, enabled: bool | None = None) -> bool:
        current = is_autostart_enabled() if IS_WINDOWS else self.state.get().launch_at_login
        target = (not current) if enabled is None else bool(enabled)
        prev_cmd = read_autostart_command() if IS_WINDOWS else ""
        reg_changed = False
        try:
            if IS_WINDOWS:
                actual = set_autostart(target)
                reg_changed = True
            else:
                actual = target
            self.state.replace(replace(self.state.get(), launch_at_login=actual))
            self.status_var.set("已开启开机自启" if actual else "已关闭开机自启")
            self._refresh_tray()
            return actual
        except Exception:
            if IS_WINDOWS and reg_changed:
                try:
                    if prev_cmd:
                        set_autostart(True, command=prev_cmd)
                    else:
                        set_autostart(False)
                    restored = read_autostart_command()
                    if restored.strip() != prev_cmd.strip():
                        self.status_var.set("开机自启保存失败且注册表回滚校验不一致，请手动核查启动项")
                        return is_autostart_enabled()
                except Exception:
                    self.status_var.set("开机自启保存失败，注册表回滚异常，请稍后重试")
                    return is_autostart_enabled()
            self.status_var.set("开机自启设置失败，已恢复原启动项")
            return current

    def export_diagnostics(self) -> None:
        self.status_var.set("正在导出控件树诊断日志…")

        def work():
            try:
                path = self.reader.export_diagnostics()
                note = f"诊断日志已导出：\n{path}"
            except Exception as error:
                note = f"导出诊断日志失败：{error}"
            self._post_ui(lambda: self._on_diagnostics_exported(note))

        threading.Thread(target=work, daemon=True).start()

    def _on_diagnostics_exported(self, note: str) -> None:
        self.status_var.set(note.replace("\n", " "))
        self._popup(note)

    def build_tray_menu(self):
        import pystray

        return pystray.Menu(
            pystray.MenuItem("设置…", lambda icon, item: self._post_ui(self.open_settings)),
            pystray.MenuItem(
                "暂停伴读",
                lambda icon, item: self._post_ui(self.toggle_pause),
                checked=lambda item: self.state.get().paused,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "伴读模式",
                pystray.Menu(
                    pystray.MenuItem(
                        "右侧伴读栏",
                        lambda icon, item: self._post_ui(lambda: self.set_display_mode("sidebar")),
                        radio=True,
                        checked=lambda item: self.state.get().display_mode == "sidebar",
                    ),
                    pystray.MenuItem(
                        "鼠标悬停浮窗",
                        lambda icon, item: self._post_ui(lambda: self.set_display_mode("hover")),
                        radio=True,
                        checked=lambda item: self.state.get().display_mode == "hover",
                    ),
                ),
            ),
            pystray.MenuItem(
                "翻译范围",
                pystray.Menu(
                    pystray.MenuItem(
                        "仅翻译对方",
                        lambda icon, item: self._post_ui(lambda: self.set_read_scope("incoming_only")),
                        radio=True,
                        checked=lambda item: self.state.get().read_scope == "incoming_only",
                    ),
                    pystray.MenuItem(
                        "双向翻译",
                        lambda icon, item: self._post_ui(lambda: self.set_read_scope("both")),
                        radio=True,
                        checked=lambda item: self.state.get().read_scope == "both",
                    ),
                ),
            ),
            pystray.MenuItem(
                "中译英语气",
                pystray.Menu(
                    pystray.MenuItem(
                        TONE_LABELS["california"],
                        lambda icon, item: self._post_ui(lambda: self._apply_tone("california")),
                        radio=True,
                        checked=lambda item: self.state.get().tone == "california",
                    ),
                    pystray.MenuItem(
                        TONE_LABELS["business"],
                        lambda icon, item: self._post_ui(lambda: self._apply_tone("business")),
                        radio=True,
                        checked=lambda item: self.state.get().tone == "business",
                    ),
                    pystray.MenuItem(
                        TONE_LABELS["support"],
                        lambda icon, item: self._post_ui(lambda: self._apply_tone("support")),
                        radio=True,
                        checked=lambda item: self.state.get().tone == "support",
                    ),
                ),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "开机自动启动",
                lambda icon, item: self._post_ui(self.toggle_autostart),
                checked=lambda item: is_autostart_enabled() if IS_WINDOWS else self.state.get().launch_at_login,
            ),
            pystray.MenuItem(
                "导出控件树诊断日志",
                lambda icon, item: self._post_ui(self.export_diagnostics),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出 礼貌兔兔", lambda icon, item: self._post_ui(self.quit)),
        )

    def start_tray(self) -> bool:
        try:
            import pystray
        except ImportError:
            return False
        try:
            image = _tray_image()
        except ImportError:
            return False
        menu = self.build_tray_menu()
        self.icon = pystray.Icon("polite-rabbit", image, "礼貌兔兔", menu)
        threading.Thread(target=self.icon.run, daemon=True).start()
        return True

    def open_settings(self):
        if self.settings is not None and self.settings.winfo_exists():
            self.settings.deiconify()
            self.settings.lift()
            return
        config = self.state.get()
        window = tk.Toplevel(self.root)
        window.title(f"礼貌兔兔 v{__version__} 设置")
        window.geometry("600x820")
        window.minsize(500, 660)
        _apply_window_icon(window)
        self.settings = window
        window.protocol("WM_DELETE_WINDOW", window.destroy)

        outer = ttk.Frame(window)
        outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, highlightthickness=0)
        vscroll = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        frame = ttk.Frame(canvas, padding=16)
        frame_win = canvas.create_window((0, 0), window=frame, anchor="nw")
        canvas.configure(yscrollcommand=vscroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        vscroll.pack(side="right", fill="y")
        frame.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(frame_win, width=e.width))
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Gemini API Key").grid(row=0, column=0, sticky="w")
        key_var = tk.StringVar(value=config.api_key)
        ttk.Entry(frame, textvariable=key_var, show="*").grid(row=0, column=1, sticky="ew", pady=4)

        buttons = ttk.Frame(frame)
        buttons.grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Button(buttons, text="测试连通性", command=lambda: self._test_key(key_var, model_var)).pack(side="left")
        ttk.Label(buttons, textvariable=self.status_var).pack(side="left", padx=8)

        ttk.Label(frame, text="模型").grid(row=2, column=0, sticky="w")
        model_var = tk.StringVar(value=config.model)
        ttk.Entry(frame, textvariable=model_var).grid(row=2, column=1, sticky="ew", pady=4)

        ttk.Label(frame, text="伴读模式").grid(row=3, column=0, sticky="nw", pady=4)
        mode_var = tk.StringVar(value=config.display_mode)
        mode_box = ttk.Frame(frame)
        mode_box.grid(row=3, column=1, sticky="w")
        ttk.Radiobutton(
            mode_box, text="右侧无缝吸附伴读栏（默认）", value="sidebar", variable=mode_var,
            command=lambda: self.set_display_mode("sidebar"),
        ).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(
            mode_box, text="鼠标悬停气泡中文浮窗", value="hover", variable=mode_var,
            command=lambda: self.set_display_mode("hover"),
        ).pack(side="left")

        ttk.Label(frame, text="翻译范围").grid(row=4, column=0, sticky="nw", pady=4)
        read_scope_var = tk.StringVar(value=config.read_scope)
        rscope_box = ttk.Frame(frame)
        rscope_box.grid(row=4, column=1, sticky="w")
        ttk.Radiobutton(
            rscope_box, text="仅翻译对方", value="incoming_only", variable=read_scope_var,
            command=lambda: self.set_read_scope("incoming_only"),
        ).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(
            rscope_box, text="双向翻译", value="both", variable=read_scope_var,
            command=lambda: self.set_read_scope("both"),
        ).pack(side="left")

        ttk.Label(frame, text="输入框热键").grid(row=5, column=0, sticky="nw", pady=4)
        hotkey_var = tk.StringVar(value=config.hotkey)
        hotkey_box = ttk.Frame(frame)
        hotkey_box.grid(row=5, column=1, sticky="w")
        for value, label in (("Alt+Enter", "Alt+Enter"), ("smartTab", "Tab（仅含中文时）"), ("Alt+T", "Alt+T")):
            ttk.Radiobutton(hotkey_box, text=label, value=value, variable=hotkey_var).pack(anchor="w")

        ttk.Label(frame, text="作用范围").grid(row=6, column=0, sticky="nw", pady=4)
        scope_var = tk.StringVar(value=config.scope)
        scope_box = ttk.Frame(frame)
        scope_box.grid(row=6, column=1, sticky="w")
        ttk.Radiobutton(scope_box, text="仅 WhatsApp", value="whatsapp", variable=scope_var).pack(anchor="w")
        ttk.Radiobutton(scope_box, text="全局", value="global", variable=scope_var).pack(anchor="w")

        ttk.Label(frame, text="中译英语气").grid(row=7, column=0, sticky="nw", pady=4)
        tone_var = tk.StringVar(value=config.tone if config.tone in TONE_LABELS else "california")
        tone_box = ttk.Frame(frame)
        tone_box.grid(row=7, column=1, sticky="w")
        zh_box = tk.Text(frame, height=5, wrap="word")

        for tone in ("california", "business", "support", "custom"):
            ttk.Radiobutton(
                tone_box, text=TONE_LABELS[tone], value=tone, variable=tone_var,
                command=lambda tone=tone: self._use_settings_tone(tone, key_var, model_var, tone_var, zh_box),
            ).pack(anchor="w")

        ttk.Label(frame, text="英文 → 中文").grid(row=8, column=0, sticky="nw", pady=4)
        en_box = tk.Text(frame, height=4, wrap="word")
        en_box.insert("1.0", config.prompt_en_to_zh)
        en_box.grid(row=8, column=1, sticky="ew", pady=4)

        ttk.Label(frame, text="中文 → 英文").grid(row=9, column=0, sticky="nw", pady=4)
        zh_box.insert("1.0", config.prompt_zh_to_en)
        zh_box.grid(row=9, column=1, sticky="ew", pady=4)

        ttk.Label(frame, text="系统与诊断").grid(row=10, column=0, sticky="nw", pady=6)
        sys_box = ttk.Frame(frame)
        sys_box.grid(row=10, column=1, sticky="w", pady=4)
        autostart_var = tk.BooleanVar(
            value=is_autostart_enabled() if IS_WINDOWS else config.launch_at_login
        )
        ttk.Checkbutton(
            sys_box,
            text="开机自动启动",
            variable=autostart_var,
            command=lambda: autostart_var.set(self.toggle_autostart(autostart_var.get())),
        ).pack(anchor="w")

        cache_row = ttk.Frame(sys_box)
        cache_row.pack(anchor="w", pady=(4, 0))

        def _cache_label_text() -> str:
            err = self._cache_status_text()
            if err or self.persistent_cache is None:
                return "本机译文缓存：已降级（仅内存）"
            try:
                return f"本机译文缓存：{self.persistent_cache.count()} 条"
            except Exception:
                return "本机译文缓存：读取异常"

        cache_label = ttk.Label(cache_row, text=_cache_label_text())
        cache_label.pack(side="left")

        def clear_cache():
            if self.persistent_cache:
                try:
                    self.persistent_cache.clear()
                except Exception as error:
                    self.cache_degraded_reason = f"本地译文缓存清空异常：{error}"
            self.translator.cache.clear()
            cache_label.configure(text=_cache_label_text())
            self.status_var.set("已清空本机译文缓存")

        def retry_cache():
            self.retry_persistent_cache()
            cache_label.configure(text=_cache_label_text())

        ttk.Button(cache_row, text="清空缓存", command=clear_cache).pack(side="left", padx=(8, 0))
        ttk.Button(cache_row, text="重试连接缓存", command=retry_cache).pack(side="left", padx=(8, 0))
        ttk.Button(cache_row, text="导出控件树诊断日志", command=self.export_diagnostics).pack(side="left", padx=(8, 0))

        ttk.Button(
            frame,
            text="保存",
            command=lambda: self._save(
                key_var, model_var, hotkey_var, scope_var, tone_var, en_box, zh_box,
                display_mode=mode_var.get(), read_scope=read_scope_var.get(),
            ),
        ).grid(row=11, column=1, sticky="w", pady=8)
        ttk.Label(
            frame,
            text=f"v{__version__} · API Key 安全存于系统凭据管理器 · 划词翻译 Alt+Q · 绝不自动回车发送。",
        ).grid(row=12, column=0, columnspan=2, sticky="w")
        if self.state.boot_error:
            self.status_var.set(self.state.boot_error)
        elif self._cache_status_text():
            self.status_var.set(self._cache_status_text())
        elif self.state.boot_notice:
            self.status_var.set(self.state.boot_notice)

    def _use_settings_tone(self, tone, key_var, model_var, tone_var, zh_box):
        current = self.state.get()
        draft = replace(current, api_key=key_var.get().strip() or current.api_key,
                        model=model_var.get().strip() or current.model)
        if tone == "custom":
            text = zh_box.get("1.0", "end").strip() or current.custom_prompt_zh_to_en or current.prompt_zh_to_en
            draft = replace(draft, tone="custom", prompt_zh_to_en=text, custom_prompt_zh_to_en=text)
        try:
            updated = apply_tone(draft, tone)
            self.state.replace(updated)
        except (ValueError, OSError) as error:
            tone_var.set(current.tone)
            self.status_var.set(str(error) if isinstance(error, ValueError) else "配置保存失败")
            return
        tone_var.set(tone)
        zh_box.delete("1.0", "end")
        zh_box.insert("1.0", updated.prompt_zh_to_en)
        self.status_var.set(f"已切换为{TONE_LABELS.get(tone, tone)}")

    def _apply_tone(self, tone: str):
        try:
            self.state.replace(apply_tone(self.state.get(), tone))
        except (ValueError, OSError) as error:
            self.status_var.set(str(error) if isinstance(error, ValueError) else "配置保存失败")
            return
        self.status_var.set(f"已切换为{TONE_LABELS.get(tone, tone)}")
        self._refresh_tray()

    def _save(self, key_var, model_var, hotkey_var, scope_var, tone_var, en_box, zh_box,
              *, display_mode: str | None = None, read_scope: str | None = None):
        try:
            config = config_from_form(
                self.state.get(),
                api_key=key_var.get().strip(),
                model=model_var.get().strip(),
                hotkey=hotkey_var.get() if hotkey_var.get() in HOTKEYS else "Alt+Enter",
                scope=scope_var.get() if scope_var.get() in SCOPES else "whatsapp",
                prompt_en_to_zh=en_box.get("1.0", "end").strip(),
                edited_zh=zh_box.get("1.0", "end").strip(),
                selected_tone=tone_var.get(),
            )
            if display_mode in DISPLAY_MODES:
                config = replace(config, display_mode=display_mode)
            if read_scope in READ_SCOPES:
                config = replace(config, read_scope=read_scope)
            self.state.replace(config)
        except (ValueError, OSError) as error:
            self.status_var.set(str(error) if isinstance(error, ValueError) else "配置保存失败，请检查权限或凭据管理器")
            return
        self.companion.refresh_settings()
        self._refresh_tray()
        self.status_var.set("已保存")

    def _test_key(self, key_var, model_var):
        key = key_var.get().strip()
        model = model_var.get().strip() or DEFAULT_MODEL
        if not key:
            self.status_var.set("先填写 API Key")
            return
        self.status_var.set("正在验证…")

        def save_verified_key():
            if key_var.get().strip() != key or (model_var.get().strip() or DEFAULT_MODEL) != model:
                self.status_var.set("输入已修改，请重新验证")
                return
            try:
                self.state.replace(replace(self.state.get(), api_key=key, model=model))
            except (ValueError, OSError):
                self.status_var.set("连接成功，但保存 Key 失败")
                return
            self.status_var.set("连接成功，已自动保存 Key")

        def work():
            try:
                self.client.send(api_key=key, model=model,
                                 system_prompt="Reply with the single word OK.", text="ping")
            except GeminiError as error:
                note = str(error)
            except Exception:
                note = "连接失败，请检查网络和 Key。"
            else:
                self._post_ui(save_verified_key)
                return
            self._post_ui(lambda: self.status_var.set(note))

        threading.Thread(target=work, daemon=True).start()

    def show_translation(self, text: str, source: str = ""):
        self._post_ui(lambda: self._popup(text, source))

    def show_error(self, text: str):
        self._post_ui(lambda: self._popup(text))

    def _popup(self, text: str, source: str = ""):
        if self.popup is not None and self.popup.winfo_exists():
            self.popup.destroy()
        popup = tk.Toplevel(self.root)
        self.popup = popup
        popup.title("礼貌兔兔")
        popup.attributes("-topmost", True)
        popup.resizable(False, False)
        _apply_window_icon(popup)
        width, height = 440, 300
        cursor_x, cursor_y = _cursor_position()
        area = monitor_work_area(cursor_x, cursor_y)
        if area is None:
            try:
                popup.update_idletasks()
                area = (0, 0, max(popup.winfo_screenwidth(), width + 24), max(popup.winfo_screenheight(), height + 24))
            except Exception:
                area = (0, 0, 1920, 1080)
        x, y = clamp_popup_position(cursor_x, cursor_y, width, height, area)
        popup.geometry(f"{width}x{height}+{x}+{y}")
        pinned = {"value": False}
        copy_text = {"value": text}
        body = ttk.Frame(popup, padding=12)
        body.pack(fill="both", expand=True)
        label = tk.Label(body, text=text, wraplength=410, justify="left", anchor="w")
        label.pack(fill="both", expand=True)
        tones = ttk.Frame(body)
        tones.pack(fill="x", pady=(8, 0))
        pin = ttk.Button(tones, text="📌 钉住")
        tone_buttons = {}

        def paint_tones():
            current = self.state.get().tone
            for tone_id, title in _POPUP_TONES:
                mark = "● " if current == tone_id else ""
                tone_buttons[tone_id].configure(text=f"{mark}{title}")
            pin.configure(text="📌 已钉住" if pinned["value"] else "📌 钉住")

        def toggle_pin():
            pinned["value"] = not pinned["value"]
            paint_tones()

        def choose_tone(tone: str):
            updated = apply_tone(self.state.get(), tone)
            try:
                self.state.replace(updated)
            except (ValueError, OSError) as error:
                self.status_var.set(str(error) if isinstance(error, ValueError) else "配置保存失败")
                return
            paint_tones()
            if not source or not contains_chinese(source):
                return
            label.configure(text="正在按这个语气重翻…")

            def work():
                try:
                    result = self.translator.translate(source, updated, "zh-en")
                except Exception as error:
                    result = str(error)

                def apply_result():
                    if not label.winfo_exists():
                        return
                    label.configure(text=result)
                    copy_text["value"] = result

                self._post_ui(apply_result)

            threading.Thread(target=work, daemon=True).start()

        pin.configure(command=toggle_pin)
        pin.pack(side="left", padx=(0, 6))
        for tone_id, title in _POPUP_TONES:
            button = ttk.Button(tones, text=title, command=lambda tone_id=tone_id: choose_tone(tone_id))
            button.pack(side="left", padx=(0, 4))
            tone_buttons[tone_id] = button
        paint_tones()
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(8, 0))
        speak_button = ttk.Button(row, text="喇叭", command=lambda: self._speak(copy_text["value"], speak_button, "喇叭"))
        speak_button.pack(side="left")
        if source.strip() and source.strip() != text.strip():
            source_button = ttk.Button(row, text="读原文", command=lambda: self._speak(source, source_button, "读原文"))
            source_button.pack(side="left", padx=(6, 0))
        copy_button = ttk.Button(row, text="复制", command=lambda: self._copy_popup(popup, copy_button, copy_text["value"]))
        copy_button.pack(side="right")

        def close_popup(_event=None):
            stop_speaking()
            if popup.winfo_exists():
                popup.destroy()

        popup.bind("<Escape>", close_popup)
        popup.bind("<FocusOut>", lambda _event: popup.after(80, lambda: self._close_if_blurred(popup, pinned)))
        popup.bind("<Destroy>", lambda event: stop_speaking() if event.widget is popup else None)
        popup.focus_force()

    def _speak(self, text: str, button, idle: str):
        if is_speaking() and self._speak_button is button:
            self._speak_token = None
            self._speak_button = None
            stop_speaking()
            if button.winfo_exists():
                button.configure(text=idle)
            return
        stop_speaking()
        token = object()
        self._speak_token = token
        self._speak_button = button
        button.configure(text="停止")

        def work():
            note = speak(text)

            def finish():
                if self._speak_token is not token:
                    return
                self._speak_button = None
                if button.winfo_exists():
                    button.configure(text=idle if note in ("ok", "fallback", "stopped") else "暂不可用")
                if note not in ("ok", "fallback", "stopped", "正在朗读"):
                    self.status_var.set(note)

            self._post_ui(finish)

        threading.Thread(target=work, daemon=True).start()

    def _copy_popup(self, popup, button, text: str):
        popup.clipboard_clear()
        popup.clipboard_append(text)
        popup.update()
        button.configure(text="已复制")
        popup.after(1200, lambda: button.configure(text="复制") if popup.winfo_exists() else None)

    def _close_if_blurred(self, popup, pinned):
        if not popup.winfo_exists():
            return
        focus_inside = False
        try:
            focused = popup.focus_get()
            focus_inside = focused is not None and focused.winfo_toplevel() is popup
        except Exception:
            focus_inside = True
        if not should_close_popup(bool(pinned.get("value")), focus_inside):
            return
        stop_speaking()
        popup.destroy()

    def quit(self):
        self._closing.set()
        if self._ui_queue_job is not None:
            try:
                self.root.after_cancel(self._ui_queue_job)
            except Exception:
                pass
            self._ui_queue_job = None
        stop_speaking()
        self.companion.stop()
        if self.hotkeys is not None:
            self.hotkeys.stop()
        if self.persistent_cache is not None:
            self.persistent_cache.close()
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
        self.root.quit()
        self.root.destroy()


def run_self_check() -> int:
    """Headless startup check used by CI to verify packaged single-file exe integrity."""
    _enable_dpi_awareness()
    cfg = load_config()
    cfg.validate()
    ico = Path(resource_path("assets/polite_rabbit.ico"))
    png = Path(resource_path("assets/polite_rabbit_64.png"))
    if not ico.is_file() or ico.read_bytes()[:4] != b"\x00\x00\x01\x00":
        raise RuntimeError("rabbit ico missing or invalid")
    if not png.is_file() or png.stat().st_size == 0:
        raise RuntimeError("rabbit png missing")
    cache = PersistentTranslationCache()
    try:
        _ = cache.count()
    finally:
        cache.close()
    return 0


def main():
    if "--self-check" in sys.argv[1:]:
        raise SystemExit(run_self_check())
    _enable_dpi_awareness()
    if not acquire_single_instance():
        return
    root = tk.Tk()
    root.withdraw()
    app = RabbitApp(root)
    if IS_WINDOWS:
        try:
            app.start_hotkeys()
        except Exception as error:
            app.state.boot_error = f"热键没有启动：{error}"
        app.start_companion()
    tray = app.start_tray()
    if not tray or app.state.boot_error or not app.state.get().api_key.strip():
        app.open_settings()
    root.mainloop()
