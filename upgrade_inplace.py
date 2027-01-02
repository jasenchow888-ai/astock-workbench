"""Safe in-place upgrade tool.

- Uses the EXACT same data-home priority as backend/storage.py:
  ASTOCK_DATA_HOME > <target_dir>/data_home.txt (UTF-8-SIG / GBK) > OS default.
- Honors the application's verified binding, including a ledger stored on a different disk.
- Rejects ambiguous legacy databases when no binding exists.
- Checks port 127.0.0.1:8765 before upgrading to ensure old server is stopped.
- Verifies PRAGMA integrity_check on BOTH live DB and backup DB, plus ledger_identity UUID
  and deterministic SHA-256 content hashes of trades, fills, cashflows, forecast_versions,
  and forecast_node_checks before & after upgrade (not just row counts!).
- On failure: restores program files first; if DB integrity or pre-existing hashes were
  affected, FIRST quarantines current DB + WAL/SHM + logs into failed_state_preserved
  before restoring backup so no new data or forensic evidence is lost.
"""

import datetime as dt
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
import zipfile
from pathlib import Path

from backend.version import APP_VERSION

PROGRAM_ITEMS = (
    "app.py",
    "launch.py",
    "requirements.txt",
    "upgrade_inplace.py",
    "一键原地升级.bat",
    "启动炒股工作台.bat",
    "安装量化依赖.bat",
    "使用说明.txt",
    "README.md",
    "当前版本_v1.10.0_量化研究中心版.txt",
    "docs/reports/v110",
    "docs/reports/v1102",
    "docs/reports/v1103",
    "docs/reports/v1104",
    "docs/reports/v11041",
    "docs/reports/v11047",
    "docs/reports/v11048",
    "docs/reports/v1105",
    "docs/reports/v1106",
    "docs/reports/v11061",
    "backend",
    "static",
    "research",
    "scripts",
    "tests",
)

HASHED_TABLES = (
    ("trades", "id"),
    ("fills", "id"),
    ("cashflows", "id"),
    ("lots", "trade_id"),
    ("allocations", "sell_id, buy_id"),
    ("ledger_audit", "id"),
    ("watchlist", "code"),
    ("settings", "key"),
    ("strategies", "id"),
    ("opportunity_events", "signal_id"),
    ("active_discovery_plans", "trade_date, code"),
    ("trade_plan_versions", "plan_id, version"),
    ("daily_voids", "trade_date, code, reason"),
    ("forecast_versions", "code, trade_date, version"),
    ("forecast_node_checks", "code, trade_date, version, node_time"),
    ("forecast_daily_outcomes", "code, trade_date, version"),
    ("rolling_predictions", "pred_id"),
    ("rolling_prediction_audit", "pred_id"),
    ("daily_model_predictions", "code, signal_date, horizon, model_name, bundle_version"),
    ("daily_model_forecasts", "prediction_id"),
    ("daily_forecast_audit", "prediction_id"),
    ("daily_forecast_events", "event_id"),
    ("daily_forecast_scheduler_runs", "run_id"),
    ("v1_research_signal_states", "trade_date, code, source"),
    ("v1_research_ab_snapshots", "id"),
    ("alert_event_log", "event_uid"),
    ("alert_user_marks", "alert_id"),
    ("minute_bars", "code, trade_date, minute_time, bar_kind"),
    ("minute_monitor_windows", "code, trade_date"),
    ("forecast_records", "code, day, version"),
    ("forecast_outcomes", "code, day, version"),
)

# Tables guaranteed to exist AFTER v1.10.4.4 ensure_schema migrations run (never silently skipped!)
EXPECTED_POST_UPGRADE_TABLES = (
    "trades",
    "watchlist",
    "settings",
    "strategies",
    "forecast_versions",
    "forecast_node_checks",
    "rolling_predictions",
    "rolling_prediction_audit",
    "daily_model_predictions",
    "daily_model_forecasts",
    "daily_forecast_audit",
    "daily_forecast_events",
    "daily_forecast_scheduler_runs",
    "v1_research_signal_states",
    "minute_bars",
    "minute_monitor_windows",
)


