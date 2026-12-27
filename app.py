"""A股一体化选股与盯盘工作台主程序（FastAPI + SQLite + 浅色交互前端）
启动方式：
  python app.py
  或直接双击【启动炒股工作台.bat】
"""
import argparse
import csv
import datetime as dt
import io
import os
import subprocess
import sys
import threading
import time
import webbrowser

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend.ai_service import ai_journal_review, ai_plan_critique, ai_risk_check, test_ai_connection
from backend.db import (
    BASE_DIR,
    close_trade,
    create_trade,
    delete_strategy,
    delete_trade,
    export_backup,
    get_latest_scan,
    get_settings,
    import_backup,
    init_db,
    list_alerts,
    list_strategies,
    list_trades,
    list_watchlist,
    mark_alerts_read,
    remove_watchlist,
    reset_builtin_strategy,
    save_settings,
    save_strategy,
    update_latest_scan_risks,
    update_trade_note,
    upsert_watchlist,
)
from backend.market_data import (
    batch_fetch_announcements,
    fetch_five_day_series,
    fetch_intraday_series,
    fetch_orderbook_and_ticks,
    fetch_realtime_quotes,
    fetch_recent_announcements,
    get_data_inventory,
    get_fundamentals_status,
    get_update_status,
    is_demo_mode,
    list_available_sectors,
    load_universe_map,
    resolve_data_dir,
    start_full_data_update,
    start_fundamentals_update,
)
from backend.monitor import (
    auto_start_if_enabled,
    dispatch_external_notification,
    evaluate_intraday_once,
    get_monitor_state,
    start_monitor,
    stop_monitor,
)
from backend.strategies import (
    calculate_position_plan,
    get_market_thermometer,
    get_stock_detail,
    run_strategy_scan,
)

STATIC_DIR = os.path.join(BASE_DIR, "static")

app = FastAPI(title="A股一体化选股与盯盘工作台", version="1.6.1")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def _no_store_api_cache(request: Request, call_next):
    resp = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/api/") or path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    return resp


@app.on_event("startup")
def _on_startup():
    init_db()
    if not get_latest_scan():
        try:
            run_strategy_scan("v2_slowbull")
        except Exception:
            pass
    try:
        auto_start_if_enabled()
    except Exception:
        pass


@app.get("/")
def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


