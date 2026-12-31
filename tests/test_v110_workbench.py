"""The research page serves fixed aggregates and upgrades a verified temporary installation."""

import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests import isolation  # noqa: F401 (sets the offline test root)
from tests.test_v171_integration import _asgi_request

import app
from upgrade_inplace import upgrade_inplace


class QuantWorkbenchTest(unittest.TestCase):
    def test_published_results_work_without_accessing_the_ledger(self):
        with patch.object(
            app.store,
            "verify",
            side_effect=AssertionError("research touched the ledger"),
        ) as verify:
            with (
                patch.object(app.store, "lock", object()),
                patch.object(app.store, "active", True),
            ):
                status, dev = _asgi_request(
                    app.app, "GET", "/api/quant-research/development"
                )
                self.assertEqual(status, 200)
                status, final = _asgi_request(
                    app.app, "GET", "/api/quant-research/final"
                )
                self.assertEqual(status, 200)
                status, receipt = _asgi_request(
                    app.app, "GET", "/api/quant-research/receipt"
                )
                self.assertEqual(status, 200)
                self.assertEqual(dev["archive_sha256"], final["archive_sha256"])
                original = (app.RESEARCH_REPORT_DIR / "development.json").read_bytes()
                self.assertEqual(
                    receipt["development_sha256"], hashlib.sha256(original).hexdigest()
                )
                self.assertEqual(
                    _asgi_request(app.app, "GET", "/api/quant-research/settings")[0],
                    404,
                )
                self.assertEqual(
                    _asgi_request(app.app, "POST", "/api/quant-research/final")[0], 405
                )
            verify.assert_not_called()

    def test_upgrade_copies_research_and_follows_the_bound_ledger(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            source, old, conf, actual = (
                folder / x for x in ("source", "old", "config", "ledger")
            )
            for place in (source, old, conf, actual):
                place.mkdir()
            (source / "app.py").write_text("# candidate\n", encoding="utf-8")
            (old / "app.py").write_text("# old\n", encoding="utf-8")
            (old / "data_home.txt").write_text(str(conf), encoding="utf-8")
            ledger_id = uuid4().hex
            (conf / "binding.json").write_text(
                json.dumps(dict(path=str(actual), id=ledger_id, version="1.8.0")),
                encoding="utf-8",
            )
            # A fallback database also exists. The saved binding is authoritative.
            stray = conf / "workbench.db"
            stray.write_bytes(b"fixture that must stay untouched")
            with sqlite3.connect(actual / "workbench.db") as ledger:
                ledger.execute("CREATE TABLE ledger_identity (id TEXT)")
                ledger.execute("INSERT INTO ledger_identity VALUES (?)", [ledger_id])
                ledger.execute(
                    "CREATE TABLE trades (id INTEGER PRIMARY KEY, code TEXT)"
                )
                ledger.execute("INSERT INTO trades VALUES (1, '600701')")

            relative = Path("docs/reports/v110/final.json")
            (source / relative).parent.mkdir(parents=True)
            data = (app.RESEARCH_REPORT_DIR / "final.json").read_bytes()
            (source / relative).write_bytes(data)
            with self.assertRaisesRegex(ValueError, "源目录与目标安装目录相同"):
                upgrade_inplace(source, source)
            with patch.dict("os.environ", {"ASTOCK_DATA_HOME": ""}):
                result = upgrade_inplace(source, old)

            self.assertEqual((old / relative).read_bytes(), data)
            self.assertEqual(stray.read_bytes(), b"fixture that must stay untouched")
            self.assertEqual(result["db_path"], str(actual / "workbench.db"))
            self.assertEqual(result["ledger_id"], ledger_id)
            self.assertEqual(
                result["before"]["hashes"]["trades"],
                result["after"]["hashes"]["trades"],
            )
            self.assertTrue((Path(result["backup_dir"]) / "workbench.db").exists())
