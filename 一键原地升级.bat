@echo off
chcp 65001 >nul
cd /d "%~dp0"
title A-Stock Workbench v1.10.4.4 原地安全升级
echo ========================================================
echo   A股选股盯盘工作台 v1.10.4.4 原地覆盖升级工具
echo   1. 请先关闭正在运行的旧版黑色终端窗口
echo   2. 输入平时启动工作台的旧程序目录
echo   3. 自动备份并校验原账本（保留永久数据目录与历史成交）
echo ========================================================
set PYCMD=
where python >nul 2>&1 && set PYCMD=python
if "%PYCMD%"=="" (where py >nul 2>&1 && set PYCMD=py)
if "%PYCMD%"=="" (
  echo [ERROR] 未找到 Python，请先安装 Python 3.10+。
  pause
  exit /b 1
)
%PYCMD% upgrade_inplace.py %*
pause