# ---------------- 1. 首页总览与市场温度计 ----------------
@app.get("/api/overview")
def api_overview():
    market = get_market_thermometer()
    settings = get_settings()
    watchlist = list_watchlist()
    open_trades = list_trades("open", account_type="real")
    closed_trades = list_trades("closed", account_type="real")
    paper_open = list_trades("open", account_type="paper")
    paper_closed = list_trades("closed", account_type="paper")
    alerts = list_alerts(20)
    latest_scan = get_latest_scan()
    data_dir, has_real = resolve_data_dir()

    # Enrich open real trades with latest quotes
    codes = list(dict.fromkeys([t["code"] for t in open_trades] + [w["code"] for w in watchlist[:20]]))
    quotes = fetch_realtime_quotes(codes) if codes else {}

    holdings_enriched = []
    today = dt.date.today()
    used_mv = 0.0
    for t in open_trades:
        q = quotes.get(t["code"], {})
        price = float(q.get("price") or t["buy_price"])
        mv = round(price * t["shares"], 2)
        used_mv += mv
        cost_total = t["buy_price"] * t["shares"] + t["buy_fee"]
        unrealized = round(mv - cost_total, 2)
        unrealized_pct = round((unrealized / cost_total) * 100.0, 2) if cost_total > 0 else 0.0
        try:
            hold_days = max(0, (today - dt.date.fromisoformat(t["buy_date"])).days)
        except Exception:
            hold_days = 0
        # Sell 4 questions status
        q4 = {
            "hit_target": t["target_price"] > 0 and price >= t["target_price"],
            "hit_hard_stop": t["hard_stop"] > 0 and price <= t["hard_stop"],
            "hit_soft_stop": t["soft_stop"] > 0 and price <= t["soft_stop"],
            "over_days": t["planned_hold_days"] > 0 and hold_days >= t["planned_hold_days"],
            "hold_days": hold_days,
        }
        holdings_enriched.append(
            {
                **t,
                "current_price": price,
                "chg_pct": q.get("chg_pct", 0.0),
                "market_value": mv,
                "unrealized_pnl": unrealized,
                "unrealized_pct": unrealized_pct,
                "q4": q4,
            }
        )

    # Real journal quick stats
    win_cnt = sum(1 for t in closed_trades if t["net_pnl"] > 0)
    total_net_pnl = round(sum(t["net_pnl"] for t in closed_trades), 2)
    total_fees = round(sum(t["buy_fee"] + t["sell_fee"] for t in closed_trades), 2)
    win_rate = round((win_cnt / len(closed_trades)) * 100.0, 1) if closed_trades else 0.0

    # Paper ledger quick stats
    p_win_cnt = sum(1 for t in paper_closed if t["net_pnl"] > 0)
    p_total_pnl = round(sum(t["net_pnl"] for t in paper_closed), 2)
    p_win_rate = round((p_win_cnt / len(paper_closed)) * 100.0, 1) if paper_closed else 0.0

    return {
        "market": market,
        "account": settings["account"],
        "used_mv": round(used_mv, 2),
        "holdings": holdings_enriched,
        "watchlist_counts": {
            "total": len(watchlist),
            "focus": sum(1 for w in watchlist if w["status"] == "focus"),
            "holding": sum(1 for w in watchlist if w["status"] == "holding"),
            "watch": sum(1 for w in watchlist if w["status"] == "watch"),
        },
        "unread_alerts": sum(1 for a in alerts if not a["is_read"]),
        "recent_alerts": alerts[:8],
        "latest_scan": latest_scan,
        "journal_summary": {
            "open_count": len(open_trades),
            "closed_count": len(closed_trades),
            "win_rate": win_rate,
            "total_net_pnl": total_net_pnl,
            "total_fees": total_fees,
        },
        "paper_summary": {
            "open_count": len(paper_open),
            "closed_count": len(paper_closed),
            "win_rate": p_win_rate,
            "total_net_pnl": p_total_pnl,
        },
        "data_info": {
            "is_demo": not has_real,
            "data_dir": data_dir,
            "last_update_date": settings.get("data", {}).get("last_update_date", ""),
            "update_state": get_update_status(),
            "monitor_state": get_monitor_state(),
        },
    }


# ---------------- 2. 策略与选股中心 ----------------
@app.get("/api/strategies")
def api_list_strategies():
    return {"strategies": list_strategies()}


@app.post("/api/strategies")
def api_save_strategy(payload: dict):
    return {"strategy": save_strategy(payload)}


@app.delete("/api/strategies/{strategy_id}")
def api_delete_strategy(strategy_id: str):
    ok = delete_strategy(strategy_id)
    if not ok:
        raise HTTPException(status_code=400, detail="内置策略模板不可删除，可使用「恢复默认」")
    return {"ok": True}


@app.post("/api/strategies/{strategy_id}/reset")
def api_reset_strategy(strategy_id: str):
    st = reset_builtin_strategy(strategy_id)
    if not st:
        raise HTTPException(status_code=404, detail="未找到内置策略")
    return {"strategy": st}


@app.post("/api/scan")
def api_run_scan(payload: dict):
    strategy_id = payload.get("strategy_id", "v1_ultrashort")
    override_params = payload.get("params")
    try:
        return run_strategy_scan(strategy_id, override_params)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/scan/latest")
def api_latest_scan(strategy_id: str | None = None):
    return {"scan": get_latest_scan(strategy_id)}


# ---------------- 3. 个股详情、K线、分时与联动计算器 ----------------
@app.get("/api/stocks/search")
def api_search_stocks(q: str = Query("", min_length=1)):
    q_low = q.strip().lower()
    u_map = load_universe_map()
    matches = []
    for code, info in u_map.items():
        if q_low in code or q_low in info.get("name", "").lower():
            matches.append(info)
            if len(matches) >= 15:
                break
    # Allow direct 6-digit code lookup even if not in universe yet
    if q_low.isdigit() and len(q_low) == 6 and not any(m["code"] == q_low for m in matches):
        matches.insert(0, {"code": q_low, "name": f"股票 {q_low}", "sector": "沪深A股"})
    return {"items": matches}


@app.get("/api/stocks/{code}/detail")
def api_stock_detail(code: str, announcements: bool = False, period: str = "day"):
    return get_stock_detail(code, with_announcements=announcements, period=period)


@app.get("/api/stocks/{code}/announcements")
def api_stock_announcements(code: str, days: int = 30, force: bool = False):
    return fetch_recent_announcements(code, days=days, force_refresh=force)


