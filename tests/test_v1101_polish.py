"""Regression tests for the v1.10.1 workbench patch (no live account or external calls)."""
import datetime as dt
from html.parser import HTMLParser
from pathlib import Path
import unittest
from unittest.mock import patch, Mock
from tests import isolation
from backend import strategies, minute_archive, portfolio_risk, ledger, monitor, trajectory_engine

class WorkbenchPolish(unittest.TestCase):
    def test_pullback_features_use_prior_lows_and_completed_bars(self):
        bars = [dict(date=f"2026-01-{i+1:02d}", close=10+i*.1, low=9.9+i*.1) for i in range(23)]
        result = strategies.pullback_research_features(bars)
        self.assertAlmostEqual(result["prior_low5"], bars[-6]["low"])
        self.assertGreater(result["ma_slope_3d_pct"]["20"], 0)
        self.assertFalse(result["close_below_prior_low"])
        bars[-1]["close"] = 10
        self.assertTrue(strategies.pullback_research_features(bars)["close_below_prior_low"])
        bars[-2]["low"] = float("nan")
        self.assertIsNone(strategies.pullback_research_features(bars))
    def test_extra_minutes_cannot_mask_missing_regular_bar(self):
        rows = [dict(time=x,complete=True) for x in minute_archive._TRADING_MINUTES_240[:-1]] + [dict(time="09:30",complete=True)]
        with patch.object(minute_archive,"get_monitor_window",return_value=None), patch.object(minute_archive,"get_bars",return_value=rows):
            info = minute_archive.day_completeness("600980","2026-12-31")
        self.assertEqual(info["complete_bars"],240)
        self.assertEqual(info["regular_complete_bars"],239)
        self.assertEqual(info["extra_complete_bars"],1)
        self.assertEqual(info["missing_bars"],1)
        self.assertEqual(info["full_day_completeness_pct"],99.6)
    def test_add_preview_preserves_original_lot_risk(self):
        cfg = {"max_risk_yuan":100,"commission_wan":2.5,"min_commission_5":True,"hard_stop_pct":7.5}
        position = dict(code="600980",total=200,base=2010,diluted=10.05,breakeven=10.11,sellable=100,locked=100,batches=[
            dict(buy_price=10,buy_fee=5,hard_stop=9.5,shares=100),dict(buy_price=10,buy_fee=5,hard_stop=9.8,shares=100)])
        with patch.object(portfolio_risk.db,"get_settings",return_value={"account":cfg}), patch.object(ledger,"positions",return_value=[position]), patch.object(portfolio_risk,"cash_trust",return_value={"verified":True,"cash":10000,"label":"本地估算"}), patch.object(portfolio_risk.db,"get_active_reserved_cash",return_value=(0,[])):
            a=portfolio_risk.add_preview("600980",100,10.1,9.8,"2026-12-31")
            b=portfolio_risk.add_preview("600980",100,10.1,9.7,"2026-12-31")
            self.assertEqual(a["before"]["risk"],b["before"]["risk"])
            self.assertGreater(b["after"]["risk"],a["after"]["risk"])
            self.assertEqual(a["after"]["locked"],200)
            self.assertEqual(a["after"]["sellable"],100)
            self.assertAlmostEqual(a["after"]["risk"],a["before"]["risk"]+a["incremental_risk"])
            self.assertFalse(a["executable"])
            with self.assertRaises(ValueError):
                portfolio_risk.add_preview("600980",float("inf"),10.1,9.8,"2026-12-31")
    def test_monitor_requires_recent_automatic_patrol(self):
        now=dt.datetime(2026,12,31,10,0,tzinfo=dt.timezone(dt.timedelta(hours=8)))
        thread=Mock();thread.is_alive.return_value=True
        state={"running":True}
        with patch.object(monitor,"now_beijing",return_value=now),patch.object(monitor,"_MONITOR_THREAD",thread),patch.object(monitor,"MONITOR_STATE",state),patch.object(monitor,"get_market_session_info",return_value={"is_open":True}) as session:
            self.assertEqual(monitor.get_monitor_state()["patrol_health"],"waiting")
            state["last_auto_patrol_stamp"]=now.isoformat()
            self.assertEqual(monitor.get_monitor_state()["patrol_health"],"healthy")
            state["quote_warnings"]=["stale"]
            self.assertEqual(monitor.get_monitor_state()["patrol_health"],"degraded")
            session.return_value={"is_open":False}
            self.assertEqual(monitor.get_monitor_state()["patrol_health"],"idle_closed")
    def test_deviation_only_compares_after_freeze(self):
        v=dict(version="V1",created_at="2026-12-31T10:00:00+08:00",trajectory=[dict(time="10:15",pred=10,low=9.8,high=10.2),dict(time="10:30",pred=10.3,low=10.1,high=10.5)])
        actual=dict(time="10:20",close=10.1,complete=True)
        a=trajectory_engine.describe_frozen_deviation(v,"2026-12-31",actual)
        self.assertEqual(a["diff"],0)
        self.assertNotIn("diff",trajectory_engine.describe_frozen_deviation(dict(v,run_mode="backfill"),"2026-12-31",actual))
        self.assertNotIn("diff",trajectory_engine.describe_frozen_deviation(dict(v,created_at="2026-12-31T10:21:00+08:00"),"2026-12-31",actual))
    def test_dock_is_in_chart_column_not_below_right_sidebar(self):
        class Parser(HTMLParser):
            def __init__(self):
                super().__init__();self.stack=[];self.parents={};self.counts={}
            def handle_starttag(self,tag,attrs):
                a=dict(attrs)
                if "id" in a:
                    self.counts[a["id"]]=self.counts.get(a["id"],0)+1
                    self.parents[a["id"]]=list(self.stack)
                if tag not in {"input","img","br","hr","meta","link","area","base","col","embed","param","source","track","wbr"}:
                    self.stack.append((tag,a))
            def handle_endtag(self,tag):
                for i in range(len(self.stack)-1,-1,-1):
                    if self.stack[i][0]==tag:
                        del self.stack[i:];break
        p=Parser();p.feed((Path(__file__).resolve().parents[1]/"static/index.html").read_text())
        self.assertTrue(any("chart-main-col" in a.get("class","").split() for _,a in p.parents["chartBottomDock"]))
        self.assertFalse(any("chart-main-col" in a.get("class","").split() for _,a in p.parents["planCard"]))
        for key in ["coach","coachTitle","coachBody","trajectoryBox","trajectoryTitle","trajectoryBody","planCard","mainChartCanvas"]:
            self.assertEqual(p.counts[key],1)
