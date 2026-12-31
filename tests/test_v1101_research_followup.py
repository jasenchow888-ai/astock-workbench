"""Isolated causal research and execution replay checks, no live market or notifications."""
from tests import isolation
import datetime as dt
import sqlite3
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from backend import minute_study as ms, trade_replay as tr, holding_observations as ho, minute_archive, ledger, db

CFG={"commission_wan":2.5,"min_commission_5":True}
def rows(day, price=10.0):
    return [dict(time=t,open=price,close=price,high=price+.02,low=price-.02,trade_date=day,
                 complete=1,source=ms.SOURCE,bar_kind="minute_ohlc",volume=100,
                 amount=price*100,volume_unit="shares",amount_unit="yuan") for t in ms.MINUTES]

class ResearchFollowup(unittest.TestCase):
    def test_strict_minute_sessions_and_future_independence(self):
        day="2026-12-29"; data=rows(day)
        self.assertEqual(len(ms.validate_day(data,day)),240)
        self.assertIsNone(ms.validate_day(data[:-1],day))
        self.assertIsNone(ms.validate_day(data[:-1]+[data[0]],day))
        data[8]["source"]="demo"
        self.assertIsNone(ms.validate_day(data,day))
        data=rows(day)
        before=list(ms.sample_rows({(day,"600980"):ms.validate_day(data,day)},15))
        data[30].update(close=10.4,high=10.4)
        after=list(ms.sample_rows({(day,"600980"):ms.validate_day(data,day)},15))
        self.assertEqual(before[0][:4],after[0][:4])
        self.assertEqual(before[0][5:],after[0][5:])
        self.assertNotEqual(before[0][4],after[0][4])
        self.assertEqual(before[0][2],"09:46")
        self.assertTrue(all(r[2] not in ("11:16","11:30","15:00") for r in before))
    def test_chronological_calibration_and_common_benchmark(self):
        days=[d.isoformat() for i in range(12) if (d:=dt.date(2026,12,14)+dt.timedelta(days=i)).weekday()<5]
        sessions={(day,"600980"):ms.validate_day(rows(day,10+i*.01),day) for i,day in enumerate(days)}
        self.assertEqual(ms.study(sessions)["status"],"data_insufficient")
        with patch.multiple(ms,MIN_TRAIN=3,MIN_CAL=2,MIN_TEST=2):
            result=ms.study(sessions,train_end=days[4],cal_end=days[6])
        self.assertEqual(result["status"],"retrospective_holdout")
        self.assertEqual(result["split"]["train"][2],5)
        for h,x in result["horizons"].items():
            self.assertEqual(len(x["results"]),8)
            self.assertEqual(len({m["samples"] for m in x["results"]}),1)
            self.assertTrue(all(m["days"]==3 for m in x["results"]))
            self.assertTrue(all(m["skill"] is None for m in x["results"]))
    def test_fifo_replay_and_missing_not_failure(self):
        days=["2026-12-29","2026-12-30","2026-12-31"]
        row=dict(code="600980",buy_day="2026-12-28",sell_day=days[0],qty=100,cost=100500,
                 buy_price=1000,sell_price=1010,sell_clock="10:30:20",buy_id=1,sell_id=2,realized=-20)
        data={days[0]:rows(days[0],10),days[2]:rows(days[2],11)}
        a=tr.replay_allocation(row,days,data,CFG)
        self.assertEqual(a["status"],"data_insufficient")
        self.assertIsNone(a["all_three_touch"])
        self.assertIsNone(a["first_touch"])
        self.assertIsNotNone(a["after_sell_touch"])
        data[days[1]]=rows(days[1],10.1)
        b=tr.replay_allocation(row,days,data,CFG)
        self.assertTrue(b["all_three_touch"])
        self.assertTrue(b["first_touch"].startswith(days[1]))
        self.assertEqual(b["realized_net"],-.2)
        self.assertEqual(b["same_day_after_sell_status"],"verified")
        self.assertIsNone(b["same_day_after_sell_touch"])
        self.assertEqual(tr.replay_allocation(row,days,data,CFG,corporate=True)["status"],"ledger_review_required")
    def test_actual_sql_review_and_archive_units(self):
        c=sqlite3.connect(":memory:")
        c.row_factory=sqlite3.Row
        for sql in ledger.SCHEMA:c.execute(sql)
        minute_archive.ensure_schema(c)
        c.execute("INSERT INTO fills(id,account_type,account,market,code,day,clock,side,qty,price,fee,basis) VALUES(1,'real','default','SH','600980','2026-12-28','','buy',100,1000,500,'actual'),(2,'real','default','SH','600980','2026-12-29','','sell',100,1010,520,'actual')")
        c.execute("INSERT INTO allocations VALUES(2,1,100,100500,520,-20,1)")
        for day in ("2026-12-29","2026-12-30","2026-12-31"):
            for b in rows(day,11):
                c.execute("INSERT INTO minute_bars(code,trade_date,minute_time,open,high,low,close,volume,amount,source,complete) VALUES(?,?,?,?,?,?,?,?,?,?,1)",("600980",day,b["time"],b["open"],b["high"],b["low"],b["close"],100,b["amount"],ms.SOURCE))
        c.commit()
        @contextmanager
        def conn():
            yield c
            c.commit()
        with patch.object(db,"get_conn",conn),patch.object(db,"get_settings",return_value={"account":CFG}):
            a=minute_archive.get_bars("600980","2026-12-29")
            self.assertEqual(a[0]["volume_unit"],"shares")
            self.assertEqual(a[0]["amount_unit"],"yuan")
            c.execute("UPDATE minute_bars SET amount=NULL WHERE minute_time='09:31'")
            c.commit()
            self.assertIsNone(minute_archive.get_bars("600980","2026-12-29")[0]["amount_unit"])
            result=tr.review(now=dt.datetime(2026,12,31,16,30))
            self.assertEqual(result["complete_count"],1)
            self.assertEqual(result["touch_count"],1)
            self.assertEqual(result["rows"][0]["realized_net"],-.2)
            self.assertEqual(tr.review(account_type="paper",now=dt.datetime(2026,12,31,16,30))["allocation_count"],0)
        c.close()
    def test_opt_in_holding_observation_dedup_without_reservation(self):
        from tests import test_v172_regression
        from backend import monitor, market_data as md
        fixture=test_v172_regression.IsolatedV172RegressionTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        t=db.create_trade(dict(code="600701",name="合成",buy_price=10,shares=100,hard_stop=9.25,soft_stop=9.55,buy_date="2026-12-28"))
        day="2026-12-31"
        db.save_settings({"schedule":{"holding_exit_observation":True},"notify":{"dingtalk_enabled":False,"feishu_enabled":False,"email":{"enabled":False}}})
        market=dict(level="red",light="红灯",entry_blocked=True,freshness="intraday_live")
        with patch.object(monitor,"_HOLDING_OBS_PREV",{}),patch.object(monitor,"get_market_thermometer",return_value=market),patch.object(monitor,"reserve_opportunity_event") as reserve:
            for minute,price in ((0,10.0),(1,10.2),(2,10.0),(3,10.2),(4,9.2)):
                clock=dt.datetime(2026,12,31,10,minute,10,tzinfo=md.BJ_TZ)
                q={"600701":dict(price=price,bid1=price,ask1=price+.01,open=10,prev_close=10,high=10.2,is_live=True,is_demo=False,time=clock.strftime("%Y%m%d%H%M%S"))}
                with patch.object(monitor,"fetch_realtime_quotes",return_value=q):
                    monitor.evaluate_intraday_once(now_bj=clock)
            alerts=db.list_alerts(limit=100)
            recovered=[a for a in alerts if "持仓回本观察"==a["title"]]
            self.assertEqual(len(recovered),1)
            self.assertTrue(any("触及盘中硬止损"==a["title"] for a in alerts))
            reserve.assert_not_called()
            self.assertEqual(db.list_trades("open","real")[0]["hard_stop"],t["hard_stop"])

    def test_observations_fail_closed(self):
        t=dict(shares=100,buy_price=10,buy_fee=5,hard_stop=9.5,soft_stop=9.8)
        self.assertEqual(ho.exit_observations(t,10.2,10,10.3,CFG)[0][0],"holding_cost_recovered")
        self.assertEqual(ho.exit_observations(t,10.2,10,10.3,CFG,locked=True),[])
        self.assertEqual(ho.exit_observations(t,9.7,10,11,CFG),[])
        day="2026-12-31"; now=dt.datetime(2026,12,31,9,36,30)
        b=rows(day)[:6]
        for i,r in enumerate(b):
            p=10+i*.01
            r.update(open=p,close=p,high=p+.01,low=p-.01,amount=p*100)
        self.assertIsNotNone(ho.stabilization(b,now,10.05,10.06))
        self.assertIsNone(ho.stabilization(b,now+dt.timedelta(minutes=3),10.05,10.06))
        b[4]["amount"]=None
        self.assertIsNone(ho.stabilization(b,now,10.05,10.06))
if __name__=="__main__":unittest.main()