@app.get("/api/stocks/{code}/intraday")
def api_stock_intraday(code: str):
    return fetch_intraday_series(code)


@app.get("/api/stocks/{code}/fiveday")
def api_stock_fiveday(code: str):
    return fetch_five_day_series(code)


@app.get("/api/stocks/{code}/orderbook")
def api_stock_orderbook(code: str):
    return fetch_orderbook_and_ticks(code)


@app.post("/api/calculator/evaluate")
def api_calc_eval(payload: dict):
    acct = {**get_settings()["account"], **(payload.get("account_override") or {})}
    return calculate_position_plan(
        buy_price=float(payload.get("buy_price") or 10.0),
        soft_stop=float(payload.get("soft_stop") or 9.55),
        hard_stop=float(payload.get("hard_stop") or 9.25),
        target_price=float(payload.get("target_price") or 10.8),
        acct_cfg=acct,
        used_mv=float(payload.get("used_mv") or 0.0),
        custom_shares=payload.get("shares"),
        market=get_market_thermometer(),
    )


# ---------------- 4. 自选池 / 重点盯盘流转 ----------------
@app.get("/api/watchlist")
def api_get_watchlist(status: str | None = None):
    items = list_watchlist(status)
    codes = [it["code"] for it in items]
    quotes = fetch_realtime_quotes(codes) if codes else {}
    enriched = []
    for it in items:
        q = quotes.get(it["code"], {})
        enriched.append(
            {
                **it,
                "price": q.get("price", it["buy_plan_price"] or 0),
                "open": q.get("open", 0),
                "prev_close": q.get("prev_close", 0),
                "chg_pct": q.get("chg_pct", 0.0),
                "vwap": q.get("vwap", 0.0),
                "turnover": q.get("turnover"),
            }
        )
    return {"items": enriched}


@app.post("/api/watchlist")
def api_upsert_watchlist(payload: dict):
    if not payload.get("code"):
        raise HTTPException(status_code=400, detail="缺少股票代码")
    return {"item": upsert_watchlist(payload)}


@app.delete("/api/watchlist/{code}")
def api_delete_watchlist(code: str):
    return {"ok": remove_watchlist(code)}


# ---------------- 5. 实盘 / 模拟盘双账本操盘日记与复盘统计 ----------------
@app.get("/api/trades")
def api_list_trades(account_type: str = Query("real")):
    acct_type = "paper" if account_type == "paper" else "real"
    trades = list_trades(account_type=acct_type)
    open_t = [t for t in trades if t["status"] == "open"]
    closed_t = [t for t in trades if t["status"] == "closed"]
    quotes = fetch_realtime_quotes([t["code"] for t in open_t]) if open_t else {}
    today = dt.date.today()

    enriched = []
    for t in trades:
        if t["status"] == "open":
            q = quotes.get(t["code"], {})
            cp = float(q.get("price") or t["buy_price"])
            cost = t["buy_price"] * t["shares"] + t["buy_fee"]
            upnl = round(cp * t["shares"] - cost, 2)
            upct = round((upnl / cost) * 100.0, 2) if cost > 0 else 0.0
            try:
                hdays = max(0, (today - dt.date.fromisoformat(t["buy_date"])).days)
            except Exception:
                hdays = 0
            enriched.append({**t, "current_price": cp, "unrealized_pnl": upnl, "unrealized_pct": upct, "hold_days": hdays})
        else:
            enriched.append(t)

    # Strategy attribution summary (strictly isolated to current ledger)
    by_strategy = {}
    for t in closed_t:
        sn = t["strategy_name"] or "未分类"
        b = by_strategy.setdefault(sn, {"name": sn, "count": 0, "wins": 0, "net_pnl": 0.0, "fees": 0.0})
        b["count"] += 1
        if t["net_pnl"] > 0:
            b["wins"] += 1
        b["net_pnl"] = round(b["net_pnl"] + t["net_pnl"], 2)
        b["fees"] = round(b["fees"] + t["buy_fee"] + t["sell_fee"], 2)
    for b in by_strategy.values():
        b["win_rate"] = round((b["wins"] / b["count"]) * 100.0, 1) if b["count"] else 0.0

    win_trades = [t for t in closed_t if t["net_pnl"] > 0]
    lose_trades = [t for t in closed_t if t["net_pnl"] <= 0]
    avg_win = round(sum(t["net_pnl"] for t in win_trades) / len(win_trades), 2) if win_trades else 0.0
    avg_loss = round(abs(sum(t["net_pnl"] for t in lose_trades) / len(lose_trades)), 2) if lose_trades else 0.0
    realized_rr = round(avg_win / avg_loss, 2) if avg_loss > 0 else 0.0
    total_pnl = round(sum(t["net_pnl"] for t in closed_t), 2)
    total_fees = round(sum(t["buy_fee"] + t["sell_fee"] for t in closed_t), 2)

    all_trades = list_trades()
    real_open_cnt = sum(1 for x in all_trades if (x.get("account_type") or "real") == "real" and x["status"] == "open")
    real_closed_cnt = sum(1 for x in all_trades if (x.get("account_type") or "real") == "real" and x["status"] == "closed")
    paper_open_cnt = sum(1 for x in all_trades if x.get("account_type") == "paper" and x["status"] == "open")
    paper_closed_cnt = sum(1 for x in all_trades if x.get("account_type") == "paper" and x["status"] == "closed")

    return {
        "account_type": acct_type,
        "trades": enriched,
        "counts": {
            "real_total": real_open_cnt + real_closed_cnt,
            "real_open": real_open_cnt,
            "real_closed": real_closed_cnt,
            "paper_total": paper_open_cnt + paper_closed_cnt,
            "paper_open": paper_open_cnt,
            "paper_closed": paper_closed_cnt,
        },
        "stats": {
            "open_count": len(open_t),
            "closed_count": len(closed_t),
            "win_rate": round((len(win_trades) / len(closed_t)) * 100.0, 1) if closed_t else 0.0,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "realized_rr": realized_rr,
            "total_net_pnl": total_pnl,
            "total_fees": total_fees,
            "by_strategy": list(by_strategy.values()),
        },
    }


