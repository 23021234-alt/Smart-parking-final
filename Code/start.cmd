@echo off
cd /d "%~dp0"
if defined PARK_PYTHON (
  "%PARK_PYTHON%" app.py
) else (
  python app.py
)
if errorlevel 1 pause

