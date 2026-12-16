"""Windows startup registry helper (HKCU\\...\\Run). Safe to import on macOS/Linux."""
from __future__ import annotations

import sys
from pathlib import Path

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "PoliteRabbit"


def build_startup_command(
    *,
    frozen: bool | None = None,
    executable: str | None = None,
    entry_script: Path | str | None = None,
) -> str:
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    exe = executable or sys.executable
    if is_frozen:
        return f'"{exe}"'
    python_path = Path(exe)
    if python_path.name.lower() == "python.exe":
        pythonw = python_path.with_name("pythonw.exe")
        if pythonw.is_file():
            exe = str(pythonw)
    script = Path(entry_script) if entry_script is not None else Path(__file__).resolve().parent.parent / "main.py"
    return f'"{exe}" "{script}"'


def _normalize_command(cmd: str) -> str:
    return " ".join((cmd or "").strip().split()).casefold()


def read_autostart_command(value_name: str = APP_VALUE_NAME) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, value_name)
            return str(value).strip()
    except (FileNotFoundError, OSError):
        return ""


def is_autostart_enabled(value_name: str = APP_VALUE_NAME, *, expected_command: str | None = None) -> bool:
    if sys.platform != "win32":
        return False
    stored = read_autostart_command(value_name)
    if not stored:
        return False
    expected = expected_command if expected_command is not None else build_startup_command()
    return _normalize_command(stored) == _normalize_command(expected)


def set_autostart(enabled: bool, value_name: str = APP_VALUE_NAME, command: str | None = None) -> bool:
    """Enable or disable HKCU startup registration on Windows. Returns actual resulting state."""
    if sys.platform != "win32":
        return False
    import winreg

    cmd = command or build_startup_command()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH) as key:
        if enabled:
            winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, cmd)
            return is_autostart_enabled(value_name, expected_command=cmd)
        try:
            winreg.DeleteValue(key, value_name)
        except FileNotFoundError:
            pass
        return False
