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


BINARY_WHEEL_PACKAGES = ("numpy", "pandas", "scikit-learn", "lightgbm")
SUPPORTED_MINOR_PREFERENCE = ((3, 12), (3, 11), (3, 13), (3, 10))


def _parse_major_minor(ver_str: str) -> tuple[int, int] | None:
    parts = [p for p in str(ver_str or "").strip().split(".") if p.isdigit()]
    if len(parts) >= 2:
        return int(parts[0]), int(parts[1])
    return None


def _is_py_compatible(major: int, minor: int, bits: str) -> tuple[bool, str]:
    if str(bits) != "64bit":
        return False, f"非 64 位解释器({bits})，LightGBM/scikit-learn 需要 64 位 Python"
    if (major, minor) < (3, 10):
        return False, f"Python {major}.{minor} 低于最低要求 3.10"
    if (major, minor) >= (3, 14):
        return False, f"Python {major}.{minor} 超出当前已验证预编译 wheel 范围(3.10~3.13)，缺乏兼容二进制轮子且禁止盲目源码编译"
    return True, "兼容 64 位解释器"


def probe_python_candidate(exe_path: str | Path) -> dict | None:
    """Safely probe a candidate Python executable for version, bits, and wheel compatibility."""
    p = Path(str(exe_path).strip().strip('"'))
    if not p.is_file():
        return None
    try:
        proc = subprocess.run(
            [str(p), "-c", "import json, platform, sys; print(json.dumps({'version': platform.python_version(), 'major': sys.version_info.major, 'minor': sys.version_info.minor, 'micro': sys.version_info.micro, 'bits': platform.architecture()[0], 'arch': platform.machine(), 'executable': sys.executable}))"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            return None
        info = json.loads((proc.stdout or "").strip().splitlines()[-1])
        ok, reason = _is_py_compatible(int(info["major"]), int(info["minor"]), str(info["bits"]))
        info["compatible"] = ok
        info["reason"] = reason
        return info
    except Exception:
        return None


def _enumerate_system_python_paths() -> list[str]:
    """Enumerate system Pythons including Windows Python Launcher (py -0p), uv/Astral CPython, and PATH."""
    import shutil as _shutil
    found: list[str] = []

    def _add(p: str | Path) -> None:
        s = str(p or "").strip().strip('"')
        if not s:
            return
        try:
            rp = str(Path(s).resolve()) if Path(s).exists() else s
        except Exception:
            rp = s
        if rp not in found and Path(s).is_file():
            found.append(rp)

    # 1. Windows Python Launcher (`py -0p`)
    if os.name == "nt" and _shutil.which("py"):
        try:
            r = subprocess.run(["py", "-0p"], capture_output=True, text=True, timeout=8)
            for line in (r.stdout or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                # Format: "-V:3.12 *        C:\Users\...\python.exe" or "-3.12-64       C:\..."
                parts = line.split(None, 1)
                if len(parts) == 2:
                    cand = parts[1].lstrip("*").strip()
                    if cand.lower().endswith(".exe"):
                        _add(cand)
        except Exception:
            pass

    # 2. uv / Astral CPython managed installs (Windows & POSIX)
    uv_roots: list[Path] = []
    for env_k in ("APPDATA", "LOCALAPPDATA"):
        ev = (os.environ.get(env_k) or "").strip()
        if ev:
            uv_roots.append(Path(ev) / "uv" / "python")
    uv_roots.append(Path.home() / ".local" / "share" / "uv" / "python")
    uv_roots.append(Path.home() / "AppData" / "Roaming" / "uv" / "python")
    for ur in uv_roots:
        if ur.is_dir():
            for pat in ("**/python.exe", "**/bin/python3", "**/bin/python"):
                for match in sorted(ur.glob(pat)):
                    _add(match)

    # Also query `uv python list` if uv is installed
    if _shutil.which("uv"):
        try:
            r = subprocess.run(["uv", "python", "list", "--only-installed"], capture_output=True, text=True, timeout=8)
            for line in (r.stdout or "").splitlines():
                toks = line.strip().split()
                if toks:
                    _add(toks[-1])
        except Exception:
            pass

    # 3. Standard Windows per-user & system install paths
    if os.name == "nt":
        la = (os.environ.get("LOCALAPPDATA") or "").strip()
        if la:
            py_root = Path(la) / "Programs" / "Python"
            if py_root.is_dir():
                for d in sorted(py_root.glob("Python3*")):
                    _add(d / "python.exe")
        for root_str in ("C:\\", "D:\\"):
            rp = Path(root_str)
            if rp.is_dir():
                for d in sorted(rp.glob("Python3*")):
                    _add(d / "python.exe")

    # 4. PATH binaries & current sys.executable
    for name in ("python3.12", "python3.11", "python3.13", "python3.10", "python3", "python"):
        w = _shutil.which(name)
        if w:
            _add(w)
    _add(sys.executable)
    return found


def select_best_python_for_quant(
    manifest_path: Path = MANIFEST_PATH,
    *,
    candidates_info: list[dict] | None = None,
) -> dict:
    """Rank discovered Python interpreters against manifest.json, preferring manifest-compatible 64-bit Python 3.12.

    NEVER blindly selects the highest Python version (e.g., 3.15.3) when compatible 3.12 exists!
    """
    preferred_minor = (3, 12)
    if manifest_path.is_file():
        try:
            man = json.loads(manifest_path.read_text(encoding="utf-8"))
            pm = _parse_major_minor((man.get("dependencies") or {}).get("python", ""))
            if pm:
                preferred_minor = pm
        except Exception:
            pass

    if candidates_info is None:
        probed: list[dict] = []
        for p in _enumerate_system_python_paths():
            if ".quant_venv" in p.replace("\\", "/").lower():
                continue
            info = probe_python_candidate(p)
            if info:
                probed.append(info)
    else:
        probed = []
        for raw in candidates_info:
            maj = int(raw.get("major") or 0)
            mn = int(raw.get("minor") or 0)
            bits = str(raw.get("bits") or "64bit")
            ok, reason = _is_py_compatible(maj, mn, bits)
            item = dict(raw)
            item["compatible"] = ok
            item["reason"] = reason
            probed.append(item)

    order = [preferred_minor] + [m for m in SUPPORTED_MINOR_PREFERENCE if m != preferred_minor]

    def _rank_key(item: dict) -> tuple[int, int, str]:
        mm = (int(item.get("major") or 0), int(item.get("minor") or 0))
        idx = order.index(mm) if mm in order else 99
        # Prefer higher patch within the SAME compatible minor (e.g., 3.12.14 over 3.12.1)
        return (idx, -int(item.get("micro") or 0), str(item.get("executable") or ""))

    compatible = sorted([x for x in probed if x.get("compatible")], key=_rank_key)
    rejected = [x for x in probed if not x.get("compatible")]
    return {
        "selected": compatible[0] if compatible else None,
        "compatible": compatible,
        "rejected": rejected,
        "preferred_minor": f"{preferred_minor[0]}.{preferred_minor[1]}",
    }


def _run_pip_install(py_exe: Path, specs: list[str]) -> tuple[bool, str]:
    """Install locked specs using prebuilt binary wheels ONLY for binary quant packages (never blind source compile!)."""
    only_bin_arg = "--only-binary=" + ",".join(BINARY_WHEEL_PACKAGES)
    last_err = ""
    for label, extra in MIRRORS:
        print(f"[安装] 尝试通过 {label} 安装锁定依赖（二进制包强制使用预编译 wheel）...", flush=True)
        cmd = [str(py_exe), "-m", "pip", "install", "--prefer-binary", only_bin_arg, *specs, *extra]
        res = subprocess.run(cmd)
        if res.returncode == 0:
            return True, "ok"
        last_err = f"{label} exit={res.returncode}"
        print(f"[提示] {label} 安装失败(exit={res.returncode})，切换备用源...", flush=True)
    return False, f"所有软件源均未能提供匹配的预编译 wheel 或网络不可达({last_err})，已停止安装并禁止盲目源码编译"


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
    """v1.10.4.3 / v1.10.4.6 Strict launcher gate before choosing `.quant_venv`.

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


MIN_FREE_DISK_MB = 800


def _check_free_disk_mb(target_dir: Path, min_mb: int = MIN_FREE_DISK_MB) -> tuple[bool, int]:
    """P0-06: Guard against disk-full mid-installation failures."""
    import shutil as _shutil
    probe = target_dir if target_dir.exists() else target_dir.parent
    try:
        usage = _shutil.disk_usage(str(probe))
        free_mb = int(usage.free // (1024 * 1024))
        return free_mb >= int(min_mb), free_mb
    except OSError:
        return True, -1


def _venv_interpreter_matches(venv_py: Path, expected_major: int, expected_minor: int) -> tuple[bool, dict | None, str]:
    """Verify the actual venv runtime Python matches expected major.minor and 64-bit architecture."""
    info = probe_python_candidate(venv_py)
    if not info:
        return False, None, "虚拟环境内 Python 无法执行或已损坏"
    if not info.get("compatible"):
        return False, info, str(info.get("reason") or "虚拟环境 Python 版本/架构不兼容")
    if (int(info["major"]), int(info["minor"])) != (int(expected_major), int(expected_minor)):
        return False, info, f"虚拟环境实际为 Python {info['version']}，与选定解释器 {expected_major}.{expected_minor} 不一致"
    return True, info, "ok"


def _safe_swap_venv_with_final_check(
    venv_dir: Path,
    work_venv: Path,
    *,
    expected_major: int,
    expected_minor: int,
    require_web_deps: bool,
    self_check_fn=None,
) -> tuple[bool, str, dict]:
    """P0-06: Atomically swap verified staging venv into final venv_dir with full rollback protection.

    Invariants:
    - NEVER deletes backup_old until final venv_dir passes interpreter probe + final-path self-check!
    - Handles Windows PermissionError / file-lock / rename failures by restoring backup_old cleanly.
    """
    import shutil as _shutil

    chk_fn = self_check_fn or _run_venv_self_check
    backup_old = venv_dir.parent / (venv_dir.name + ".old_backup")
    if backup_old.exists():
        try:
            _shutil.rmtree(backup_old)
        except OSError as exc:
            return False, f"清理旧备份目录失败（可能被文件占用）: {exc}；已保留原健康环境未改动", {}

    moved_old = False
    moved_new = False
    try:
        if venv_dir.exists():
            venv_dir.rename(backup_old)
            moved_old = True
        work_venv.rename(venv_dir)
        moved_new = True
    except OSError as exc:
        # Rollback immediately if either rename failed (e.g. Windows file lock!)
        if moved_new and venv_dir.exists() and not work_venv.exists():
            try:
                venv_dir.rename(work_venv)
            except OSError:
                pass
        if moved_old and backup_old.exists() and not venv_dir.exists():
            try:
                backup_old.rename(venv_dir)
            except OSError:
                pass
        return False, f"虚拟环境目录切换失败（可能存在 Windows 文件占用，请先关闭工作台再重试）: {exc}；已自动恢复原健康环境", {}

    final_vpy = _venv_python(venv_dir)
    match_ok, vinfo, match_msg = _venv_interpreter_matches(final_vpy, expected_major, expected_minor)
    if not match_ok:
        # Rollback to backup_old!
        try:
            _shutil.rmtree(venv_dir, ignore_errors=True)
            if moved_old and backup_old.exists():
                backup_old.rename(venv_dir)
        except OSError:
            pass
        return False, f"迁移至最终路径后解释器校验失败({match_msg})，已回滚恢复原健康环境", {}

    # Mandatory final-path self-check AFTER rename (catches path-relocation breakage on Windows!)
    ok_final, detail_final, res_final = chk_fn(final_vpy, require_web_deps=require_web_deps)
    if not ok_final:
        try:
            _shutil.rmtree(venv_dir, ignore_errors=True)
            if moved_old and backup_old.exists():
                backup_old.rename(venv_dir)
        except OSError:
            pass
        return False, f"最终启动路径自检未通过({detail_final})，已回滚恢复原健康环境", res_final

    # ONLY now is it safe to remove backup_old!
    if moved_old and backup_old.exists():
        _shutil.rmtree(backup_old, ignore_errors=True)
    return True, "ok", res_final


def main() -> int:
    import shutil as _shutil

    ap = argparse.ArgumentParser()
    ap.add_argument("--check-only", action="store_true", help="仅执行环境与四模型自检，不安装")
    ap.add_argument("--verify-launcher", action="store_true", help="启动器预检：验证 .quant_ready.json 与独立环境完整性")
    ap.add_argument("--skip-web-check", action="store_true", help="仅在测试纯量化 venv 时跳过 fastapi/uvicorn 导入校验")
    ap.add_argument("--force", action="store_true", help="强制重新安装（先在临时环境验证并在最终路径复检，绝不破坏原健康环境）")
    ap.add_argument("--python", default="", help="手动指定用于创建 .quant_venv 的 64 位 Python 解释器路径")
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

    print("============================================================", flush=True)
    print("  A股选股与盯盘工作台 — 量化依赖隔离安装与四模型自检", flush=True)
    print("============================================================", flush=True)

    # P0-06 §1: Auto-detect existing healthy .quant_venv FIRST — skip reinstall & protect healthy env!
    existing_check = verify_quant_venv_for_launcher(
        venv_dir, manifest_path=MANIFEST_PATH, require_web_deps=not args.skip_web_check
    )
    if existing_check["usable"] and not args.force:
        mk = existing_check.get("marker") or {}
        print("[已就绪] 检测到健康且已验签的独立量化环境 .quant_venv，无需重复安装！", flush=True)
        print(f"         解释器: {existing_check.get('python')} (Python {mk.get('python_version', '')})", flush=True)
        print(f"         验签时间: {mk.get('verified_at', '')} | 四模型全部真实预测通过", flush=True)
        return 0

    specs, man = build_locked_specs(MANIFEST_PATH)

    if args.check_only:
        vpy = _venv_python(venv_dir)
        target_py = vpy if vpy.is_file() else Path(sys.executable)
        print(f"[自检] 使用 {target_py} 执行 SHA-256 验签 + 四模型真实预测测试...", flush=True)
        ok, detail, res_chk = _run_venv_self_check(target_py, require_web_deps=False)
        if res_chk:
            print(json.dumps(res_chk, ensure_ascii=False, indent=2), flush=True)
        return 0 if ok else 2

    # P0-06 §7: Verify free disk space before creating or rebuilding venv
    disk_ok, free_mb = _check_free_disk_mb(venv_dir)
    if not disk_ok:
        print(f"[失败] 目标磁盘剩余空间不足（当前 {free_mb} MB < 最低要求 {MIN_FREE_DISK_MB} MB），已中止安装并保护现有环境与永久数据目录。", flush=True)
        return 1

    # Enumerate system Pythons (py -0p, uv/Astral CPython, PATH) BEFORE creating venv!
    if args.python.strip():
        chosen = probe_python_candidate(args.python.strip())
        if not chosen or not chosen.get("compatible"):
            print(f"[失败] 指定的 Python 解释器不可用或不兼容: {args.python} ({(chosen or {}).get('reason', '未找到或无法执行')})", flush=True)
            return 1
        rejected = []
    else:
        disc = select_best_python_for_quant(MANIFEST_PATH)
        chosen = disc["selected"]
        rejected = disc["rejected"]
        print(f"[解释器枚举] 模型清单优先匹配 Python {disc['preferred_minor']} (64位)：兼容 {len(disc['compatible'])} 个，跳过不兼容 {len(rejected)} 个", flush=True)
        for rej in rejected:
            print(f"  - [跳过] Python {rej.get('version')} ({rej.get('bits')}) @ {rej.get('executable')} -> {rej.get('reason')}", flush=True)

    if not chosen:
        print("[失败] 未找到兼容的 64 位 Python（推荐 Python 3.12 64 位，如 Astral CPython 3.12 / python.org 3.12）。", flush=True)
        print("       当前系统若仅有 Python 3.14/3.15，因 NumPy/scikit-learn/LightGBM 尚无匹配预编译 wheel，已主动停止并禁止盲目源码编译。", flush=True)
        return 1

    base_py = Path(chosen["executable"])
    py_ver = str(chosen["version"])
    exp_maj, exp_min = int(chosen["major"]), int(chosen["minor"])
    arch = str(chosen.get("arch") or platform.machine())
    print(f"[选定解释器] Python {py_ver} ({arch}, {chosen.get('bits')}) @ {base_py}", flush=True)

    # P0-06 §2/5/6:
    # - If healthy .quant_venv exists and --force: ALWAYS stage into .quant_venv.staging and never touch healthy env until final-path check passes!
    # - If an UNHEALTHY or INCOMPATIBLE-PYTHON old .quant_venv exists: DO NOT reuse its broken/3.15 python.exe! Clean & rebuild cleanly!
    staging_mode = bool(existing_check["usable"] and args.force)
    work_venv = venv_dir.parent / (venv_dir.name + ".staging") if staging_mode else venv_dir
    if staging_mode and work_venv.exists():
        _shutil.rmtree(work_venv, ignore_errors=True)
    if not staging_mode:
        clear_ready_marker(work_venv)
        existing_vpy = _venv_python(work_venv)
        if work_venv.exists():
            ok_match, old_info, old_reason = _venv_interpreter_matches(existing_vpy, exp_maj, exp_min)
            if not ok_match:
                print(f"[清理旧环境] 检测到损坏或不兼容的旧虚拟环境({old_reason})，禁止继续复用，正在安全重建...", flush=True)
                try:
                    _shutil.rmtree(work_venv)
                except OSError as exc:
                    print(f"[失败] 无法清理损坏的旧 .quant_venv（可能被占用，请关闭工作台后重试）: {exc}", flush=True)
                    return 1

    vpy = _venv_python(work_venv)
    if not vpy.is_file():
        print(f"[隔离环境] 正在使用 Python {py_ver} 创建独立虚拟环境: {work_venv}（绝不破坏系统其他 Python 项目及永久数据目录）...", flush=True)
        r_v = subprocess.run([str(base_py), "-m", "venv", str(work_venv)])
        if r_v.returncode != 0 or not vpy.is_file():
            clear_ready_marker(work_venv)
            print("[失败] 创建独立虚拟环境失败，请确认所选 Python 的 venv 模块可用。", flush=True)
            return 1

    # P0-06 §3: Verify created venv interpreter matches chosen Python version & 64-bit architecture!
    match_ok, vinfo, match_msg = _venv_interpreter_matches(vpy, exp_maj, exp_min)
    if not match_ok:
        clear_ready_marker(work_venv)
        if staging_mode:
            _shutil.rmtree(work_venv, ignore_errors=True)
        print(f"[失败] 虚拟环境解释器校验失败: {match_msg}", flush=True)
        return 1

    print(f"[锁定清单] {specs}", flush=True)
    pip_ok, pip_msg = _run_pip_install(vpy, specs)
    if not pip_ok:
        clear_ready_marker(work_venv)
        if staging_mode:
            _shutil.rmtree(work_venv, ignore_errors=True)
            print("[保护] 已保留原有健康 .quant_venv 未受影响。", flush=True)
        print(f"[失败] {pip_msg}。未通过完整自检前，启动器将自动回退原系统 Python。", flush=True)
        return 1

    print(f"\n[自检] 使用 {vpy} 执行 SHA-256 验签 + 四模型真实预测测试...", flush=True)
    ok, detail, res_chk = _run_venv_self_check(vpy, require_web_deps=not args.skip_web_check)
    if res_chk:
        print(json.dumps(res_chk, ensure_ascii=False, indent=2), flush=True)
    if not ok:
        clear_ready_marker(work_venv)
        if staging_mode:
            _shutil.rmtree(work_venv, ignore_errors=True)
            print("[保护] 重建自检未通过，已保留原有健康 .quant_venv 未受影响。", flush=True)
        print(f"\n[失败] 四模型或工作台依赖自检未全部通过({detail})！未写入 .quant_ready.json，启动器将自动回退原系统 Python。", flush=True)
        return 2

    if staging_mode:
        swap_ok, swap_msg, _ = _safe_swap_venv_with_final_check(
            venv_dir, work_venv,
            expected_major=exp_maj, expected_minor=exp_min,
            require_web_deps=not args.skip_web_check,
        )
        if not swap_ok:
            print(f"\n[失败] {swap_msg}", flush=True)
            return 2
        vpy = _venv_python(venv_dir)

    write_ready_marker(
        venv_dir,
        {
            "ready": True,
            "verified": True,
            "verified_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
            "python_version": str((vinfo or {}).get("version") or py_ver),
            "python_executable": str(vpy),
            "base_python": str(base_py),
            "architecture": str((vinfo or {}).get("arch") or arch),
            "bits": str((vinfo or {}).get("bits") or chosen.get("bits") or "64bit"),
            "manifest_sha256": _manifest_sha256(MANIFEST_PATH),
            "model_bundle_version": str(man.get("model_bundle_version") or ""),
            "all_four_executed": True,
            "workbench_deps_ok": not args.skip_web_check,
        },
    )
    print("\n[成功] 独立量化环境就绪：JSON/PKL 双验签通过，naive_persistence / ridge / gbr_l1 / lightgbm_l1 全部真实预测通过！", flush=True)
    print(f"[环境] Python {py_ver} ({chosen.get('bits')}) @ {vpy}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
