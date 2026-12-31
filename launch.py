"""Windows / 跨平台启动引导程序（仅依赖 Python 标准库，确保首次双击自动安装并稳定启动）"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import traceback

from backend.version import APP_VERSION

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

MIRRORS = [
    ("清华镜像", ["-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--trusted-host", "pypi.tuna.tsinghua.edu.cn"]),
    ("阿里云镜像", ["-i", "https://mirrors.aliyun.com/pypi/simple/", "--trusted-host", "mirrors.aliyun.com"]),
    ("官方源", []),
]


def has_pkg(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def install_packages(pkgs: list[str], required: bool = True) -> bool:
    timeout_args = ["--timeout", "15", "--retries", "1"] if not required else ["--timeout", "30"]
    for label, extra in MIRRORS:
        print(f"[自动安装] 正在通过 {label} 安装: {' '.join(pkgs)} ...", flush=True)
        cmd = [sys.executable, "-m", "pip", "install", *pkgs, *timeout_args, *extra]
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
    print(f"  A股一体化选股与盯盘工作台 v{APP_VERSION}（量化研究中心）", flush=True)
    print("========================================================", flush=True)

    # 1. 必装核心组件：fastapi + uvicorn
    missing_core = [p for p in ("fastapi", "uvicorn") if not has_pkg(p)]
    if missing_core:
        print("[首次运行] 检测到缺少核心网页组件，正在自动安装（约 15~30 秒）...", flush=True)
        if not install_packages(["fastapi", "uvicorn"], required=True):
            sys.exit(1)

    # 2. 可选组件：requests / akshare（仅尝试一次，避免每次启动被外网/代理卡住）
    flag_path = os.path.join(tempfile.gettempdir(), "astock_workbench_opt_pkgs_v190.flag")
    missing_opt = [p for p in ("requests", "akshare") if not has_pkg(p)]
    if missing_opt and not os.path.exists(flag_path):
        print(f"[提示] 正在补充安装可选行情组件 {' '.join(missing_opt)}（失败不影响正常打开）...", flush=True)
        install_packages(missing_opt, required=False)
        try:
            with open(flag_path, "w", encoding="utf-8") as f:
                f.write("checked\n")
        except Exception:
            pass

    print("\n[启动中] 正在启动本地工作台服务，待端口真正就绪后将自动打开浏览器...", flush=True)
    print("[提示] 使用期间请保持此黑色窗口开启（可最小化），关闭窗口即退出软件。\n", flush=True)

    try:
        sys.argv = [os.path.join(BASE_DIR, "app.py"), "--host", "127.0.0.1", "--port", "8765"]
        import app

        app.main()
    except Exception:
        print("\n[启动失败] 程序运行出现异常，请将下方完整报错截图发给我：", flush=True)
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
