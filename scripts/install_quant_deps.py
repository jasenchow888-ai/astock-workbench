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
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

BASE_DIR = Path(__file__).resolve().parent.parent
MANIFEST_PATH = BASE_DIR / "docs" / "reports" / "v11041" / "models" / "manifest.json"
VENV_DIR = BASE_DIR / ".quant_venv"
READY_MARKER_NAME = ".quant_ready.json"

MIRRORS = (
    ("清华镜像", ["-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--trusted-host", "pypi.tuna.tsinghua.edu.cn"]),
    ("阿里云镜像", ["-i", "https://mirrors.aliyun.com/pypi/simple/", "--trusted-host", "mirrors.aliyun.com"]),
    ("PyPI 官方源", []),
)


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def ready_marker_path(venv_dir: Path = VENV_DIR) -> Path:
    return Path(venv_dir) / READY_MARKER_NAME


def clear_ready_marker(venv_dir: Path = VENV_DIR) -> None:
    """Remove readiness marker before install or on any failure so partial/broken venv is NEVER launched."""
    p = ready_marker_path(venv_dir)
    try:
        if p.exists():
            p.unlink()
    except OSError:
        pass


def _manifest_sha256(manifest_path: Path = MANIFEST_PATH) -> str:
    if not manifest_path.is_file():
        return ""
    return hashlib.sha256(manifest_path.read_bytes()).hexdigest()


