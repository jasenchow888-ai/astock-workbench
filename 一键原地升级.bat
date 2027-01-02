@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal
title A-Stock Workbench v1.10.4.6 - Safe In-Place Upgrade
set "PYTHONUTF8=1"
set "PYCMD="
py -3.12 -c "import sys" >nul 2>&1 && set "PYCMD=py -3.12"
if "%PYCMD%"=="" (py -3 -c "import sys" >nul 2>&1 && set "PYCMD=py -3")
if "%PYCMD%"=="" (python -c "import sys" >nul 2>&1 && set "PYCMD=python")
if "%PYCMD%"=="" (py -c "import sys" >nul 2>&1 && set "PYCMD=py")
if "%PYCMD%"=="" (
  echo [ERROR] Python 3.10+ not found. Please install Python 3.12 64-bit.
  pause
  exit /b 1
)
%PYCMD% -u "%~dp0upgrade_inplace.py" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  echo [FAILED] Upgrade exited with code %RC%. Original ledger and backups were preserved.
)
pause
exit /b %RC%
