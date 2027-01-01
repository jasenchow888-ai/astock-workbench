@echo off
chcp 65001 >nul
cd /d "%~dp0"
title A-Stock Workbench v1.10.4.5
set "PYCMD="
set "VENV_PY=%~dp0.quant_venv\Scripts\python.exe"
set "VENV_READY=%~dp0.quant_venv\.quant_ready.json"
if exist "%VENV_PY%" (
  if exist "%VENV_READY%" (
    echo [启动] 检测到 .quant_venv 及就绪标记，正在执行快速依赖与四模型自检...
    "%VENV_PY%" -u "%~dp0scripts\install_quant_deps.py" --verify-launcher --venv-dir "%~dp0.quant_venv"
    if not errorlevel 1 (
      echo [启动] .quant_venv 验证通过，优先使用独立量化环境启动...
      set "PYCMD="%VENV_PY%""
    ) else (
      echo [降级提示] .quant_venv 未通过完整依赖或四模型自检（可能依赖损坏或模型清单已更新），自动回退原系统 Python 启动！
      echo [降级提示] 回退后高级树模型将诚实降级为纯Python Ridge+现价基准，绝不影响原账本与永久数据目录。
    )
  ) else (
    echo [降级提示] 检测到未完成验签的 .quant_venv（缺少 .quant_ready.json，可能上次安装中断），拒绝优先启动并自动回退原系统 Python！
    echo [降级提示] 如需启用四模型，请重新运行「安装量化依赖.bat」直至显示全部自检通过。
  )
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
