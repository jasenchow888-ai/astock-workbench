@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal
title A-Stock Workbench v1.10.4.6 - Quant Env Installer
set "PYTHONUTF8=1"
set "PYCMD="
if exist "%~dp0.quant_venv\Scripts\python.exe" (
  "%~dp0.quant_venv\Scripts\python.exe" -u "%~dp0scripts\install_quant_deps.py" %*
  set "RC=%ERRORLEVEL%"
  if "%RC%"=="0" (
    echo.
    pause
    exit /b 0
  )
)
py -3.12 -c "import sys" >nul 2>&1 && set "PYCMD=py -3.12"
if "%PYCMD%"=="" (py -3.11 -c "import sys" >nul 2>&1 && set "PYCMD=py -3.11")
if "%PYCMD%"=="" (py -3.13 -c "import sys" >nul 2>&1 && set "PYCMD=py -3.13")
if "%PYCMD%"=="" (py -3 -c "import sys" >nul 2>&1 && set "PYCMD=py -3")
if "%PYCMD%"=="" (python -c "import sys" >nul 2>&1 && set "PYCMD=python")
if "%PYCMD%"=="" (py -c "import sys" >nul 2>&1 && set "PYCMD=py")
if "%PYCMD%"=="" (
  echo [ERROR] Python 3.10-3.13 64-bit not found. Please install 64-bit Python 3.12.
  pause
  exit /b 1
)
%PYCMD% -u "%~dp0scripts\install_quant_deps.py" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  echo [FAILED] Quant setup or 4-model self-check failed with exit code %RC%.
  pause
  exit /b %RC%
)
pause
exit /b 0