def _is_port_listening(port: int = 8765) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def _resolve_data_home(target_dir: Path) -> Path:
    """Identical priority to backend/storage.py::resolve_data_home(target_dir, ignore_test_root=True)."""
    try:
        from backend.storage import resolve_data_home
        return resolve_data_home(target_dir, ignore_test_root=True)
    except Exception:
        pass
    custom_home = (os.environ.get("ASTOCK_DATA_HOME") or "").strip()
    if not custom_home:
        cfg = target_dir / "data_home.txt"
        if cfg.is_file():
            raw_bytes = cfg.read_bytes()
            try:
                custom_home = raw_bytes.decode("utf-8-sig").strip()
            except UnicodeDecodeError:
                custom_home = raw_bytes.decode("gbk", errors="ignore").strip()
    if custom_home:
        return Path(custom_home).expanduser().resolve()
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "AStockWorkbench"
    return Path.home() / ".local/share/AStockWorkbench"


def _locate_active_db(data_home: Path) -> Path:
    """Follow a verified binding, or resolve unambiguous pre-binding layouts."""
    from backend.storage import Store

    binding = Store(home=data_home)
    if any((data_home / name).exists() for name in ("binding.json", "bound", "pending.json", "recover")):
        if binding.problem:
            raise ValueError(f"账本绑定未就绪：{binding.problem}")
        binding.verify()
        return binding.root.resolve() / "workbench.db"

    root_db = data_home / "workbench.db"
    sub_db = data_home / "storage" / "workbench.db"
    has_root = root_db.is_file()
    has_sub = sub_db.is_file()
    if has_root and has_sub and root_db.resolve() != sub_db.resolve():
        raise ValueError(
            f"同时检测到根目录({root_db})与 storage 子目录({sub_db})存在两份 workbench.db，"
            "禁止盲选！请先确认实际运行账本并移走旧副本后再升级。"
        )
    if has_root:
        return root_db
    if has_sub:
        return sub_db
    raise ValueError(f"未找到原账本数据库 {root_db}，拒绝静默创建空账本")


def _sqlite_safe_backup(src_db: Path, dst_db: Path):
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(src_db), timeout=15) as src, sqlite3.connect(str(dst_db)) as dst:
        src.backup(dst)


