@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal
title A-Stock Workbench v1.10.4.6
set "PYTHONUTF8=1"
set "PYCMD="
set "VENV_PY=%~dp0.quant_venv\Scripts\python.exe"
set "VENV_READY=%~dp0.quant_venv\.quant_ready.json"
if exist "%VENV_PY%" (
  if exist "%VENV_READY%" (
    echo [BOOT] Verifying isolated .quant_venv and 4-model self-check...
    "%VENV_PY%" -u "%~dp0scripts\install_quant_deps.py" --verify-launcher --venv-dir "%~dp0.quant_venv"
    if not errorlevel 1 (
      echo [BOOT] .quant_venv verified OK. Launching with isolated quant Python...
      set "PYCMD="%VENV_PY%""
    ) else (
      echo [FALLBACK] .quant_venv verification failed. Falling back to system Python...
    )
  ) else (
    echo [FALLBACK] .quant_venv missing .quant_ready.json. Falling back to system Python...
  )
)
if "%PYCMD%"=="" (py -3.12 -c "import sys" >nul 2>&1 && set "PYCMD=py -3.12")
if "%PYCMD%"=="" (python -c "import sys" >nul 2>&1 && set "PYCMD=python")
if "%PYCMD%"=="" (py -3 -c "import sys" >nul 2>&1 && set "PYCMD=py -3")
if "%PYCMD%"=="" (py -c "import sys" >nul 2>&1 && set "PYCMD=py")
if "%PYCMD%"=="" (
  echo [ERROR] Python 3.10+ not found. Please install Python 3.12 64-bit.
  pause
  exit /b 1
)
%PYCMD% -u "%~dp0launch.py"
echo.
pause
