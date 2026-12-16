import io
import json
import os
import sys
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import unittest

from polite_rabbit.secret_store import restore_memory_store, snapshot_memory_store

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

from polite_rabbit.config import (
    BASE_URL,
    DEFAULT_MODEL,
    PROMPT_BUSINESS,
    PROMPT_EN_TO_ZH,
    PROMPT_SUPPORT,
    PROMPT_ZH_TO_EN,
    REQUEST_TIMEOUT,
    Config,
    apply_tone,
    config_from_form,
    load_config,
    prompt_for_tone,
    resolve_zh_prompt,
    save_config,
)
from polite_rabbit.speech import choose_voice, speak, speech_synthesis_options
from polite_rabbit.gemini_client import GeminiClient, GeminiError
from polite_rabbit.translator import TranslationCache, Translator, contains_chinese, should_trigger
from polite_rabbit.win_hook import scope_allows

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "original_defaults.json").read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body if isinstance(body, bytes) else body.encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.timeouts = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        self.timeouts.append(timeout)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        if status >= 400:
            payload = body if isinstance(body, bytes) else body.encode()
            raise urllib.error.HTTPError(request.full_url, status, "error", Message(), io.BytesIO(payload))
        return FakeResponse(status, body)


def ok_body(text='"没问题"'):
    return json.dumps({"candidates": [{"content": {"parts": [
        {"text": "hidden thought", "thought": True},
        {"text": text},
    ]}}]}).encode()


class PromptTests(unittest.TestCase):
    def test_prompts_match_original_swift_defaults(self):
        self.assertEqual(DEFAULT_MODEL, "gemini-3.5-flash-lite")
        self.assertEqual(BASE_URL, "https://generativelanguage.googleapis.com")
        self.assertEqual(REQUEST_TIMEOUT, 12)
        self.assertEqual(PROMPT_EN_TO_ZH, FIXTURE["values"]["PROMPT_EN_TO_ZH"])
        self.assertEqual(PROMPT_ZH_TO_EN, FIXTURE["values"]["PROMPT_ZH_TO_EN"])
        self.assertIn("大白话", PROMPT_EN_TO_ZH)
        self.assertIn("West Coast (California)", PROMPT_ZH_TO_EN)
        self.assertTrue(PROMPT_ZH_TO_EN.endswith("Output ONLY the English translation, with no quotes, labels, or explanations."))


class HotkeyPolicyTests(unittest.TestCase):
    def test_chinese_detection_and_smart_tab_boundary(self):
        self.assertFalse(contains_chinese(""))
        self.assertFalse(contains_chinese("hello, this is english"))
        self.assertTrue(contains_chinese("这个样品质感很好，我们周四之前能寄出"))
        self.assertTrue(contains_chinese("ok 好"))
        self.assertFalse(should_trigger("", "smartTab"))
        self.assertFalse(should_trigger("   ", "smartTab"))
        self.assertFalse(should_trigger("hello, this is english", "smartTab"))
        self.assertTrue(should_trigger("这个样品质感很好", "smartTab"))
        self.assertTrue(should_trigger("ok 好", "Alt+Enter"))
        self.assertFalse(should_trigger("Totally oven-safe.", "Alt+Enter"))
        self.assertFalse(should_trigger("Totally oven-safe.", "Alt+T"))
        self.assertTrue(should_trigger("这个样品", "Alt+T"))
        self.assertFalse(should_trigger("这个样品", "Alt+Q"))

    def test_scope_switch(self):
        self.assertTrue(scope_allows("whatsapp", "WhatsApp"))
        self.assertTrue(scope_allows("whatsapp", "WhatsApp", process_name=r"C:\Program Files\WindowsApps\WhatsApp.exe"))
        self.assertFalse(scope_allows("whatsapp", "WhatsApp - Google Chrome"))
        self.assertFalse(scope_allows("whatsapp", "WhatsApp", process_name="chrome.exe"))
        self.assertFalse(scope_allows("whatsapp", "WhatsApp", process_name="<unknown>"))
        self.assertFalse(scope_allows("whatsapp", "记事本"))
        self.assertTrue(scope_allows("global", "记事本"))


