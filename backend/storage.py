"""Local ledger bootstrap. No implicit database creation, including on a missing drive."""

import datetime as dt
import itertools
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

VERSION = "1.8.0"
BASE = Path(__file__).resolve().parents[1]
TEST = os.environ.get("ASTOCK_TEST_ROOT")


def resolve_data_home(base_dir: Path | None = None, *, ignore_test_root: bool = False) -> Path:
    """Single source of truth for data-home resolution shared by runtime app and upgrade_inplace.py.
    Priority: ASTOCK_TEST_ROOT (unless ignore_test_root) > ASTOCK_DATA_HOME > <base_dir>/data_home.txt (UTF-8-SIG/GBK) > OS default.
    """
    test_root = None if ignore_test_root else os.environ.get("ASTOCK_TEST_ROOT")
    if test_root is not None:
        if not Path(test_root).is_absolute() or not (Path(test_root) / ".isolated").is_file():
            raise RuntimeError("拒绝在未隔离环境下运行测试")
        return Path(test_root).resolve()
    custom_home = (os.environ.get("ASTOCK_DATA_HOME") or "").strip()
    if not custom_home:
        cfg_file = (Path(base_dir) if base_dir is not None else BASE) / "data_home.txt"
        if cfg_file.is_file():
            try:
                raw = cfg_file.read_bytes()
                try:
                    custom_home = raw.decode("utf-8-sig").strip()
                except UnicodeDecodeError:
                    custom_home = raw.decode("gbk", errors="ignore").strip()
            except OSError:
                custom_home = ""
    if custom_home:
        return Path(custom_home).expanduser().resolve()
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "AStockWorkbench"
    return Path.home() / ".local/share/AStockWorkbench"


HOME = resolve_data_home(BASE)

DB = "workbench.db"
MUTEX = threading.RLock()


def private(path):
    existed = path.exists()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "nt":
        if not existed:
            import subprocess

            # Backups can contain credentials. Remove inherited grants on new private roots.
            try:
                sid = (
                    subprocess.check_output(
                        ["whoami", "/user", "/fo", "csv", "/nh"],
                        stdin=subprocess.DEVNULL,
                        timeout=8,
                    )
                    .split(b'"')[-2]
                    .decode("ascii")
                )
                subprocess.run(
                    ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
                    check=True,
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=8,
                )
            except Exception:
                pass
    else:
        path.chmod(0o700)
    return path


def sync_dir(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic(path, data):
    tmp = path.with_name("." + uuid.uuid4().hex)
    with tmp.open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    sync_dir(path.parent)


def connect(path, mode="ro"):
    if not path.is_file():
        raise ValueError("账本不存在，禁止自动创建")
    return sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0.4)


def identity(con):
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_identity'"
    ).fetchone():
        return None
    rows = con.execute("SELECT id FROM ledger_identity").fetchall()
    if len(rows) != 1 or uuid.UUID(rows[0][0]).hex != rows[0][0]:
        raise ValueError("账本 ID 异常")
    return rows[0][0]


def check(con):
    if con.execute("PRAGMA user_version").fetchone()[0] > 180:
        raise ValueError("数据库来自更新版本，已停止降级")
    if con.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise ValueError("数据库完整性检查失败")
    con.execute("SELECT shares, buy_price, code, status, buy_date FROM trades LIMIT 0")
    con.execute("SELECT code,status FROM watchlist LIMIT 0")
    con.execute("SELECT params_json FROM strategies LIMIT 0")
    if not any(
        r[1] == "account_type" for r in con.execute("PRAGMA table_info(trades)")
    ):
        raise ValueError("缺少账本分类，请使用旧版 JSON 分类恢复")
    if con.execute(
        "SELECT 1 FROM trades WHERE account_type IS NULL OR account_type NOT IN ('real','paper') LIMIT 1"
    ).fetchone():
        raise ValueError("存在无法确认分类的交易记录")
    row = con.execute(
        "SELECT value_json FROM settings WHERE key='app_settings'"
    ).fetchone()
    if not row or not isinstance(json.loads(row[0]), dict):
        raise ValueError("账本设置缺失或损坏")
    return json.loads(row[0])


