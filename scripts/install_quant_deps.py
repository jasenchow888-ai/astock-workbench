"""Cross-platform / Windows isolated quant dependency installer & 4-model smoke self-check (P0-3).

Invoked by `安装量化依赖.bat` (avoids all Windows CMD `>` redirection hazards):
1. Detects Python version & 64-bit architecture.
2. Reads `docs/reports/v11041/models/manifest.json` to lock manifest-compatible versions
   (`numpy`, `pandas`, `scikit-learn`, `lightgbm`) without breaking user's other Python environments.
3. Creates/reuses project-local isolated virtual environment `.quant_venv` (automatically picked up by `启动炒股工作台.bat`).
4. Installs core workbench deps + locked quant deps with explicit non-zero exit on failure.
5. Runs `model_inference.dependency_self_check(run_smoke_predict=True)` inside `.quant_venv` to prove
   all 4 models (`naive_persistence`, `ridge`, `gbr_l1`, `lightgbm_l1`) pass SHA-256 verification and
   execute a live smoke prediction.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

BASE_DIR = Path(__file__).resolve().parent.parent
MANIFEST_PATH = BASE_DIR / "docs" / "reports" / "v11041" / "models" / "manifest.json"
VENV_DIR = BASE_DIR / ".quant_venv"

MIRRORS = (
    ("清华镜像", ["-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--trusted-host", "pypi.tuna.tsinghua.edu.cn"]),
    ("阿里云镜像", ["-i", "https://mirrors.aliyun.com/pypi/simple/", "--trusted-host", "mirrors.aliyun.com"]),
    ("PyPI 官方源", []),
)


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def build_locked_specs(manifest_path: Path = MANIFEST_PATH) -> tuple[list[str], dict]:
    """Read manifest.json and build manifest-locked compatible package specs."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到模型包清单: {manifest_path}")
    man = json.loads(manifest_path.read_text(encoding="utf-8"))
    deps = man.get("dependencies") or {}

    def _minor_pin(pkg: str, ver: str | None, fallback: str) -> str:
        if not ver:
            return fallback
        parts = str(ver).split(".")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            maj, mn = int(parts[0]), int(parts[1])
            return f"{pkg}>={maj}.{mn}.0,<{maj}.{mn + 1}.0"
        return f"{pkg}=={ver}"

    # scikit-learn pickle requires exact minor-series compatibility (e.g. 1.8.x)
    specs = [
        "fastapi>=0.110,<1.0",
        "uvicorn>=0.27,<1.0",
        "requests>=2.31,<3.0",
        _minor_pin("numpy", deps.get("numpy"), "numpy>=2.0,<3.0"),
        _minor_pin("pandas", deps.get("pandas"), "pandas>=2.2,<3.0"),
        _minor_pin("scikit-learn", deps.get("scikit_learn"), "scikit-learn==1.8.0"),
        _minor_pin("lightgbm", deps.get("lightgbm"), "lightgbm>=4.5,<5.0"),
    ]
    return specs, man


def _run_pip_install(py_exe: Path, specs: list[str]) -> bool:
    for label, extra in MIRRORS:
        print(f"[安装] 尝试通过 {label} 安装锁定依赖...", flush=True)
        cmd = [str(py_exe), "-m", "pip", "install", "--prefer-binary", *specs, *extra]
        res = subprocess.run(cmd)
        if res.returncode == 0:
            return True
        print(f"[提示] {label} 安装失败(exit={res.returncode})，切换备用源...", flush=True)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check-only", action="store_true", help="仅执行环境与四模型自检，不安装")
    ap.add_argument("--venv-dir", default=str(VENV_DIR))
    args = ap.parse_args()

    py_ver = platform.python_version()
    arch = platform.machine()
    bits = platform.architecture()[0]
    print(f"[环境检测] 当前 Python: {py_ver} ({arch}, {bits}) @ {sys.executable}", flush=True)
    if sys.version_info < (3, 10):
        print("[失败] Python 版本低于 3.10，请先安装 Python 3.12 (64位)。", flush=True)
        return 1
    if bits != "64bit":
        print("[失败] 检测到非 64 位 Python，LightGBM/scikit-learn 需 64 位 Python。", flush=True)
        return 1

    specs, man = build_locked_specs(MANIFEST_PATH)
    tr_py = (man.get("dependencies") or {}).get("python", "")
    if tr_py and not py_ver.startswith(".".join(tr_py.split(".")[:2])):
        print(
            f"[提示] 模型包在 Python {tr_py} 训练，当前为 Python {py_ver}；将按 manifest 锁定次版本并在安装后执行四模型真实加载测试。",
            flush=True,
        )

    venv_dir = Path(args.venv_dir)
    vpy = _venv_python(venv_dir)

    if not args.check_only:
        if not vpy.is_file():
            print(f"[隔离环境] 正在创建工作台独立量化虚拟环境: {venv_dir}（不影响系统其他 Python 项目）...", flush=True)
            r_v = subprocess.run([sys.executable, "-m", "venv", str(venv_dir)])
            if r_v.returncode != 0 or not vpy.is_file():
                print("[失败] 创建独立虚拟环境 .quant_venv 失败，请确认 Python venv 模块可用。", flush=True)
                return 1
        print(f"[锁定清单] {specs}", flush=True)
        if not _run_pip_install(vpy, specs):
            print("[失败] 量化依赖安装失败，请检查网络/代理后重试。未安装成功时工作台将诚实降级为纯Python Ridge+基准。", flush=True)
            return 1

    target_py = vpy if vpy.is_file() else Path(sys.executable)
    print(f"\n[自检] 使用 {target_py} 执行 SHA-256 验签 + 四模型真实预测测试...", flush=True)
    code = (
        "import json, sys; "
        "from backend import model_inference as mi; "
        "res = mi.dependency_self_check(run_smoke_predict=True); "
        "print(json.dumps(res, ensure_ascii=False, indent=2)); "
        "sm = res.get('smoke_predict') or {}; "
        "ok = bool(res.get('ok') and res.get('json_sha_ok') and res.get('pkl_sha_ok') and res.get('advanced_models_ready') and sm.get('all_four_executed')); "
        "sys.exit(0 if ok else 2)"
    )
    chk = subprocess.run([str(target_py), "-c", code], cwd=str(BASE_DIR))
    if chk.returncode != 0:
        print("\n[失败] 四模型自检未全部通过！高级树模型未激活，请查看上方诊断信息。", flush=True)
        return chk.returncode
    print("\n[成功] 独立量化环境就绪：JSON/PKL 双验签通过，naive_persistence / ridge / gbr_l1 / lightgbm_l1 全部真实预测通过！", flush=True)
    print("[提示] 下次双击「启动炒股工作台.bat」时将自动使用此独立量化环境。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
