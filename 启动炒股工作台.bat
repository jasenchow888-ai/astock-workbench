@echo off
chcp 65001 >nul
cd /d "%~dp0"
title A-Stock Workbench v1.10.0
set PYCMD=
python -c "import sys" >nul 2>&1 && set PYCMD=python
if "%PYCMD%"=="" (py -3 -c "import sys" >nul 2>&1 && set PYCMD=py -3)
if "%PYCMD%"=="" (py -c "import sys" >nul 2>&1 && set PYCMD=py)
if "%PYCMD%"=="" (
  echo [ERROR] Python 3.10+ not found. Please install Python and check Add python.exe to PATH.
  pause
  exit /b 1
)
%PYCMD% -u launch.py
echo.
pause
