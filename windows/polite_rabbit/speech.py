"""Neural read-aloud. edge-tts is optional; failure never raises to the UI."""
from __future__ import annotations

import subprocess
import sys
import threading

from .translator import contains_chinese

VOICE_EN = "en-US-AriaNeural"
VOICE_ZH = "zh-CN-XiaoxiaoNeural"
_BUSY = threading.Lock()
_STATE = {"generation": 0, "active": 0, "playing": False, "proc": None}


def is_speaking() -> bool:
    return _STATE["playing"]


def playback_cancelled() -> bool:
    return _STATE["generation"] != _STATE["active"]


def hidden_process_kwargs() -> dict:
    if sys.platform != "win32":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def stop_speaking() -> None:
    _STATE["generation"] += 1
    proc = _STATE.get("proc")
    _STATE["proc"] = None
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
    if sys.platform == "win32":
        try:
            _mci("stop polite_rabbit_voice")
            _mci("close polite_rabbit_voice")
        except Exception:
            pass


def _mci(command: str) -> None:
    import ctypes

    winmm = ctypes.WinDLL("winmm")
    winmm.mciSendStringW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
    winmm.mciSendStringW.restype = ctypes.c_uint
    error = winmm.mciSendStringW(command, None, 0, None)
    if error:
        raise RuntimeError(f"mci {error}")


def choose_voice(text: str) -> str:
    return VOICE_ZH if contains_chinese(text) else VOICE_EN


def speech_synthesis_options(text: str) -> dict:
    """Browser fallback payload. A Chrome host can pass this to speechSynthesis."""
    voice = choose_voice(text)
    return {
        "text": text.strip(),
        "lang": "zh-CN" if voice == VOICE_ZH else "en-US",
        "voiceURI": voice,
        "rate": 1,
    }


def edge_synthesize(text: str, voice: str) -> bytes:
    import asyncio
    import edge_tts

    async def _run() -> bytes:
        communicate = edge_tts.Communicate(text, voice)
        chunks = []
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                chunks.append(chunk["data"])
        return b"".join(chunks)

    audio = asyncio.run(_run())
    if not audio:
        raise RuntimeError("empty audio")
    return audio


def play_audio(audio: bytes) -> None:
    import os
    import tempfile
    from pathlib import Path

    if not audio:
        raise RuntimeError("empty audio")
    descriptor, path = tempfile.mkstemp(suffix=".mp3")
    os.close(descriptor)
    try:
        Path(path).write_bytes(audio)
        if sys.platform == "win32":
            _play_windows(path)
        elif sys.platform == "darwin":
            subprocess.run(["afplay", path], check=True, timeout=180)
        else:
            subprocess.run(["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", path], check=True, timeout=180, **hidden_process_kwargs())
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def local_speak(text: str, voice: str) -> None:
    """Last-resort on-device voice using in-memory stdin pipe (zero temp files on disk)."""
    del voice
    if sys.platform == "darwin":
        subprocess.run(["say", text], check=True, timeout=180)
        return
    if sys.platform != "win32":
        raise RuntimeError("no local voice")
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
        "$t = [Console]::In.ReadToEnd(); "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.Speak($t)"
    )
    proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-Command", script],
        stdin=subprocess.PIPE,
        **hidden_process_kwargs(),
    )
    _STATE["proc"] = proc
    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(text.encode("utf-8"))
                proc.stdin.close()
            except OSError:
                pass
        while proc.poll() is None:
            if playback_cancelled():
                proc.terminate()
                break
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                continue
        if proc.returncode not in (0, None) and not playback_cancelled():
            raise RuntimeError("local voice failed")
    finally:
        if _STATE.get("proc") is proc:
            _STATE["proc"] = None


def _play_windows(path: str) -> None:
    import ctypes
    import time

    winmm = ctypes.WinDLL("winmm")
    winmm.mciSendStringW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
    winmm.mciSendStringW.restype = ctypes.c_uint
    alias = "polite_rabbit_voice"

    def mci(command: str) -> None:
        error = winmm.mciSendStringW(command, None, 0, None)
        if error:
            raise RuntimeError(f"mci {error}")

    safe = path.replace('"', "")
    try:
        mci(f'open "{safe}" type mpegvideo alias {alias}')
        mci(f"play {alias}")
        while True:
            if playback_cancelled():
                try:
                    mci(f"stop {alias}")
                except Exception:
                    pass
                return
            status = ctypes.create_unicode_buffer(32)
            winmm.mciSendStringW(f"status {alias} mode", status, 32, None)
            if status.value.lower() != "playing":
                return
            time.sleep(0.05)
    finally:
        try:
            mci(f"close {alias}")
        except Exception:
            pass


def speak(text: str, synthesizer=None, player=None, fallback=None) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return "没有可朗读的文字"
    if not _BUSY.acquire(blocking=False):
        return "正在朗读"
    generation = _STATE["generation"]
    _STATE["active"] = generation
    _STATE["playing"] = True
    try:
        voice = choose_voice(cleaned)
        try:
            audio = (synthesizer or edge_synthesize)(cleaned, voice)
            if playback_cancelled():
                return "stopped"
            (player or play_audio)(audio)
            if playback_cancelled():
                return "stopped"
            return "ok"
        except Exception:
            if playback_cancelled():
                return "stopped"
            try:
                (fallback or local_speak)(cleaned, voice)
                if playback_cancelled():
                    return "stopped"
                return "fallback"
            except Exception:
                if playback_cancelled():
                    return "stopped"
                return "朗读暂时不可用"
    finally:
        if _STATE["active"] == generation:
            _STATE["playing"] = False
        _BUSY.release()
