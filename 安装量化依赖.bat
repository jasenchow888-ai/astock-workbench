@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal
title A股选股盯盘工作台 v1.10.4.4 量化依赖隔离安装与四模型自检
echo ============================================================
echo   A股选股与盯盘工作台 v1.10.4.4 — 量化依赖隔离安装与自检
echo ============================================================
echo.
echo 说明：
echo   1. 将在工作台目录创建独立隔离环境 .quant_venv，绝不破坏其他 Python 项目；
echo   2. 按模型包 manifest.json 锁定兼容版本，避免 CMD 符号转义与 PKL 版本冲突；
echo   3. 仅在完整依赖与四模型真实预测自检全部通过后写入 .quant_ready.json；
echo   4. 若安装中断或依赖损坏，「启动炒股工作台.bat」会自动回退原系统 Python 并显示降级原因。
echo.

set "PYCMD="
python -c "import sys" >nul 2>&1 && set "PYCMD=python"
if "%PYCMD%"=="" (py -3 -c "import sys" >nul 2>&1 && set "PYCMD=py -3")
if "%PYCMD%"=="" (py -c "import sys" >nul 2>&1 && set "PYCMD=py")
if "%PYCMD%"=="" (
    echo [失败] 未检测到 Python 3.10+，请先安装 64 位 Python 3.12 并勾选 Add python.exe to PATH。
    pause
    exit /b 1
)

%PYCMD% -u "%~dp0scripts\install_quant_deps.py"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
    echo [失败] 安装或四模型自检未通过（退出码 %RC%），请勿视作高级模型已激活。
    pause
    exit /b %RC%
)

echo [完成] 全部检查通过，请重启「启动炒股工作台.bat」使高级树模型生效。
pause
exit /b 0
