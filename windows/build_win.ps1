# Build a single windowed exe. Run this on Windows.
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $MyInvocation.MyCommand.Path)

python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed --name PoliteRabbit-Win `
  --icon assets/polite_rabbit.ico `
  --add-data "assets;assets" `
  --hidden-import pystray `
  --hidden-import pystray._win32 `
  --hidden-import pynput.keyboard._win32 `
  --hidden-import pynput.mouse._win32 `
  --hidden-import PIL `
  --hidden-import pyperclip `
  --hidden-import edge_tts `
  --hidden-import aiohttp `
  --hidden-import sqlite3 `
  --collect-all edge_tts `
  main.py

$exe = Join-Path (Get-Location) 'dist\PoliteRabbit-Win.exe'
Write-Host "EXE=$exe"
$hash = (Get-FileHash -Path $exe -Algorithm SHA256).Hash.ToLower()
Set-Content -Path (Join-Path (Get-Location) 'dist\SHA256SUMS.txt') -Value "$hash  PoliteRabbit-Win.exe" -Encoding ascii
Write-Host "SHA256=$hash"
