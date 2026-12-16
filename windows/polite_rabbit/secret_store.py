"""Windows Credential Manager secret store (pure stdlib ctypes, zero plaintext on disk).

On Windows: stores the Gemini API key in the native Windows Credential Manager
(`advapi32.dll` CredWriteW / CredReadW / CredDeleteW) under CRED_TYPE_GENERIC.
On non-Windows / unit tests: uses an isolated process-local keyring backend so
config.json NEVER persists plaintext API keys on any platform.
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
from ctypes import wintypes

IS_WINDOWS = sys.platform == "win32"

DEFAULT_CREDENTIAL_TARGET = "PoliteRabbit/gemini-api-key"
CRED_REF_PREFIX = "wincred:"

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168

_MEM_LOCK = threading.Lock()
_MEM_STORE: dict[str, str] = {}


def make_credential_ref(target: str = DEFAULT_CREDENTIAL_TARGET) -> str:
    return f"{CRED_REF_PREFIX}{target}"


def target_from_ref(ref: str | None) -> str:
    if ref and ref.startswith(CRED_REF_PREFIX):
        cleaned = ref[len(CRED_REF_PREFIX):].strip()
        if cleaned:
            return cleaned
    return DEFAULT_CREDENTIAL_TARGET


def _use_memory_backend() -> bool:
    if os.environ.get("POLITE_RABBIT_USE_MEMORY_CRED") == "1":
        return True
    return not IS_WINDOWS


def _assert_native_target_allowed(target: str) -> None:
    """Guard native Windows Credential Manager access when running isolated tests."""
    prefix = os.environ.get("POLITE_RABBIT_TEST_TARGET_PREFIX", "")
    if prefix and not target.startswith(prefix):
        raise PermissionError(f"测试隔离模式禁止访问非测试凭据目标：{target}")


if IS_WINDOWS:
    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", _FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    _advapi32.CredWriteW.restype = wintypes.BOOL
    _advapi32.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
    _advapi32.CredReadW.restype = wintypes.BOOL
    _advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _advapi32.CredDeleteW.restype = wintypes.BOOL
    _advapi32.CredFree.argtypes = [ctypes.c_void_p]
    _advapi32.CredFree.restype = None


def save_secret(secret: str, target: str = DEFAULT_CREDENTIAL_TARGET) -> str:
    """Save secret to Windows Credential Manager and verify readback. Returns credential ref."""
    cleaned = (secret or "").strip()
    if "\r" in cleaned or "\n" in cleaned:
        raise ValueError("API Key 不能含换行。")
    if not cleaned:
        delete_secret(target)
        return ""
    if _use_memory_backend():
        with _MEM_LOCK:
            _MEM_STORE[target] = cleaned
        return make_credential_ref(target)

    _assert_native_target_allowed(target)
    blob = cleaned.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = _CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.Comment = "PoliteRabbit Gemini API Key"
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = buf
    cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = "PoliteRabbit"
    if not _advapi32.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise OSError(f"Windows 凭据管理器写入失败（错误码 {err}）。")
    try:
        verified = load_secret(target)
        if verified != cleaned:
            raise OSError("Windows 凭据管理器写入后回读校验不一致。")
    except BaseException:
        try:
            delete_secret(target)
        except OSError:
            pass
        raise
    return make_credential_ref(target)


def load_secret(target: str = DEFAULT_CREDENTIAL_TARGET) -> str:
    """Read secret from Windows Credential Manager. Returns '' if absent."""
    if _use_memory_backend():
        with _MEM_LOCK:
            return _MEM_STORE.get(target, "")
    _assert_native_target_allowed(target)
    ptr = ctypes.POINTER(_CREDENTIALW)()
    if not _advapi32.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        err = ctypes.get_last_error()
        if err == _ERROR_NOT_FOUND:
            return ""
        raise OSError(f"Windows 凭据管理器读取失败（错误码 {err}）。")
    try:
        cred = ptr.contents
        size = int(cred.CredentialBlobSize)
        if not size or not cred.CredentialBlob:
            return ""
        raw = bytes(ctypes.string_at(cred.CredentialBlob, size))
        return raw.decode("utf-16-le", errors="strict").strip()
    finally:
        _advapi32.CredFree(ptr)


def delete_secret(target: str = DEFAULT_CREDENTIAL_TARGET) -> None:
    """Remove secret from Windows Credential Manager (no-op if already absent)."""
    if _use_memory_backend():
        with _MEM_LOCK:
            _MEM_STORE.pop(target, None)
        return
    _assert_native_target_allowed(target)
    if not _advapi32.CredDeleteW(target, _CRED_TYPE_GENERIC, 0):
        err = ctypes.get_last_error()
        if err != _ERROR_NOT_FOUND:
            raise OSError(f"Windows 凭据管理器删除失败（错误码 {err}）。")


def clear_memory_store() -> None:
    """Helper for unit tests running with the in-memory credential backend."""
    with _MEM_LOCK:
        _MEM_STORE.clear()


def snapshot_memory_store() -> dict[str, str]:
    """Return a shallow copy of the in-memory credential store for test isolation."""
    with _MEM_LOCK:
        return dict(_MEM_STORE)


def restore_memory_store(snapshot: dict[str, str]) -> None:
    """Restore the in-memory credential store to a prior snapshot."""
    with _MEM_LOCK:
        _MEM_STORE.clear()
        _MEM_STORE.update(snapshot)


def list_memory_targets() -> tuple[str, ...]:
    """Return sorted target names currently stored in the in-memory backend."""
    with _MEM_LOCK:
        return tuple(sorted(_MEM_STORE.keys()))