def files(root):
    for folder, dirs, names in os.walk(root, onerror=raise_io):
        for name in dirs + names:
            p = Path(folder) / name
            info = p.lstat()
            if (
                p.is_symlink()
                or getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("请先移除数据目录中的链接或目录联接")
            if (
                name in names
                and p.parent == root
                and name in (DB, DB + "-wal", DB + "-shm", DB + "-journal","operations.sqlite","operations.sqlite-wal","operations.sqlite-shm","operations.sqlite-journal")
            ):
                continue
            if name in names:
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("数据目录包含非常规文件")
                rel = p.relative_to(root)
                if rel.parts and rel.parts[0] == "telemetry":
                    continue
                if name.startswith("summary_") and name.endswith(".json"):
                    continue
                yield p


def raise_io(error):
    raise error


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1048576), b""):
            h.update(block)
    return h.hexdigest()


def copy_checked(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as r, dst.open("xb") as w:
        shutil.copyfileobj(r, w)
        w.flush()
        os.fsync(w.fileno())
    if digest(src) != digest(dst):
        raise ValueError("复制校验不一致，请关闭旧版后重试")


def csv_summary(root):
    directory = root / "data"
    count, latest, incomplete = 0, "", 0
    for path in directory.glob("*.csv"):
        if path.is_symlink():
            raise ValueError("行情目录包含链接")
        count += 1
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - 4096))
            lines = f.read().strip().splitlines()
        try:
            date = lines[-1].split(b",", 1)[0].strip(b'"').decode("ascii")
            latest = max(latest, dt.date.fromisoformat(date).isoformat())
        except (IndexError, UnicodeError, ValueError):
            incomplete += 1
    return dict(daily=count, latest_daily=latest, unchecked_csv=incomplete)


def inspect(root):
    with closing(connect(root / DB)) as c:
        settings = check(c)
        cols = [r[1] for r in c.execute("PRAGMA table_info(trades)")]
        acct = "account_type" if "account_type" in cols else "'real'"
        real, codes, hist, paper, last = c.execute(f"""
            SELECT count(*) filter(where {acct}='real' and status='open'),
                   count(distinct code) filter(where {acct}='real' and status='open'),
                   count(*) filter(where {acct}='real' and status='closed'),
                   count(*) filter(where {acct}='paper'),max(max(buy_date,coalesce(sell_date,'')))
            FROM trades""").fetchone()
        stars = c.execute(
            "SELECT count(*) FROM watchlist WHERE status='focus'"
        ).fetchone()[0]
        return dict(
            path=str(root),
            id=identity(c),
            real=real,
            codes=codes,
            history=hist,
            paper=paper,
            stars=stars,
            last=last,
            **csv_summary(root),
            external=(settings.get("data") or {}).get("v2_data_dir", ""),
        )


def reserve_space(src, dest):
    size = sum(p.stat().st_size for p in files(src)) + (src / DB).stat().st_size
    wal = src / (DB + "-wal")
    if wal.exists():
        size += wal.stat().st_size
    if shutil.disk_usage(dest).free < size * 2 + 2**20 * 16:
        raise ValueError("可用空间不足，已停止复制")


@contextmanager
def frozen(root):
    # Hold the single-writer reservation across the snapshot and verification.
    with closing(connect(root / DB, "rw")) as guard:
        guard.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            guard.rollback()


