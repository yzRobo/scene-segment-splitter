@echo off
REM run_gui.bat - Launch the Scene Segment Splitter GUI on Windows.
setlocal EnableDelayedExpansion
title Scene Segment Splitter - GUI

REM Always run from the folder this script lives in.
cd /d "%~dp0"

REM Pick an interpreter: project venv first, then system python.
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

echo Checking Python...
"%PY%" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python 3.10 or newer is not installed or not on PATH.
    echo Install it from https://www.python.org/ and tick "Add Python to PATH".
    pause
    exit /b 1
)

REM Create the working folders if missing.
for %%D in (input_videos output_videos configs logs episode_lists) do (
    if not exist "%%D" mkdir "%%D"
)

REM Install the optional modern theme if it is missing.
"%PY%" -c "import sv_ttk" >nul 2>&1
if errorlevel 1 (
    echo Installing the interface theme...
    "%PY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt >nul 2>&1
)

REM ffmpeg / ffprobe / mkvmerge are downloaded automatically on first launch
REM (see bootstrap.py); no manual setup needed.

echo Launching Scene Segment Splitter...
set "SSS_LAUNCHER=bat"
REM An update may replace this file while it runs. cmd reads a ( ) block as a
REM whole before running it, so everything from here on must stay inside it.
(
    "%PY%" scene_splitter.py
    if !errorlevel! equ 42 (
        REM Without "call" this hands over to the updated file for good.
        "%~f0"
    ) else if !errorlevel! neq 0 (
        echo.
        echo The application exited with an error. Check the logs\ folder.
        pause
    )
    exit /b
)
