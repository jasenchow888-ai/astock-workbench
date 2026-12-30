"""Safe in-place upgrade tool: v1.8.2 -> v1.9.0 (Section 15).

- Preserves existing installation directory, desktop shortcut, data_home.txt, and D-drive storage/.
- Safely backs up SQLite database using sqlite3.Connection.backup() (never raw-copies live DB).
- Archives old program files into backups/program-pre-v190-<ts>.zip for 1-click rollback.
- Verifies PRAGMA integrity_check and row counts before & after; auto-rolls back on any error.
"""

import datetime as dt
import shutil
import sqlite3
import sys
import zipfile
from pathlib import Path

PROGRAM_ITEMS = (
    "app.py",
    "launch.py",
    "requirements.txt",
    "启动炒股工作台.bat",
    "使用说明.txt",
    "backend",
    "static",
    "research",
    "tests",
)


def _resolve_data_home(target_dir: Path) -> Path:
    cfg = target_dir / "data_home.txt"
    if cfg.is_file():
        raw = cfg.read_text(encoding="utf-8-sig").strip()
        if raw:
            return Path(raw).expanduser().resolve()
    import os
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
        for tbl in ("trades", "watchlist", "fills", "cashflows"):
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                counts[tbl] = int(c.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] or 0)
        return {"integrity": integ, "counts": counts}


def _zip_program_backup(target_dir: Path, zip_path: Path):
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in PROGRAM_ITEMS:
            p = target_dir / name
            if p.is_file():
                zf.write(p, arcname=name)
            elif p.is_dir():
                for child in p.rglob("*"):
                    if child.is_file() and "__pycache__" not in child.parts:
                        zf.write(child, arcname=str(child.relative_to(target_dir)))


def upgrade_inplace(src_dir: Path, target_dir: Path) -> dict:
    src_dir = src_dir.resolve()
    target_dir = target_dir.resolve()
    if src_dir == target_dir:
        raise ValueError("源目录与目标安装目录相同，请从解压出的新版本目录运行升级脚本并指向旧安装目录")
    if not (target_dir / "app.py").is_file():
        raise ValueError(f"目标目录 {target_dir} 中未找到旧版 app.py，拒绝盲目覆盖")

    data_home = _resolve_data_home(target_dir)
    db_path = data_home / "workbench.db"
    if not db_path.is_file():
        db_path = data_home / "storage" / "workbench.db"
    if not db_path.is_file():
        raise ValueError(f"未找到原账本数据库 {data_home / 'workbench.db'}，拒绝静默创建空账本")

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_root = data_home / "backups" / f"pre-v190-{stamp}"
    db_backup = backup_root / "workbench.db"
    prog_backup = backup_root / "program-old.zip"

    before = _db_stats(db_path)
    if before["integrity"] != "ok":
        raise ValueError(f"升级前数据库完整性异常: {before['integrity']}")

    _sqlite_safe_backup(db_path, db_backup)
    _zip_program_backup(target_dir, prog_backup)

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

        # Ensure new additive v1.9.0 tables without altering any existing rows
        if str(target_dir) not in sys.path:
            sys.path.insert(0, str(target_dir))
        with sqlite3.connect(str(db_path), timeout=15) as c:
            from backend import feature_store, minute_archive, trajectory_engine
            feature_store.ensure_schema(c)
            minute_archive.ensure_schema(c)
            trajectory_engine.ensure_schema(c)

        after = _db_stats(db_path)
        if after["integrity"] != "ok" or after["counts"] != before["counts"]:
            raise RuntimeError(f"升级后校验不一致: before={before}, after={after}")
        return {
            "ok": True,
            "target_dir": str(target_dir),
            "data_home": str(data_home),
            "backup_dir": str(backup_root),
            "before": before,
            "after": after,
        }
    except Exception as exc:
        # Automatic rollback of program files and SQLite database
        with zipfile.ZipFile(prog_backup, "r") as zf:
            zf.extractall(target_dir)
        _sqlite_safe_backup(db_backup, db_path)
        raise RuntimeError(f"升级失败并已自动回滚到升级前状态: {exc}") from exc


def main():
    src = Path(__file__).resolve().parent
    if len(sys.argv) >= 2:
        target = Path(sys.argv[1])
    else:
        raw = input("请输入现有旧版程序安装目录（例如 D:\\夸克\\astock-workbench-1.8.2\\astock-workbench-1.8.2）：").strip().strip('"')
        target = Path(raw)
    print(f"开始原地安全升级：{target} <- {src}")
    res = upgrade_inplace(src, target)
    print("✅ 升级并校验成功！")
    print(f"   程序目录：{res['target_dir']}")
    print(f"   永久数据目录：{res['data_home']}")
    print(f"   自动备份位置：{res['backup_dir']}")
    print(f"   账本记录核对：{res['after']['counts']}")
    input("按回车键退出，之后可直接用原快捷方式启动...")


if __name__ == "__main__":
    main()
