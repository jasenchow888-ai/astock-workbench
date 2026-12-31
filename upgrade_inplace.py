"""Safe in-place upgrade tool (v1.9.3, GPT Section 8 hardened).

- Checks port 127.0.0.1:8765 before upgrading to ensure old server is stopped.
- Resolves active data_home.txt with UTF-8 / GBK fallback and verifies exact workbench.db path.
- Backs up SQLite DB via sqlite3.Connection.backup(), archives old program files + config/logs.
- Only touches program files (never overwrites data_home.txt or user ledgers).
- Rolls back program files first on failure; only restores DB if DB integrity check failed.
"""

import datetime as dt
import os
import shutil
import socket
import sqlite3
import sys
import zipfile
from pathlib import Path

PROGRAM_ITEMS = (
    "app.py",
    "launch.py",
    "requirements.txt",
    "upgrade_inplace.py",
    "一键原地升级.bat",
    "启动炒股工作台.bat",
    "使用说明.txt",
    "backend",
    "static",
    "research",
    "tests",
)


def _is_port_listening(port: int = 8765) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def _resolve_data_home(target_dir: Path) -> Path:
    cfg = target_dir / "data_home.txt"
    if cfg.is_file():
        raw_bytes = cfg.read_bytes()
        try:
            raw = raw_bytes.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            raw = raw_bytes.decode("gbk", errors="ignore").strip()
        if raw:
            return Path(raw).expanduser().resolve()
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "AStockWorkbench"
    return Path.home() / ".local/share/AStockWorkbench"


def _sqlite_safe_backup(src_db: Path, dst_db: Path):
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(src_db), timeout=15) as src, sqlite3.connect(str(dst_db)) as dst:
        src.backup(dst)


def _db_stats(db_path: Path) -> dict:
    with sqlite3.connect(str(db_path), timeout=15) as c:
        integ = c.execute("PRAGMA integrity_check").fetchone()[0]
        counts = {}
        for tbl in ("trades", "watchlist", "fills", "cashflows", "forecast_versions", "forecast_node_checks"):
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                counts[tbl] = int(c.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] or 0)
        return {"integrity": integ, "counts": counts}


def _zip_program_backup(target_dir: Path, zip_path: Path):
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in PROGRAM_ITEMS + ("data_home.txt",):
            p = target_dir / name
            if p.is_file():
                zf.write(p, arcname=name)
            elif p.is_dir():
                for child in p.rglob("*"):
                    if child.is_file() and "__pycache__" not in child.parts:
                        zf.write(child, arcname=str(child.relative_to(target_dir)))


def upgrade_inplace(src_dir: Path, target_dir: Path, *, check_port: bool = False) -> dict:
    src_dir = src_dir.resolve()
    target_dir = target_dir.resolve()
    if src_dir == target_dir:
        raise ValueError("源目录与目标安装目录相同，请从解压出的新版本目录运行升级脚本并指向旧安装目录")
    if check_port and _is_port_listening(8765):
        raise ValueError("检测到 127.0.0.1:8765 仍有旧版工作台运行，请先关闭旧版黑色终端窗口后再升级")
    if not (target_dir / "app.py").is_file():
        raise ValueError(f"目标目录 {target_dir} 中未找到旧版 app.py，拒绝盲目覆盖")

    data_home = _resolve_data_home(target_dir)
    db_path = data_home / "workbench.db"
    if not db_path.is_file():
        db_path = data_home / "storage" / "workbench.db"
    if not db_path.is_file():
        raise ValueError(f"未找到原账本数据库 {data_home / 'workbench.db'}，拒绝静默创建空账本")

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_root = data_home / "backups" / f"pre-v193-{stamp}"
    db_backup = backup_root / "workbench.db"
    prog_backup = backup_root / "program-old.zip"

    before = _db_stats(db_path)
    if before["integrity"] != "ok":
        raise ValueError(f"升级前数据库完整性异常: {before['integrity']}")

    _sqlite_safe_backup(db_path, db_backup)
    _zip_program_backup(target_dir, prog_backup)

    # Also archive recent telemetry/log files if present (frozen baseline snapshot!)
    for log_sub in ("storage/telemetry", "telemetry"):
        lp = data_home / log_sub
        if lp.is_dir():
            shutil.copytree(lp, backup_root / "telemetry_snapshot", dirs_exist_ok=True)
            break

    try:
        for name in PROGRAM_ITEMS:
            src_item = src_dir / name
            dst_item = target_dir / name
            if not src_item.exists():
                continue
            if src_item.is_file():
                shutil.copy2(src_item, dst_item)
            elif src_item.is_dir():
                shutil.copytree(src_item, dst_item, dirs_exist_ok=True)

        # Ensure additive v1.9.3 tables/indexes without modifying ANY existing rows
        if str(target_dir) not in sys.path:
            sys.path.insert(0, str(target_dir))
        with sqlite3.connect(str(db_path), timeout=15) as c:
            from backend import feature_store, minute_archive, trajectory_engine
            feature_store.ensure_schema(c)
            minute_archive.ensure_schema(c)
            trajectory_engine.ensure_schema(c)

        after = _db_stats(db_path)
        for tbl, cnt in before["counts"].items():
            if after["counts"].get(tbl, 0) < cnt:
                raise RuntimeError(f"升级后表 {tbl} 行数减少: before={cnt}, after={after['counts'].get(tbl)}")
        if after["integrity"] != "ok":
            raise RuntimeError(f"升级后数据库完整性异常: {after['integrity']}")

        return {
            "ok": True,
            "target_dir": str(target_dir),
            "data_home": str(data_home),
            "db_path": str(db_path),
            "backup_dir": str(backup_root),
            "before": before,
            "after": after,
        }
    except Exception as exc:
        # Program-first rollback (GPT Section 8): always restore program files;
        # only restore DB if DB integrity was actually compromised!
        with zipfile.ZipFile(prog_backup, "r") as zf:
            zf.extractall(target_dir)
        try:
            post_err = _db_stats(db_path)
            if post_err["integrity"] != "ok":
                _sqlite_safe_backup(db_backup, db_path)
        except Exception:
            _sqlite_safe_backup(db_backup, db_path)
        raise RuntimeError(f"升级失败并已自动回滚程序（原账本已保护）: {exc}") from exc


def main():
    src = Path(__file__).resolve().parent
    if len(sys.argv) >= 2:
        target = Path(sys.argv[1])
    else:
        raw = input("请输入现有旧版程序安装目录（例如 D:\\ai自动化\\炒股\\astock-workbench-1.8.2）：").strip().strip('"')
        target = Path(raw)
    print(f"开始原地安全升级：{target} <- {src}")
    res = upgrade_inplace(src, target, check_port=True)
    print("✅ 升级并校验成功！")
    print(f"   程序目录：{res['target_dir']}")
    print(f"   永久数据目录：{res['data_home']}")
    print(f"   实际运行数据库：{res['db_path']}")
    print(f"   自动备份位置（含上午日志与预测冻结快照）：{res['backup_dir']}")
    print(f"   账本与预测记录核对：{res['after']['counts']}")
    input("按回车键退出，之后可直接用原快捷方式启动...")


if __name__ == "__main__":
    main()
