"""Standalone isolated fresh-process rehearsal. Requires local git history (no fetch)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from tests import isolation

BASE = Path(__file__).resolve().parents[1]
REV = "14445a62d9690cf9e98b2a00187417d9ff92611d"
GUARD = """
import sys, os
from pathlib import Path
def offline(event,args):
    if event in ("socket.connect","socket.getaddrinfo","socket.sendto"):
        raise RuntimeError("no network")
sys.addaudithook(offline)
assert (Path(os.environ["ASTOCK_TEST_ROOT"])/".isolated").is_file()
"""


def process(base, script):
    result = subprocess.run(
        [sys.executable, "-B", "-c", GUARD + script],
        cwd=base,
        check=True,
        text=True,
        capture_output=True,
    )
    print(base.name, result.stdout.strip())
    return result.stdout.strip()


def main():
    root = Path(isolation.root.name)
    a, b, c = [root / ("astock-" + name + " 测试") for name in "ABC"]
    (a / "backend").mkdir(parents=True)
    (a / "backend/db.py").write_bytes(
        subprocess.check_output(["git", "show", REV + ":backend/db.py"], cwd=BASE)
    )
    (a / "backend/__init__.py").touch()
    (a / "app.py").touch()
    for dest in (b, c):
        dest.mkdir()
        for folder in ("backend", "static"):
            shutil.copytree(
                BASE / folder,
                dest / folder,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        shutil.copyfile(BASE / "app.py", dest / "app.py")
    process(
        a,
        """
from backend import db
assert Path(db.STORAGE_DIR)==Path.cwd()/"storage"
db.init_db()
for i in range(4):
    db.create_trade(dict(account_type="real" if i<3 else "paper",code=str(600001+i),
                         buy_price=10,shares=100,buy_date="2026-12-25"))
for i in range(9):
    db.upsert_watchlist(dict(code=str(600111+i),status="focus"))
db.add_alert("600001","test","info","test","test")
db.set_meta("alert_delivery_state",{"2026-12-25:trade_1:hard_stop:9.25":
    dict(local_logged=True,completed=True,completed_at=1798207200,sent_channels=["dingtalk"])})
db.record_daily_void("2026-12-25","600123","soft_stop")
for i, status in enumerate(["sent","unknown"]):
    event=dict(signal_id=status,trade_date="2026-12-25",code=str(600151+i),session_bucket="morning")
    assert db.reserve_opportunity_event(event,consume_quota=True)["ok"]
    db.update_opportunity_delivery(status,status=status,delivery_status="platform_accepted" if i==0 else "unknown")
db.upsert_active_discovery_plan("2026-12-25","600123",plan_id="P",strategy_id="v1_ultrashort",
    effective_at="2026-12-25 10:20:00",effective_hhmm="10:20",invalid_price=9.25)
db.update_trade_peak_price(1,11.23)
db.save_scan_history("v1_ultrashort","test","2026-12-25","green",[])
print("v1.7.2 fixture seeded")
""",
    )
    src = a / "storage" / "workbench.db"
    before = src.read_bytes()
    process(
        b,
        """
import app
app._on_startup()
assert not app.store.active
item, = app.store.discover()
assert (item["real"],item["stars"],item["paper"])==(3,9,1)
app.storage_action("bind",dict(source=item["path"],confirmed=True))
assert app.store.binding.exists()
print("backup and migration completed")
""",
    )
    check = """
import app
from backend import db,market_data,telemetry
app._on_startup()
s = app.store
assert s.active, s.problem
assert s.root==Path(db.STORAGE_DIR)==Path(market_data.STORAGE_DIR)
assert Path(telemetry._telemetry_dir()).parent==s.root
assert len(db.list_watchlist("focus"))==9 and len(db.list_trades(account_type="paper"))==1
assert len(db.list_alerts())==1 and db.get_meta("alert_delivery_state")
assert db.get_active_discovery_plan("2026-12-25","600123")["plan_id"]=="P"
assert db.is_code_voided_today("2026-12-25","600123")
assert any(t["peak_price"]==11.23 for t in db.list_trades())
assert db.get_latest_scan()
assert len(db.get_quota_usage("2026-12-25")["occupied_codes"])==2
assert not db.reserve_opportunity_event(dict(signal_id="retry",code="600151",trade_date="2026-12-25"))["ok"]
assert len(list(s.backups.glob("snapshot-*")))==1
print(s.data["id"])
"""
    uid = process(
        b,
        check
        + """
assert len(db.list_watchlist("holding"))==3
db.create_trade(dict(code="600099",shares=100,buy_price=10))
""",
    )
    assert before == src.read_bytes()
    a.rename(root / "old-moved")
    assert process(c, check + 'assert len(db.list_watchlist("holding"))==4\n') == uid
    assert process(c, check + 'assert len(db.list_watchlist("holding"))==4\n') == uid
    print(
        "unchanged original, one migration, same ID, 4 real + 1 paper + 9 stars, sent/unknown veto OK"
    )


if __name__ == "__main__":
    main()
