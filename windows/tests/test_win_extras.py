import contextlib
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from polite_rabbit.app import (
    AppState,
    RabbitApp,
    _enable_dpi_awareness,
    acquire_single_instance,
    clamp_popup_position,
    resource_path,
    should_close_popup,
)
from polite_rabbit.config import apply_tone, load_config
from polite_rabbit.secret_store import restore_memory_store, snapshot_memory_store
from polite_rabbit.speech import is_speaking, local_speak, playback_cancelled, speak, stop_speaking
from polite_rabbit.win_hook import (
    ClipboardBackup,
    HotkeyService,
    build_clipboard_backup,
    collect_clipboard_snapshot,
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


class _Keys:
    class Key:
        ctrl = "ctrl"
        right = "right"
        tab = "tab"


class _Native:
    def __init__(self, items):
        self.items = items
        self.sequence_no = 3
        self.restores = []
        self.cleared = False

    def foreground(self):
        return 1, "WhatsApp"

    def down(self, _vk):
        return False

    def sequence(self):
        return self.sequence_no

    def snapshot(self):
        return build_clipboard_backup(self.items, sequence=self.sequence_no)

    def restore(self, snapshot, expected):
        if isinstance(snapshot, ClipboardBackup):
            if not snapshot.complete or (snapshot.had_content and not snapshot.items):
                return False
            items = list(snapshot.items)
            empty = not snapshot.had_content
        else:
            items = list(snapshot)
            empty = not items
        self.restores.append((items, expected))
        if self.sequence() != expected:
            return False
        if empty:
            self.cleared = True
        return True


class _Clipboard:
    def __init__(self, text, native):
        self.text = text
        self.native = native

    def paste(self):
        return self.text

    def copy(self, value):
        self.text = value
        self.native.sequence_no += 1


class _Controller:
    def __init__(self, native):
        self.native = native

    def pressed(self, _key):
        return contextlib.nullcontext()

    def press(self, key):
        if key == "c":
            self.native.sequence_no += 1

    def release(self, _key):
        return None

    def tap(self, _key):
        return None


def _run(items, text, action):
    native = _Native(items)
    config_holder = {}

    class _Translator:
        def translate(self, source, _config, direction=None):
            config_holder.setdefault("calls", []).append((source, direction))
            return "All good"

    service = HotkeyService(
        lambda: config_holder["config"],
        _Translator(),
        lambda result, source: config_holder.setdefault("results", []).append((result, source)),
        lambda message: config_holder.setdefault("errors", []).append(message),
        native=native,
        clipboard=_Clipboard(text, native),
        controller=_Controller(native),
        keyboard=_Keys,
    )
    from polite_rabbit.config import Config
    config_holder["config"] = Config()
    with patch("polite_rabbit.win_hook.time.sleep", lambda *_args, **_kwargs: None):
        service._busy.acquire()
        service._run(action, 1, 0, config_holder["config"])
    return native, config_holder


class ClipboardHotkeyTests(unittest.TestCase):
    def test_bitmap_formats_are_skipped(self):
        text = "你好".encode("utf-16-le") + b"\x00\x00"
        self.assertEqual(collect_clipboard_snapshot([(2, None), (13, text), (14, None)]), [(13, text)])
        self.assertEqual(collect_clipboard_snapshot([(2, None)]), [])
        huge = b"x" * (32 * 1024 * 1024 + 1)
        self.assertEqual(collect_clipboard_snapshot([(13, huge), (13, b"ok")]), [(13, b"ok")])

    def test_hotkeys_protect_unbacked_screenshot_and_restore_dib_screenshot(self):
        # 1. Convertible DIB screenshot + text: completes cleanly and restores both DIB & text.
        dib_mixed = [(2, None), (8, b"dib-image-payload"), (13, "hi".encode("utf-16-le") + b"\x00\x00")]
        native, bag = _run(dib_mixed, "Hello there", "read")
        self.assertEqual(bag.get("errors", []), [])
        self.assertEqual(bag.get("calls"), [("Hello there", "en-zh")])
        self.assertEqual(bag.get("results"), [("All good", "Hello there")])
        self.assertFalse(native.cleared)
        self.assertTrue(any(any(fmt == 8 for fmt, _ in snap) for snap, _exp in native.restores))

        native, bag = _run(dib_mixed, "你好", "rewrite")
        self.assertEqual(bag.get("errors", []), [])
        self.assertEqual(bag.get("calls"), [("你好", "zh-en")])
        self.assertFalse(native.cleared)
        self.assertTrue(any(any(fmt == 8 for fmt, _ in snap) for snap, _exp in native.restores))

        # 2. Unconvertible bitmap-only or mixed without DIB: abort before touching clipboard (0 screenshot loss).
        for unsafe_items in ([(2, None)], [(2, None), (13, "hi".encode("utf-16-le") + b"\x00\x00")]):
            native, bag = _run(unsafe_items, "你好", "rewrite")
            self.assertEqual(bag.get("calls", []), [])
            self.assertTrue(bag.get("errors"))
            self.assertFalse(native.cleared)
            self.assertEqual(native.restores, [])


class PopupGeometryTests(unittest.TestCase):
    def test_clamp_keeps_popup_inside_the_work_area(self):
        self.assertEqual(clamp_popup_position(100, 80, 380, 280, (0, 0, 1920, 1080)), (100, 80))
        x, y = clamp_popup_position(1800, 1000, 380, 280, (0, 0, 1920, 1080))
        self.assertLessEqual(x + 380, 1920 - 12)
        self.assertLessEqual(y + 280, 1080 - 12)
        x, y = clamp_popup_position(2000, 40, 380, 280, (1920, 0, 3840, 1080))
        self.assertGreaterEqual(x, 1920 + 12)
        self.assertLessEqual(x + 380, 3840 - 12)
        self.assertEqual(y, 40)
        self.assertFalse(should_close_popup(True, False))
        self.assertFalse(should_close_popup(False, True))
        self.assertTrue(should_close_popup(False, False))

    def test_dpi_and_singleton_do_not_open_a_window_here(self):
        _enable_dpi_awareness()
        self.assertTrue(acquire_single_instance())


class AppStateTests(unittest.TestCase):
    def setUp(self):
        snap = snapshot_memory_store()
        self.addCleanup(restore_memory_store, snap)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config_dir = patch.dict(
            os.environ,
            {
                "POLITE_RABBIT_CONFIG_DIR": folder.name,
                "POLITE_RABBIT_USE_MEMORY_CRED": "1",
            },
        )
        config_dir.start()
        self.addCleanup(config_dir.stop)
        self.config_file = Path(folder.name) / "config.json"
        self.state = AppState()

    def test_replace_writes_config_that_load_can_read(self):
        updated = replace(apply_tone(self.state.get(), "business"), api_key="unit-test-key")
        self.state.replace(updated)
        self.assertEqual(load_config(), updated)
        self.assertTrue(self.config_file.is_file())

    def test_successful_key_test_saves_key_and_model_in_main_thread_callback(self):
        app = Mock(state=self.state)
        key_var = Mock()
        key_var.get.return_value = "  unit-verified-key  "
        model_var = Mock()
        model_var.get.return_value = "  unit-verified-model  "

        with patch("polite_rabbit.app.threading.Thread") as thread:
            RabbitApp._test_key(app, key_var, model_var)
            thread.return_value.start.assert_called_once_with()
            thread.call_args.kwargs["target"]()

        app.client.send.assert_called_once_with(
            api_key="unit-verified-key", model="unit-verified-model",
            system_prompt="Reply with the single word OK.", text="ping",
        )
        self.assertFalse(self.config_file.exists())
        latest = apply_tone(self.state.get(), "support")
        self.state.replace(latest)
        app._post_ui.assert_called_once()
        (callback,) = app._post_ui.call_args.args
        callback()

        self.assertEqual(load_config(), replace(latest, api_key="unit-verified-key", model="unit-verified-model"))
        self.assertEqual(self.state.get(), load_config())
        app.status_var.set.assert_called_with("连接成功，已自动保存 Key")

    def test_settings_tone_saves_unsaved_key_and_model(self):
        app = Mock(state=self.state)
        key_var = Mock()
        key_var.get.return_value = "  unit-unsaved-key  "
        model_var = Mock()
        model_var.get.return_value = "  unit-new-model  "
        tone_var, zh_box = Mock(), Mock()
        previous = self.state.get()

        RabbitApp._use_settings_tone(app, "business", key_var, model_var, tone_var, zh_box)

        expected = replace(apply_tone(previous, "business"), api_key="unit-unsaved-key", model="unit-new-model")
        self.assertEqual(load_config(), expected)
        self.assertEqual(self.state.get(), expected)
        tone_var.set.assert_called_once_with("business")
        zh_box.insert.assert_called_once_with("1.0", expected.prompt_zh_to_en)


class SpeechControlTests(unittest.TestCase):
    def test_stop_button_can_interrupt(self):
        started = threading.Event()

        def player(_audio):
            started.set()
            while not playback_cancelled():
                time.sleep(0.01)

        box = {}
        thread = threading.Thread(
            target=lambda: box.setdefault(
                "note",
                speak("hello", synthesizer=lambda *_args: b"audio", player=player, fallback=lambda *_args: None),
            )
        )
        thread.start()
        self.assertTrue(started.wait(1))
        self.assertTrue(is_speaking())
        stop_speaking()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(box.get("note"), "stopped")
        self.assertFalse(is_speaking())

    def test_windows_powershell_is_created_without_a_console(self):
        proc = unittest.mock.Mock()
        proc.poll.return_value = 0
        proc.returncode = 0
        proc.wait.return_value = 0
        proc.stdin = unittest.mock.Mock()
        with patch("polite_rabbit.speech.sys.platform", "win32"), \
                patch("tempfile.mkstemp", side_effect=AssertionError("must not create temp file")), \
                patch("polite_rabbit.speech.subprocess.Popen", return_value=proc) as popen:
            local_speak("hello 世界", "en-US-AriaNeural")
        flags = popen.call_args.kwargs["creationflags"]
        self.assertEqual(flags & 0x08000000, 0x08000000)
        self.assertEqual(popen.call_args.args[0][0], "powershell")
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.PIPE)
        proc.stdin.write.assert_called_once_with("hello 世界".encode("utf-8"))
        proc.stdin.close.assert_called_once_with()


class IconTests(unittest.TestCase):
    def test_rabbit_icon_is_a_real_ico(self):
        path = Path(resource_path("assets/polite_rabbit.ico"))
        data = path.read_bytes()
        self.assertEqual(data[:4], b"\x00\x00\x01\x00")
        count = struct.unpack_from("<H", data, 4)[0]
        self.assertEqual(count, 6)
        self.assertGreater(path.stat().st_size, 1000)
        png = Path(resource_path("assets/polite_rabbit_64.png"))
        self.assertTrue(png.is_file())
        self.assertEqual(png.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