class GeminiTests(unittest.TestCase):
    def test_request_shape_skips_thought_and_legacy_budget(self):
        opener = FakeOpener([(200, ok_body())])
        text = GeminiClient(opener).send(api_key="unit-test-key", system_prompt=PROMPT_EN_TO_ZH,
                                         text="Please ship it", model=DEFAULT_MODEL)
        self.assertEqual(text, "没问题")
        request = opener.requests[0]
        self.assertEqual(opener.timeouts, [12])
        self.assertIn("/v1beta/models/gemini-3.5-flash-lite:generateContent", request.full_url)
        self.assertNotIn("unit-test-key", request.full_url)
        self.assertEqual(request.get_header("X-goog-api-key"), "unit-test-key")
        body = json.loads(request.data.decode())
        self.assertEqual(body["generationConfig"]["temperature"], 0.2)
        self.assertNotIn("thinkingConfig", body["generationConfig"])
        self.assertEqual(body["systemInstruction"]["parts"][0]["text"], PROMPT_EN_TO_ZH)

    def test_rate_limit_does_not_retry(self):
        opener = FakeOpener([(429, b'{"error":{"message":"rate"}}'), (200, ok_body())])
        with self.assertRaises(GeminiError) as caught:
            GeminiClient(opener).send("unit-test-key", "p", "hi")
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertEqual(len(opener.requests), 1)

    def test_unauthorized_and_region(self):
        invalid = FakeOpener([(401, b'{"error":{"message":"permission denied"}}')])
        with self.assertRaises(GeminiError) as caught:
            GeminiClient(invalid).send("unit-test-key", "p", "hi")
        self.assertEqual(caught.exception.code, "invalid_key")
        self.assertEqual(len(invalid.requests), 1)

        blocked = FakeOpener([(403, b'{"error":{"message":"User location is not supported"}}')])
        with self.assertRaises(GeminiError) as caught:
            GeminiClient(blocked).send("unit-test-key", "p", "hi")
        self.assertEqual(caught.exception.code, "region_blocked")

        bad_key = FakeOpener([(400, b'{"error":{"status":"INVALID_ARGUMENT","message":"API_KEY_INVALID"}}')])
        with self.assertRaises(GeminiError) as caught:
            GeminiClient(bad_key).send("unit-test-key", "p", "hi", model="gemini-2.5-flash")
        self.assertEqual(caught.exception.code, "invalid_key")
        self.assertEqual(len(bad_key.requests), 1)

    def test_legacy_model_retries_without_thinking_budget(self):
        opener = FakeOpener([
            (400, b'{"error":{"message":"thinking is not supported"}}'),
            (200, ok_body('"all good"')),
        ])
        text = GeminiClient(opener).send("unit-test-key", PROMPT_ZH_TO_EN, "好的", model="gemini-2.5-flash")
        self.assertEqual(text, "all good")
        first = json.loads(opener.requests[0].data.decode())
        second = json.loads(opener.requests[1].data.decode())
        self.assertEqual(first["generationConfig"]["thinkingConfig"], {"thinkingBudget": 0})
        self.assertNotIn("thinkingConfig", second["generationConfig"])

    def test_server_error_retries_once(self):
        opener = FakeOpener([(500, b'{"error":{"message":"down"}}'), (200, ok_body('"ok"'))])
        self.assertEqual(GeminiClient(opener).send("unit-test-key", "p", "hi"), "ok")
        self.assertEqual(len(opener.requests), 2)

        failed = FakeOpener([(500, b'{"error":{"message":"down"}}'), (502, b'{"error":{"message":"still"}}')])
        with self.assertRaises(GeminiError) as caught:
            GeminiClient(failed).send("unit-test-key", "p", "hi")
        self.assertEqual(caught.exception.code, "rejected")
        self.assertEqual(len(failed.requests), 2)

    def test_rejected_detail_redacts_keys(self):
        raw = json.dumps({"error": {"message": "bad AIzaSy0123456789abcdefKEY and AQ.abcdefghijklmnopqrstuvwxyz"}}).encode()
        opener = FakeOpener([(400, raw)])
        with self.assertRaises(GeminiError) as caught:
            GeminiClient(opener).send("unit-test-key", "p", "hi")
        message = str(caught.exception)
        self.assertNotIn("AIzaSy0123456789abcdefKEY", message)
        self.assertNotIn("AQ.abcdefghijklmnopqrstuvwxyz", message)
        self.assertIn("[REDACTED_KEY]", message)

    def test_timeout_retries_once(self):
        timeout = urllib.error.URLError(TimeoutError("timed out"))
        opener = FakeOpener([timeout, timeout])
        with self.assertRaises(GeminiError) as caught:
            GeminiClient(opener).send("unit-test-key", "p", "hi")
        self.assertEqual(caught.exception.code, "timeout")
        self.assertEqual(len(opener.requests), 2)


