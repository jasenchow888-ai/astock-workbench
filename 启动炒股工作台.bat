@echo off
chcp 65001 >nul
cd /d "%~dp0"
title A股一体化选股与盯盘工作台

echo ========================================================
echo   A股一体化选股与盯盘工作台（浅色个人版）
echo ========================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 Python！请先安装 Python 3.10+ 并勾选 Add python.exe to PATH。
    echo 下载地址: https://www.python.org/downloads/
    pause
    exit /b 1
)

python -c "import fastapi, uvicorn" >nul 2>nul
if errorlevel 1 (
    echo [首次运行] 正在自动安装运行所需组件（使用国内清华镜像，约 20 秒）...
    python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
)

echo.
echo [启动中] 浏览器将自动打开工作台界面...
echo [提示] 使用期间请保持此黑色窗口开启（可最小化），关闭即退出软件。
echo.
python app.py --host 127.0.0.1 --port 8765
pause
