"""Real Windows cross-process COM UIA + non-activating companion integration tests.

Runs automatically on GitHub Actions `windows-latest` runners (and real Windows PCs).
Skipped cleanly on macOS/Linux.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from polite_rabbit.autostart import is_autostart_enabled, set_autostart
from polite_rabbit.cache import PersistentTranslationCache
from polite_rabbit.companion import CompanionController, monitor_work_area_for_rect
from polite_rabbit.config import Config
from polite_rabbit.secret_store import DEFAULT_CREDENTIAL_TARGET, delete_secret, load_secret, save_secret
from polite_rabbit.translator import Translator
from polite_rabbit.uia_reader import WhatsAppUIAReader, WindowsUIABackend

_GWL_EXSTYLE = -20
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_TRANSPARENT = 0x00000020


def _get_exstyle(hwnd: int) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
    fn = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
    fn.argtypes = [ctypes.c_void_p, ctypes.c_int]
    fn.restype = ctypes.c_ssize_t
    return int(fn(hwnd, _GWL_EXSTYLE))


@unittest.skipUnless(sys.platform == "win32", "Windows-only live cross-process UIA test")
class WindowsCrossProcessUIAIntegrationTests(unittest.TestCase):
    HOST_TITLE = "WhatsApp - CI CrossProcess Mock"

    def setUp(self):
        host_script = Path(__file__).resolve().parent / "mock_whatsapp_host.py"
        self.proc = subprocess.Popen(
            [sys.executable, str(host_script), self.HOST_TITLE, "20", "40", "620", "540"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        ready = self.proc.stdout.readline().strip()
        if not ready.startswith("READY "):
            err = self.proc.stderr.read()
            self.proc.kill()
            self.fail(f"Mock host failed to start: ready={ready!r}, stderr={err!r}")
        _, hwnd_s, pid_s = ready.split()
        self.host_hwnd = int(hwnd_s)
        self.host_pid = int(pid_s)
        self.assertNotEqual(self.host_pid, os.getpid())
        time.sleep(0.25)

    def tearDown(self):
        if self.proc.poll() is None:
            try:
                self.proc.stdin.write("QUIT\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=3)
            except Exception:
                self.proc.kill()
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def _send_host(self, command: str) -> str:
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()
        reply = self.proc.stdout.readline().strip()
        time.sleep(0.15)
        return reply

    def test_cross_process_uia_sidebar_follow_edge_guard_hover_cache_and_diagnostics(self):
        backend = WindowsUIABackend()
        reader = WhatsAppUIAReader(backend=backend, host_title_override=self.HOST_TITLE)
        self.addCleanup(reader.close)

        # 1. Cross-process COM UIA read & dual-engine extraction
        snap = reader.snapshot()
        self.assertIsNotNone(snap)
        self.assertEqual(snap.hwnd, self.host_hwnd)
        self.assertGreater(snap.node_count, 5)
        self.assertGreaterEqual(len(snap.bubbles), 3)
        self.assertIsNotNone(snap.composer_rect)
        texts = [b.text for b in snap.bubbles]
        self.assertTrue(any("griddle sample" in t for t in texts), f"bubbles={texts}")
        self.assertTrue(any("TikTok Shop link" in t for t in texts), f"bubbles={texts}")

        # 2. Live companion sidebar + capsule + hover + SQLite cache
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cache.db"
            api_calls: list[str] = []

            class FakeClient:
                def send(self, **kwargs):
                    api_calls.append(kwargs["text"])
                    return f"中文译文:{kwargs['text'][:16]}"

            cache1 = PersistentTranslationCache(db_path)
            cache2 = None
            root = None
            controller = None
            try:
                translator = Translator(client=FakeClient(), persistent_cache=cache1)

                cfg_box = {"cfg": Config(api_key="unit-test-key", display_mode="sidebar", read_scope="incoming_only")}
                cursor_box = {"pos": (0, 0)}

                root = tk.Tk()
                root.withdraw()

                # Wrap reader so foreground check can simulate active vs background deterministically on headless CI
                fg_box = {"hwnd": self.host_hwnd}

                class ForegroundAwareReader(WhatsAppUIAReader):
                    def foreground_hwnd(self_inner):
                        return fg_box["hwnd"]

                live_reader = ForegroundAwareReader(backend=backend, host_title_override=self.HOST_TITLE)
                controller = CompanionController(
                    root,
                    get_config=lambda: cfg_box["cfg"],
                    update_config=lambda c: cfg_box.__setitem__("cfg", c),
                    translator=translator,
                    open_settings=lambda: None,
                    on_copy=lambda _t: None,
                    on_speak=lambda _t: None,
                    reader=live_reader,
                    cursor_provider=lambda: cursor_box["pos"],
                )

                # First tick: sidebar docks flush to right of host window & capsule sits above EDIT composer
                snap1 = controller.tick_once()
                root.update()
                self.assertIsNotNone(snap1)
                self.assertTrue(controller.sidebar.visible)
                self.assertEqual(controller.sidebar.dock_side, "right")
                self.assertEqual(controller.sidebar.last_rect.left, snap1.window_rect.right + 2)

                # Verify non-activating extended Win32 styles
                sb_style = _get_exstyle(controller.sidebar.hwnd)
                self.assertEqual(sb_style & _WS_EX_NOACTIVATE, _WS_EX_NOACTIVATE)
                self.assertEqual(sb_style & _WS_EX_TOOLWINDOW, _WS_EX_TOOLWINDOW)

                # Verify status capsule is placed above composer and is click-through
                self.assertTrue(controller.capsule.visible)
                self.assertLessEqual(controller.capsule.last_rect.bottom, snap1.composer_rect.top)
                cap_style = _get_exstyle(controller.capsule.hwnd)
                self.assertEqual(cap_style & _WS_EX_TRANSPARENT, _WS_EX_TRANSPARENT)

                # Wait for background translation of the 2 incoming English bubbles (URL + Photo + outgoing filtered)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    controller.drain_ui_queue()
                    root.update()
                    if controller.cards and all(c.translation for c in controller.cards):
                        break
                    time.sleep(0.05)
                self.assertEqual(len(controller.cards), 2, f"cards={controller.cards}")
                self.assertTrue(all(c.translation and c.translation.startswith("中文译文:") for c in controller.cards))
                self.assertEqual(len(api_calls), 2)

                # 3. Move host window -> sidebar follows to new right coordinate
                self.assertEqual(self._send_host("MOVE 60 60 620 540"), "MOVED")
                snap2 = controller.tick_once()
                root.update()
                self.assertGreater(snap2.window_rect.left, snap1.window_rect.left)
                self.assertEqual(controller.sidebar.dock_side, "right")
                self.assertEqual(controller.sidebar.last_rect.left, snap2.window_rect.right + 2)

                # 4. Push host window against right screen edge -> anti-overflow inside_right protection triggers
                work = monitor_work_area_for_rect(snap2.window_rect)
                edge_x = max(work.left, work.right - 620)
                self.assertEqual(self._send_host(f"MOVE {edge_x} 60 620 540"), "MOVED")
                controller.tick_once()
                root.update()
                self.assertEqual(controller.sidebar.dock_side, "inside_right")
                self.assertLessEqual(controller.sidebar.last_rect.right, work.right)
                self.assertGreaterEqual(controller.sidebar.last_rect.left, work.left)

                # 5. Switch to hover mode -> 150ms hover over first bubble shows floating Chinese card without overlapping
                controller.set_display_mode("hover")
                controller.tick_once()
                root.update()
                self.assertFalse(controller.sidebar.visible)
                target_hit = controller.hits[0]
                cursor_box["pos"] = (int(target_hit.rect.mid_x), int(target_hit.rect.mid_y))
                controller.mouse_tick()
                time.sleep(0.18)
                controller.mouse_tick()
                root.update()
                self.assertTrue(controller.hover.visible)
                self.assertEqual(controller.hover.last_rect.intersection_area(target_hit.rect), 0)
                self.assertLessEqual(controller.hover.last_rect.right, work.right)

                # Move cursor away -> hover card disappears after 120ms
                cursor_box["pos"] = (0, 0)
                controller.mouse_tick()
                time.sleep(0.16)
                controller.mouse_tick()
                root.update()
                self.assertFalse(controller.hover.visible)

                # 6. Persistent SQLite cache survives fresh instance without extra API calls
                cache2 = PersistentTranslationCache(db_path)
                translator2 = Translator(client=FakeClient(), persistent_cache=cache2)
                for card in controller.cards:
                    re_val = translator2.translate(card.source, cfg_box["cfg"], "en-zh")
                    self.assertEqual(re_val, card.translation)
                self.assertEqual(len(api_calls), 2)

                # 7. Diagnostics export on real Windows produces redacted, key-free report
                diag_path = reader.export_diagnostics(Path(tmp) / "live_diag.txt")
                diag_text = diag_path.read_text(encoding="utf-8")
                self.assertIn(f"window_hwnd=0x{self.host_hwnd:X}", diag_text)
                self.assertIn("version=1.1.0", diag_text)
                self.assertIn("bubbles_found=", diag_text)
                self.assertIn("skeleton=", diag_text)
                self.assertNotIn("griddle sample", diag_text)
                self.assertNotIn("unit-test-key", diag_text)

                # 8. Real Windows background switch hides all companion chrome with 0 delayed exposure
                fg_box["hwnd"] = 999999
                controller.tick_once()
                controller.mouse_tick()
                controller.set_capsule_status("success", "已替换")
                controller.drain_ui_queue()
                root.update()
                self.assertFalse(controller.sidebar.visible)
                self.assertFalse(controller.hover.visible)
                self.assertFalse(controller.capsule.visible)
            finally:
                if controller is not None:
                    controller.stop()
                if root is not None:
                    root.destroy()
                if cache2 is not None:
                    cache2.close()
                cache1.close()

    def test_windows_autostart_registry_roundtrip(self):
        test_name = f"PoliteRabbitCITest_{os.getpid()}"
        cmd = '"C:\\PoliteRabbit-Win.exe"'
        try:
            self.assertFalse(is_autostart_enabled(test_name, expected_command=cmd))
            self.assertTrue(set_autostart(True, value_name=test_name, command=cmd))
            self.assertTrue(is_autostart_enabled(test_name, expected_command=cmd))
            self.assertFalse(is_autostart_enabled(test_name, expected_command='"C:\\Other\\PoliteRabbit-Win.exe"'))
            self.assertFalse(set_autostart(False, value_name=test_name))
            self.assertFalse(is_autostart_enabled(test_name, expected_command=cmd))
        finally:
            set_autostart(False, value_name=test_name)

    def test_windows_credential_manager_roundtrip(self):
        prefix = f"PoliteRabbit/ci_test_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        target = f"{prefix}/key"
        clean_env = dict(os.environ)
        clean_env.pop("POLITE_RABBIT_USE_MEMORY_CRED", None)
        clean_env["POLITE_RABBIT_TEST_TARGET_PREFIX"] = prefix
        with patch.dict(os.environ, clean_env, clear=True):
            # Guard: isolated live Windows test must refuse touching default/production credentials.
            with self.assertRaises(PermissionError):
                delete_secret(DEFAULT_CREDENTIAL_TARGET)
            with self.assertRaises(PermissionError):
                save_secret("should-not-write", target=DEFAULT_CREDENTIAL_TARGET)
            try:
                ref = save_secret("ci-wincred-secret-value", target=target)
                self.assertEqual(ref, f"wincred:{target}")
                self.assertEqual(load_secret(target), "ci-wincred-secret-value")
                delete_secret(target)
                self.assertEqual(load_secret(target), "")
            finally:
                delete_secret(target)


if __name__ == "__main__":
    unittest.main()
