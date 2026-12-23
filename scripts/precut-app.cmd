@echo off
setlocal
set "ROOT=%~dp0.."
if defined PYTHONPATH (set "PYTHONPATH=%ROOT%;%PYTHONPATH%") else (set "PYTHONPATH=%ROOT%")
set "PY=%PRECUT_PYTHON%"
if not defined PY if exist "%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" set "PY=%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if not defined PY set "PY=python"
if not defined PRECUT_FFMPEG if exist "%ROOT%\..\cutready\bin\ffmpeg.exe" set "PRECUT_FFMPEG=%ROOT%\..\cutready\bin\ffmpeg.exe"
if not defined PRECUT_FFPROBE if exist "%ROOT%\..\cutready\bin\ffprobe.exe" set "PRECUT_FFPROBE=%ROOT%\..\cutready\bin\ffprobe.exe"
"%PY%" -m precut app --open %*
exit /b %ERRORLEVEL%

