@echo off
rem Mike - the full web interface. Opens http://127.0.0.1:8080 in your browser.
setlocal

if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY=%~dp0.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

rem ffmpeg is needed for the echo effect and stitching lines together.
where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo WARNING: ffmpeg not found on PATH. The hollow-echo effect and the
    echo combined file will not work. Install it with: winget install Gyan.FFmpeg
)

"%PY%" "%~dp0mike_web.py"
pause