class CacheAndConfigTests(unittest.TestCase):
    def test_cache_hits_and_expires(self):
        clock = {"now": 0.0}
        cache = TranslationCache(maxsize=2, ttl=10, clock=lambda: clock["now"])
        cache.put("a", "1")
        cache.put("b", "2")
        cache.get("a")
        cache.put("c", "3")
        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("a"), "1")
        clock["now"] = 11
        self.assertIsNone(cache.get("a"))

        calls = []

        class FakeClient:
            def send(self, **kwargs):
                calls.append(kwargs["text"])
                return "译文"

        config = Config(api_key="unit-test-key")
        translator = Translator(client=FakeClient(), cache=TranslationCache())
        self.assertEqual(translator.translate("  hello  ", config), "译文")
        self.assertEqual(translator.translate("hello", config), "译文")
        self.assertEqual(calls, ["hello"])
        self.assertEqual(translator.translate("", config), "")
        self.assertEqual(calls, ["hello"])

    def test_config_roundtrip(self):
        import tempfile
        from pathlib import Path

        snap = snapshot_memory_store()
        self.addCleanup(restore_memory_store, snap)
        env_patch = patch.dict(os.environ, {"POLITE_RABBIT_USE_MEMORY_CRED": "1"})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        with tempfile.TemporaryDirectory() as missing_dir:
            missing = Path(missing_dir) / "missing.json"
            defaults = load_config(missing)
        self.assertEqual(defaults.model, DEFAULT_MODEL)
        self.assertEqual(defaults.prompt_zh_to_en, PROMPT_ZH_TO_EN)
        self.assertEqual(defaults.api_key, "")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            custom = Config(api_key="unit-test-key", model="gemini-3.5-flash-lite", hotkey="smartTab",
                            scope="global", prompt_en_to_zh="keep en", prompt_zh_to_en="keep zh")
            save_config(custom, path)
            loaded = load_config(path)
            self.assertEqual(loaded, custom)
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("api_key", stored)
            self.assertTrue(stored["api_key_ref"])
            self.assertEqual(stored["scope"], "global")
            self.assertEqual(stored["prompt_zh_to_en"], "keep zh")

        with self.assertRaises(ValueError):
            save_config(Config(hotkey="Ctrl+Enter"))

        with tempfile.TemporaryDirectory() as directory:
            legacy = Path(directory) / "legacy.json"
            legacy.write_text(json.dumps({"prompt_zh_to_en": "keep my wording", "model": DEFAULT_MODEL}), encoding="utf-8")
            restored = load_config(legacy)
        self.assertEqual(restored.tone, "custom")
        self.assertEqual(restored.custom_prompt_zh_to_en, "keep my wording")
        self.assertEqual(resolve_zh_prompt(restored), "keep my wording")


