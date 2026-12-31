@echo off
chcp 65001 >nul
cd /d "%~dp0"
title A-Stock Workbench v1.9.4 智能量化整合版原地安全升级
echo ========================================================
echo   A股选股盯盘工作台 v1.9.4 智能量化整合版原地覆盖升级工具
echo   1. 请先关闭正在运行的旧版黑色终端窗口
echo   2. 自动核对 D 盘数据库并校验账本 ID 与内容 SHA-256 哈希
echo   3. 保留原有全部持仓、预测记录、钉钉配置与定时任务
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
