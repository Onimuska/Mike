@echo off
rem Mike - the script reader. Usage: run.bat your_script.txt [extra args...]
setlocal

if ".%~1"=="" goto usage

rem Prefer this folder's own virtual environment if it exists.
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

"%PY%" "%~dp0mike.py" %*
pause
goto :eof

:usage
echo Usage: run.bat your_script.txt [-o outdir] [--voice "Name=voiceId"] [--list-voices]
pause
