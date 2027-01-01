@echo off
chcp 65001 >nul
setlocal
echo ============================================================
echo   A股选股与盯盘工作台 v1.10.4.1 — 量化模型依赖一键安装与自检
echo ============================================================
echo.
echo 本脚本用于安装可选树模型依赖 (numpy, scikit-learn, lightgbm, pandas)，
echo 以便在 Windows 本机激活 GBR_L1 与 LightGBM_L1 并行研究预测。
echo 若不安装，工作台仍可运行纯 Python Ridge 与现价基准模型（并明确显示原因）。
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10~3.12 并勾选 Add to PATH。
    pause
    exit /b 1
)

python -c "import sys; print('检测到 Python:', sys.version)"
echo.
echo 正在安装量化依赖（优先使用国内镜像源，失败自动回退官方源）...
python -m pip install --upgrade pip
python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple numpy>=1.26 pandas>=2.1 scikit-learn>=1.5 lightgbm>=4.3
if %errorlevel% neq 0 (
    echo [提示] 镜像源安装失败，尝试使用 PyPI 官方源重试...
    python -m pip install numpy>=1.26 pandas>=2.1 scikit-learn>=1.5 lightgbm>=4.3
)

echo.
echo 正在执行模型包完整性与依赖自检...
python -c "from backend import model_inference; import json; print(json.dumps(model_inference.dependency_self_check(), ensure_ascii=False, indent=2))"
echo.
echo 自检完成。按任意键关闭窗口。
pause >nul
