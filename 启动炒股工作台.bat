@echo off
chcp 65001 >nul
cd /d "%~dp0"
title A-Stock Workbench v1.10.4.2
set "PYCMD="
if exist "%~dp0.quant_venv\Scripts\python.exe" (
  echo [启动] 检测到工作台独立量化环境 .quant_venv，优先使用该解释器启动...
  set "PYCMD="%~dp0.quant_venv\Scripts\python.exe""
)
if "%PYCMD%"=="" (python -c "import sys" >nul 2>&1 && set "PYCMD=python")
if "%PYCMD%"=="" (py -3 -c "import sys" >nul 2>&1 && set "PYCMD=py -3")
if "%PYCMD%"=="" (py -c "import sys" >nul 2>&1 && set "PYCMD=py")
if "%PYCMD%"=="" (
  echo [ERROR] Python 3.10+ not found. Please install Python and check Add python.exe to PATH.
  pause
  exit /b 1
)
%PYCMD% -u launch.py
echo.
pause
