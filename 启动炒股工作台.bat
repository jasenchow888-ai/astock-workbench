@echo off
chcp 65001 >nul
cd /d "%~dp0"
title A-Stock Workbench
set PYCMD=
where python >nul 2>&1 && set PYCMD=python
if "%PYCMD%"=="" (where py >nul 2>&1 && set PYCMD=py)
if "%PYCMD%"=="" (
  echo [ERROR] Python not found in PATH. Please install Python 3.10+ and check Add python.exe to PATH.
  pause
  exit /b 1
)
%PYCMD% launch.py
echo.
pause
