"""Translation service with persistent SQLite cache, in-flight dedup, and concurrency gate."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Callable

from .cache import PersistentTranslationCache, make_cache_key
from .config import Config, resolve_zh_prompt
from .gemini_client import GeminiClient


class TranslationCancelled(Exception):
    """Raised when a queued translation is cancelled before reaching the API."""
    pass


def contains_chinese(text: str) -> bool:
    # Match HotkeyPolicy.containsHan exactly, including its U+4E00–U+9FFF range.
    return any("\u4e00" <= character <= "\u9fff" for character in text)


def should_trigger(text: str, hotkey: str) -> bool:
    # The original composer policy leaves pure English unchanged for all hotkeys.
    return hotkey in ("smartTab", "Alt+Enter", "Alt+T") and bool(text.strip()) and contains_chinese(text)


class TranslationCache:
    """Bounded, memory-only LRU/TTL cache kept for backward compatibility and lightweight tests."""

    def __init__(self, maxsize: int = 128, ttl: float = 300, clock=time.monotonic):
        if maxsize < 1 or ttl <= 0:
            raise ValueError("缓存容量和有效期必须为正数。")
        self.maxsize, self.ttl, self.clock = maxsize, ttl, clock
        self._items = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            expires, value = item
            if self.clock() >= expires:
                del self._items[key]
                return None
            self._items.move_to_end(key)
            return value

    def put(self, key, value):
        with self._lock:
            self._items[key] = (self.clock() + self.ttl, value)
            self._items.move_to_end(key)
            while len(self._items) > self.maxsize:
                self._items.popitem(last=False)

    def clear(self):
        with self._lock:
            self._items.clear()


class _InflightSlot:
    def __init__(self):
        self.event = threading.Event()
        self.result: str | None = None
        self.error: BaseException | None = None


class Translator:
    def __init__(
        self,
        client=None,
        cache=None,
        *,
        persistent_cache: PersistentTranslationCache | None = None,
        max_concurrency: int = 2,
        throttle_seconds: float = 0.0,
    ):
        self.client = client if client is not None else GeminiClient()
        self.cache = cache if cache is not None else TranslationCache()
        self.persistent_cache = persistent_cache
        self._gate = threading.BoundedSemaphore(max(1, int(max_concurrency)))
        self._throttle_seconds = max(0.0, float(throttle_seconds))
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, _InflightSlot] = {}
        self.persistent_cache_read_error: str = ""
        self.persistent_cache_write_error: str = ""

    @property
    def persistent_cache_error(self) -> str:
        return self.persistent_cache_read_error or self.persistent_cache_write_error

    @persistent_cache_error.setter
    def persistent_cache_error(self, value: str) -> None:
        cleaned = value or ""
        if not cleaned:
            self.persistent_cache_read_error = ""
            self.persistent_cache_write_error = ""
        else:
            self.persistent_cache_read_error = cleaned

    @staticmethod
    def _check_cancel(should_cancel: Callable[[], bool] | None) -> None:
        if should_cancel is not None and should_cancel():
            raise TranslationCancelled("翻译已取消。")

    def translate(
        self,
        text: str,
        config: Config,
        direction: str | None = None,
        *,
        should_cancel: Callable[[], bool] | None = None,
    ) -> str:
        text = text.strip()
        if not text:
            return ""
        direction = direction or ("zh-en" if contains_chinese(text) else "en-zh")
        if direction not in ("zh-en", "en-zh"):
            raise ValueError("翻译方向不正确。")
        self._check_cancel(should_cancel)
        prompt = resolve_zh_prompt(config) if direction == "zh-en" else config.prompt_en_to_zh
        mem_key = (config.model, prompt, direction, text)
        disk_key = make_cache_key(direction, text, config.model, prompt)

        cached = self._lookup_caches(mem_key, disk_key)
        self._check_cancel(should_cancel)
        if cached is not None:
            return cached

        # In-flight deduplication: concurrent callers for the same sentence share one API request.
        while True:
            self._check_cancel(should_cancel)
            with self._inflight_lock:
                existing = self._inflight.get(disk_key)
                if existing is None:
                    slot = _InflightSlot()
                    self._inflight[disk_key] = slot
                    leader = True
                else:
                    slot = existing
                    leader = False

            if not leader:
                while not slot.event.wait(timeout=0.05):
                    self._check_cancel(should_cancel)
                if slot.error is not None:
                    if isinstance(slot.error, TranslationCancelled):
                        # Leader was cancelled; if we are still active, retry leadership.
                        self._check_cancel(should_cancel)
                        continue
                    raise slot.error
                return slot.result or ""

            try:
                self._check_cancel(should_cancel)
                cached = self._lookup_caches(mem_key, disk_key)
                self._check_cancel(should_cancel)
                if cached is not None:
                    slot.result = cached
                    return cached
                with self._gate:
                    self._check_cancel(should_cancel)
                    cached = self._lookup_caches(mem_key, disk_key)
                    self._check_cancel(should_cancel)
                    if cached is not None:
                        slot.result = cached
                        return cached
                    value = self.client.send(
                        api_key=config.api_key,
                        model=config.model,
                        system_prompt=prompt,
                        text=text,
                    )
                    self._store_caches(mem_key, disk_key, text, value, direction, config.model)
                    if self._throttle_seconds > 0 and not (should_cancel is not None and should_cancel()):
                        time.sleep(self._throttle_seconds)
                slot.result = value
                return value
            except BaseException as error:
                slot.error = error
                raise
            finally:
                slot.event.set()
                with self._inflight_lock:
                    if self._inflight.get(disk_key) is slot:
                        del self._inflight[disk_key]

    def _lookup_caches(self, mem_key, disk_key: str) -> str | None:
        if self.cache is not None:
            value = self.cache.get(mem_key)
            if value is not None:
                return value
        if self.persistent_cache is not None:
            try:
                value = self.persistent_cache.lookup(disk_key)
                self.persistent_cache_read_error = ""
            except Exception as error:
                self.persistent_cache_read_error = f"本地译文缓存读取异常：{error}"
                value = None
            if value is not None:
                if self.cache is not None:
                    self.cache.put(mem_key, value)
                return value
        return None

    def _store_caches(self, mem_key, disk_key: str, source: str, value: str, direction: str, model: str) -> None:
        if self.cache is not None:
            self.cache.put(mem_key, value)
        if self.persistent_cache is not None:
            try:
                self.persistent_cache.store(disk_key, source, value, direction, model)
                self.persistent_cache_write_error = ""
            except Exception as error:
                self.persistent_cache_write_error = f"本地译文缓存写入异常：{error}"