def _table_content_hash(conn: sqlite3.Connection, tbl: str, order_by: str, columns: list[str]) -> str:
    available = {r[1] for r in conn.execute(f'PRAGMA table_info("{tbl}")')}
    if not set(columns) <= available:
        raise RuntimeError(f"表 {tbl} 缺少升级前字段")
    column_sql = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
    order_cols = [name for name in order_by.split(", ") if name in available]
    # The table and order clause are static release metadata.
    order_sql = " ORDER BY " + ", ".join(order_cols) if order_cols else ""
    digest = hashlib.sha256()
    for row in conn.execute(f'SELECT {column_sql} FROM "{tbl}"{order_sql}'):
        digest.update(json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _db_stats(db_path: Path, original_columns: dict[str, list[str]] | None = None) -> dict:
    with sqlite3.connect(str(db_path), timeout=15) as c:
        integ = c.execute("PRAGMA integrity_check").fetchone()[0]
        ledger_id = None
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_identity'").fetchone():
            row = c.execute("SELECT id FROM ledger_identity LIMIT 1").fetchone()
            ledger_id = str(row[0]) if row else None
        counts = {}
        hashes = {}
        columns = {}
        for tbl, order_by in HASHED_TABLES:
            names = [r[1] for r in c.execute(f'PRAGMA table_info("{tbl}")')]
            if not names:
                continue
            columns[tbl] = names
            counts[tbl] = c.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
            projection = names if original_columns is None else original_columns.get(tbl, names)
            hashes[tbl] = _table_content_hash(c, tbl, order_by, projection)
        return {"integrity": integ, "ledger_id": ledger_id, "counts": counts, "hashes": hashes, "columns": columns}


def _preserve_failed_state(db_path: Path, data_home: Path, preserve_dir: Path) -> Path:
    """Before restoring backup during rollback, preserve current DB + WAL/SHM + logs so nothing is ever lost."""
    preserve_dir.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{db_path}{suffix}")
        if p.is_file():
            shutil.copy2(p, preserve_dir / p.name)
    for log_sub in ("storage/telemetry", "telemetry"):
        lp = data_home / log_sub
        if lp.is_dir():
            shutil.copytree(lp, preserve_dir / "telemetry", dirs_exist_ok=True)
            break
    return preserve_dir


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

    from backend.storage import Store

    data_home = _resolve_data_home(target_dir)
    if not data_home.is_dir():
        raise ValueError("未找到原账本的配置目录，请核对旧安装目录和启动时使用的数据路径")
    guard = Store(home=data_home, base=target_dir)
    guard.acquire()
    try:
        db_path = _locate_active_db(data_home)
        return _apply_upgrade(src_dir, target_dir, data_home, db_path)
    finally:
        guard.lock.close()


def _apply_upgrade(src_dir: Path, target_dir: Path, data_home: Path, db_path: Path) -> dict:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_root = data_home / "backups" / f"pre-v{APP_VERSION}-{stamp}"
    db_backup = backup_root / "workbench.db"
    prog_backup = backup_root / "program-old.zip"

    before = _db_stats(db_path)
    if before["integrity"] != "ok":
        raise ValueError(f"升级前数据库完整性异常: {before['integrity']}")

    _sqlite_safe_backup(db_path, db_backup)
    # P0-6: Verify backup DB integrity & fingerprint BEFORE touching any program file!
    backup_check = _db_stats(db_backup)
    if (backup_check["integrity"] != "ok" or backup_check["ledger_id"] != before["ledger_id"]
        or backup_check["counts"] != before["counts"] or backup_check["hashes"] != before["hashes"]):
        raise RuntimeError("备份数据库完整性或内容哈希校验失败，已中止升级")

    _zip_program_backup(target_dir, prog_backup)

    # Also archive recent telemetry/log files if present (frozen baseline snapshot!)
    for log_sub in ("storage/telemetry", "telemetry"):
        lp = data_home / log_sub
        if lp.is_dir():
            shutil.copytree(lp, backup_root / "telemetry_snapshot", dirs_exist_ok=True)
            break

    new_files = []
    try:
        for name in PROGRAM_ITEMS:
            src_item = src_dir / name
            dst_item = target_dir / name
            if not src_item.exists():
                continue
            if src_item.is_file():
                if not dst_item.exists():
                    new_files.append(dst_item)
                shutil.copy2(src_item, dst_item)
            elif src_item.is_dir():
                new_files.extend(dst_item / p.relative_to(src_item) for p in src_item.rglob("*")
                                 if p.is_file() and not (dst_item / p.relative_to(src_item)).exists())
                shutil.copytree(src_item, dst_item, dirs_exist_ok=True)

        # Ensure additive v1.9.4~v1.10.4 tables/columns/indexes without modifying ANY existing rows
        if str(target_dir) not in sys.path:
            sys.path.insert(0, str(target_dir))
        with sqlite3.connect(str(db_path), timeout=15) as c:
            from backend import (
                feature_store, minute_archive, trajectory_engine, trade_plan,
                rolling_forecast, v1_research_chain, model_inference,
            )
            feature_store.ensure_schema(c)
            minute_archive.ensure_schema(c)
            trajectory_engine.ensure_schema(c)
            trade_plan.ensure_schema(c)
            rolling_forecast.ensure_schema(c)
            v1_research_chain.ensure_state_schema(c)
            model_inference.ensure_schema(c)

        after = _db_stats(db_path, before["columns"])
        if after["integrity"] != "ok":
            raise RuntimeError(f"升级后数据库完整性异常: {after['integrity']}")
        if before["ledger_id"] and after["ledger_id"] != before["ledger_id"]:
            raise RuntimeError(f"升级后账本 ID 发生变化: before={before['ledger_id']}, after={after['ledger_id']}")
        for tbl, cnt in before["counts"].items():
            if tbl not in after["counts"] or after["counts"].get(tbl, 0) < cnt:
                raise RuntimeError(f"升级后表 {tbl} 缺失或行数减少: before={cnt}, after={after['counts'].get(tbl)}")
        for tbl, h_before in before["hashes"].items():
            if after["hashes"].get(tbl) != h_before:
                raise RuntimeError(f"升级后表 {tbl} 既有内容哈希发生变化（拒绝静默篡改）")

        expected_additive = (
            "v1_research_signal_states",
            "daily_model_forecasts",
            "daily_forecast_audit",
            "minute_bars",
            "rolling_predictions",
            "forecast_versions",
        )
        missing_additive = [t for t in expected_additive if t not in after["counts"]]
        if missing_additive:
            raise RuntimeError(f"升级后预期新增核心表缺失（禁止静默跳过）: {', '.join(missing_additive)}")
        # If this is a full initialized workbench DB (has settings table), enforce all core ledger/app tables too
        if "settings" in before["counts"]:
            missing_core = [t for t in EXPECTED_POST_UPGRADE_TABLES if t not in after["counts"]]
            if missing_core:
                raise RuntimeError(f"升级后预期核心表缺失（禁止静默跳过）: {', '.join(missing_core)}")

        return {
            "ok": True,
            "target_dir": str(target_dir),
            "data_home": str(data_home),
            "db_path": str(db_path),
            "backup_dir": str(backup_root),
            "ledger_id": after["ledger_id"],
            "before": before,
            "after": after,
        }
    except Exception as exc:
        # P0-6: Program-first rollback; if DB was compromised or mutated, FIRST preserve
        # current DB + WAL/SHM + logs into failed_state_preserved before restoring db_backup!
        for added in new_files:
            added.unlink(missing_ok=True)
        with zipfile.ZipFile(prog_backup, "r") as zf:
            zf.extractall(target_dir)
        need_db_restore = False
        try:
            post_err = _db_stats(db_path, before["columns"])
            if (
                post_err["integrity"] != "ok"
                or (before["ledger_id"] and post_err["ledger_id"] != before["ledger_id"])
                or any(post_err["hashes"].get(t) != h for t, h in before["hashes"].items())
            ):
                need_db_restore = True
        except Exception:
            need_db_restore = True
        preserved = None
        if need_db_restore:
            preserved = _preserve_failed_state(db_path, data_home, backup_root / "failed_state_preserved")
            _sqlite_safe_backup(db_backup, db_path)
        note = f"（异常现场已先保全至 {preserved} 再恢复备份）" if preserved else "（原账本完好未回写）"
        raise RuntimeError(f"升级失败并已自动回滚程序{note}: {exc}") from exc


def list_backups(target_dir: Path) -> list[dict]:
    """List verified pre-upgrade backup snapshots under the resolved data_home."""
    data_home = _resolve_data_home(target_dir.resolve())
    broot = data_home / "backups"
    if not broot.is_dir():
        return []
    out = []
    for p in sorted(broot.iterdir(), key=lambda x: x.name, reverse=True):
        if p.is_dir() and (p / "program-old.zip").is_file() and (p / "workbench.db").is_file():
            out.append({
                "name": p.name,
                "path": str(p),
                "has_program_zip": True,
                "has_db_backup": True,
            })
    return out


def rollback_inplace(
    target_dir: Path,
    *,
    backup_dir: Path | None = None,
    restore_db: bool = False,
    check_port: bool = False,
) -> dict:
    """Item #19: True executable active rollback with backup selection, integrity checks,
    failure-state preservation, and strict protection against overwriting post-upgrade live fills!
    """
    target_dir = target_dir.resolve()
    if check_port and _is_port_listening(8765):
        raise ValueError("检测到 127.0.0.1:8765 仍有工作台运行，请先关闭黑色终端窗口后再回滚")
    if not target_dir.is_dir():
        raise ValueError(f"目标程序目录不存在：{target_dir}")

    from backend.storage import Store

    data_home = _resolve_data_home(target_dir)
    if not data_home.is_dir():
        raise ValueError(f"未找到永久数据目录：{data_home}")

    # Pick backup directory (explicit or latest valid pre-* snapshot)
    if backup_dir is not None:
        chosen = Path(backup_dir).resolve()
    else:
        avail = list_backups(target_dir)
        if not avail:
            raise ValueError(f"在 {data_home / 'backups'} 下未找到可用回滚备份")
        chosen = Path(avail[0]["path"])

    prog_zip = chosen / "program-old.zip"
    db_bak = chosen / "workbench.db"
    if not prog_zip.is_file() or not db_bak.is_file():
        raise ValueError(f"所选备份目录缺少 program-old.zip 或 workbench.db：{chosen}")

    guard = Store(home=data_home, base=target_dir)
    guard.acquire()
    try:
        db_path = _locate_active_db(data_home)
        bak_stats = _db_stats(db_bak)
        if bak_stats["integrity"] != "ok":
            raise RuntimeError(f"备份数据库完整性异常，拒绝回滚：{bak_stats['integrity']}")
        cur_stats = _db_stats(db_path)
        if cur_stats["integrity"] != "ok":
            raise RuntimeError(f"当前数据库完整性异常（请先手工备份）：{cur_stats['integrity']}")
        if bak_stats["ledger_id"] and cur_stats["ledger_id"] and bak_stats["ledger_id"] != cur_stats["ledger_id"]:
            raise ValueError(f"备份账本 ID({bak_stats['ledger_id']}) 与当前账本 ID({cur_stats['ledger_id']}) 不匹配，拒绝回滚")

        # Strict guard: NEVER overwrite post-upgrade newly recorded live trades/fills/cashflows!
        new_live_tables = []
        for tbl in ("trades", "fills", "cashflows"):
            if cur_stats["counts"].get(tbl, 0) > bak_stats["counts"].get(tbl, 0):
                new_live_tables.append(f"{tbl}({bak_stats['counts'].get(tbl, 0)}->{cur_stats['counts'].get(tbl, 0)})")
        if restore_db and new_live_tables:
            raise ValueError(
                f"拒绝回写数据库：检测到升级后新增了实盘/账本记录 {', '.join(new_live_tables)}！"
                "为防止丢失升级后的真实成交，默认仅回滚程序文件并完整保留当前账本。"
            )

        # Preserve pre-rollback snapshot of current state BEFORE touching anything!
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        preserve_dir = data_home / "backups" / f"pre-rollback-preserved-{stamp}"
        _preserve_failed_state(db_path, data_home, preserve_dir)
        _zip_program_backup(target_dir, preserve_dir / "program-before-rollback.zip")

        # Restore program files cleanly from program-old.zip
        with zipfile.ZipFile(prog_zip, "r") as zf:
            if zf.testzip() is not None:
                raise RuntimeError("备份程序压缩包损坏，已中止回滚")
            zf.extractall(target_dir)

        db_restored = False
        if restore_db:
            _sqlite_safe_backup(db_bak, db_path)
            after_db = _db_stats(db_path)
            if after_db["integrity"] != "ok":
                raise RuntimeError("恢复备份库后完整性校验失败")
            db_restored = True

        after_check = _db_stats(db_path)
        return {
            "ok": True,
            "target_dir": str(target_dir),
            "data_home": str(data_home),
            "db_path": str(db_path),
            "backup_used": str(chosen),
            "preserved_before_rollback": str(preserve_dir),
            "db_restored": db_restored,
            "post_upgrade_live_records_preserved": new_live_tables,
            "ledger_id": after_check["ledger_id"],
            "counts": after_check["counts"],
        }
    finally:
        guard.lock.close()


def main():
    import argparse

    parser = argparse.ArgumentParser(description=f"A股选股盯盘工作台 v{APP_VERSION} 安全原地升级与回滚工具")
    parser.add_argument("target", nargs="?", help="平时启动工作台的旧程序完整目录")
    parser.add_argument("--rollback", action="store_true", help="主动回滚程序至指定或最近一次升级前备份（默认保护升级后新增账本记录）")
    parser.add_argument("--list-backups", action="store_true", help="列出该目录关联永久数据目录下的全部可用备份")
    parser.add_argument("--backup", type=Path, help="指定回滚备份目录（配合 --rollback 使用，省略则选最新备份）")
    parser.add_argument("--restore-db", action="store_true", help="同时回滚数据库（若检测到升级后有新增成交/资金记录则强制拒绝）")
    parser.add_argument("--no-port-check", action="store_true", help="跳过 8765 端口占用检查（仅限自动化测试）")
    args = parser.parse_args()

    src = Path(__file__).resolve().parent
    raw = args.target
    if not raw:
        print(f"新版来源目录：{src}")
        raw = input("请输入平时启动工作台的旧程序目录（该目录有启动炒股工作台.bat）：")
    raw = raw.strip().strip('"')
    if not raw:
        print("操作已取消。")
        return 2
    target = Path(raw)
    if not target.is_absolute():
        print("操作已停止，请输入程序的完整绝对路径。")
        return 2

    if args.list_backups:
        baks = list_backups(target)
        if not baks:
            print("未找到可用备份目录。")
            return 0
        for i, b in enumerate(baks, 1):
            print(f"{i}. {b['name']} -> {b['path']}")
        return 0

    if args.rollback:
        try:
            res = rollback_inplace(
                target,
                backup_dir=args.backup,
                restore_db=bool(args.restore_db),
                check_port=not args.no_port_check,
            )
        except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            print(f"回滚已停止：{exc}")
            return 1
        print("✅ 主动回滚成功！")
        print(f"   程序目录：{res['target_dir']}")
        print(f"   采用备份：{res['backup_used']}")
        print(f"   回滚前现场已保全至：{res['preserved_before_rollback']}")
        print(f"   数据库回写：{'是' if res['db_restored'] else '否（完整保留当前账本）'}")
        print(f"   账本唯一 ID：{res.get('ledger_id') or '未初始化'}")
        return 0

    try:
        res = upgrade_inplace(src, target, check_port=not args.no_port_check)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"升级已停止：{exc}")
        return 1
    print("✅ 升级并校验成功（完整性 + 账本 ID + 历史内容 SHA-256 全部一致）！")
    print(f"   程序目录：{res['target_dir']}")
    print(f"   永久数据目录：{res['data_home']}")
    print(f"   实际运行数据库：{res['db_path']}")
    print(f"   账本唯一 ID：{res.get('ledger_id') or '未初始化'}")
    print(f"   自动备份位置（含日志与预测冻结快照）：{res['backup_dir']}")
    print(f"   账本与预测记录核对：{res['after']['counts']}")
    qv = target / ".quant_venv"
    if qv.is_dir():
        ready_ok = (qv / ".quant_ready.json").is_file()
        print(f"   独立量化环境：已完整保留 .quant_venv（就绪标记 {'存在' if ready_ok else '待验签'}），无需重装！")
    print("请使用原快捷方式启动，打开「看图与盯盘 -> 未来1～3日预测」或「量化研究中心」。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
