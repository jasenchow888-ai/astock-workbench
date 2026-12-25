"""Windows / 跨平台启动引导程序（仅依赖 Python 标准库，确保首次双击自动安装并启动）"""
import importlib.util
import os
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

MIRRORS = [
    ("清华镜像", ["-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--trusted-host", "pypi.tuna.tsinghua.edu.cn"]),
    ("阿里云镜像", ["-i", "https://mirrors.aliyun.com/pypi/simple/", "--trusted-host", "mirrors.aliyun.com"]),
    ("官方源", []),
]


def has_pkg(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def install_packages(pkgs: list[str], required: bool = True) -> bool:
    for label, extra in MIRRORS:
        print(f"[自动安装] 正在通过 {label} 安装: {' '.join(pkgs)} ...", flush=True)
        cmd = [sys.executable, "-m", "pip", "install", *pkgs, *extra]
        res = subprocess.run(cmd)
        if res.returncode == 0:
            return True
        print(f"[提示] {label} 安装未成功，尝试下一个源...", flush=True)
    if required:
        print("\n[错误] 必要依赖安装失败，请检查网络或代理设置后重试。", flush=True)
    return False


def main():
    os.chdir(BASE_DIR)
    print("========================================================", flush=True)
    print("  A股一体化选股与盯盘工作台（浅色个人版）", flush=True)
    print("========================================================", flush=True)

    # 1. 必装核心组件：fastapi + uvicorn
    missing_core = [p for p in ("fastapi", "uvicorn") if not has_pkg(p)]
    if missing_core:
        print("[首次运行] 检测到缺少核心网页组件，正在自动安装（约 15~30 秒）...", flush=True)
        if not install_packages(["fastapi", "uvicorn"], required=True):
            sys.exit(1)

    # 2. 可选全市场名单组件：akshare（若安装失败不影响软件正常启动）
    if not has_pkg("akshare"):
        print("[提示] 正在补充安装全市场行情组件 akshare（可选）...", flush=True)
        install_packages(["akshare"], required=False)

    print("\n[启动中] 正在启动本地工作台服务，浏览器将自动打开...", flush=True)
    print("[提示] 使用期间请保持此窗口开启（可最小化），关闭窗口即退出软件。\n", flush=True)

    sys.argv = [os.path.join(BASE_DIR, "app.py"), "--host", "127.0.0.1", "--port", "8765"]
    import app

    app.main()


if __name__ == "__main__":
    main()