@app.post("/api/trades")
def api_create_trade(payload: dict):
    try:
        return {"trade": create_trade(payload)}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/trades/{trade_id}/close")
def api_close_trade(trade_id: int, payload: dict):
    tr = close_trade(trade_id, payload)
    if not tr:
        raise HTTPException(status_code=404, detail="未找到该笔交易")
    return {"trade": tr}


@app.put("/api/trades/{trade_id}")
def api_update_trade(trade_id: int, payload: dict):
    tr = update_trade_note(trade_id, payload)
    if not tr:
        raise HTTPException(status_code=404, detail="未找到该笔交易")
    return {"trade": tr}


@app.delete("/api/trades/{trade_id}")
def api_delete_trade(trade_id: int):
    return {"ok": delete_trade(trade_id)}


@app.get("/api/trades/export-csv")
def api_export_trades_csv(account_type: str = Query("real")):
    acct_filter = account_type if account_type in ("real", "paper") else None
    trades = list_trades(account_type=acct_filter)
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for Windows Excel
    cols = [
        "id", "account_type", "code", "name", "status", "strategy_name",
        "buy_date", "buy_price", "shares", "buy_fee",
        "soft_stop", "hard_stop", "target_price",
        "sell_date", "sell_price", "sell_fee", "net_pnl", "net_pnl_pct",
        "buy_reason", "sell_reason", "review_note",
    ]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(trades)
    tag = acct_filter or "all"
    filename = f"astock_journal_{tag}_{dt.date.today().strftime('%Y%m%d')}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ---------------- 6. 盘中监控、行情更新与预警 ----------------
@app.get("/api/monitor/status")
def api_monitor_status():
    return get_monitor_state()


@app.post("/api/monitor/start")
def api_monitor_start():
    return start_monitor()


@app.post("/api/monitor/stop")
def api_monitor_stop():
    return stop_monitor()


@app.post("/api/monitor/check-now")
def api_monitor_check_now():
    return evaluate_intraday_once(force=True)


@app.get("/api/alerts")
def api_list_alerts():
    return {"alerts": list_alerts(60)}


@app.post("/api/alerts/read-all")
def api_read_all_alerts():
    mark_alerts_read()
    return {"ok": True}


@app.post("/api/data/update")
def api_start_update(payload: dict):
    scope = payload.get("scope", "watchlist")
    return start_full_data_update(scope=scope)


@app.get("/api/data/update-status")
def api_update_status():
    return get_update_status()


@app.post("/api/data/fundamentals-update")
def api_start_fundamentals():
    return start_fundamentals_update()


