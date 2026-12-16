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
        from polite_rabbit.secret_store import delete_secret

        self.addCleanup(delete_secret)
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

            # 2. Legacy plaintext file migrates after readback verification
            legacy_path = Path(tmp) / "legacy.json"
            legacy_path.write_text(json.dumps({"api_key": "legacy-plain-key-999"}), encoding="utf-8")
            self.assertTrue(has_legacy_plaintext_key(legacy_path))
            self.assertTrue(migrate_legacy_plaintext_key(legacy_path))
            self.assertFalse(has_legacy_plaintext_key(legacy_path))
            self.assertNotIn("legacy-plain-key-999", legacy_path.read_text(encoding="utf-8"))
            self.assertEqual(load_config(legacy_path).api_key, "legacy-plain-key-999")

            # 3. If credential manager fails during migration, legacy file stays untouched
            fail_path = Path(tmp) / "fail_legacy.json"
            fail_path.write_text(json.dumps({"api_key": "keep-me-safe"}), encoding="utf-8")
            with patch("polite_rabbit.config.save_secret", side_effect=OSError("cred store locked")):
                with self.assertRaises(OSError):
                    migrate_legacy_plaintext_key(fail_path)
            self.assertIn("keep-me-safe", fail_path.read_text(encoding="utf-8"))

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


if __name__ == "__main__":
    unittest.main()