def snapshot(src, dst):
    if src == dst or src in dst.parents:
        raise ValueError("备份位置不能在原数据目录内")
    reserve_space(src, dst)
    with (
        closing(connect(src / DB)) as original,
        closing(sqlite3.connect(dst / DB)) as target,
    ):
        check(original)
        deadline = time.monotonic() + 90

        def progress(status, remaining, total):
            if (
                status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                or time.monotonic() > deadline
            ):
                raise ValueError("数据库忙或备份超时，请退出旧程序重试")

        original.backup(target, pages=512, progress=progress)
        check(target)
        target.execute("PRAGMA journal_mode=DELETE")
    paths = set(files(src))

    def fingerprints():
        return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in files(src)}

    before = fingerprints()
    for p in paths:
        copy_checked(p, dst / p.relative_to(src))
    if (
        paths != set(files(src))
        or before != fingerprints()
        or csv_summary(src) != csv_summary(dst)
    ):
        raise ValueError("数据文件正在更新，请稍后重试")
    sync_dir(dst)


def compare(old, new):
    """Compare every original column, including private settings. Never log the values."""
    with closing(connect(new / DB)) as c:
        check(c)
        c.execute("ATTACH DATABASE ? AS prev", ((old / DB).as_uri() + "?mode=ro",))
        for (name,) in c.execute(
            "SELECT name FROM prev.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ):
            table = '"' + name.replace('"', '""') + '"'
            cols = [r[1] for r in c.execute(f"PRAGMA prev.table_info({table})")]
            fields = ",".join('"' + k.replace('"', '""') + '"' for k in cols)
            if c.execute(
                f"SELECT {fields} FROM prev.{table} EXCEPT SELECT {fields} FROM main.{table} LIMIT 1"
            ).fetchone():
                raise ValueError("逐表数据核对未通过")
            if (
                name != "strategies"
                and c.execute(f"SELECT count(*) FROM prev.{table}").fetchone()
                != c.execute(f"SELECT count(*) FROM main.{table}").fetchone()
            ):
                raise ValueError("迁移记录数不一致")


class Store:
    def __init__(self, home=HOME, base=BASE):
        self.home, self.base = home, base
        self.binding = home / "binding.json"
        self.pending = home / "pending.json"
        self.default = home / "storage"
        self.backups = home / "backups"
        self.lock = None
        self.active = False
        self.data = {}
        self.problem = ""
        self.load()

    def load(self):
        self.problem, self.data = "", {}
        try:
            if self.binding.exists():
                d = json.loads(self.binding.read_text("utf8"))
                if not Path(d["path"]).is_absolute() or not uuid.UUID(d["id"]):
                    raise ValueError
                self.data = d
                if tuple(map(int, d["version"].split("."))) > tuple(
                    map(int, VERSION.split("."))
                ):
                    self.problem = "绑定来自更高版本，请使用新版程序"
            else:
                self.problem = (
                    "首次使用，请确认账本"
                    if not (self.home / "bound").exists()
                    else "绑定文件丢失"
                )
            if self.pending.exists():
                self.problem = "迁移或恢复未完成，请核对以下副本"
            elif (self.home / "recover").exists():
                self.problem = "已进入恢复模式，可取消并继续使用原账本"
        except Exception:
            self.problem = "绑定损坏，请选择已核实的账本"

    @property
    def root(self):
        return Path(self.data.get("path", self.default))

    def path(self, raw):
        p = Path(raw).expanduser()
        if not raw or not p.is_absolute() or str(p).startswith(("//", chr(92) * 2)):
            raise ValueError("请输入本机绝对路径")
        p = p.resolve()
        if TEST and not p.is_relative_to(HOME):
            raise ValueError("测试禁止访问隔离目录之外的数据")
        if os.name == "nt":
            import ctypes

            if ctypes.windll.kernel32.GetDriveTypeW(str(p.anchor)) != 3:
                raise ValueError("请选择本机固定磁盘")
        return p

    def acquire(self):
        if self.lock:
            return
        private(self.home)
        f = (self.home / "instance.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise RuntimeError("已有工作台实例，请使用已打开的窗口")
        self.lock = f
        self.load()

    def verify(self):
        if not self.data:
            raise ValueError("未绑定账本")
        root = self.path(str(self.root))
        with closing(connect(root / DB, "rw")) as c:
            if identity(c) != self.data["id"]:
                raise ValueError("账本 ID 不匹配，已停止启动")

    def upgrade(self):
        """Schema-only migration. Retain ledger identity and all original rows."""
        from .ledger import migrate
        if self.data.get("version")!="1.7.3" or self.active or not self.lock or self.problem:
            raise ValueError("未确认旧版绑定")
        self.verify()
        with closing(connect(self.root/DB)) as c:
            check(c)
            version=c.execute("PRAGMA user_version").fetchone()[0]
        if version==173:
            saved=self.backup()
            atomic(self.home/"rollback-v173.json",dict(binding=self.data,backup=str(saved)))
            with closing(connect(self.root/DB,"rw")) as c,c:
                c.row_factory=sqlite3.Row
                c.execute("BEGIN IMMEDIATE")
                if identity(c)!=self.data["id"]: raise ValueError("账本 ID 异常")
                migrate(c)
                if c.execute("SELECT count(*) FROM trades").fetchone()[0]!=c.execute("SELECT count(*) FROM lots").fetchone()[0]:
                    raise ValueError("批次核对失败")
                c.execute("PRAGMA user_version=180")
        self.publish(self.root,self.data["id"])

    def activate(self):
        if self.problem or not self.lock or self.lock.closed:
            raise ValueError("尚未获取可用绑定")
        self.verify()
        with tempfile.TemporaryFile(dir=self.root):
            pass
        with frozen(self.root), closing(connect(self.root / DB)) as c:
            check(c)
            for table in (
                "strategies",
                "alerts",
                "scan_history",
                "daily_voids",
                "active_discovery_plans",
                "opportunity_events",
                "alert_delivery",
                "trade_requests",
                "alert_receipts","fills","lots","allocations","ledger_audit","cashflows",
            ):
                c.execute(f"SELECT 1 FROM {table} LIMIT 0")
            if c.execute("PRAGMA user_version").fetchone()[0] != 180:
                raise ValueError("数据库版本异常")
        self.active = True

    def discover(self, raw=None):
        paths = [self.root, self.default, self.base / "storage"]
        if raw:
            p = self.path(raw)
            paths.insert(0, p if (p / DB).is_file() else p / "storage")
        if self.pending.exists():
            try:
                paths.insert(
                    0, Path(json.loads(self.pending.read_text("utf8"))["path"])
                )
            except Exception:
                pass
        if not TEST or self.base.is_relative_to(HOME):
            paths.extend(
                p / "storage"
                for p in itertools.islice(self.base.parent.glob("astock*"), 40)
                if (p / "app.py").is_file() and (p / "backend/db.py").is_file()
            )
        if self.backups.is_dir():
            paths.extend(sorted(self.backups.glob("snapshot-*"), reverse=True)[:10])
        out = []
        for p in dict.fromkeys(paths):
            try:
                p = self.path(str(p))
                if (p / DB).is_file():
                    out.append(inspect(p))
                elif raw and p == paths[0]:
                    out.append(dict(path=str(p), error="未找到数据库"))
            except Exception:
                if not TEST or p.is_relative_to(HOME):
                    out.append(dict(path=str(p), error="不可读或结构异常"))
        return out

    def backup(self, src=None, other=None):
        with MUTEX:
            if src is None:
                self.verify()
                src = self.root
            parent = (
                self.path(other) / "AStockWorkbench-backups" if other else self.backups
            )
            if src == parent or src in parent.parents:
                raise ValueError("请将备份放在数据目录之外")
            private(parent)
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            final = parent / ("snapshot-" + stamp + "-" + uuid.uuid4().hex[:8])
            with tempfile.TemporaryDirectory(dir=parent) as tmp, frozen(src):
                stage = Path(tmp) / "copy"
                stage.mkdir(mode=0o700)
                snapshot(src, stage)
                compare(src, stage)
                stage.rename(final)
                sync_dir(parent)
            atomic(self.home / "last-backup.json", dict(path=str(final), time=stamp))
            return final

    def bind(
        self, source=None, target=None, *, fresh=False, external=None, reuse=False
    ):
        from .db import init_db

        with MUTEX:
            if self.active or not self.lock or self.lock.closed:
                raise ValueError("请先进入恢复模式并退出其他实例")
            if fresh == bool(source):
                raise ValueError("须明确选择已有账本或首次新建")
            if fresh and (
                self.binding.exists()
                or self.pending.exists()
                or (self.home / "bound").exists()
            ):
                raise ValueError("曾绑定或迁移未完成，禁止建立空账本")
            src = self.path(source) if source else None
            dst = self.path(target or str(self.default))
            if src:
                if not (src / DB).is_file():
                    src = src / "storage"
                info = inspect(src)
                if reuse:
                    if (
                        not info["id"]
                        or src.is_relative_to(self.backups)
                        or src == self.base / "storage"
                    ):
                        raise ValueError("请将旧账本或备份恢复到独立目录")
                    return self.publish(src, info["id"])
            if (
                dst.exists()
                or "AStockWorkbench-backups" in dst.parts
                or self.home.is_relative_to(dst)
                or dst.is_relative_to(self.backups)
                or dst.is_relative_to(self.base)
            ):
                raise ValueError("目标必须是程序与备份之外的全新目录，原件不会被覆盖")
            if src and (dst.is_relative_to(src) or src.is_relative_to(dst)):
                raise ValueError("源与目标不能嵌套")
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src:
                self.backup(src)
            with (
                frozen(src) if src else nullcontext(),
                tempfile.TemporaryDirectory(dir=dst.parent) as tmp,
            ):
                stage = private(Path(tmp) / "storage")
                if src:
                    snapshot(src, stage)
                if external:
                    market = self.path(external)
                    if (
                        market.is_relative_to(stage)
                        or not market.is_dir()
                        or not list(market.glob("*.csv"))
                    ):
                        raise ValueError("外部行情目录无 CSV")
                    for p in market.glob("*.csv"):
                        dest = stage / "data" / p.name
                        if dest.exists() and digest(dest) == digest(p):
                            continue
                        if dest.exists() or p.is_symlink():
                            raise ValueError("行情冲突，请分开核对")
                        copy_checked(p, dest)
                with closing(sqlite3.connect(stage / DB)) as c, c:
                    c.row_factory = sqlite3.Row
                    init_db(c, preserve=True)
                    c.execute(
                        "CREATE TABLE IF NOT EXISTS ledger_identity (id TEXT PRIMARY KEY)"
                    )
                    ledger = info["id"] if src and info["id"] else uuid.uuid4().hex
                    c.execute(
                        "INSERT OR IGNORE INTO ledger_identity VALUES (?)", (ledger,)
                    )
                    c.execute("PRAGMA user_version=180")
                if src:
                    compare(src, stage)
                inspect(stage)
                if external:
                    atomic(
                        stage / "import-source.json",
                        dict(path=str(market), **csv_summary(stage)),
                    )
                if dst.exists():
                    raise ValueError("目标已被其他进程创建，请重新选择")
                atomic(self.pending, dict(path=str(dst), id=ledger))
                stage.rename(dst)
                sync_dir(dst.parent)
                self.publish(dst, ledger)

    def publish(self, dst, ledger):
        if (
            dst.is_relative_to(self.base)
            or dst.is_relative_to(self.backups)
            or "AStockWorkbench-backups" in dst.parts
        ):
            raise ValueError("程序目录与备份不能直接绑定")
        with closing(connect(dst / DB, "rw")) as c:
            check(c)
            if (
                identity(c) != ledger
                or c.execute("PRAGMA user_version").fetchone()[0] != 180
            ):
                raise ValueError("账本标识或版本不匹配")
        data = dict(
            path=str(dst), id=ledger, version=VERSION, revision=uuid.uuid4().hex
        )
        atomic(self.home / "bound", True)
        atomic(self.binding, data)
        self.pending.unlink(missing_ok=True)
        (self.home / "recover").unlink(missing_ok=True)
        sync_dir(self.home)
        self.load()


store = Store()