class ToneTests(unittest.TestCase):
    def test_presets_keep_california_default_and_custom_text(self):
        self.assertEqual(prompt_for_tone("california"), PROMPT_ZH_TO_EN)
        self.assertEqual(resolve_zh_prompt(Config()), PROMPT_ZH_TO_EN)
        self.assertIn("tracking numbers", PROMPT_BUSINESS)
        self.assertIn("product specs", PROMPT_BUSINESS)
        self.assertIn("TikTok Shop", PROMPT_SUPPORT)
        self.assertIn("empathy", PROMPT_SUPPORT)
        self.assertNotEqual(PROMPT_BUSINESS, PROMPT_ZH_TO_EN)
        self.assertNotEqual(PROMPT_SUPPORT, PROMPT_BUSINESS)

        custom = Config(tone="custom", prompt_zh_to_en="my own prompt", custom_prompt_zh_to_en="my own prompt")
        business = apply_tone(custom, "business")
        self.assertEqual(business.tone, "business")
        self.assertEqual(resolve_zh_prompt(business), PROMPT_BUSINESS)
        self.assertEqual(business.custom_prompt_zh_to_en, "my own prompt")
        restored = apply_tone(business, "custom")
        self.assertEqual(resolve_zh_prompt(restored), "my own prompt")

        support = apply_tone(Config(), "support")
        calls = []

        class FakeClient:
            def send(self, **kwargs):
                calls.append(kwargs["system_prompt"])
                return "Sounds good."

        Translator(client=FakeClient(), cache=TranslationCache()).translate("好的，下周寄出", support)
        self.assertEqual(calls, [PROMPT_SUPPORT])

        stale = Config(tone="business", prompt_zh_to_en=PROMPT_ZH_TO_EN)
        self.assertEqual(resolve_zh_prompt(stale), PROMPT_BUSINESS)

    def test_form_keeps_a_hand_edited_prompt(self):
        saved = config_from_form(
            Config(),
            api_key="",
            model=DEFAULT_MODEL,
            hotkey="Alt+Enter",
            scope="whatsapp",
            prompt_en_to_zh=PROMPT_EN_TO_ZH,
            edited_zh="please keep this wording",
            selected_tone="california",
        )
        self.assertEqual(saved.tone, "custom")
        self.assertEqual(resolve_zh_prompt(saved), "please keep this wording")
        switched = config_from_form(
            saved,
            api_key="",
            model=DEFAULT_MODEL,
            hotkey="Alt+Enter",
            scope="whatsapp",
            prompt_en_to_zh=PROMPT_EN_TO_ZH,
            edited_zh=PROMPT_BUSINESS,
            selected_tone="business",
        )
        self.assertEqual(switched.tone, "business")
        self.assertEqual(switched.custom_prompt_zh_to_en, "please keep this wording")


class SpeechTests(unittest.TestCase):
    def test_voice_choice_and_safe_fallback(self):
        self.assertEqual(choose_voice("Sounds good, I'll ship it Thursday."), "en-US-AriaNeural")
        self.assertEqual(choose_voice("好的，周四寄出"), "zh-CN-XiaoxiaoNeural")
        options = speech_synthesis_options("好的")
        self.assertEqual(options["lang"], "zh-CN")
        self.assertEqual(options["voiceURI"], "zh-CN-XiaoxiaoNeural")

        heard = {}

        def synthesize(text, voice):
            heard["synth"] = (text, voice)
            return b"audio"

        def play(audio):
            heard["audio"] = audio

        self.assertEqual(speak("all good", synthesizer=synthesize, player=play, fallback=lambda *_: None), "ok")
        self.assertEqual(heard["synth"][1], "en-US-AriaNeural")
        self.assertEqual(heard["audio"], b"audio")

        def fail(*_args, **_kwargs):
            raise RuntimeError("edge down")

        fallen = {}
        self.assertEqual(speak("你好", synthesizer=fail, player=play, fallback=lambda text, voice: fallen.setdefault("voice", voice)), "fallback")
        self.assertEqual(fallen["voice"], "zh-CN-XiaoxiaoNeural")
        self.assertEqual(speak("   ", synthesizer=fail, player=play, fallback=fail), "没有可朗读的文字")
        self.assertEqual(speak("hello", synthesizer=fail, player=play, fallback=fail), "朗读暂时不可用")


if __name__ == "__main__":
    unittest.main()
