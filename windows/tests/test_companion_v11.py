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


if __name__ == "__main__":
    unittest.main()
