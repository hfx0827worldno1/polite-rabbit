"""Persistent SQLite translation cache, aligned 1:1 with Mac TranslationCache."""
from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path

from .bubble_parser import strip_bidi
from .config import cache_db_path


def normalize_cache_text(text: str) -> str:
    stripped = strip_bidi(text)
    folded = unicodedata.normalize("NFC", stripped)
    return " ".join(folded.split())


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def make_cache_key(direction: str, source: str, model: str, prompt: str) -> str:
    preimage = f"{direction}|{normalize_cache_text(source)}|{model}|{prompt_hash(prompt)}"
    return hashlib.sha256(preimage.encode("utf-8")).hexdigest()


class PersistentTranslationCache:
    """Thread-safe SQLite WAL LRU cache within configured capacity (default 10,000 entries).

    Privacy minimization: stores SHA-256 key and translated output without persisting
    full raw source message text in plaintext.
    """

    def __init__(self, db_path: Path | str | None = None, capacity: int = 10_000):
        if capacity < 1:
            raise ValueError("缓存容量必须为正数。")
        self.db_path = Path(db_path) if db_path is not None else cache_db_path()
        self.capacity = capacity
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._bootstrap()

    def _bootstrap(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS translations (
                  cache_key TEXT PRIMARY KEY,
                  source_text TEXT NOT NULL,
                  translated_text TEXT NOT NULL,
                  direction TEXT NOT NULL,
                  model_name TEXT NOT NULL,
                  last_access INTEGER NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_translations_access ON translations(last_access);"
            )
            self._conn.commit()

    def lookup(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT translated_text FROM translations WHERE cache_key = ? LIMIT 1;",
                (key,),
            ).fetchone()
            if row is None:
                return None
            now_ms = int(time.time() * 1000)
            self._conn.execute(
                "UPDATE translations SET last_access = ? WHERE cache_key = ?;",
                (now_ms, key),
            )
            self._conn.commit()
            return str(row[0])

    def store(self, key: str, source: str, result: str, direction: str, model: str) -> None:
        now_ms = int(time.time() * 1000)
        source_digest = hashlib.sha256(normalize_cache_text(source).encode("utf-8")).hexdigest()[:16]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO translations (cache_key, source_text, translated_text, direction, model_name, last_access)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                  source_text = excluded.source_text,
                  translated_text = excluded.translated_text,
                  last_access = excluded.last_access;
                """,
                (key, f"sha256:{source_digest}", result, direction, model, now_ms),
            )
            self._evict_if_needed()
            self._conn.commit()

    def _evict_if_needed(self) -> None:
        count = self._conn.execute("SELECT COUNT(*) FROM translations;").fetchone()[0]
        extra = int(count) - self.capacity
        if extra <= 0:
            return
        self._conn.execute(
            """
            DELETE FROM translations WHERE cache_key IN (
              SELECT cache_key FROM translations ORDER BY last_access ASC LIMIT ?
            );
            """,
            (extra,),
        )

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM translations;").fetchone()
            return int(row[0]) if row else 0

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM translations;")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
