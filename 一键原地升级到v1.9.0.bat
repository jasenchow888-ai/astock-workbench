@echo off
chcp 65001 >nul
cd /d "%~dp0"
title A-Stock Workbench v1.9.0 原地安全升级
echo ========================================================
echo   A股选股盯盘工作台 v1.9.0 原地覆盖升级工具
echo   1. 请先关闭正在运行的旧版黑色终端窗口
echo   2. 升级前会自动安全备份旧程序与数据库（失败自动回滚）
echo   3. 保留原有 D 盘永久数据目录、持仓、钉钉与定时任务
echo ========================================================
set PYCMD=
python -c "import sys" >nul 2>&1 && set PYCMD=python
if "%PYCMD%"=="" (py -3 -c "import sys" >nul 2>&1 && set PYCMD=py -3)
if "%PYCMD%"=="" (py -c "import sys" >nul 2>&1 && set PYCMD=py)
if "%PYCMD%"=="" (
  echo [ERROR] 未找到 Python，请先安装 Python 3.10+。
  pause
  exit /b 1
)
%PYCMD% -u upgrade_inplace.py %*
pause
