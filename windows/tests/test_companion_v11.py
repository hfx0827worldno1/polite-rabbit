"""Comprehensive unit tests for Polite Rabbit Windows v1.1.0 companion features."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from polite_rabbit.app import run_self_check
from polite_rabbit.autostart import build_startup_command
from polite_rabbit.bubble_parser import (
    MessageDirection,
    make_anchor,
    meaningful_composer_text,
    parse_bubble,
    redact_summary,
    should_translate,
    strip_bidi,
)
from polite_rabbit.cache import PersistentTranslationCache, make_cache_key, normalize_cache_text
from polite_rabbit.companion import build_cards_from_snapshot
from polite_rabbit.config import Config, load_config, save_config
from polite_rabbit.secret_store import (
    DEFAULT_CREDENTIAL_TARGET,
    list_memory_targets,
    load_secret,
    restore_memory_store,
    save_secret,
    snapshot_memory_store,
)

_CRED_ENV_PATCH = None
_CRED_SNAPSHOT = None


def setUpModule():
    global _CRED_ENV_PATCH, _CRED_SNAPSHOT
    _CRED_SNAPSHOT = snapshot_memory_store()
    _CRED_ENV_PATCH = patch.dict(os.environ, {"POLITE_RABBIT_USE_MEMORY_CRED": "1"})
    _CRED_ENV_PATCH.start()


def tearDownModule():
    global _CRED_ENV_PATCH, _CRED_SNAPSHOT
    if _CRED_ENV_PATCH is not None:
        _CRED_ENV_PATCH.stop()
        _CRED_ENV_PATCH = None
    if _CRED_SNAPSHOT is not None:
        restore_memory_store(_CRED_SNAPSHOT)
        _CRED_SNAPSHOT = None
from polite_rabbit.layout import (
    Rect,
    decide_monitor,
    place_capsule,
    place_hover,
    place_sidebar,
)
from polite_rabbit.translator import Translator
from polite_rabbit.uia_reader import (
    UIA_EDIT,
    UIA_LIST,
    UIA_LIST_ITEM,
    UIA_PANE,
    UIA_TEXT,
    UIA_WINDOW,
    UIABubble,
    UIANode,
    UIASnapshot,
    WhatsAppUIAReader,
    WindowInfo,
    extract_snapshot_from_nodes,
    is_whatsapp_window,
)
from polite_rabbit.win_hook import HotkeyService


class BubbleParserAndFilterTests(unittest.TestCase):
    def test_bidi_prefix_metadata_and_coordinate_direction(self):
        raw = "\u200eYour message, Sounds good! I'll ship tomorrow., Read, Today 10:35 AM\u200f"
        parsed = parse_bubble(raw)
        self.assertEqual(parsed.direction, MessageDirection.OUTGOING)
        self.assertEqual(parsed.body, "Sounds good! I'll ship tomorrow.")
        self.assertNotIn("\u200e", strip_bidi(raw))

        incoming = parse_bubble("消息，Hey can we hop on a quick call?, 昨天 下午 4:20")
        self.assertEqual(incoming.direction, MessageDirection.INCOMING)
        self.assertEqual(incoming.body, "Hey can we hop on a quick call?")

        # Coordinate fallback when prefix is absent (WinUI3 WhatsApp)
        left_bubble = parse_bubble("Can you ship 2 samples to LA? 11:02 AM", bubble_mid_x=520, container_mid_x=700)
        self.assertEqual(left_bubble.direction, MessageDirection.INCOMING)
        self.assertEqual(left_bubble.body, "Can you ship 2 samples to LA?")

        right_bubble = parse_bubble("For sure, shipping Thursday!", bubble_mid_x=860, container_mid_x=700)
        self.assertEqual(right_bubble.direction, MessageDirection.OUTGOING)

    def test_message_filter_skips_noise_and_keeps_english(self):
        self.assertTrue(should_translate("Hey! Are samples ready?", "Hey! Are samples ready?"))
        self.assertTrue(should_translate("Price is $39.99 per unit", "Price is $39.99 per unit"))
        self.assertFalse(should_translate("Photo, 10:00 AM", "Photo"))
        self.assertFalse(should_translate("语音消息, 0:12", "语音消息"))
        self.assertFalse(should_translate("https://tiktok.com/shop", "https://tiktok.com/shop"))
        self.assertFalse(should_translate("🔥🔥👍", "🔥🔥👍"))
        self.assertFalse(should_translate("1234567890", "1234567890"))
        self.assertFalse(should_translate("好的收到明天发货", "好的收到明天发货"))
        self.assertEqual(meaningful_composer_text("Type a message"), "")
        self.assertEqual(meaningful_composer_text("撰写消息"), "")
        self.assertEqual(meaningful_composer_text("明天寄出样品"), "明天寄出样品")
        self.assertTrue(make_anchor("A" * 60).endswith("…"))
        summary = redact_summary("Your message, Hello 123 你好")
        self.assertIn("prefix=Your message", summary)
        self.assertNotIn("Hello", summary)


class PersistentCacheTests(unittest.TestCase):
    def test_sqlite_cache_persists_across_reopen_and_evicts_lru(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cache.db"
            cache1 = PersistentTranslationCache(db, capacity=2)
            k1 = make_cache_key("en-zh", "  Hello   world ", "gemini-3.5-flash-lite", "p1")
            k2 = make_cache_key("en-zh", "Ship tomorrow", "gemini-3.5-flash-lite", "p1")
            k3 = make_cache_key("en-zh", "Sounds good", "gemini-3.5-flash-lite", "p1")
            cache1.store(k1, "Hello world", "你好世界", "en-zh", "gemini-3.5-flash-lite")
            time.sleep(0.01)
            cache1.store(k2, "Ship tomorrow", "明天发货", "en-zh", "gemini-3.5-flash-lite")
            time.sleep(0.01)
            # Touch k1 so k2 becomes the oldest entry.
            self.assertEqual(cache1.lookup(k1), "你好世界")
            time.sleep(0.01)
            cache1.store(k3, "Sounds good", "听起来不错", "en-zh", "gemini-3.5-flash-lite")
            cache1.close()

            # Reopen fresh instance from disk.
            cache2 = PersistentTranslationCache(db, capacity=2)
            self.assertEqual(cache2.lookup(k1), "你好世界")
            self.assertIsNone(cache2.lookup(k2))
            self.assertEqual(cache2.lookup(k3), "听起来不错")
            self.assertEqual(cache2.count(), 2)
            cache2.close()

    def test_translator_calls_api_only_once_across_restarts_and_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cache.db"
            calls = []
            gate = threading.Event()

            class SlowClient:
                def send(self, **kwargs):
                    calls.append(kwargs["text"])
                    gate.wait(1.0)
                    return "听起来不错，周四发"

            cfg = Config(api_key="unit-test-key")
            disk1 = PersistentTranslationCache(db)
            tr1 = Translator(client=SlowClient(), persistent_cache=disk1)

            results = []

            def worker():
                results.append(tr1.translate("Sounds good, shipping Thursday", cfg, "en-zh"))

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            time.sleep(0.05)
            gate.set()
            t1.join(2)
            t2.join(2)
            self.assertEqual(results, ["听起来不错，周四发", "听起来不错，周四发"])
            self.assertEqual(len(calls), 1)
            disk1.close()

            # Simulate app restart: new memory cache, new Translator, same SQLite file.
            disk2 = PersistentTranslationCache(db)
            tr2 = Translator(client=SlowClient(), persistent_cache=disk2)
            self.assertEqual(tr2.translate("Sounds  good,  shipping Thursday", cfg, "en-zh"), "听起来不错，周四发")
            self.assertEqual(len(calls), 1)
            self.assertEqual(normalize_cache_text("  a\u200e   b "), "a b")
            disk2.close()


class LayoutAndMonitorTests(unittest.TestCase):
    def test_sidebar_dock_right_shrink_and_inside_right_protection(self):
        work = Rect(0, 0, 1920, 1040)
        # Plenty of room on right
        p1 = place_sidebar(Rect(100, 80, 1100, 900), work, width=320)
        self.assertEqual(p1.side, "right")
        self.assertEqual(p1.rect.left, 1102)
        self.assertEqual(p1.rect.width, 320)
        self.assertEqual(p1.rect.height, 820)

        # Slightly tight on right (260px left) -> shrink to fit outside right
        p2 = place_sidebar(Rect(600, 80, 1658, 900), work, width=320)
        self.assertEqual(p2.side, "right")
        self.assertEqual(p2.rect.width, 260)
        self.assertLessEqual(p2.rect.right, work.right)

        # Near right screen edge -> fold inside_right, never overflow off-screen
        p3 = place_sidebar(Rect(900, 80, 1910, 900), work, width=320)
        self.assertEqual(p3.side, "inside_right")
        self.assertLessEqual(p3.rect.right, work.right - 4)
        self.assertGreaterEqual(p3.rect.left, work.left)

    def test_hover_and_capsule_never_overflow_high_dpi_work_area(self):
        work = Rect(1920, 0, 3840, 1080)  # Secondary high-DPI monitor
        bubble = Rect(2400, 300, 2700, 360)
        h1 = place_hover(bubble, 280, 120, work)
        self.assertGreaterEqual(h1.left, bubble.right + 10)
        self.assertLessEqual(h1.right, work.right)

        # Bubble near right edge -> place above without covering bubble
        right_bubble = Rect(3550, 300, 3820, 360)
        h2 = place_hover(right_bubble, 280, 120, work)
        self.assertLessEqual(h2.bottom, right_bubble.top)
        self.assertLessEqual(h2.right, work.right - 8)

        # Capsule sits above composer
        composer = Rect(2300, 960, 3100, 1010)
        cap = place_capsule(composer, 260, 28, work)
        self.assertLessEqual(cap.bottom, composer.top)
        self.assertGreaterEqual(cap.left, work.left + 8)

    def test_monitor_policy_allows_own_chrome_and_hides_on_minimize_or_background(self):
        self.assertTrue(decide_monitor(foreground_hwnd=10, whatsapp_hwnd=10, own_hwnds={20}, minimized=False, has_window=True).should_show_chrome)
        self.assertTrue(decide_monitor(foreground_hwnd=20, whatsapp_hwnd=10, own_hwnds={20}, minimized=False, has_window=True).should_show_chrome)
        self.assertFalse(decide_monitor(foreground_hwnd=99, whatsapp_hwnd=10, own_hwnds={20}, minimized=False, has_window=True).should_show_chrome)
        self.assertFalse(decide_monitor(foreground_hwnd=10, whatsapp_hwnd=10, own_hwnds={20}, minimized=True, has_window=True).should_show_chrome)


class DualEngineUIATests(unittest.TestCase):
    def test_window_matcher_targets_official_desktop_and_ignores_browsers_and_self(self):
        self.assertTrue(is_whatsapp_window("WhatsApp", r"C:\Program Files\WindowsApps\WhatsApp.exe"))
        self.assertTrue(is_whatsapp_window("WhatsApp", "ApplicationFrameHost.exe", class_name="ApplicationFrameWindow"))
        self.assertFalse(is_whatsapp_window("WhatsApp - Google Chrome", "chrome.exe"))
        self.assertFalse(is_whatsapp_window("WhatsApp - Microsoft Edge", "msedge.exe"))
        self.assertFalse(is_whatsapp_window("礼貌兔兔 - WhatsApp 伴读", "python.exe"))
        self.assertTrue(is_whatsapp_window("Mock Host Chat", "python.exe", host_title_override="Mock Host"))

    def test_engine_one_known_ids_and_engine_two_heuristic_fallback(self):
        win = WindowInfo(101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass", Rect(100, 100, 1100, 800), False)
        known_nodes = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "WinUIDesktopWin32WindowClass", "", win.rect, index=0, parent_index=None),
            UIANode(1, UIA_LIST, "", "MessagesList", "ListView", "", Rect(420, 160, 1080, 700), index=1, parent_index=0),
            UIANode(2, UIA_LIST_ITEM, "Hey! Can we ship the griddle sample? 10:12 AM", "BubbleListItem", "", "", Rect(440, 200, 740, 250), index=2, parent_index=1),
            UIANode(2, UIA_LIST_ITEM, "For sure, shipping Thursday!", "BubbleListItem", "", "", Rect(800, 270, 1060, 320), index=3, parent_index=1),
            UIANode(1, UIA_EDIT, "Type a message", "InputBarTextBox", "RichEditBox", "", Rect(420, 720, 1040, 770), has_focus=True, index=4, parent_index=0),
        ]
        snap1 = extract_snapshot_from_nodes(window=win, nodes=known_nodes, walk_ms=3.5)
        self.assertEqual(snap1.engine_used, "known")
        self.assertEqual(len(snap1.bubbles), 2)
        self.assertIsNotNone(snap1.composer_rect)
        self.assertTrue(snap1.composer_focused)

        cards_in, _, _ = build_cards_from_snapshot(snap1, read_scope="incoming_only", paused=False, previous_cards=[])
        self.assertEqual(len(cards_in), 1)
        self.assertEqual(cards_in[0].source, "Hey! Can we ship the griddle sample?")
        cards_both, _, _ = build_cards_from_snapshot(snap1, read_scope="both", paused=False, previous_cards=[])
        self.assertEqual(len(cards_both), 2)

        # Engine 2: strip all known AutomationIds -> heuristic list & bubble extraction must take over.
        heur_nodes = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "CustomHost", "", win.rect, index=0, parent_index=None),
            UIANode(1, UIA_PANE, "", "", "ChatArea", "", Rect(420, 160, 1080, 700), index=1, parent_index=0),
            UIANode(2, UIA_TEXT, "Do you offer bulk discounts for 50 units?", "", "Static", "", Rect(440, 210, 730, 250), index=2, parent_index=1),
            UIANode(2, UIA_TEXT, "Yes, let me send you the quote.", "", "Static", "", Rect(780, 280, 1060, 320), index=3, parent_index=1),
            UIANode(1, UIA_EDIT, "Type a message", "", "Edit", "", Rect(420, 720, 1040, 770), index=4, parent_index=0),
        ]
        snap2 = extract_snapshot_from_nodes(window=win, nodes=heur_nodes, walk_ms=4.1)
        self.assertEqual(snap2.engine_used, "heuristic")
        self.assertEqual(len(snap2.bubbles), 2)
        self.assertIsNotNone(snap2.composer_rect)

    def test_diagnostics_export_is_redacted_and_has_no_secrets(self):
        class FakeBackend:
            def find_whatsapp_window(self, host_title_override=None):
                return WindowInfo(222, "WhatsApp", "WhatsApp.exe", "WinUI", Rect(0, 0, 1000, 700), False)

            def walk_window_nodes(self, hwnd, max_nodes=1200):
                return [
                    UIANode(0, UIA_WINDOW, "WhatsApp", "", "WinUI", "", Rect(0, 0, 1000, 700), index=0, parent_index=None),
                    UIANode(1, UIA_LIST_ITEM, "Secret customer address 123 Main St", "BubbleListItem", "", "", Rect(400, 200, 700, 240), index=1, parent_index=0),
                ], 2.0

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "diag.txt"
            reader = WhatsAppUIAReader(backend=FakeBackend())
            written = reader.export_diagnostics(out)
            content = written.read_text(encoding="utf-8")
            self.assertIn("engine_used=known", content)
            self.assertIn("bubbles_found=1", content)
            self.assertNotIn("Secret customer address", content)
            self.assertIn("skeleton=", content)


class ConfigAndStatusTests(unittest.TestCase):
    def setUp(self):
        snap = snapshot_memory_store()
        self.addCleanup(restore_memory_store, snap)
        env_patch = patch.dict(os.environ, {"POLITE_RABBIT_USE_MEMORY_CRED": "1"})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_v11_config_defaults_and_legacy_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            # Legacy v1.0 config without companion keys
            path.write_text(json.dumps({"api_key": "k", "model": "gemini-3.5-flash-lite", "hotkey": "Alt+Enter", "scope": "whatsapp"}), encoding="utf-8")
            loaded = load_config(path)
            self.assertEqual(loaded.display_mode, "sidebar")
            self.assertEqual(loaded.read_scope, "incoming_only")
            self.assertFalse(loaded.paused)
            self.assertEqual(loaded.sidebar_width, 320)
            self.assertFalse(loaded.launch_at_login)

            updated = replace(loaded, display_mode="hover", read_scope="both", paused=True, sidebar_width=360, launch_at_login=True)
            save_config(updated, path)
            self.assertEqual(load_config(path), updated)

    def test_autostart_command_and_self_check(self):
        frozen_cmd = build_startup_command(frozen=True, executable=r"C:\Apps\PoliteRabbit-Win.exe")
        self.assertEqual(frozen_cmd, r'"C:\Apps\PoliteRabbit-Win.exe"')
        script_cmd = build_startup_command(frozen=False, executable=r"C:\Python\python.exe", entry_script=r"C:\src\main.py")
        self.assertIn("main.py", script_cmd)

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"POLITE_RABBIT_CONFIG_DIR": tmp}):
                self.assertEqual(run_self_check(), 0)

    def test_hotkey_emits_capsule_working_and_success_without_enter(self):
        import contextlib

        events = []

        class _Keys:
            class Key:
                ctrl = "ctrl"
                right = "right"
                tab = "tab"

        class _Native:
            def __init__(self):
                self.seq = 1

            def foreground(self):
                return 1, "WhatsApp"

            def down(self, _vk):
                return False

            def sequence(self):
                return self.seq

            def snapshot(self):
                return self.seq, [(13, b"x")]

            def restore(self, _snap, _exp):
                return True

        class _Clip:
            def __init__(self, native):
                self.native = native
                self.text = "周四寄出样品"

            def paste(self):
                return self.text

            def copy(self, val):
                self.text = val
                self.native.seq += 1

        class _Ctrl:
            def __init__(self, native):
                self.native = native
                self.pressed_keys = []

            def pressed(self, _k):
                return contextlib.nullcontext()

            def press(self, key):
                self.pressed_keys.append(key)
                if key == "c":
                    self.native.seq += 1

            def release(self, _k):
                pass

            def tap(self, key):
                self.pressed_keys.append(key)

        class _Tr:
            def translate(self, _text, _cfg, _dir):
                return "Shipping the sample on Thursday!"

        native = _Native()
        ctrl = _Ctrl(native)
        cfg = Config(api_key="unit-test-key")
        svc = HotkeyService(
            lambda: cfg,
            _Tr(),
            lambda *_a: None,
            lambda msg: events.append(("error", msg)),
            on_status=lambda st, msg: events.append((st, msg)),
            native=native,
            clipboard=_Clip(native),
            controller=ctrl,
            keyboard=_Keys,
        )
        with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
            svc._busy.acquire()
            svc._run("rewrite", 1, 0, cfg)
        self.assertEqual([e[0] for e in events], ["working", "success"])
        self.assertNotIn("enter", [str(k).lower() for k in ctrl.pressed_keys])


class _StubChromeWindow:
    def __init__(self, *_args, **_kwargs):
        self.visible = False
        self.hwnd = 0
        self.last_rect = None
        self.dock_side = "right"
        self.last_text = ""

    def show_at(self, rect, side):
        self.visible = True
        self.last_rect = rect
        self.dock_side = side

    def show(self, text, *args):
        self.visible = True
        self.last_text = text
        rect = args[0] if args and isinstance(args[0], Rect) else (args[1] if len(args) > 1 and isinstance(args[1], Rect) else None)
        self.last_rect = rect
        return rect

    def hide(self):
        self.visible = False

    def destroy(self):
        self.visible = False

    def update_view(self, **_kwargs):
        pass

    def contains_point(self, px, py):
        return self.visible and self.last_rect is not None and self.last_rect.contains(px, py)


class _StubRoot:
    def after(self, _delay, _fn):
        return "job-1"

    def after_cancel(self, _job):
        pass


class HighRiskCounterExampleTests(unittest.TestCase):
    """Explicit counter-example tests for all 7 high-risk items + medium/low regressions."""

    def setUp(self):
        snap = snapshot_memory_store()
        self.addCleanup(restore_memory_store, snap)
        env_patch = patch.dict(os.environ, {"POLITE_RABBIT_USE_MEMORY_CRED": "1"})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _make_controller(self, reader, translator, cfg_box, cursor_box):
        from polite_rabbit.companion import CompanionController

        with patch("polite_rabbit.companion.SidebarWindow", _StubChromeWindow), \
                patch("polite_rabbit.companion.HoverCardWindow", _StubChromeWindow), \
                patch("polite_rabbit.companion.StatusCapsuleWindow", _StubChromeWindow):
            return CompanionController(
                _StubRoot(),
                get_config=lambda: cfg_box["cfg"],
                update_config=lambda c: cfg_box.__setitem__("cfg", c),
                translator=translator,
                open_settings=lambda: None,
                on_copy=lambda _t: None,
                on_speak=lambda _t: None,
                reader=reader,
                work_area_provider=lambda _r: Rect(0, 0, 1024, 768),
                cursor_provider=lambda: cursor_box["pos"],
            )

    def test_counterexample_h1_background_minimize_close_zero_exposure(self):
        snap_active = UIASnapshot(
            hwnd=101,
            window_title="WhatsApp",
            process_name="WhatsApp.exe",
            window_rect=Rect(20, 40, 640, 580),
            minimized=False,
            chat_title="Alex",
            container_rect=Rect(220, 100, 620, 500),
            bubbles=[UIABubble("Can you ship 2 samples?", Rect(240, 140, 460, 190))],
            composer_rect=Rect(220, 515, 620, 560),
            composer_focused=True,
            engine_used="known",
        )
        state = {"snap": snap_active, "fg": 101}

        class FakeReader:
            def snapshot(self):
                return state["snap"]

            def foreground_hwnd(self):
                return state["fg"]

            def close(self):
                pass

        class FakeTr:
            def translate(self, text, _cfg, _dir, should_cancel=None):
                return "能发两个样品吗？"

        cfg_box = {"cfg": Config(api_key="unit-test-key", display_mode="hover")}
        cursor_box = {"pos": (300, 160)}
        ctrl = self._make_controller(FakeReader(), FakeTr(), cfg_box, cursor_box)

        ctrl.tick_once()
        self.assertTrue(ctrl.capsule.visible)
        self.assertEqual(len(ctrl.hits), 1)

        # Case A: Switch to background app -> zero chrome, zero hover, zero delayed capsule/callback exposure
        state["fg"] = 999
        ctrl.tick_once()
        self.assertFalse(ctrl.sidebar.visible)
        self.assertFalse(ctrl.hover.visible)
        self.assertFalse(ctrl.capsule.visible)
        self.assertEqual(ctrl.hits, [])
        ctrl.mouse_tick()
        ctrl.set_capsule_status("success", "已替换")
        ctrl.drain_ui_queue()
        ctrl._reset_capsule_idle()
        ctrl._on_card_translated(ctrl._generation, ctrl._signature, "incoming|can you ship 2 samples?#1", "旧译文")
        self.assertFalse(ctrl.sidebar.visible)
        self.assertFalse(ctrl.hover.visible)
        self.assertFalse(ctrl.capsule.visible)

        # Case B: Minimized -> zero exposure
        state["fg"] = 101
        ctrl.tick_once()
        self.assertTrue(ctrl.capsule.visible)
        state["snap"] = replace(snap_active, minimized=True)
        ctrl.tick_once()
        ctrl.set_capsule_status("working", "翻译中")
        ctrl.drain_ui_queue()
        ctrl.mouse_tick()
        self.assertFalse(ctrl.sidebar.visible)
        self.assertFalse(ctrl.hover.visible)
        self.assertFalse(ctrl.capsule.visible)

        # Case C: Window closed -> zero exposure
        state["snap"] = None
        ctrl.tick_once()
        ctrl.set_capsule_status("failure", "失败")
        ctrl.drain_ui_queue()
        ctrl.mouse_tick()
        self.assertFalse(ctrl.sidebar.visible)
        self.assertFalse(ctrl.hover.visible)
        self.assertFalse(ctrl.capsule.visible)

    def test_counterexample_h2_left_sidebar_other_chat_zero_misselection(self):
        win = WindowInfo(101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass", Rect(0, 0, 1000, 720), False)
        # Split-view tree with left sidebar TextBlock previews + stray left preview + active chat pane
        nodes_known = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "WinUIDesktopWin32WindowClass", "", win.rect, index=0, parent_index=None),
            UIANode(1, UIA_LIST, "Chats", "ChatList", "ListView", "", Rect(0, 60, 300, 700), index=1, parent_index=0),
            UIANode(2, UIA_TEXT, "Other Chat: Please refund order #882 immediately", "TextBlock", "TextBlock", "", Rect(20, 110, 280, 150), index=2, parent_index=1),
            UIANode(2, UIA_LIST_ITEM, "Bob Preview: Send contract by 5pm", "BubbleListItem", "ListViewItem", "", Rect(20, 170, 280, 220), index=3, parent_index=1),
            UIANode(1, UIA_LIST, "Messages", "MessagesList", "ListView", "", Rect(320, 70, 980, 620), index=4, parent_index=0),
            UIANode(2, UIA_LIST_ITEM, "Active Chat: Can you ship 2 griddle samples?", "BubbleListItem", "ListViewItem", "", Rect(360, 140, 700, 190), index=5, parent_index=4),
            UIANode(3, UIA_TEXT, "Active Chat: Can you ship 2 griddle samples?", "BubbleListItem", "TextBlock", "", Rect(365, 145, 695, 185), index=6, parent_index=5),
            UIANode(1, UIA_EDIT, "Type a message", "InputBarTextBox", "RichEditBox", "", Rect(320, 640, 960, 700), index=7, parent_index=0),
        ]
        snap1 = extract_snapshot_from_nodes(window=win, nodes=nodes_known)
        self.assertEqual(snap1.engine_used, "known")
        self.assertEqual([b.text for b in snap1.bubbles], ["Active Chat: Can you ship 2 griddle samples?"])

        # Same layout with all known IDs stripped (heuristic engine) -> still 0 left-sidebar leaks
        nodes_heur = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "CustomHost", "", win.rect, index=0, parent_index=None),
            UIANode(1, UIA_PANE, "", "", "LeftPane", "", Rect(0, 60, 300, 700), index=1, parent_index=0),
            UIANode(2, UIA_TEXT, "Other Chat: Please refund order #882 immediately", "", "Static", "", Rect(20, 110, 280, 150), index=2, parent_index=1),
            UIANode(2, UIA_TEXT, "Bob Preview: Send contract by 5pm", "", "Static", "", Rect(20, 170, 280, 220), index=3, parent_index=1),
            UIANode(1, UIA_PANE, "", "", "ChatArea", "", Rect(320, 70, 980, 620), index=4, parent_index=0),
            UIANode(2, UIA_TEXT, "Active Chat: Do you have 50 units in stock?", "", "Static", "", Rect(360, 150, 700, 190), index=5, parent_index=4),
            UIANode(2, UIA_TEXT, "Yes, ready to ship from CA warehouse.", "", "Static", "", Rect(660, 220, 950, 260), index=6, parent_index=4),
            UIANode(1, UIA_EDIT, "Type a message", "", "Edit", "", Rect(320, 640, 960, 700), index=7, parent_index=0),
        ]
        snap2 = extract_snapshot_from_nodes(window=win, nodes=nodes_heur)
        self.assertEqual(snap2.engine_used, "heuristic")
        self.assertEqual(len(snap2.bubbles), 2)
        for b in snap2.bubbles:
            self.assertNotIn("Other Chat", b.text)
            self.assertNotIn("Bob Preview", b.text)

    def test_counterexample_h3_browser_tab_and_search_box_zero_paste(self):
        import contextlib
        from polite_rabbit.win_hook import ClipboardBackup, scope_allows

        # 1. Browser tab with "WhatsApp" in title & unknown process must be rejected
        self.assertFalse(scope_allows("whatsapp", "WhatsApp - Google Chrome", process_name="chrome.exe"))
        self.assertFalse(scope_allows("whatsapp", "WhatsApp - Microsoft Edge", process_name="msedge.exe"))
        self.assertFalse(scope_allows("whatsapp", "WhatsApp", process_name="<unknown>"))
        self.assertFalse(is_whatsapp_window("WhatsApp", ""))
        self.assertTrue(scope_allows("whatsapp", "WhatsApp", process_name=r"C:\Program Files\WindowsApps\WhatsApp.exe"))

        # 2. Search box focus inside official WhatsApp must be detected & rejected by composer check
        win = WindowInfo(101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass", Rect(0, 0, 1000, 720), False)
        search_focused_nodes = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "WinUIDesktopWin32WindowClass", "", win.rect, index=0, parent_index=None),
            UIANode(1, UIA_EDIT, "Search or start a new chat", "SearchBox", "TextBox", "", Rect(20, 70, 260, 110), has_focus=True, index=1, parent_index=0),
            UIANode(1, UIA_EDIT, "Type a message", "InputBarTextBox", "RichEditBox", "", Rect(320, 640, 960, 700), has_focus=False, index=2, parent_index=0),
        ]
        snap = extract_snapshot_from_nodes(window=win, nodes=search_focused_nodes)
        self.assertFalse(snap.composer_focused)

        class _Keys:
            class Key:
                ctrl = "ctrl"
                right = "right"
                tab = "tab"

        class _Ctrl:
            def __init__(self):
                self.keys = []

            def pressed(self, _k):
                return contextlib.nullcontext()

            def press(self, k):
                self.keys.append(k)

            def release(self, _k):
                pass

            def tap(self, k):
                self.keys.append(k)

        class _Native:
            def __init__(self, title, proc):
                self.title = title
                self.proc = proc
                self.seq = 1

            def foreground_details(self):
                return 101, self.title, self.proc, "WinUIDesktopWin32WindowClass"

            def foreground(self):
                return 101, self.title

            def down(self, _vk):
                return False

            def sequence(self):
                return self.seq

            def snapshot(self):
                return ClipboardBackup(self.seq, [(13, b"x")], True, True)

            def restore(self, _snap, _exp):
                return True

        class _Clip:
            def paste(self):
                return "明天发货"

            def copy(self, _v):
                pass

        class _Tr:
            def translate(self, *_a, **_k):
                return "Shipping tomorrow!"

        cfg = Config(api_key="unit-test-key", scope="whatsapp")
        # Browser tab -> 0 pastes
        ctrl_browser = _Ctrl()
        errors_browser = []
        svc_browser = HotkeyService(
            lambda: cfg, _Tr(), lambda *_a: None, errors_browser.append,
            native=_Native("WhatsApp - Google Chrome", "chrome.exe"),
            clipboard=_Clip(), controller=ctrl_browser, keyboard=_Keys,
        )
        with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
            svc_browser._busy.acquire()
            svc_browser._run("rewrite", 101, 0, cfg)
        self.assertNotIn("v", ctrl_browser.keys)
        self.assertTrue(errors_browser)

        # Official WhatsApp with focus in SearchBox -> 0 pastes
        ctrl_search = _Ctrl()
        errors_search = []
        svc_search = HotkeyService(
            lambda: cfg, _Tr(), lambda *_a: None, errors_search.append,
            composer_checker=lambda _hwnd: snap.composer_focused,
            native=_Native("WhatsApp", "WhatsApp.exe"),
            clipboard=_Clip(), controller=ctrl_search, keyboard=_Keys,
        )
        with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
            svc_search._busy.acquire()
            svc_search._run("rewrite", 101, 0, cfg)
        self.assertNotIn("v", ctrl_search.keys)
        self.assertTrue(errors_search)

    def test_counterexample_h4_clipboard_mutated_before_paste_zero_wrong_paste(self):
        import contextlib
        from polite_rabbit.win_hook import ClipboardBackup

        class _Keys:
            class Key:
                ctrl = "ctrl"
                right = "right"
                tab = "tab"

        class _Native:
            def __init__(self):
                self.seq = 10
                self.restores = []

            def foreground_details(self):
                return 101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass"

            def foreground(self):
                return 101, "WhatsApp"

            def down(self, _vk):
                return False

            def sequence(self):
                return self.seq

            def snapshot(self):
                return ClipboardBackup(self.seq, [(13, b"old")], True, True)

            def restore(self, snap, exp):
                self.restores.append((snap, exp))
                return True

        class _RacingClip:
            def __init__(self, native):
                self.native = native
                self.text = "周四寄出样品"
                self.copy_count = 0

            def paste(self):
                return self.text

            def copy(self, val):
                self.copy_count += 1
                self.text = val
                self.native.seq += 1
                # Another app immediately overwrites clipboard right before Ctrl+V!
                self.text = "SECRET_FROM_OTHER_APP"
                self.native.seq += 1

        class _Ctrl:
            def __init__(self, native):
                self.native = native
                self.keys = []

            def pressed(self, _k):
                return contextlib.nullcontext()

            def press(self, key):
                self.keys.append(key)
                if key == "c":
                    self.native.seq += 1

            def release(self, _k):
                pass

        class _Tr:
            def translate(self, *_a, **_k):
                return "Shipping sample Thursday!"

        native = _Native()
        clip = _RacingClip(native)
        ctrl = _Ctrl(native)
        errors = []
        cfg = Config(api_key="unit-test-key", scope="whatsapp")
        svc = HotkeyService(
            lambda: cfg, _Tr(), lambda *_a: None, errors.append,
            composer_checker=lambda _h: True,
            native=native, clipboard=clip, controller=ctrl, keyboard=_Keys,
        )
        with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
            svc._busy.acquire()
            svc._run("rewrite", 101, 0, cfg)
        self.assertNotIn("v", ctrl.keys)
        self.assertEqual(clip.text, "SECRET_FROM_OTHER_APP")
        self.assertTrue(any("剪贴板" in e for e in errors))

    def test_counterexample_h5_oversized_and_mixed_bitmap_zero_screenshot_loss(self):
        import contextlib
        from polite_rabbit.win_hook import MAX_CLIPBOARD_BYTES, build_clipboard_backup

        huge = b"A" * (MAX_CLIPBOARD_BYTES + 10)
        # 1. Oversized DIB -> incomplete
        b_huge = build_clipboard_backup([(8, huge)], sequence=1)
        self.assertFalse(b_huge.complete)
        # 2. Mixed text + oversized DIB -> incomplete
        b_mixed_huge = build_clipboard_backup([(13, b"hi\x00\x00"), (8, huge)], sequence=2)
        self.assertFalse(b_mixed_huge.complete)
        # 3. Unconvertible CF_BITMAP(2) without DIB -> incomplete
        b_bmp = build_clipboard_backup([(2, None)], sequence=3)
        self.assertFalse(b_bmp.complete)
        # 4. Mixed text + unconvertible CF_BITMAP(2) -> incomplete
        b_mixed_bmp = build_clipboard_backup([(2, None), (13, b"hi\x00\x00")], sequence=4)
        self.assertFalse(b_mixed_bmp.complete)

        class _Keys:
            class Key:
                ctrl = "ctrl"
                right = "right"
                tab = "tab"

        for bad_backup in (b_huge, b_mixed_huge, b_bmp, b_mixed_bmp):
            ctrl_keys = []
            clip_mutated = []
            restore_called = []

            class _Native:
                def foreground_details(self):
                    return 101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass"

                def down(self, _vk):
                    return False

                def sequence(self):
                    return bad_backup.sequence

                def snapshot(self):
                    return bad_backup

                def restore(self, snap, exp):
                    restore_called.append((snap, exp))
                    return False

            class _Clip:
                def paste(self):
                    return "你好"

                def copy(self, v):
                    clip_mutated.append(v)

            class _Ctrl:
                def pressed(self, _k):
                    return contextlib.nullcontext()

                def press(self, k):
                    ctrl_keys.append(k)

                def release(self, _k):
                    pass

            errors = []
            cfg = Config(api_key="unit-test-key", scope="whatsapp")
            svc = HotkeyService(
                lambda: cfg,
                type("_T", (), {"translate": lambda *_a: "Hi"})(),
                lambda *_a: None,
                errors.append,
                composer_checker=lambda _h: True,
                native=_Native(),
                clipboard=_Clip(),
                controller=_Ctrl(),
                keyboard=_Keys,
            )
            with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
                svc._busy.acquire()
                svc._run("rewrite", 101, 0, cfg)
            self.assertEqual(ctrl_keys, [])
            self.assertEqual(clip_mutated, [])
            self.assertEqual(restore_called, [])
            self.assertTrue(errors)

    def test_counterexample_h6_pause_cancels_queued_translations_zero_post_pause_calls(self):
        first_started = threading.Event()
        release_first = threading.Event()
        calls: list[str] = []

        class BlockingClient:
            def send(self, **kwargs):
                calls.append(kwargs["text"])
                if len(calls) == 1:
                    first_started.set()
                    release_first.wait(2.0)
                return f"译:{kwargs['text']}"

        translator = Translator(client=BlockingClient(), max_concurrency=1)
        snap = UIASnapshot(
            hwnd=101,
            window_title="WhatsApp",
            process_name="WhatsApp.exe",
            window_rect=Rect(20, 40, 640, 580),
            minimized=False,
            chat_title="Alex",
            container_rect=Rect(220, 100, 620, 500),
            bubbles=[
                UIABubble("First queued message here", Rect(240, 120, 460, 160)),
                UIABubble("Second queued message here", Rect(240, 180, 460, 220)),
                UIABubble("Third queued message here", Rect(240, 240, 460, 280)),
                UIABubble("Fourth queued message here", Rect(240, 300, 460, 340)),
            ],
            composer_rect=Rect(220, 515, 620, 560),
            engine_used="known",
        )

        class FakeReader:
            def snapshot(self):
                return snap

            def foreground_hwnd(self):
                return 101

            def close(self):
                pass

        cfg_box = {"cfg": Config(api_key="unit-test-key", paused=False)}
        ctrl = self._make_controller(FakeReader(), translator, cfg_box, {"pos": (0, 0)})
        ctrl.tick_once()
        self.assertTrue(first_started.wait(2.0))
        # Pause while 3 messages are still queued behind the concurrency gate
        ctrl.toggle_pause()
        release_first.set()
        time.sleep(0.15)
        ctrl.drain_ui_queue()
        self.assertEqual(len(calls), 1, f"Expected 0 post-pause API calls, got calls={calls}")

    def test_counterexample_h7_no_plaintext_key_and_safe_legacy_migration(self):
        from polite_rabbit.config import has_legacy_plaintext_key, migrate_legacy_plaintext_key

        # Record default target before test without ever writing to DEFAULT_CREDENTIAL_TARGET.
        default_before = load_secret(DEFAULT_CREDENTIAL_TARGET)
        before_targets = set(list_memory_targets())

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            # 1. Saving config leaves zero plaintext api_key in config.json
            save_config(Config(api_key="unit-secret-cred-123"), path)
            raw_text = path.read_text(encoding="utf-8")
            self.assertNotIn("unit-secret-cred-123", raw_text)
            stored = json.loads(raw_text)
            self.assertNotIn("api_key", stored)
            self.assertTrue(stored.get("api_key_ref"))
            self.assertEqual(load_config(path).api_key, "unit-secret-cred-123")
            # Clear cleanly so temp target leaves 0 residue
            save_config(Config(api_key=""), path)

            # 2. Legacy plaintext file migrates after readback verification
            legacy_path = Path(tmp) / "legacy.json"
            legacy_path.write_text(json.dumps({"api_key": "legacy-plain-key-999"}), encoding="utf-8")
            self.assertTrue(has_legacy_plaintext_key(legacy_path))
            self.assertTrue(migrate_legacy_plaintext_key(legacy_path))
            self.assertFalse(has_legacy_plaintext_key(legacy_path))
            self.assertNotIn("legacy-plain-key-999", legacy_path.read_text(encoding="utf-8"))
            self.assertEqual(load_config(legacy_path).api_key, "legacy-plain-key-999")
            save_config(Config(api_key=""), legacy_path)

            # 3. If credential manager fails during migration, legacy file stays untouched
            fail_path = Path(tmp) / "fail_legacy.json"
            fail_path.write_text(json.dumps({"api_key": "keep-me-safe"}), encoding="utf-8")
            with patch("polite_rabbit.config.save_secret", side_effect=OSError("cred store locked")):
                with self.assertRaises(OSError):
                    migrate_legacy_plaintext_key(fail_path)
            self.assertIn("keep-me-safe", fail_path.read_text(encoding="utf-8"))

        # Verify default credential is untouched and 0 test credential entries remain.
        self.assertEqual(load_secret(DEFAULT_CREDENTIAL_TARGET), default_before)
        self.assertEqual(set(list_memory_targets()), before_targets)

    def test_medium_and_low_regressions(self):
        from polite_rabbit import __version__
        from polite_rabbit.autostart import is_autostart_enabled
        from polite_rabbit.gemini_client import GeminiError

        # Low #1: version aligned to 1.1.0
        self.assertEqual(__version__, "1.1.0")

        # Medium #2: legitimate body endings preserved
        p_time = parse_bubble("Let's meet at 10:30")
        self.assertEqual(p_time.body, "Let's meet at 10:30")
        p_from = parse_bubble("Shipped today, from Boston")
        self.assertEqual(p_from.body, "Shipped today, from Boston")

        # Medium #1: 1024x768 tall bubble near right edge -> zero overlap via left/compact placement
        work_small = Rect(0, 0, 1024, 768)
        tall_bubble = Rect(520, 80, 960, 700)
        h_rect = place_hover(tall_bubble, 280, 220, work_small)
        self.assertEqual(h_rect.intersection_area(tall_bubble), 0)
        self.assertGreaterEqual(h_rect.left, work_small.left)
        self.assertLessEqual(h_rect.right, work_small.right)
        self.assertGreaterEqual(h_rect.top, work_small.top)
        self.assertLessEqual(h_rect.bottom, work_small.bottom)

        # Medium #1: direct hover from bubble A to bubble B hides A and shows B
        snap_ab = UIASnapshot(
            hwnd=101,
            window_title="WhatsApp",
            process_name="WhatsApp.exe",
            window_rect=Rect(20, 40, 640, 580),
            minimized=False,
            chat_title="Alex",
            container_rect=Rect(220, 100, 620, 500),
            bubbles=[
                UIABubble("Message Alpha here", Rect(240, 120, 440, 170)),
                UIABubble("Message Beta here", Rect(240, 171, 440, 220)),
            ],
            composer_rect=Rect(220, 515, 620, 560),
            engine_used="known",
        )
        reader_ab = type("_R", (), {"snapshot": lambda self: snap_ab, "foreground_hwnd": lambda self: 101, "close": lambda self: None})()
        tr_ab = Translator(client=type("_C", (), {"send": lambda self, **k: f"译:{k['text']}"})())
        cfg_box = {"cfg": Config(api_key="unit-test-key", display_mode="hover")}
        cursor_box = {"pos": (300, 140)}
        ctrl = self._make_controller(reader_ab, tr_ab, cfg_box, cursor_box)
        ctrl.tick_once()
        time.sleep(0.08)
        ctrl.drain_ui_queue()
        # Dwell on A
        ctrl.mouse_tick()
        ctrl._hover_since -= 0.2
        ctrl.mouse_tick()
        self.assertTrue(ctrl.hover.visible)
        self.assertIn("Alpha", ctrl.hover.last_text)
        # Move directly onto B without gap -> A hides immediately, then B appears after 150ms
        cursor_box["pos"] = (300, 195)
        ctrl.mouse_tick()
        self.assertFalse(ctrl.hover.visible)
        ctrl._hover_since -= 0.2
        ctrl.mouse_tick()
        self.assertTrue(ctrl.hover.visible)
        self.assertIn("Beta", ctrl.hover.last_text)

        # Medium #6: changing model or prompt invalidates cached cards
        c_old, _, sig_old = build_cards_from_snapshot(
            snap_ab, read_scope="incoming_only", paused=False, previous_cards=[],
            model="gemini-3.5-flash-lite", prompt_en_to_zh="p1",
        )
        c_old[0].translation = "旧模型译文"
        c_new, _, sig_new = build_cards_from_snapshot(
            snap_ab, read_scope="incoming_only", paused=False, previous_cards=c_old,
            model="gemini-2.5-flash", prompt_en_to_zh="p1",
        )
        self.assertIsNone(c_new[0].translation)
        self.assertNotEqual(sig_old, sig_new)

        # Medium #6: 60s rate-limit expiry retries failed cards automatically
        ctrl._on_card_failed(ctrl._generation, ctrl._signature, ctrl.cards[0].id, GeminiError("rate_limited", "限流"))
        self.assertGreater(ctrl._rate_limited_until, time.monotonic())
        ctrl.cards[0].translation = None
        ctrl._rate_limited_until = time.monotonic() - 1.0
        ctrl.tick_once()
        time.sleep(0.08)
        ctrl.drain_ui_queue()
        self.assertIsNone(ctrl._rate_limited_until)
        self.assertIsNotNone(ctrl.cards[0].translation)

        # Medium #3: diagnostics redact unknown AutomationId, unknown class_name, and raw emojis
        class LeakyBackend:
            def find_whatsapp_window(self, host_title_override=None):
                return WindowInfo(333, "WhatsApp", "WhatsApp.exe", "PrivateCustomWinClass", Rect(0, 0, 1000, 700), False)

            def walk_window_nodes(self, hwnd, max_nodes=1200):
                return [
                    UIANode(0, UIA_WINDOW, "WhatsApp", "SecretUserId_9988", "PrivateCustomWinClass", "", Rect(0, 0, 1000, 700), index=0, parent_index=None),
                    UIANode(1, UIA_LIST_ITEM, "Hi 🔥🚀 secret", "BubbleListItem", "LeakySubClass", "", Rect(400, 200, 700, 240), index=1, parent_index=0),
                ], 1.5

        with tempfile.TemporaryDirectory() as tmp:
            diag = WhatsAppUIAReader(backend=LeakyBackend()).export_diagnostics(Path(tmp) / "d.txt")
            content = diag.read_text(encoding="utf-8")
            self.assertIn("version=1.1.0", content)
            self.assertNotIn("SecretUserId_9988", content)
            self.assertNotIn("PrivateCustomWinClass", content)
            self.assertNotIn("LeakySubClass", content)
            self.assertNotIn("🔥", content)
            self.assertIn("custom_id", content)
            self.assertIn("custom_cls", content)

        # Medium #7: SQLite cache minimizes source_text (does not store raw message plaintext)
        with tempfile.TemporaryDirectory() as tmp:
            import sqlite3
            db = Path(tmp) / "cache.db"
            cache = PersistentTranslationCache(db)
            k = make_cache_key("en-zh", "Top secret buyer phone 555-0199", "m", "p")
            cache.store(k, "Top secret buyer phone 555-0199", "客户电话", "en-zh", "m")
            cache.close()
            conn = sqlite3.connect(db)
            raw_source = conn.execute("SELECT source_text FROM translations").fetchone()[0]
            conn.close()
            self.assertNotIn("555-0199", raw_source)
            self.assertTrue(raw_source.startswith("sha256:"))

        # Medium #8: non-finite sidebar_width raises ValueError (not OverflowError) & clamps safely
        from polite_rabbit.config import clamp_sidebar_width

        self.assertEqual(clamp_sidebar_width(float("inf")), 320)
        self.assertEqual(clamp_sidebar_width(float("nan")), 320)
        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = Path(tmp) / "bad.json"
            bad_cfg.write_text('{"sidebar_width": 1e999}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(bad_cfg)

        with patch("polite_rabbit.autostart.sys.platform", "win32"), \
                patch("polite_rabbit.autostart.read_autostart_command", return_value='"C:\\Old\\PoliteRabbit-Win.exe"'):
            self.assertFalse(is_autostart_enabled(expected_command='"C:\\New\\PoliteRabbit-Win.exe"'))
            self.assertTrue(is_autostart_enabled(expected_command='"C:\\Old\\PoliteRabbit-Win.exe"'))

        # Medium #8: CreateMutexW returning NULL (0) blocks startup instead of passing
        from polite_rabbit.app import acquire_single_instance

        fake_kernel = type("_K", (), {"CreateMutexW": type("_F", (), {"__call__": lambda self, *_a: 0})()})()
        fake_user = type("_U", (), {"MessageBoxW": type("_F", (), {"__call__": lambda self, *_a: 1})()})()
        with patch("polite_rabbit.app.sys.platform", "win32"), \
                patch("polite_rabbit.app.ctypes.WinDLL", side_effect=lambda name, **_k: fake_kernel if name == "kernel32" else fake_user, create=True), \
                patch("polite_rabbit.app.ctypes.set_last_error", lambda *_a: None, create=True), \
                patch("polite_rabbit.app.ctypes.get_last_error", lambda: 5, create=True):
            self.assertFalse(acquire_single_instance())

    def test_round2_p0_native_target_prefix_guard(self):
        from polite_rabbit.secret_store import _assert_native_target_allowed

        with patch.dict(os.environ, {"POLITE_RABBIT_TEST_TARGET_PREFIX": "PoliteRabbit/ci_test_abc"}):
            with self.assertRaises(PermissionError):
                _assert_native_target_allowed(DEFAULT_CREDENTIAL_TARGET)
            _assert_native_target_allowed("PoliteRabbit/ci_test_abc/key")

    def test_round2_h1_same_window_chat_switch_hover_delayed_capsule_and_empty_chat_no_flicker(self):
        snap_alice = UIASnapshot(
            hwnd=101,
            window_title="WhatsApp",
            process_name="WhatsApp.exe",
            window_rect=Rect(20, 40, 640, 580),
            minimized=False,
            chat_title="Alice",
            container_rect=Rect(220, 100, 620, 500),
            bubbles=[UIABubble("Alice secret message here", Rect(240, 140, 460, 190))],
            composer_rect=Rect(220, 515, 620, 560),
            composer_focused=True,
            engine_used="known",
        )
        snap_bob = UIASnapshot(
            hwnd=101,
            window_title="WhatsApp",
            process_name="WhatsApp.exe",
            window_rect=Rect(20, 40, 640, 580),
            minimized=False,
            chat_title="Bob",
            container_rect=Rect(220, 100, 620, 500),
            bubbles=[UIABubble("Bob new message here", Rect(240, 260, 460, 310))],
            composer_rect=Rect(220, 515, 620, 560),
            composer_focused=True,
            engine_used="known",
        )
        snap_empty = UIASnapshot(
            hwnd=101,
            window_title="WhatsApp",
            process_name="WhatsApp.exe",
            window_rect=Rect(20, 40, 640, 580),
            minimized=False,
            chat_title="EmptyChat",
            container_rect=Rect(220, 100, 620, 500),
            bubbles=[],
            composer_rect=Rect(220, 515, 620, 560),
            composer_focused=True,
            engine_used="known",
        )
        state = {"snap": snap_alice, "fg": 101}
        reader = type("_R", (), {
            "snapshot": lambda self: state["snap"],
            "foreground_hwnd": lambda self: state["fg"],
            "close": lambda self: None,
        })()
        tr = Translator(client=type("_C", (), {"send": lambda self, **k: f"译:{k['text']}"})())
        cfg_box = {"cfg": Config(api_key="unit-test-key", display_mode="hover")}
        cursor_box = {"pos": (300, 160)}
        ctrl = self._make_controller(reader, tr, cfg_box, cursor_box)

        # 1. Show hover card for Alice
        ctrl.tick_once()
        time.sleep(0.08)
        ctrl.drain_ui_queue()
        ctrl.mouse_tick()
        ctrl._hover_since -= 0.2
        ctrl.mouse_tick()
        self.assertTrue(ctrl.hover.visible)
        self.assertIn("Alice", ctrl.hover.last_text)
        # Keep pointer inside old hover card rect, then switch to Bob inside same HWND (101)
        old_hover_rect = ctrl.hover.last_rect
        cursor_box["pos"] = (int(old_hover_rect.mid_x), int(old_hover_rect.mid_y))
        state["snap"] = snap_bob
        ctrl.tick_once()
        self.assertFalse(ctrl.hover.visible, "Switching chat in same window must immediately hide old hover")
        ctrl.mouse_tick()
        self.assertFalse(ctrl.hover.visible, "Mouse tick inside old hover rect must not resurrect old chat hover")

        # 2. Delayed capsule status fired before/during background must not reappear on returning foreground
        ctrl.set_capsule_status("success", "旧聊天已替换")
        state["fg"] = 999
        ctrl.tick_once()
        self.assertFalse(ctrl.capsule.visible)
        # Returning to foreground must show idle text, never stale status
        state["fg"] = 101
        ctrl.tick_once()
        self.assertTrue(ctrl.capsule.visible)
        self.assertEqual(ctrl._capsule_state, "idle")
        self.assertNotIn("旧聊天已替换", ctrl.capsule.last_text)

        # 3. Empty chat across 2 consecutive tick + mouse_tick cycles must not flicker sidebar/capsule
        cfg_box["cfg"] = Config(api_key="unit-test-key", display_mode="sidebar")
        state["snap"] = snap_empty
        for _ in range(2):
            ctrl.tick_once()
            self.assertTrue(ctrl.sidebar.visible)
            self.assertTrue(ctrl.capsule.visible)
            ctrl.mouse_tick()
            self.assertTrue(ctrl.sidebar.visible, "Empty chat mouse_tick must not hide sidebar")
            self.assertTrue(ctrl.capsule.visible, "Empty chat mouse_tick must not hide capsule")

    def test_round2_h2_narrow_two_column_540_620_mixed_listitem_text_and_search_keywords(self):
        # 1. Narrow two-column windows (540/260 and 620/280) with 12 left previews vs 1 right message, no known IDs
        for win_w, left_w in ((540, 260), (620, 280)):
            win = WindowInfo(101, "WhatsApp", "WhatsApp.exe", "CustomHost", Rect(0, 0, win_w, 720), False)
            nodes = [
                UIANode(0, UIA_WINDOW, "WhatsApp", "", "CustomHost", "", win.rect, index=0, parent_index=None),
                UIANode(1, UIA_LIST, "", "", "ListBox", "", Rect(0, 60, left_w, 700), index=1, parent_index=0),
            ]
            idx = 2
            for i in range(12):
                nodes.append(
                    UIANode(2, UIA_LIST_ITEM, f"Sidebar Preview {i}: urgent refund request", "", "ListItem", "", Rect(8, 70 + i * 48, left_w - 8, 112 + i * 48), index=idx, parent_index=1)
                )
                idx += 1
            right_list_idx = idx
            nodes.append(UIANode(1, UIA_LIST, "", "", "ListBox", "", Rect(left_w, 60, win_w, 620), index=right_list_idx, parent_index=0))
            idx += 1
            nodes.append(UIANode(2, UIA_LIST_ITEM, "Active Right Chat: Please send tracking number", "", "ListItem", "", Rect(left_w + 12, 140, win_w - 16, 185), index=idx, parent_index=right_list_idx))
            idx += 1
            # Test both WITH composer and WITHOUT composer
            nodes_with_composer = list(nodes) + [
                UIANode(1, UIA_EDIT, "Type a message", "", "Edit", "", Rect(left_w + 8, 640, win_w - 8, 695), index=idx, parent_index=0)
            ]
            for variant_nodes in (nodes_with_composer, nodes):
                snap = extract_snapshot_from_nodes(window=win, nodes=variant_nodes)
                texts = [b.text for b in snap.bubbles]
                self.assertEqual(texts, ["Active Right Chat: Please send tracking number"], f"win_w={win_w} left_w={left_w} texts={texts}")
                self.assertFalse(any("Sidebar Preview" in t for t in texts))

        # 2. Ambiguous single left-half list with no composer and no right column -> 0 bubbles (stop translating)
        win_ambig = WindowInfo(101, "WhatsApp", "WhatsApp.exe", "CustomHost", Rect(0, 0, 800, 720), False)
        ambig_nodes = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "CustomHost", "", win_ambig.rect, index=0, parent_index=None),
            UIANode(1, UIA_LIST, "", "", "ListBox", "", Rect(0, 60, 300, 700), index=1, parent_index=0),
            UIANode(2, UIA_LIST_ITEM, "Unopened Chat Preview One", "", "ListItem", "", Rect(10, 80, 280, 120), index=2, parent_index=1),
            UIANode(2, UIA_LIST_ITEM, "Unopened Chat Preview Two", "", "ListItem", "", Rect(10, 130, 280, 170), index=3, parent_index=1),
        ]
        snap_ambig = extract_snapshot_from_nodes(window=win_ambig, nodes=ambig_nodes)
        self.assertEqual(snap_ambig.bubbles, [])

        # 3. Mixed 1 ListItem + 1 standalone Text in message pane + bubbles containing "search" / "research"
        win_mix = WindowInfo(101, "WhatsApp", "WhatsApp.exe", "CustomHost", Rect(0, 0, 960, 720), False)
        mix_nodes = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "CustomHost", "", win_mix.rect, index=0, parent_index=None),
            UIANode(1, UIA_LIST, "", "MessagesList", "ListView", "", Rect(320, 60, 940, 620), index=1, parent_index=0),
            UIANode(2, UIA_LIST_ITEM, "Please search the catalog for red griddles", "", "ListItem", "", Rect(340, 120, 720, 165), index=2, parent_index=1),
            UIANode(2, UIA_TEXT, "We finished our market research yesterday", "", "TextBlock", "", Rect(340, 190, 720, 235), index=3, parent_index=1),
            UIANode(1, UIA_EDIT, "Type a message", "InputBarTextBox", "RichEditBox", "", Rect(320, 640, 940, 695), index=4, parent_index=0),
        ]
        snap_mix = extract_snapshot_from_nodes(window=win_mix, nodes=mix_nodes)
        self.assertEqual(
            [b.text for b in snap_mix.bubbles],
            [
                "Please search the catalog for red griddles",
                "We finished our market research yesterday",
            ],
        )

    def test_round2_h3_same_window_chat_switch_same_draft_and_focus_change_during_uia_read(self):
        import contextlib
        from polite_rabbit.win_hook import ClipboardBackup

        class _Keys:
            class Key:
                ctrl = "ctrl"
                right = "right"
                tab = "tab"

        # Case A: Same window (101), identical draft text, no physical key/mouse events, chat switches Alice -> Bob during translate
        state = {"ctx": "101|Alice|320,640,960,700|Hi", "fg": 101}
        pasted = []

        class _Native:
            def __init__(self):
                self.seq = 1

            def foreground_details(self):
                return state["fg"], "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass"

            def foreground(self):
                return state["fg"], "WhatsApp"

            def down(self, _vk):
                return False

            def sequence(self):
                return self.seq

            def snapshot(self):
                return ClipboardBackup(self.seq, [(13, b"x")], True, True)

            def restore(self, _s, _e):
                return True

        class _Clip:
            def __init__(self, native):
                self.native = native
                self.text = "周四寄样品"

            def paste(self):
                return self.text

            def copy(self, val):
                self.text = val
                self.native.seq += 1

        class _Ctrl:
            def __init__(self, native):
                self.native = native

            def pressed(self, _k):
                return contextlib.nullcontext()

            def press(self, k):
                if k == "c":
                    self.native.seq += 1
                if k == "v":
                    pasted.append(k)

            def release(self, _k):
                pass

        class _TrSwitch:
            def translate(self, _text, _cfg, _dir):
                # Chat switches inside same window while draft text remains identical
                state["ctx"] = "101|Bob|320,640,960,700|Different"
                return "Shipping sample Thursday."

        native_a = _Native()
        errors_a = []
        cfg = Config(api_key="unit-test-key", scope="whatsapp")
        svc_a = HotkeyService(
            lambda: cfg,
            _TrSwitch(),
            lambda *_a: None,
            errors_a.append,
            composer_checker=lambda _h: (True, state["ctx"]),
            native=native_a,
            clipboard=_Clip(native_a),
            controller=_Ctrl(native_a),
            keyboard=_Keys,
        )
        with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
            svc_a._busy.acquire()
            svc_a._run("rewrite", 101, 0, cfg)
        self.assertEqual(pasted, [], "Same-window chat switch with identical draft must result in 0 pastes")
        self.assertTrue(errors_a)

        # Case B: Foreground changes DURING final composer_checker UIA read right before Ctrl+V
        state["ctx"] = "101|Alice|320,640,960,700|Hi"
        state["fg"] = 101
        checker_calls = {"n": 0}

        def checker_flip_fg_on_last(_h):
            checker_calls["n"] += 1
            # On the final check inside _paste(), simulate foreground switching during the UIA read
            if checker_calls["n"] >= 8:
                state["fg"] = 999
            return True, state["ctx"]

        native_b = _Native()
        errors_b = []
        svc_b = HotkeyService(
            lambda: cfg,
            type("_T", (), {"translate": lambda *_a: "Shipping sample Thursday."})(),
            lambda *_a: None,
            errors_b.append,
            composer_checker=checker_flip_fg_on_last,
            native=native_b,
            clipboard=_Clip(native_b),
            controller=_Ctrl(native_b),
            keyboard=_Keys,
        )
        with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
            svc_b._busy.acquire()
            svc_b._run("rewrite", 101, 0, cfg)
        self.assertEqual(pasted, [], "Foreground switch during final UIA check must result in 0 pastes")
        self.assertTrue(errors_b)

    def test_round2_h4_clipboard_race_during_paste_read_and_foreign_copy_overwrite(self):
        import contextlib
        from polite_rabbit.win_hook import ClipboardBackup

        class _Keys:
            class Key:
                ctrl = "ctrl"
                right = "right"
                tab = "tab"

        # 1. Mutation DURING clipboard.paste() validation read inside _paste() -> 0 pastes, foreign clipboard preserved
        pasted_v = []
        restored = []

        class _NativePasteRace:
            def __init__(self):
                self.seq = 10

            def foreground_details(self):
                return 101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass"

            def foreground(self):
                return 101, "WhatsApp"

            def down(self, _vk):
                return False

            def sequence(self):
                return self.seq

            def snapshot(self):
                return ClipboardBackup(self.seq, [(13, b"orig")], True, True)

            def restore(self, _s, _e):
                restored.append(_e)
                return True

        class _ClipPasteRace:
            def __init__(self, native):
                self.native = native
                self.text = "你好"

            def paste(self):
                val = self.text
                if val == "Hello there.":
                    # Foreign app overwrites clipboard DURING validation read!
                    self.text = "FOREIGN_SECRET_CLIP"
                    self.native.seq += 1
                return val

            def copy(self, val):
                self.text = val
                self.native.seq += 1

        class _CtrlPasteRace:
            def __init__(self, native):
                self.native = native

            def pressed(self, _k):
                return contextlib.nullcontext()

            def press(self, k):
                if k == "c":
                    self.native.seq += 1
                if k == "v":
                    pasted_v.append(k)

            def release(self, _k):
                pass

        n1 = _NativePasteRace()
        c1 = _ClipPasteRace(n1)
        errs1 = []
        cfg = Config(api_key="unit-test-key", scope="whatsapp")
        svc1 = HotkeyService(
            lambda: cfg,
            type("_T", (), {"translate": lambda *_a: "Hello there."})(),
            lambda *_a: None,
            errs1.append,
            composer_checker=lambda _h: (True, "101|Alice"),
            native=n1,
            clipboard=c1,
            controller=_CtrlPasteRace(n1),
            keyboard=_Keys,
        )
        with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
            svc1._busy.acquire()
            svc1._run("rewrite", 101, 0, cfg)
        self.assertEqual(pasted_v, [])
        self.assertEqual(c1.text, "FOREIGN_SECRET_CLIP")
        self.assertTrue(errs1)

        # 2. Foreign app overwrites clipboard during _copy() (foreign owner PID or unknown owner 0) -> 0 foreign text sent to translate
        for owner_pid_val in (9999, 0):
            for action in ("read", "rewrite"):
                translated_inputs = []
                restores_foreign = []

                class _NativeForeignOwner:
                    def __init__(self):
                        self.seq = 20

                    def foreground_details(self):
                        return 101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass"

                    def foreground(self):
                        return 101, "WhatsApp"

                    def down(self, _vk):
                        return False

                    def sequence(self):
                        return self.seq

                    def window_pid(self, _h):
                        return 1001

                    def clipboard_owner_pid(self):
                        return owner_pid_val

                    def snapshot(self):
                        return ClipboardBackup(self.seq, [(13, b"orig")], True, True)

                    def restore(self, _s, _e):
                        restores_foreign.append(_e)
                        return True

                class _ClipForeign:
                    def paste(self):
                        return "来自其他程序的敏感文本"

                    def copy(self, _v):
                        pass

                n2 = _NativeForeignOwner()
                errs2 = []
                svc2 = HotkeyService(
                    lambda: cfg,
                    type("_T", (), {"translate": lambda self, text, *_a: translated_inputs.append(text) or "x"})(),
                    lambda *_a: None,
                    errs2.append,
                    composer_checker=lambda _h: (True, "101|Alice"),
                    native=n2,
                    clipboard=_ClipForeign(),
                    controller=_CtrlPasteRace(n2),
                    keyboard=_Keys,
                )
                with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
                    svc2._busy.acquire()
                    svc2._run(action, 101, 0, cfg)
                self.assertEqual(translated_inputs, [], f"Foreign/unknown clipboard must never reach translate in action={action}, owner={owner_pid_val}")
                self.assertEqual(restores_foreign, [], "Must preserve foreign clipboard when owner check aborts")
                self.assertTrue(errs2)

    def test_round2_h5_unreadable_unicode_mixed_and_custom_0x200_abort(self):
        from polite_rabbit.win_hook import build_clipboard_backup

        for bad_items in (
            [(13, None)],
            [(13, None), (8, b"dib-payload")],
            [(0x200, None)],
        ):
            backup = build_clipboard_backup(bad_items, sequence=7)
            self.assertFalse(backup.complete, f"Expected incomplete backup for {bad_items}")

    def test_round2_h6_pause_during_final_cache_lookup_and_switch_to_empty_or_translated_chat(self):
        # 1. Pause triggered inside final persistent_cache.lookup() under _gate -> 0 API calls
        paused_flag = {"paused": False}
        api_calls = []

        class SlowCache:
            def __init__(self):
                self.lookups = 0

            def lookup(self, _key):
                self.lookups += 1
                if self.lookups >= 3:
                    # Simulate user clicking Pause right during the final cache lookup inside _gate!
                    paused_flag["paused"] = True
                return None

            def store(self, *_args):
                pass

        tr = Translator(
            client=type("_C", (), {"send": lambda self, **k: api_calls.append(k["text"]) or "译"})(),
            persistent_cache=SlowCache(),
        )
        from polite_rabbit.translator import TranslationCancelled

        with self.assertRaises(TranslationCancelled):
            tr.translate("Hello world", Config(api_key="k"), "en-zh", should_cancel=lambda: paused_flag["paused"])
        self.assertEqual(api_calls, [])

        # 2. Switching from busy chat A to empty chat B or already-translated chat C cancels queued batch (0 extra calls)
        for mode_label in ("empty", "already_translated"):
            first_started = threading.Event()
            release_first = threading.Event()
            calls = []

            class GateClient:
                def send(self, **kwargs):
                    calls.append(kwargs["text"])
                    if len(calls) == 1:
                        first_started.set()
                        release_first.wait(2.0)
                    return f"译:{kwargs['text']}"

            tr2 = Translator(client=GateClient(), max_concurrency=1)
            snap_a = UIASnapshot(
                hwnd=101,
                window_title="WhatsApp",
                process_name="WhatsApp.exe",
                window_rect=Rect(20, 40, 640, 580),
                minimized=False,
                chat_title="ChatA",
                container_rect=Rect(220, 100, 620, 500),
                bubbles=[
                    UIABubble("ChatA msg one", Rect(240, 120, 460, 160)),
                    UIABubble("ChatA msg two", Rect(240, 180, 460, 220)),
                    UIABubble("ChatA msg three", Rect(240, 240, 460, 280)),
                ],
                composer_rect=Rect(220, 515, 620, 560),
                engine_used="known",
            )
            if mode_label == "empty":
                snap_next = UIASnapshot(
                    hwnd=101,
                    window_title="WhatsApp",
                    process_name="WhatsApp.exe",
                    window_rect=Rect(20, 40, 640, 580),
                    minimized=False,
                    chat_title="ChatEmpty",
                    container_rect=Rect(220, 100, 620, 500),
                    bubbles=[],
                    composer_rect=Rect(220, 515, 620, 560),
                    engine_used="known",
                )
            else:
                # Chat with one message already cached in translator memory cache -> 0 new API calls needed
                snap_next = UIASnapshot(
                    hwnd=101,
                    window_title="WhatsApp",
                    process_name="WhatsApp.exe",
                    window_rect=Rect(20, 40, 640, 580),
                    minimized=False,
                    chat_title="ChatTranslated",
                    container_rect=Rect(220, 100, 620, 500),
                    bubbles=[UIABubble("ChatA msg one", Rect(240, 120, 460, 160))],
                    composer_rect=Rect(220, 515, 620, 560),
                    engine_used="known",
                )

            state = {"snap": snap_a}
            reader = type("_R", (), {
                "snapshot": lambda self: state["snap"],
                "foreground_hwnd": lambda self: 101,
                "close": lambda self: None,
            })()
            cfg_box = {"cfg": Config(api_key="unit-test-key", paused=False)}
            ctrl = self._make_controller(reader, tr2, cfg_box, {"pos": (0, 0)})
            ctrl.tick_once()
            self.assertTrue(first_started.wait(2.0))
            if mode_label == "already_translated":
                ctrl.cards[0].translation = "已有译文"
            state["snap"] = snap_next
            ctrl.tick_once()
            release_first.set()
            time.sleep(0.15)
            ctrl.drain_ui_queue()
            self.assertEqual(len(calls), 1, f"mode={mode_label} leaked extra calls={calls}")

    def test_round2_h7_atomic_rollback_on_os_replace_failure_update_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(Config(api_key="original-secret-key"), path)
            self.assertEqual(load_config(path).api_key, "original-secret-key")
            targets_after_init = set(list_memory_targets())

            # Scenario 1: os.replace fails during key UPDATE -> original key recovers intact, 0 orphan targets
            with patch("polite_rabbit.config.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    save_config(Config(api_key="new-secret-key"), path)
            self.assertEqual(load_config(path).api_key, "original-secret-key")
            self.assertEqual(set(list_memory_targets()), targets_after_init)

            # Scenario 2: os.replace fails during key CLEAR -> original key recovers intact, 0 orphan targets
            with patch("polite_rabbit.config.os.replace", side_effect=OSError("permission denied")):
                with self.assertRaises(OSError):
                    save_config(Config(api_key=""), path)
            self.assertEqual(load_config(path).api_key, "original-secret-key")
            self.assertEqual(set(list_memory_targets()), targets_after_init)

    def test_round2_medium_and_low_regressions(self):
        import sqlite3

        # 1. Giant bubble (60,40,970,730) on 1024x768 with hover 280x232 -> returns None (0 overlap)
        giant = Rect(60, 40, 970, 730)
        work = Rect(0, 0, 1024, 768)
        self.assertIsNone(place_hover(giant, 280, 232, work))

        # 2. Body accuracy: "Next call, 10:30" and "The sample, sent to Boston" preserved verbatim
        self.assertEqual(parse_bubble("Next call, 10:30").body, "Next call, 10:30")
        self.assertEqual(parse_bubble("The sample, sent to Boston").body, "The sample, sent to Boston")
        # Real metadata with explicit AM/PM or Chinese time period is still stripped
        self.assertEqual(parse_bubble("Hello there, 10:30 AM").body, "Hello there")
        self.assertEqual(parse_bubble("Hello there, 下午 4:20").body, "Hello there")

        # 3. Separate cache read/write errors: write success must not erase active read error
        class FlakyReadCache:
            def __init__(self):
                self.fail_read = True

            def lookup(self, _k):
                if self.fail_read:
                    raise OSError("read corrupted")
                return None

            def store(self, *_a):
                return None

        flaky = FlakyReadCache()
        tr = Translator(
            client=type("_C", (), {"send": lambda self, **_k: "ok"})(),
            persistent_cache=flaky,
        )
        tr.translate("Need sample", Config(api_key="k"), "en-zh")
        self.assertIn("读取异常", tr.persistent_cache_error)
        # Once read succeeds, error clears
        flaky.fail_read = False
        tr.translate("Another sentence", Config(api_key="k"), "en-zh")
        self.assertEqual(tr.persistent_cache_error, "")

        # 4. SQLite upsert on legacy DB row replaces legacy plaintext source_text with sha256 digest
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy_cache.db"
            cache = PersistentTranslationCache(db)
            k = make_cache_key("en-zh", "Legacy plaintext phone 555-9999", "m", "p")
            cache._conn.execute(
                "INSERT INTO translations (cache_key, source_text, translated_text, direction, model_name, last_access) VALUES (?, ?, ?, ?, ?, ?);",
                (k, "Legacy plaintext phone 555-9999", "旧译文", "en-zh", "m", 1),
            )
            cache._conn.commit()
            cache.store(k, "Legacy plaintext phone 555-9999", "新译文", "en-zh", "m")
            cache.close()
            conn = sqlite3.connect(db)
            row = conn.execute("SELECT source_text, translated_text FROM translations WHERE cache_key = ?", (k,)).fetchone()
            conn.close()
            self.assertTrue(row[0].startswith("sha256:"))
            self.assertNotIn("555-9999", row[0])
            self.assertEqual(row[1], "新译文")

        # 5. toggle_autostart rolls back Windows registry when config save fails
        from polite_rabbit.app import RabbitApp

        reg_state = {"cmd": '"C:\\Prev\\PoliteRabbit-Win.exe"'}

        def fake_read():
            return reg_state["cmd"]

        def fake_set(enabled, value_name="PoliteRabbit", command=None):
            if enabled:
                reg_state["cmd"] = command or '"C:\\New\\PoliteRabbit-Win.exe"'
                return True
            reg_state["cmd"] = ""
            return False

        fake_app = type("_App", (), {})()
        fake_app.state = type("_S", (), {
            "get": lambda self: Config(launch_at_login=True),
            "replace": lambda self, _c: (_ for _ in ()).throw(OSError("config write failed")),
        })()
        fake_app.status_var = type("_V", (), {"set": lambda self, v: setattr(self, "v", v)})()
        fake_app._refresh_tray = lambda: None
        with patch("polite_rabbit.app.IS_WINDOWS", True), \
                patch("polite_rabbit.app.is_autostart_enabled", return_value=True), \
                patch("polite_rabbit.app.read_autostart_command", side_effect=fake_read), \
                patch("polite_rabbit.app.set_autostart", side_effect=fake_set):
            result = RabbitApp.toggle_autostart(fake_app, enabled=False)
        self.assertTrue(result)
        self.assertEqual(reg_state["cmd"], '"C:\\Prev\\PoliteRabbit-Win.exe"')

    def test_round3_p0_zero_default_target_writes_during_config_tests(self):
        from polite_rabbit import secret_store

        default_mutations = []
        orig_save = secret_store.save_secret
        orig_del = secret_store.delete_secret

        def tracked_save(secret, target=DEFAULT_CREDENTIAL_TARGET):
            if target == DEFAULT_CREDENTIAL_TARGET:
                default_mutations.append(("save", target))
            return orig_save(secret, target=target)

        def tracked_del(target=DEFAULT_CREDENTIAL_TARGET):
            if target == DEFAULT_CREDENTIAL_TARGET:
                default_mutations.append(("delete", target))
            return orig_del(target)

        self.assertEqual(os.environ.get("POLITE_RABBIT_USE_MEMORY_CRED"), "1")
        with patch("polite_rabbit.config.save_secret", side_effect=tracked_save), \
                patch("polite_rabbit.config.delete_secret", side_effect=tracked_del):
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "config.json"
                save_config(Config(api_key="temp-isolated-key-1"), p)
                save_config(Config(api_key="temp-isolated-key-2"), p)
                save_config(Config(api_key=""), p)
        self.assertEqual(default_mutations, [])

    def test_round3_h2_single_column_full_width_unidentified_list_zero_cards_zero_translate(self):
        # 540, 620, 800px full-width single unidentified list (no known container, no title, no composer, no two-column peer)
        # MUST produce 0 bubbles, 0 cards, and 0 translation calls.
        for win_w in (540, 620, 800):
            win = WindowInfo(101, "WhatsApp", "WhatsApp.exe", "CustomHost", Rect(0, 0, win_w, 720), False)
            nodes = [
                UIANode(0, UIA_WINDOW, "WhatsApp", "", "CustomHost", "", win.rect, index=0, parent_index=None),
                UIANode(1, UIA_LIST, "", "", "ListBox", "", Rect(0, 60, win_w, 700), index=1, parent_index=0),
            ]
            for i in range(12):
                nodes.append(
                    UIANode(
                        2, UIA_LIST_ITEM,
                        f"Preview Chat {i}: Please send invoice for order #{1000 + i}",
                        "", "ListItem", "",
                        Rect(10, 70 + i * 50, win_w - 10, 114 + i * 50),
                        index=2 + i, parent_index=1,
                    )
                )
            snap = extract_snapshot_from_nodes(window=win, nodes=nodes)
            self.assertEqual(snap.bubbles, [], f"win_w={win_w} leaked {len(snap.bubbles)} bubbles")
            cards, hits, _ = build_cards_from_snapshot(snap, read_scope="both", paused=False, previous_cards=[])
            self.assertEqual(cards, [], f"win_w={win_w} produced {len(cards)} cards")
            self.assertEqual(hits, [])

            if win_w == 620:
                api_calls = []
                tr = Translator(client=type("_C", (), {"send": lambda self, **k: api_calls.append(k["text"]) or "译"})())
                reader = type("_R", (), {
                    "snapshot": lambda self: snap,
                    "foreground_hwnd": lambda self: 101,
                    "close": lambda self: None,
                })()
                cfg_box = {"cfg": Config(api_key="unit-test-key", read_scope="both")}
                ctrl = self._make_controller(reader, tr, cfg_box, {"pos": (0, 0)})
                ctrl.tick_once()
                time.sleep(0.08)
                ctrl.drain_ui_queue()
                self.assertEqual(ctrl.cards, [])
                self.assertEqual(api_calls, [])

    def test_round3_h3_missing_session_identity_cancels_paste_and_valid_identity_pastes(self):
        import contextlib
        from polite_rabbit.win_hook import ClipboardBackup

        class _Keys:
            class Key:
                ctrl = "ctrl"
                right = "right"
                tab = "tab"

        win = WindowInfo(101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass", Rect(0, 0, 1000, 720), False)

        def _run_with_nodes(nodes_list):
            pasted = []
            errors = []

            class _Backend:
                def foreground_hwnd(self):
                    return 101

                def find_whatsapp_window(self, host_title_override=None):
                    return win

                def walk_window_nodes(self, _hwnd, max_nodes=1200):
                    return nodes_list, 1.0

            reader = WhatsAppUIAReader(backend=_Backend())

            class _Native:
                def __init__(self):
                    self.seq = 1

                def foreground_details(self):
                    return 101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass"

                def foreground(self):
                    return 101, "WhatsApp"

                def down(self, _vk):
                    return False

                def sequence(self):
                    return self.seq

                def snapshot(self):
                    return ClipboardBackup(self.seq, [(13, b"x")], True, True)

                def restore(self, _s, _e):
                    return True

            class _Clip:
                def __init__(self, native):
                    self.native = native
                    self.text = "周四发样品"

                def paste(self):
                    return self.text

                def copy(self, val):
                    self.text = val
                    self.native.seq += 1

            class _Ctrl:
                def __init__(self, native):
                    self.native = native

                def pressed(self, _k):
                    return contextlib.nullcontext()

                def press(self, k):
                    if k == "c":
                        self.native.seq += 1
                    if k == "v":
                        pasted.append(k)

                def release(self, _k):
                    pass

            n = _Native()
            cfg = Config(api_key="unit-test-key", scope="whatsapp")
            svc = HotkeyService(
                lambda: cfg,
                type("_T", (), {"translate": lambda *_a: "Shipping Thursday."})(),
                lambda *_a: None,
                errors.append,
                composer_checker=reader.composer_context,
                native=n,
                clipboard=_Clip(n),
                controller=_Ctrl(n),
                keyboard=_Keys,
            )
            with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
                svc._busy.acquire()
                svc._run("rewrite", 101, 0, cfg)
            return reader.composer_context(101), pasted, errors

        # 1. Counter-example: no chat title AND no message bubbles (only identical composer coords & draft) -> 0 pastes
        anonymous_nodes = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "WinUIDesktopWin32WindowClass", "", win.rect, index=0, parent_index=None),
            UIANode(1, UIA_EDIT, "Type a message", "InputBarTextBox", "RichEditBox", "周四发样品", Rect(320, 640, 960, 700), has_focus=True, index=1, parent_index=0),
        ]
        ctx_anon, pasted_anon, errors_anon = _run_with_nodes(anonymous_nodes)
        self.assertEqual(ctx_anon, (False, ""))
        self.assertEqual(pasted_anon, [])
        self.assertTrue(errors_anon)

        # 2. Control A: identifiable chat title (even empty chat) -> 1 paste
        titled_nodes = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "WinUIDesktopWin32WindowClass", "", win.rect, index=0, parent_index=None),
            UIANode(1, UIA_TEXT, "Alex Creator", "TitleButton", "TextBlock", "", Rect(340, 20, 600, 56), index=1, parent_index=0),
            UIANode(1, UIA_EDIT, "Type a message", "InputBarTextBox", "RichEditBox", "周四发样品", Rect(320, 640, 960, 700), has_focus=True, index=2, parent_index=0),
        ]
        ctx_titled, pasted_titled, errors_titled = _run_with_nodes(titled_nodes)
        self.assertTrue(ctx_titled[0])
        self.assertEqual(pasted_titled, ["v"])
        self.assertEqual(errors_titled, [])

        # 3. Control B: identifiable message bubbles without header ID -> 1 paste
        bubble_nodes = [
            UIANode(0, UIA_WINDOW, "WhatsApp", "", "WinUIDesktopWin32WindowClass", "", win.rect, index=0, parent_index=None),
            UIANode(1, UIA_LIST, "", "MessagesList", "ListView", "", Rect(320, 70, 960, 620), index=1, parent_index=0),
            UIANode(2, UIA_LIST_ITEM, "Can you ship two samples?", "BubbleListItem", "", "", Rect(340, 140, 700, 185), index=2, parent_index=1),
            UIANode(1, UIA_EDIT, "Type a message", "InputBarTextBox", "RichEditBox", "周四发样品", Rect(320, 640, 960, 700), has_focus=True, index=3, parent_index=0),
        ]
        ctx_bub, pasted_bub, errors_bub = _run_with_nodes(bubble_nodes)
        self.assertTrue(ctx_bub[0])
        self.assertEqual(pasted_bub, ["v"])
        self.assertEqual(errors_bub, [])

    def test_round3_h4_clipboard_updated_right_after_backup_zero_overwrite_zero_restore(self):
        import contextlib
        from polite_rabbit.win_hook import ClipboardBackup

        class _Keys:
            class Key:
                ctrl = "ctrl"
                right = "right"
                tab = "tab"

        for native_mode in ("opened_clipboard", "write_text_if_sequence", "plain"):
            pasted = []
            restored = []
            copy_calls = []

            class _NativePostBackupRace:
                def __init__(self, clip_ref):
                    self.seq = 10
                    self.clip_ref = clip_ref

                def foreground_details(self):
                    return 101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass"

                def foreground(self):
                    return 101, "WhatsApp"

                def down(self, _vk):
                    return False

                def sequence(self):
                    return self.seq

                def snapshot(self):
                    snap = ClipboardBackup(self.seq, [(13, b"old-backup")], True, True)
                    # Simulate foreign app updating clipboard IMMEDIATELY after backup completes!
                    self.clip_ref["text"] = "FOREIGN_NEW_CLIP_AFTER_BACKUP"
                    self.seq += 1
                    return snap

                def restore(self, _s, _e):
                    restored.append(_e)
                    return True

            if native_mode == "opened_clipboard":
                class _NativeLock(_NativePostBackupRace):
                    @contextlib.contextmanager
                    def opened_clipboard(self):
                        yield
                native_cls = _NativeLock
            elif native_mode == "write_text_if_sequence":
                class _NativeAtomic(_NativePostBackupRace):
                    def write_text_if_sequence(self, value, expected_sequence):
                        if self.sequence() != expected_sequence:
                            from polite_rabbit.win_hook import AutomationCancelled
                            raise AutomationCancelled("粘贴前剪贴板已被其他程序更新，已取消粘贴。")
                        self.clip_ref["text"] = value
                        self.seq += 1
                        return self.seq
                native_cls = _NativeAtomic
            else:
                native_cls = _NativePostBackupRace

            clip_box = {"text": "old-backup"}
            native = native_cls(clip_box)

            class _Clip:
                def paste(self):
                    return clip_box["text"]

                def copy(self, val):
                    copy_calls.append(val)
                    clip_box["text"] = val
                    native.seq += 1

            class _Ctrl:
                def pressed(self, _k):
                    return contextlib.nullcontext()

                def press(self, k):
                    if k == "v":
                        pasted.append(k)

                def release(self, _k):
                    pass

            cfg = Config(api_key="unit-test-key", scope="whatsapp")
            svc = HotkeyService(
                lambda: cfg,
                type("_T", (), {"translate": lambda *_a: "Hello"})(),
                lambda *_a: None,
                lambda *_a: None,
                composer_checker=lambda _h: (True, "101|t:Alex|a:Hi|r:0,0,1,1"),
                native=native,
                clipboard=_Clip(),
                controller=_Ctrl(),
                keyboard=_Keys,
            )
            from polite_rabbit.win_hook import AutomationCancelled

            with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None):
                with self.assertRaises(AutomationCancelled):
                    svc._paste(
                        "Translated English", 101, cfg, 0,
                        require_composer=True,
                        expected_context="101|t:Alex|a:Hi|r:0,0,1,1",
                    )
            self.assertEqual(copy_calls, [], f"mode={native_mode} overwrote foreign clipboard!")
            self.assertEqual(clip_box["text"], "FOREIGN_NEW_CLIP_AFTER_BACKUP")
            self.assertEqual(pasted, [])
            self.assertEqual(restored, [], f"mode={native_mode} restored stale backup over foreign clipboard!")

    def test_round3_m1_credential_write_or_readback_exception_zero_orphan_residue(self):
        from polite_rabbit import secret_store

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(Config(api_key="original-key-r3"), path)
            targets_init = set(list_memory_targets())

            # Scenario A: save_secret writes the new entry and immediately raises OSError
            orig_save = secret_store.save_secret

            def write_then_fail(secret, target=DEFAULT_CREDENTIAL_TARGET):
                orig_save(secret, target=target)
                raise OSError("post-write crash")

            with patch("polite_rabbit.config.save_secret", side_effect=write_then_fail):
                with self.assertRaises(OSError):
                    save_config(Config(api_key="new-key-fail-a"), path)
            self.assertEqual(load_config(path).api_key, "original-key-r3")
            self.assertEqual(set(list_memory_targets()), targets_init)

            # Scenario B: save_secret succeeds, subsequent load_secret(new_target) raises OSError
            orig_load = secret_store.load_secret
            orig_target = next(iter(targets_init))

            def fail_readback_on_new(target=DEFAULT_CREDENTIAL_TARGET):
                if target != orig_target:
                    raise OSError("readback locked")
                return orig_load(target)

            with patch("polite_rabbit.config.load_secret", side_effect=fail_readback_on_new):
                with self.assertRaises(OSError):
                    save_config(Config(api_key="new-key-fail-b"), path)
            self.assertEqual(load_config(path).api_key, "original-key-r3")
            self.assertEqual(set(list_memory_targets()), targets_init)

    def test_round3_m2_autostart_rollback_detects_wrong_nonempty_command_2_of_2(self):
        from polite_rabbit.app import RabbitApp

        for prev_cmd, wrong_readback in (
            ('"C:\\App\\PoliteRabbit-Win.exe"', '"C:\\Wrong\\OtherApp.exe"'),
            ('"C:\\Other\\Tool.exe" --mode=prod', '"C:\\Other\\Tool.exe" --mode=wrong'),
        ):
            status_holder = {"msg": ""}
            read_calls = {"n": 0}

            def fake_read():
                read_calls["n"] += 1
                return prev_cmd if read_calls["n"] == 1 else wrong_readback

            fake_app = type("_App", (), {})()
            fake_app.state = type("_S", (), {
                "get": lambda self: Config(launch_at_login=True),
                "replace": lambda self, _c: (_ for _ in ()).throw(OSError("config write failed")),
            })()
            fake_app.status_var = type("_V", (), {"set": lambda self, v: status_holder.__setitem__("msg", v)})()
            fake_app._refresh_tray = lambda: None

            with patch("polite_rabbit.app.IS_WINDOWS", True), \
                    patch("polite_rabbit.app.is_autostart_enabled", return_value=False), \
                    patch("polite_rabbit.app.read_autostart_command", side_effect=fake_read), \
                    patch("polite_rabbit.app.set_autostart", return_value=False):
                RabbitApp.toggle_autostart(fake_app, enabled=False)
            self.assertIn("回滚校验不一致", status_holder["msg"], f"Failed to detect mismatch: {prev_cmd} vs {wrong_readback}")


class Round4ClipboardWriteFailureRecoveryTests(unittest.TestCase):
    """Round-4 counter-example tests: real NativeWindows.write_text_if_sequence recovery on SetClipboardData failure."""

    def _make_native_env(
        self,
        initial_formats: dict[int, bytes],
        *,
        fail_set_indices: set[int] | None = None,
        fail_empty: bool = False,
        corrupt_verify_fmt: int | None = None,
        foreign_update_on_open: dict[int, bytes] | None = None,
    ):
        import ctypes
        from polite_rabbit.win_hook import NativeWindows

        state = {
            "seq": 10,
            "opened": False,
            "open_count": 0,
            "owners_live": set(),
            "next_owner": 500,
            "next_handle": 1000,
            "buffers": {},          # handle -> ctypes buffer
            "sizes": {},            # handle -> int
            "unowned": set(),       # handles owned by caller (must be freed)
            "locked": {},           # handle -> lock count
            "clipboard": dict(initial_formats),  # fmt_id -> bytes
            "clip_handles": {},     # fmt_id -> handle
            "empty_calls": 0,
            "set_calls": 0,
            "double_free": 0,
            "foreign_injected": False,
        }
        fail_sets = set(fail_set_indices or ())

        def _alloc_internal(raw: bytes, owned_by_clip: bool = False) -> int:
            h = state["next_handle"]
            state["next_handle"] += 1
            buf = ctypes.create_string_buffer(raw, len(raw))
            state["buffers"][h] = buf
            state["sizes"][h] = len(raw)
            if not owned_by_clip:
                state["unowned"].add(h)
            return h

        def _sync_clip_handles():
            state["clip_handles"] = {
                fmt: _alloc_internal(raw, owned_by_clip=True)
                for fmt, raw in state["clipboard"].items()
            }

        _sync_clip_handles()

        class _FakeKernel:
            def GlobalAlloc(self, _flags, size):
                if size <= 0:
                    return 0
                return _alloc_internal(b"\x00" * size, owned_by_clip=False)

            def GlobalSize(self, handle):
                return state["sizes"].get(handle, 0)

            def GlobalLock(self, handle):
                buf = state["buffers"].get(handle)
                if buf is None:
                    return 0
                state["locked"][handle] = state["locked"].get(handle, 0) + 1
                return ctypes.addressof(buf)

            def GlobalUnlock(self, handle):
                cur = state["locked"].get(handle, 0)
                if cur > 0:
                    state["locked"][handle] = cur - 1
                return 1

            def GlobalFree(self, handle):
                if handle not in state["unowned"]:
                    state["double_free"] += 1
                    return handle
                state["unowned"].remove(handle)
                state["buffers"].pop(handle, None)
                state["sizes"].pop(handle, None)
                return 0

        class _FakeUser:
            def CreateWindowExW(self, *_a):
                owner = state["next_owner"]
                state["next_owner"] += 1
                state["owners_live"].add(owner)
                return owner

            def DestroyWindow(self, owner):
                state["owners_live"].discard(owner)
                return 1

            def OpenClipboard(self, owner):
                if owner not in state["owners_live"] or state["opened"]:
                    return 0
                state["open_count"] += 1
                if foreign_update_on_open is not None and state["open_count"] == 2 and not state["foreign_injected"]:
                    state["foreign_injected"] = True
                    state["clipboard"] = dict(foreign_update_on_open)
                    _sync_clip_handles()
                    state["seq"] += 1
                state["opened"] = True
                return 1

            def CloseClipboard(self):
                state["opened"] = False
                return 1

            def GetClipboardSequenceNumber(self):
                return state["seq"]

            def EnumClipboardFormats(self, prev_fmt):
                assert state["opened"], "EnumClipboardFormats called without OpenClipboard"
                fmts = sorted(state["clipboard"].keys())
                if prev_fmt == 0:
                    return fmts[0] if fmts else 0
                try:
                    idx = fmts.index(prev_fmt)
                except ValueError:
                    return 0
                return fmts[idx + 1] if idx + 1 < len(fmts) else 0

            def GetClipboardData(self, fmt):
                assert state["opened"], "GetClipboardData called without OpenClipboard"
                if corrupt_verify_fmt is not None and fmt == corrupt_verify_fmt and state["set_calls"] >= 2:
                    return _alloc_internal(b"CORRUPTED_BYTES", owned_by_clip=True)
                return state["clip_handles"].get(fmt, 0)

            def EmptyClipboard(self):
                assert state["opened"], "EmptyClipboard called without OpenClipboard"
                state["empty_calls"] += 1
                if fail_empty:
                    return 0
                state["clipboard"].clear()
                state["clip_handles"].clear()
                state["seq"] += 1
                return 1

            def SetClipboardData(self, fmt, handle):
                assert state["opened"], "SetClipboardData called without OpenClipboard"
                state["set_calls"] += 1
                if state["set_calls"] in fail_sets:
                    return 0
                buf = state["buffers"].get(handle)
                if buf is None:
                    return 0
                raw = bytes(buf.raw[: state["sizes"][handle]])
                state["unowned"].discard(handle)
                state["clipboard"][fmt] = raw
                state["clip_handles"][fmt] = handle
                state["seq"] += 1
                return handle

        native = NativeWindows.__new__(NativeWindows)
        native.user = _FakeUser()
        native.kernel = _FakeKernel()
        native.foreground_details = lambda: (101, "WhatsApp", "WhatsApp.exe", "WinUIDesktopWin32WindowClass")
        native.foreground = lambda: (101, "WhatsApp")
        native.down = lambda _vk: False

        class _ClipView:
            def paste(self):
                raw = state["clipboard"].get(13, b"")
                return raw.decode("utf-16-le").rstrip("\x00") if raw else ""

            def copy(self, _v):
                raise AssertionError("Native path must use write_text_if_sequence, not pyperclip.copy")

        return native, state, _ClipView()

    def _run_paste(self, native, clip_view, text="Translated English", pasted_out=None):
        import contextlib
        from polite_rabbit.win_hook import HotkeyService

        class _Keys:
            class Key:
                ctrl = "ctrl"

        pasted = pasted_out if pasted_out is not None else []

        class _Ctrl:
            def pressed(self, _k):
                return contextlib.nullcontext()

            def press(self, k):
                if k == "v":
                    pasted.append(k)

            def release(self, _k):
                pass

        cfg = Config(api_key="unit-test-key", scope="whatsapp")
        svc = HotkeyService(
            lambda: cfg,
            type("_T", (), {"translate": lambda *_a: text})(),
            lambda *_a: None,
            lambda *_a: None,
            composer_checker=lambda _h: (True, "101|t:Alex|a:Hi|r:0,0,1,1"),
            native=native,
            clipboard=clip_view,
            controller=_Ctrl(),
            keyboard=_Keys,
        )
        with patch("polite_rabbit.win_hook.time.sleep", lambda *_a, **_k: None), \
                patch("polite_rabbit.win_hook.ctypes.set_last_error", lambda *_a: None, create=True), \
                patch("polite_rabbit.win_hook.ctypes.get_last_error", lambda: 0, create=True):
            svc._paste(
                text, 101, cfg, 0,
                require_composer=True,
                expected_context="101|t:Alex|a:Hi|r:0,0,1,1",
            )
        return pasted

    def test_round4_native_write_failure_restores_text_and_dib_2_of_2(self):
        from polite_rabbit.win_hook import AutomationCancelled

        text_sample = "原剪贴板中文与Emoji测试".encode("utf-16-le") + b"\x00\x00"
        dib_sample = (
            b"\x28\x00\x00\x00" + b"\x02\x00\x00\x00" + b"\x02\x00\x00\x00"
            + b"\x01\x00\x18\x00" + b"\x00" * 24 + b"\x11\x22\x33\x44\x55\x66\x77\x88" * 2
        )
        cases = (
            ("unicode_text", {13: text_sample}),
            ("dib_image", {8: dib_sample}),
            ("mixed_text_and_dib", {13: text_sample, 8: dib_sample}),
        )
        recovered = 0
        for label, initial in cases:
            native, state, clip_view = self._make_native_env(initial, fail_set_indices={1})
            pasted = []
            with self.assertRaises(AutomationCancelled) as ctx:
                self._run_paste(native, clip_view, pasted_out=pasted)
            self.assertEqual(pasted, [], label)
            self.assertIn("已自动恢复原剪贴板内容", str(ctx.exception), label)
            self.assertEqual(state["empty_calls"], 1, label)
            self.assertEqual(state["clipboard"], initial, f"{label}: original clipboard lost!")
            self.assertFalse(state["opened"], label)
            self.assertEqual(state["owners_live"], set(), label)
            self.assertEqual(state["unowned"], set(), f"{label}: leaked GlobalAlloc handle")
            self.assertEqual(state["double_free"], 0, label)
            self.assertTrue(all(v == 0 for v in state["locked"].values()), label)
            if label in ("unicode_text", "dib_image"):
                recovered += 1
        self.assertEqual(recovered, 2)

    def test_round4_native_write_failure_when_restore_also_fails_raises_explicit_warning(self):
        from polite_rabbit.win_hook import AutomationCancelled

        dib_sample = b"\x28\x00\x00\x00" + b"\xAB" * 52
        # Case A: both initial write and restore SetClipboardData fail
        native, state, clip_view = self._make_native_env({8: dib_sample}, fail_set_indices={1, 2})
        pasted1 = []
        with self.assertRaises(AutomationCancelled) as ctx:
            self._run_paste(native, clip_view, pasted_out=pasted1)
        self.assertEqual(pasted1, [])
        self.assertIn("恢复失败", str(ctx.exception))
        self.assertFalse(state["opened"])
        self.assertEqual(state["owners_live"], set())
        self.assertEqual(state["unowned"], set())
        self.assertEqual(state["double_free"], 0)

        # Case B: restore SetClipboardData returns truthy but readback verification mismatches
        native2, state2, clip_view2 = self._make_native_env(
            {8: dib_sample}, fail_set_indices={1}, corrupt_verify_fmt=8
        )
        pasted2 = []
        with self.assertRaises(AutomationCancelled) as ctx2:
            self._run_paste(native2, clip_view2, pasted_out=pasted2)
        self.assertEqual(pasted2, [])
        self.assertIn("恢复失败", str(ctx2.exception))
        self.assertFalse(state2["opened"])
        self.assertEqual(state2["unowned"], set())
        self.assertEqual(state2["double_free"], 0)

    def test_round4_native_write_foreign_update_and_empty_failure_preserve_clipboard(self):
        from polite_rabbit.win_hook import AutomationCancelled

        orig_text = "OriginalUserClip".encode("utf-16-le") + b"\x00\x00"
        foreign_text = "ForeignAppUpdate".encode("utf-16-le") + b"\x00\x00"

        # Case A: Foreign app updates clipboard while acquiring OpenClipboard lock
        native, state, clip_view = self._make_native_env(
            {13: orig_text}, foreign_update_on_open={13: foreign_text}
        )
        pasted_a = []
        with self.assertRaises(AutomationCancelled) as ctx:
            self._run_paste(native, clip_view, pasted_out=pasted_a)
        self.assertEqual(pasted_a, [])
        self.assertIn("已被其他程序更新", str(ctx.exception))
        self.assertEqual(state["empty_calls"], 0)
        self.assertEqual(state["set_calls"], 0)
        self.assertEqual(state["clipboard"], {13: foreign_text})
        self.assertEqual(state["unowned"], set())
        self.assertFalse(state["opened"])

        # Case B: EmptyClipboard fails -> original DIB stays untouched, no restore overwrite
        dib_sample = b"\x28\x00\x00\x00" + b"\xCD" * 44
        native2, state2, clip_view2 = self._make_native_env({8: dib_sample}, fail_empty=True)
        pasted_b = []
        with self.assertRaises(AutomationCancelled):
            self._run_paste(native2, clip_view2, pasted_out=pasted_b)
        self.assertEqual(pasted_b, [])
        self.assertEqual(state2["set_calls"], 0)
        self.assertEqual(state2["clipboard"], {8: dib_sample})
        self.assertEqual(state2["unowned"], set())
        self.assertFalse(state2["opened"])

    def test_round4_native_write_happy_path_text_and_dib_paste_and_restore_zero_leak(self):
        text_sample = "HappyPathOrig".encode("utf-16-le") + b"\x00\x00"
        dib_sample = b"\x28\x00\x00\x00" + b"\xEF" * 48
        for initial in ({13: text_sample}, {8: dib_sample}):
            native, state, clip_view = self._make_native_env(initial)
            pasted = self._run_paste(native, clip_view, text="Hello there!")
            self.assertEqual(pasted, ["v"])
            self.assertEqual(state["clipboard"], initial)
            self.assertFalse(state["opened"])
            self.assertEqual(state["owners_live"], set())
            self.assertEqual(state["unowned"], set())
            self.assertEqual(state["double_free"], 0)


if __name__ == "__main__":
    unittest.main()