def write_ready_marker(venv_dir: Path, payload: dict) -> Path:
    p = ready_marker_path(venv_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return p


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


def _run_venv_self_check(target_py: Path, *, require_web_deps: bool = False) -> tuple[bool, str, dict]:
    """Run real SHA-256 + 4-model smoke prediction (and optional web dependency import check) inside target_py."""
    web_check = (
        "import fastapi, uvicorn, requests; " if require_web_deps else ""
    )
    code = (
        f"import json, sys; {web_check}"
        "from backend import model_inference as mi; "
        "res = mi.dependency_self_check(run_smoke_predict=True); "
        "print(json.dumps(res, ensure_ascii=False)); "
        "sm = res.get('smoke_predict') or {}; "
        "ok = bool(res.get('ok') and res.get('json_sha_ok') and res.get('pkl_sha_ok') "
        "and res.get('advanced_models_ready') and sm.get('all_four_executed')); "
        "sys.exit(0 if ok else 2)"
    )
    try:
        proc = subprocess.run(
            [str(target_py), "-c", code],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=90,
        )
    except Exception as exc:
        return False, f"自检执行异常: {type(exc).__name__}: {exc}", {}

    parsed: dict = {}
    out = (proc.stdout or "").strip()
    if out:
        try:
            parsed = json.loads(out.splitlines()[-1] if not out.startswith("{") else out)
        except Exception:
            try:
                parsed = json.loads(out)
            except Exception:
                parsed = {}
    if proc.returncode != 0:
        err_tail = ((proc.stderr or "").strip().splitlines() or ["自检未通过"])[-1]
        return False, f"exit={proc.returncode}: {err_tail}", parsed
    return True, "ok", parsed


def verify_quant_venv_for_launcher(
    venv_dir: Path = VENV_DIR,
    *,
    manifest_path: Path = MANIFEST_PATH,
    require_web_deps: bool = True,
) -> dict:
    """v1.10.4.3 Item 6: Strict launcher gate before choosing `.quant_venv`.

    Returns `usable=True` ONLY when:
    1. `.quant_venv` Python binary exists;
    2. `.quant_venv/.quant_ready.json` exists, parses cleanly, has `ready=True` & `all_four_executed=True`;
    3. Marker `manifest_sha256` matches current `manifest.json` SHA-256;
    4. Live subprocess check inside `.quant_venv` verifies core workbench deps + 4-model SHA-256 + smoke predict.
    Otherwise returns `usable=False` with an explicit degradation reason so launcher falls back to system Python!
    """
    vdir = Path(venv_dir)
    vpy = _venv_python(vdir)
    if not vpy.is_file():
        return {"usable": False, "reason_code": "venv_missing", "reason": f"未找到独立环境解释器: {vpy}"}

    marker = ready_marker_path(vdir)
    if not marker.is_file():
        return {
            "usable": False,
            "reason_code": "marker_missing",
            "reason": "未检测到 .quant_ready.json 就绪标记（上次安装可能中断或未通过完整自检），拒绝优先启动 .quant_venv",
        }
    try:
        mdata = json.loads(marker.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "usable": False,
            "reason_code": "marker_corrupt",
            "reason": f".quant_ready.json 损坏({type(exc).__name__})，已回退原系统 Python",
        }
    if not (isinstance(mdata, dict) and mdata.get("ready") is True and mdata.get("all_four_executed") is True):
        return {
            "usable": False,
            "reason_code": "marker_incomplete",
            "reason": ".quant_ready.json 标记未就绪（四模型自检未完成），已回退原系统 Python",
        }
    cur_sha = _manifest_sha256(manifest_path)
    if cur_sha and mdata.get("manifest_sha256") != cur_sha:
        return {
            "usable": False,
            "reason_code": "manifest_changed",
            "reason": "模型包 manifest.json 已变更，.quant_venv 需重新运行「安装量化依赖.bat」验签，暂回退原系统 Python",
        }

    ok, detail, self_chk = _run_venv_self_check(vpy, require_web_deps=require_web_deps)
    if not ok:
        return {
            "usable": False,
            "reason_code": "venv_broken",
            "reason": f".quant_venv 运行自检失败({detail})，已自动回退原系统 Python 并降级为纯Python模型",
            "self_check": self_chk,
        }
    return {
        "usable": True,
        "reason_code": "ready",
        "reason": "独立量化环境 .quant_venv 完整依赖及四模型自检全部通过",
        "python": str(vpy),
        "marker": mdata,
        "self_check": self_chk,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check-only", action="store_true", help="仅执行环境与四模型自检，不安装")
    ap.add_argument("--verify-launcher", action="store_true", help="启动器预检：验证 .quant_ready.json 与独立环境完整性")
    ap.add_argument("--skip-web-check", action="store_true", help="仅在测试纯量化 venv 时跳过 fastapi/uvicorn 导入校验")
    ap.add_argument("--venv-dir", default=str(VENV_DIR))
    args = ap.parse_args()

    venv_dir = Path(args.venv_dir)
    if args.verify_launcher:
        res = verify_quant_venv_for_launcher(
            venv_dir, manifest_path=MANIFEST_PATH, require_web_deps=not args.skip_web_check
        )
        if res["usable"]:
            print(f"[就绪] {res['reason']}", flush=True)
            return 0
        print(f"[降级回退] {res['reason']}", flush=True)
        return 3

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

    vpy = _venv_python(venv_dir)

    if not args.check_only:
        # Item 6: Clear any previous ready marker BEFORE starting install so interrupted install is NEVER marked ready!
        clear_ready_marker(venv_dir)
        if not vpy.is_file():
            print(f"[隔离环境] 正在创建工作台独立量化虚拟环境: {venv_dir}（不影响系统其他 Python 项目）...", flush=True)
            r_v = subprocess.run([sys.executable, "-m", "venv", str(venv_dir)])
            if r_v.returncode != 0 or not vpy.is_file():
                clear_ready_marker(venv_dir)
                print("[失败] 创建独立虚拟环境 .quant_venv 失败，请确认 Python venv 模块可用。", flush=True)
                return 1
        print(f"[锁定清单] {specs}", flush=True)
        if not _run_pip_install(vpy, specs):
            clear_ready_marker(venv_dir)
            print("[失败] 量化依赖安装失败，请检查网络/代理后重试。未通过完整自检前，启动器将自动回退原系统 Python。", flush=True)
            return 1

    target_py = vpy if vpy.is_file() else Path(sys.executable)
    print(f"\n[自检] 使用 {target_py} 执行 SHA-256 验签 + 四模型真实预测测试...", flush=True)
    ok, detail, res_chk = _run_venv_self_check(target_py, require_web_deps=(not args.check_only and not args.skip_web_check))
    if res_chk:
        print(json.dumps(res_chk, ensure_ascii=False, indent=2), flush=True)
    if not ok:
        if not args.check_only:
            clear_ready_marker(venv_dir)
        print(f"\n[失败] 四模型或工作台依赖自检未全部通过({detail})！高级树模型未激活，启动器将自动回退原系统 Python。", flush=True)
        return 2

    if not args.check_only:
        write_ready_marker(
            venv_dir,
            {
                "ready": True,
                "verified_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
                "python_version": py_ver,
                "architecture": arch,
                "manifest_sha256": _manifest_sha256(MANIFEST_PATH),
                "model_bundle_version": str(man.get("model_bundle_version") or ""),
                "all_four_executed": True,
                "workbench_deps_ok": not args.skip_web_check,
            },
        )
    print("\n[成功] 独立量化环境就绪：JSON/PKL 双验签通过，naive_persistence / ridge / gbr_l1 / lightgbm_l1 全部真实预测通过！", flush=True)
    print("[提示] 下次双击「启动炒股工作台.bat」时将先验证 .quant_ready.json 与环境健康状态后自动使用此隔离环境。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
