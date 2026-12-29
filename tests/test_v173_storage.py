import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tests import isolation
from backend import db, storage, windows
from backend.storage import Store, DB, inspect


class Upgrade(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="工作 台 ")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.home = self.dir / "local"
        self.old = self.dir / "astock-A" / "storage"
        self.old.mkdir(parents=True)
        (self.old / "data").mkdir()
        (self.old / "data" / "600001.csv").write_text("date,close\n2026-12-25,9.9")
        (self.old.parent / "backend").mkdir()
        (self.old.parent / "app.py").touch()
        (self.old.parent / "backend/db.py").touch()
        self.seed(self.old)

    def seed(self, path):
        with (
            patch.object(db, "STORAGE_DIR", str(path)),
            patch.object(db, "DB_PATH", str(path / DB)),
        ):
            db.init_db()
            for n in range(4):
                db.create_trade(
                    dict(
                        code=str(600001 + n),
                        buy_price=10,
                        shares=100,
                        account_type="paper" if n == 3 else "real",
                        buy_date="2026-12-25",
                    )
                )
            for n in range(9):
                db.upsert_watchlist(dict(code=str(600021 + n), status="focus"))
            db.reserve_opportunity_event(
                dict(
                    signal_id="old",
                    code="600081",
                    trade_date="2026-12-25",
                    session_bucket="morning",
                ),
                consume_quota=True,
            )
            db.update_opportunity_delivery(
                "old", status="sent", delivery_status="platform_accepted"
            )
            db.record_daily_void("2026-12-25", "600082", "soft_stop")

    def boot(self, suffix="B"):
        base = self.dir / ("astock-" + suffix)
        base.mkdir(exist_ok=True)
        s = Store(self.home, base)
        s.acquire()
        self.addCleanup(s.lock.close)
        return s

    def test_abc_upgrade_restore_and_event(self):
        b = self.boot()
        self.assertEqual(b.discover()[0]["stars"], 9)
        b.bind(str(self.old.parent))
        b.verify()
        item = inspect(b.root)
        self.assertEqual(
            (item["real"], item["paper"], item["stars"], item["daily"]), (3, 1, 9, 1)
        )
        with (
            patch.object(db, "DB_PATH", str(b.root / DB)),
            patch.object(db, "STORAGE_DIR", str(b.root)),
        ):
            db.create_trade(dict(code="600099", shares=100, buy_price=10))
        b.lock.close()
        self.old.parent.rename(self.dir / "moved-A")
        c = self.boot("C")
        self.assertFalse(c.problem)
        c.verify()
        self.assertEqual(b.data, c.data)
        self.assertEqual(inspect(c.root)["real"], 4)
        with (
            patch.object(db, "DB_PATH", str(c.root / DB)),
            patch.object(db, "STORAGE_DIR", str(c.root)),
        ):
            self.assertIn("600081", db.get_quota_usage("2026-12-25")["occupied_codes"])
            self.assertTrue(db.is_code_voided_today("2026-12-25", "600082"))
        snap = c.backup(other=str(self.dir / "异盘"))
        c.bind(str(snap), str(self.dir / "恢复 副本"))
        self.assertEqual(inspect(c.root)["real"], 4)
        self.assertEqual(inspect(b.root)["real"], 4)
        self.assertEqual(c.data["id"], item["id"])

    def test_closed_busy_space_and_second_process(self):
        b = self.boot()
        with self.assertRaises(RuntimeError):
            Store(self.home).acquire()
        with closing(sqlite3.connect(self.old / DB)) as c:
            c.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                b.bind(str(self.old))
        with patch("shutil.disk_usage") as du:
            du.return_value.free = 1
            with self.assertRaises(ValueError):
                b.bind(str(self.old))
        original = (self.old / DB).read_bytes()
        with (
            patch("backend.storage.snapshot", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            b.bind(str(self.old))
        self.assertEqual((self.old / DB).read_bytes(), original)
        self.assertFalse(b.binding.exists())
        self.assertEqual(inspect(self.old)["real"], 3)

    def test_wal_committed(self):
        b = self.boot()
        with closing(sqlite3.connect(self.old / DB)) as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("UPDATE trades SET peak_price=11.17")
            c.commit()
            b.bind(str(self.old))
        with closing(sqlite3.connect(b.root / DB)) as new:
            self.assertEqual(
                new.execute("SELECT min(peak_price) FROM trades").fetchone()[0], 11.17
            )

    def test_interrupt_offline_identity_and_bad_binding(self):
        b = self.boot()
        with (
            patch.object(b, "publish", side_effect=OSError("power loss")),
            self.assertRaises(OSError),
        ):
            b.bind(str(self.old))
        b.load()
        self.assertTrue(b.pending.exists())
        self.assertFalse(b.binding.exists())
        b.bind(str(b.default), reuse=True)
        b.verify()
        b.data["id"] = "other"
        with self.assertRaises(ValueError):
            b.verify()
        b.load()
        path = b.root
        path.rename(self.dir / "offline")
        with self.assertRaises(ValueError):
            b.verify()
        self.assertFalse(path.exists())
        b.binding.write_text("invalid")
        b.load()
        self.assertIn("损坏", b.problem)
        self.assertEqual(inspect(self.old)["real"], 3)

    def test_existing_target_and_empty_install(self):
        b = self.boot()
        with self.assertRaises(ValueError):
            b.bind()
        b.bind(fresh=True)
        self.assertEqual(inspect(b.root)["real"], 0)
        self.assertGreaterEqual(len(b.discover()), 2)
        with self.assertRaises(ValueError):
            b.bind(str(self.old))
        self.assertEqual(inspect(self.old)["real"], 3)
        self.assertEqual(inspect(b.root)["real"], 0)

    def test_task_repair_keeps_disabled_tasks(self):
        for enabled in [True, False]:
            state = windows.parse(
                f"<Task><Settings><Enabled>{str(enabled).lower()}</Enabled></Settings>"
                "<Actions><Exec><Command>启动炒股工作台.bat</Command></Exec></Actions></Task>"
            )
            with (
                patch.object(windows, "query", return_value=state),
                patch("subprocess.run") as run,
            ):
                windows.schedule(True, None, repair=True)
                self.assertEqual(run.call_count, int(enabled))
                if enabled:
                    self.assertIn("/Change", run.call_args.args[0])
                    self.assertIn(str(windows.ENTRY), run.call_args.args[0][-1])