@app.get("/api/data/fundamentals-status")
def api_fundamentals_status():
    return get_fundamentals_status()


@app.get("/api/data/inventory")
def api_data_inventory():
    return get_data_inventory()


@app.get("/api/sectors")
def api_list_sectors():
    return {"sectors": list_available_sectors()}


@app.post("/api/scan/batch-risk")
def api_batch_risk(payload: dict):
    codes = payload.get("codes") or []
    days = int(payload.get("days") or 30)
    force = bool(payload.get("force", False))
    strategy_id = payload.get("strategy_id")
    res = batch_fetch_announcements(codes[:40], days=days, force_refresh=force)
    try:
        update_latest_scan_risks(res, strategy_id=strategy_id)
    except Exception:
        pass
    return {"results": res}


# ---------------- 7. AI 助手接口（GPT / Gemini / DeepSeek 等） ----------------
@app.post("/api/ai/test")
def api_ai_test():
    return test_ai_connection()


@app.post("/api/ai/risk-check/{code}")
def api_ai_risk_check(code: str):
    return ai_risk_check(code)


@app.post("/api/ai/critique-plan")
def api_ai_critique_plan(payload: dict):
    return ai_plan_critique(payload)


@app.post("/api/ai/journal-review")
def api_ai_journal_review(payload: dict | None = Body(default=None)):
    acct_type = (payload or {}).get("account_type", "real")
    return ai_journal_review(account_type="paper" if acct_type == "paper" else "real")


# ---------------- 8. 系统设置、通知测试、备份恢复与 Windows 定时任务 ----------------
@app.get("/api/settings")
def api_get_settings():
    return {"settings": get_settings()}


@app.put("/api/settings")
def api_save_settings(payload: dict):
    return {"settings": save_settings(payload)}


@app.post("/api/notify/test")
def api_notify_test(payload: dict | None = Body(default=None)):
    channel = (payload or {}).get("channel") or "all"
    if channel not in ("all", "feishu", "dingtalk", "email"):
        channel = "all"
    return dispatch_external_notification(
        "测试提醒",
        "你的 A 股一体化工作台推送通道配置成功！当前预警监控正常待命中。",
        return_detail=True,
        only_channel=channel,
    )


@app.get("/api/backup/export")
def api_export_backup():
    data = export_backup()
    filename = f"astock_workbench_backup_{dt.date.today().strftime('%Y%m%d')}.json"
    return JSONResponse(
        content=data,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.post("/api/backup/import")
def api_import_backup(payload: dict):
    return import_backup(payload)


@app.post("/api/schedule/windows")
def api_windows_schedule(payload: dict):
    enabled = bool(payload.get("enabled", False))
    scan_time = str(payload.get("time") or "16:30")
    save_settings({"schedule": {"auto_scan_enabled": enabled, "auto_scan_time": scan_time}})
    if not sys.platform.startswith("win"):
        return {
            "ok": True,
            "message": f"已保存定时偏好（每日 {scan_time}）。在 Windows 电脑上运行即可自动写入系统计划任务。",
        }
    task_name = "AStockWorkbenchDailyScan"
    bat_path = os.path.join(BASE_DIR, "启动炒股工作台.bat")
    try:
        if enabled:
            cmd = ["schtasks", "/Create", "/TN", task_name, "/TR", f'"{bat_path}"', "/SC", "WEEKLY", "/D", "MON,TUE,WED,THU,FRI", "/ST", scan_time, "/F"]
            subprocess.run(cmd, check=True, capture_output=True)
            return {"ok": True, "message": f"已开启 Windows 工作日 {scan_time} 自动启动任务。"}
        else:
            subprocess.run(["schtasks", "/Delete", "/TN", task_name, "/F"], capture_output=True)
            return {"ok": True, "message": "已关闭 Windows 自动启动任务。"}
    except Exception as e:
        return {"ok": False, "message": f"写入 Windows 计划任务失败：{e}"}


def main():
    parser = argparse.ArgumentParser(description="A股一体化选股与盯盘工作台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    url = f"http://{args.host}:{args.port}"
    print(f"========================================")
    print(f"  A股一体化选股与盯盘工作台 已启动")
    print(f"  访问地址: {url}")
    print(f"  提示: 保持此窗口运行，关闭即停止软件")
    print(f"========================================")

    if not args.no_browser:
        def _open():
            time.sleep(1.2)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
