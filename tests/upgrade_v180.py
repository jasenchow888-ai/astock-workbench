"""Create an actual disposable v1.7.3 installation from local git objects."""

from tests.upgrade_v173 import BASE, process, isolation
from pathlib import Path
import subprocess

OLD = "416b524a65c25659f94ac5c3eba958f0d2dc5ba7"
if __name__ == "__main__":
    old = Path(isolation.root.name) / "old"
    for name in subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", OLD, "app.py", "backend", "static"],
        cwd=BASE,
        text=True,
    ).splitlines():
        p = old / name
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_bytes(
            subprocess.check_output(["git", "show", OLD + ":" + name], cwd=BASE)
        )
    process(
        old,
        """
import app
app._on_startup()
app.storage_action("bind",dict(fresh=True,confirmed=True))
""",
    )
    prior = process(
        old,
        """
import app
app._on_startup()
assert app.store.active
for i in range(2):app.db.create_trade(dict(code="600111",buy_price=10+i,shares=100,buy_date="2026-12-25"))
app.db.upsert_watchlist(dict(code="600111",status="focus"))
print(app.store.data["id"])
""",
    )
    process(
        BASE,
        """
import app
from unittest.mock import patch
app._on_startup()
s=app.store
assert not s.active and app.storage_status()["upgrade"]
def crash(c):
    c.execute("CREATE TABLE fail_me(id INTEGER)")
    raise ValueError("abort")
with patch.object(app.ledger,"migrate",crash):
    try:s.upgrade()
    except ValueError as e:assert str(e)=="abort"
    else:raise AssertionError
import sqlite3
with sqlite3.connect(s.root/"workbench.db") as c:
    assert c.execute("PRAGMA user_version").fetchone()[0]==173
    assert not c.execute("SELECT * FROM sqlite_master WHERE name='fail_me'").fetchone()
app.storage_action("upgrade",dict(confirmed=True))
assert list(s.backups.glob("snapshot-*"))
print("rollback + backup verified")
""",
    )
    check = """
import app
app._on_startup()
assert app.store.active,app.store.problem
assert len(app.db.list_watchlist("focus"))==1
assert app.ledger.positions("2026-12-29")[0]["total"]==200
assert len(app.executions()["fills"])==2
print(app.store.data["id"])
"""
    for i in range(2):
        assert process(BASE, check) == prior
    process(
        old,
        """
import app
app._on_startup()
assert not app.store.active
print("old writer refused")
""",
    )
