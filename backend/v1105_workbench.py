"""v1.10.5 workbench services:
- §6 Scientific trade calculator one-click plan, multi-scenario comparison & alert-expiry re-verification
- §2 Daily preparation schedule, premarket readiness self-check & funnel report
- §9 Alert & trade review closed loop (independent research version; never touches frozen 2027 protocol)
- §10.2 Scheduler health 'why no alert' diagnostics
"""

from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any

from . import (
    alert_policy,
    db,
    intraday_scanner,
    ledger,
    market_data as md,
    minute_archive,
    model_inference,
    monitor,
    monitor_templates,
    rolling_forecast,
    strategies,
    trade_plan,
    v1_research_chain as v1r,
)

BJ_TZ = dt.timezone(dt.timedelta(hours=8))
ALERT_REVIEW_VERSION = "v1.10.5-alert-review-1"

DEFAULT_PREP_SCHEDULE: dict[str, Any] = {
    "postclose_update_enabled": True,
    "postclose_update_time": "16:30",
    "premarket_start_enabled": True,
    "premarket_start_time": "09:00",
    "premarket_recheck_enabled": True,
    "premarket_recheck_time": "09:15",
    "intraday_monitor_start_time": "09:25",
    "postclose_review_enabled": True,
    "postclose_review_time": "15:10",
    "use_cn_trading_calendar": True,
}


def _hhmm_ok(val: str) -> str:
    s = str(val or "").strip()
    dt.datetime.strptime(s, "%H:%M")
    return s


# ==========================================================================================================
# §2.1 Daily preparation schedule (never overwrites user's existing keys)
# ==========================================================================================================
def get_prep_schedule(settings: dict | None = None) -> dict[str, Any]:
    s = settings if settings is not None else db.get_settings()
    sched = s.get("schedule") or {}
    prep = s.get("prep_schedule") or {}
    merged = dict(DEFAULT_PREP_SCHEDULE)
    # Preserve legacy auto_scan_time if user already configured it and prep_schedule has not been set yet
    if "postclose_update_time" not in prep and sched.get("auto_scan_time"):
        merged["postclose_update_time"] = str(sched["auto_scan_time"])
    if "postclose_update_enabled" not in prep and "auto_scan_enabled" in sched:
        merged["postclose_update_enabled"] = bool(sched["auto_scan_enabled"])
    for k, v in prep.items():
        if k in merged:
            merged[k] = v
    now = md.now_beijing()
    day_str = now.date().isoformat()
    is_trading_day = bool(ledger.trading(day_str))
    sess = strategies.get_market_session_info(now_bj=now)
    return {
        **merged,
        "today": day_str,
        "is_trading_day": is_trading_day,
        "session": sess,
        "calendar_note": "基于中国交易所交易日历判断休市、节假日与交易时段（2027年节假日待官方公告核验）",
        "runtime_condition_note": "Windows 休眠、断网或关机期间无法保证后台监控与自动任务执行。",
    }


def save_prep_schedule(payload: dict[str, Any]) -> dict[str, Any]:
    cur = db.get_settings()
    existing = dict(cur.get("prep_schedule") or {})
    out = dict(existing)
    for k in ("postclose_update_time", "premarket_start_time", "premarket_recheck_time",
              "intraday_monitor_start_time", "postclose_review_time"):
        if k in payload and payload[k] is not None:
            out[k] = _hhmm_ok(str(payload[k]))
    for k in ("postclose_update_enabled", "premarket_start_enabled",
              "premarket_recheck_enabled", "postclose_review_enabled", "use_cn_trading_calendar"):
        if k in payload and payload[k] is not None:
            out[k] = bool(payload[k])
    cur["prep_schedule"] = out
    db.save_settings(cur)
    return get_prep_schedule()


# ==========================================================================================================
# §2.2 Premarket data readiness check
# ==========================================================================================================
def premarket_readiness_check(*, now_bj: dt.datetime | None = None) -> dict[str, Any]:
    now = now_bj or md.now_beijing()
    day = now.date().isoformat()
    is_trading = bool(ledger.trading(day))
    expected_daily = str(md.latest_cn_trading_date(now.date(), include_today=(now.hour, now.minute) >= (15, 5)))
    settings = db.get_settings()
    acct = settings.get("account") or {}
    notify = settings.get("notify") or {}
    disc = settings.get("discovery") or {}

    items: list[dict[str, Any]] = []
    blockers: list[str] = []

    # 1. Market scope & stock basic info
    data_dir, has_real = md.resolve_data_dir()
    local_codes = md.list_local_stock_codes() if hasattr(md, "list_local_stock_codes") else []
    scope_ok = bool(has_real and len(local_codes) > 0)
    items.append({
        "key": "universe_scope", "label": "市场范围与股票基础资料",
        "status": "ok" if scope_ok else "pending",
        "detail": f"本地真实日线目录 {data_dir or '未配置'}，股票 {len(local_codes)} 只" if scope_ok else "本地无真实日线缓存（待核/仅演示数据时暂停放行）",
    })
    if not scope_ok:
        blockers.append("本地真实日线股票池缺失，暂停机会放行")

    # 2. Latest completed daily bars & adjustment basis
    finalized = db.get_meta("kline_finalized_dates", {}) or {}
    final_cnt = sum(1 for v in finalized.values() if str(v) >= expected_daily)
    raw_cache_dir = getattr(md, "RAW_DAILY_CACHE_DIR", "")
    daily_status = "ok" if (scope_ok and final_cnt > 0) else ("pending" if scope_ok else "blocked")
    items.append({
        "key": "daily_bars", "label": "最近完整交易日日线及复权口径",
        "status": daily_status,
        "detail": f"应至 {expected_daily}；已确认收盘日线 {final_cnt} 只；原始未复权缓存目录：{raw_cache_dir or '内置'}",
    })
    if daily_status != "ok":
        blockers.append(f"最近完整交易日({expected_daily})日线未全部确认，相关机会标注待核")

    # 3. Fundamentals / sector / announcements
    fund_updated = str(db.get_meta("fundamentals_updated_at", "") or "")
    fund_cnt = 0
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fundamentals_cache'").fetchone():
                fund_cnt = int(c.execute("SELECT count(*) FROM fundamentals_cache").fetchone()[0])
    except Exception:
        pass
    fund_ok = fund_cnt > 0
    items.append({
        "key": "fundamentals_announcements", "label": "财务、行业、公告数据及有效日期",
        "status": "ok" if fund_ok else "pending",
        "detail": f"财务缓存 {fund_cnt} 只（更新：{fund_updated or '未知'}）；公告在终审/排雷时实时拉取30天记录",
    })

    # 4. Realtime quote API & backup sources
    mkt = strategies.get_shared_market_state(max_age_sec=60.0, allow_live_fetch=False)
    mkt_demo = bool(mkt.get("is_demo"))
    mkt_level = str(mkt.get("level") or "unconfirmed")
    quote_status = "blocked" if mkt_demo else ("ok" if mkt_level in ("green", "yellow", "red") else "pending")
    items.append({
        "key": "realtime_quotes", "label": "全市场实时行情与备用数据源状态",
        "status": quote_status,
        "detail": f"大盘状态：{mkt.get('light') or mkt_level}（{mkt.get('freshness_label') or mkt.get('freshness') or '未刷新'}）" + (" · 演示数据禁止放行" if mkt_demo else ""),
    })
    if mkt_demo:
        blockers.append("当前仅有演示行情数据，严格暂停机会放行")

    # 5. Local cache integrity
    m1_cnt = 0
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='minute_bars_archive'").fetchone():
                m1_cnt = int(c.execute("SELECT count(*) FROM minute_bars_archive WHERE trade_date=?", (day,)).fetchone()[0])
    except Exception:
        pass
    items.append({
        "key": "cache_integrity", "label": "本地缓存完整性",
        "status": "ok" if has_real else "pending",
        "detail": f"当日分钟归档 {m1_cnt} 条；SQLite 账本与状态库在线",
    })

    # 6. 4 daily models + 3 minute models status
    try:
        dep = model_inference.dependency_self_check(run_smoke_predict=False)
        daily_models_ok = bool(dep.get("all_models_ready") or dep.get("ready"))
        daily_models_detail = f"4日线模型就绪={daily_models_ok}（{dep.get('summary') or dep.get('python_executable') or 'ok'}）；3分钟模型（EWMA/动量回归/卡尔曼）内置就绪"
    except Exception as exc:
        daily_models_ok = False
        daily_models_detail = f"4日线模型自检异常：{str(exc)[:100]}；3分钟模型内置就绪"
    items.append({
        "key": "models_status", "label": "四日线与三分钟模型运行状态",
        "status": "ok" if daily_models_ok else "pending",
        "detail": daily_models_detail,
    })

    # 7. Real ledger binding & cash config
    cash_info = db.ledger_cash(acct)
    ledger_ok = bool(cash_info.get("verified"))
    items.append({
        "key": "ledger_cash", "label": "实盘账本绑定及资金配置",
        "status": "ok" if ledger_ok else "pending",
        "detail": f"实盘资金已核实={ledger_ok}，可用估算 ¥{float(cash_info.get('cash') or 0):,.2f}，单笔风险预算 ¥{float(acct.get('max_risk_yuan') or 0):,.0f}",
    })

    # 8. Mobile notification config & background scheduler threads
    ext_chs = monitor._enabled_external_channels(settings)
    mon_st = monitor.get_monitor_state()
    scan_st = intraday_scanner.get_scanner_status(trade_date=day)
    sched_ok = bool(mon_st.get("running") or scan_st.get("running"))
    items.append({
        "key": "notify_and_threads", "label": "手机通知配置及后台调度线程",
        "status": "ok" if sched_ok else "pending",
        "detail": f"已启用手机通道：{', '.join(ext_chs) or '无'}；动态推送总开关={'开' if disc.get('push_live_enabled') else '关'}；"
                  f"持仓监控线程={'运行中' if mon_st.get('running') else '未运行'}；动态扫描线程={'运行中' if scan_st.get('running') else '未运行'}",
    })

    overall = "blocked" if any(x["status"] == "blocked" for x in items) else (
        "ready" if all(x["status"] == "ok" for x in items) else "pending_verify"
    )
    return {
        "trade_date": day,
        "checked_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "is_trading_day": is_trading,
        "expected_daily_date": expected_daily,
        "overall_status": overall,
        "allow_opportunity_release": overall == "ready" and not blockers,
        "blockers": blockers,
        "items": items,
        "schedule": get_prep_schedule(settings),
        "monitor_templates": monitor_templates.get_monitor_config(settings),
    }


# ==========================================================================================================
# §2.3 Premarket funnel report (reuses existing strategy scan results; never relaxes filters)
# ==========================================================================================================
def premarket_funnel_report(
    strategy_id: str | None = None,
    *,
    strategy_ids: list[str] | None = None,
    set_mode: str = "union",
) -> dict[str, Any]:
    mt_cfg = monitor_templates.get_monitor_config()
    mode_norm = "intersection" if str(set_mode or "").lower() in ("intersection", "all", "and") else "union"
    if strategy_ids:
        sids = [str(s).strip() for s in strategy_ids if str(s).strip()]
    elif strategy_id and "," in str(strategy_id):
        sids = [s.strip() for s in str(strategy_id).split(",") if s.strip()]
    else:
        sids = [strategy_id or (mt_cfg["templates"][0] if mt_cfg.get("templates") else "v1_5d_low_research")]

    # Multi-strategy union / intersection / deduplication
    if len(sids) > 1:
        per_strat: dict[str, list[dict[str, Any]]] = {}
        by_code: dict[str, dict[str, Any]] = {}
        matched_map: dict[str, list[str]] = {}
        scanned_sum = 0
        scan_times: list[str] = []
        for s in sids:
            lat = db.get_latest_scan(s)
            if not lat:
                per_strat[s] = []
                continue
            r = lat.get("result") if isinstance(lat.get("result"), dict) else lat
            cs = list(r.get("candidates") or lat.get("results") or [])
            per_strat[s] = cs
            st = r.get("stats") or r.get("funnel") or {}
            scanned_sum = max(scanned_sum, int(r.get("total_scanned") or st.get("total_scanned") or st.get("scanned") or len(cs)))
            if lat.get("created_at"):
                scan_times.append(str(lat["created_at"]))
            for item in cs:
                c6 = str(item.get("code") or "").zfill(6)
                if not c6.isdigit():
                    continue
                matched_map.setdefault(c6, [])
                if s not in matched_map[c6]:
                    matched_map[c6].append(s)
                if c6 not in by_code:
                    by_code[c6] = dict(item)
        all_codes_union = list(by_code.keys())
        inter_codes = [c for c in all_codes_union if len(matched_map.get(c, [])) == len(sids)]
        chosen_codes = inter_codes if mode_norm == "intersection" else all_codes_union
        combined_cands = []
        for c in chosen_codes:
            row = dict(by_code[c])
            row["matched_strategies"] = list(matched_map.get(c, []))
            combined_cands.append(row)
        unverified = [
            {"code": c.get("code"), "name": c.get("name"), "reason": c.get("fundamentals_label") or c.get("ann_note") or "部分数据待核验"}
            for c in combined_cands
            if c.get("fundamentals_status") in ("unverified", "data_insufficient") or c.get("formal_allowed") is False
        ]
        return {
            "ok": True,
            "has_report": any(bool(v) for v in per_strat.values()) or bool(scan_times),
            "strategy_id": ",".join(sids),
            "strategy_ids": sids,
            "set_mode": mode_norm,
            "union_count": len(all_codes_union),
            "intersection_count": len(inter_codes),
            "per_strategy_counts": {k: len(v) for k, v in per_strat.items()},
            "scan_time": max(scan_times) if scan_times else "",
            "scanned_total": scanned_sum,
            "funnel_layers": [
                {"stage": f"多策略并集去重({len(sids)}模板)", "count": len(all_codes_union)},
                {"stage": f"多策略交集({len(sids)}模板共同通过)", "count": len(inter_codes)},
                {"stage": f"当前模式输出({mode_norm})", "count": len(combined_cands)},
            ],
            "candidates": combined_cands,
            "reject_samples": [],
            "unverified_items": unverified[:30],
            "zero_candidate_reason": (
                "" if combined_cands else f"多策略 {sids} 在 {mode_norm} 模式下合格候选为 0（绝不放宽条件）。"
            ),
            "market": strategies.get_shared_market_state(max_age_sec=60.0, allow_live_fetch=False),
            "monitor_templates": mt_cfg,
        }

    sid = sids[0]
    latest = db.get_latest_scan(sid) or db.get_latest_scan()
    if not latest:
        return {
            "ok": True,
            "strategy_id": sid,
            "strategy_ids": [sid],
            "set_mode": mode_norm,
            "has_report": False,
            "scanned_total": 0,
            "funnel_layers": [],
            "candidates": [],
            "unverified_items": [],
            "zero_candidate_reason": "尚未运行过选股扫描，请先在「策略选股」执行扫描或等待收盘后自动筛选。",
            "market": strategies.get_shared_market_state(max_age_sec=60.0, allow_live_fetch=False),
            "monitor_templates": mt_cfg,
        }

    res = latest.get("result") if isinstance(latest.get("result"), dict) else latest
    cands = list(res.get("candidates") or [])
    rejects = list(res.get("rejects") or res.get("rejected_samples") or [])
    stats = res.get("stats") or res.get("funnel") or {}
    scanned_total = int(res.get("total_scanned") or stats.get("total_scanned") or stats.get("scanned") or len(cands) + len(rejects))
    layers: list[dict[str, Any]] = []
    if isinstance(stats, dict):
        for k, v in stats.items():
            if isinstance(v, (int, float)):
                layers.append({"stage": str(k), "count": int(v)})
    if not layers:
        layers = [
            {"stage": "扫描股票总数", "count": scanned_total},
            {"stage": "最终候选股票", "count": len(cands)},
            {"stage": "淘汰样本记录", "count": len(rejects)},
        ]
    unverified = [
        {"code": c.get("code"), "name": c.get("name"), "reason": c.get("fundamentals_label") or c.get("ann_note") or "部分数据待核验"}
        for c in cands
        if c.get("fundamentals_status") in ("unverified", "data_insufficient") or c.get("formal_allowed") is False
    ]
    zero_reason = ""
    if not cands:
        zero_reason = (
            f"本次按模板 {sid} 严格扫描 {scanned_total} 只股票，最终合格候选为 0。"
            "系统坚持不为了产生候选股而放宽筛选条件，请核对下方淘汰原因或市场环境。"
        )
    return {
        "ok": True,
        "has_report": True,
        "strategy_id": latest.get("strategy_id") or sid,
        "strategy_ids": [latest.get("strategy_id") or sid],
        "set_mode": mode_norm,
        "scan_time": latest.get("created_at") or res.get("scan_time") or "",
        "scanned_total": scanned_total,
        "funnel_layers": layers,
        "candidates": cands,
        "reject_samples": rejects[:30],
        "unverified_items": unverified[:30],
        "zero_candidate_reason": zero_reason,
        "market": res.get("market") or strategies.get_shared_market_state(max_age_sec=60.0, allow_live_fetch=False),
        "monitor_templates": mt_cfg,
    }


# ==========================================================================================================
# §6 Scientific trade calculator one-click plan + multi-scenario + expiry verification
# ==========================================================================================================
def build_calculator_plan(payload: dict[str, Any], *, now_bj: dt.datetime | None = None) -> dict[str, Any]:
    """Build a complete, re-verified, non-mutating trade plan for one-click entry into the calculator.

    NEVER writes to trades, holdings, watchlist or saved account settings.
    Strictly separates:
      - structural_ref_prices (L5 / support / resistance / pullback low)
      - forecast_ref_prices   (quant model predictions, read-only reference)
      - planned_trade_prices  (buy / soft_stop / hard_stop / target)
      - actual_fill_prices    (real ledger fills, if holding)
    Strictly isolates research trial budget (`trial_max_risk_yuan`) from the official account budget.
    """
    code = db.valid_code(str(payload.get("code") or ""))
    now = now_bj or md.now_beijing()
    day = now.date().isoformat()
    settings = db.get_settings()
    official_acct = dict(settings.get("account") or {})

    # Research trial budget isolation: trial_budget overrides ONLY the trial calculation, NEVER settings or formal check
    is_research_trial = payload.get("trial_max_risk_yuan") is not None
    trial_acct = dict(official_acct)
    if is_research_trial:
        trial_acct["max_risk_yuan"] = max(10.0, float(payload["trial_max_risk_yuan"]))

    # Load bars (cache-only when requested or default local) & quote
    bars, is_demo_bars = md.load_stock_bars(code, limit=160)
    quotes_map = md.fetch_realtime_quotes([code]) if not payload.get("skip_live_quote") else {}
    q = dict(payload.get("quote_override") or quotes_map.get(code) or {})
    if not q and bars:
        last_b = bars[-1]
        q = {"code": code, "name": payload.get("name") or code, "price": float(last_b["close"]),
             "high": float(last_b["high"]), "low": float(last_b["low"]), "open": float(last_b["open"]),
             "prev_close": float(bars[-2]["close"]) if len(bars) >= 2 else float(last_b["close"]),
             "time": str(last_b["date"]), "is_demo": is_demo_bars}
    cur_price = float(q.get("price") or (bars[-1]["close"] if bars else 0.0) or 0.0)
    quote_time = str(q.get("time") or "")
    quote_fresh, quote_fresh_reason = md.is_quote_fresh_for_live(q, now_bj=now, max_stale_seconds=60, allow_post_close=True)
    is_demo = bool(is_demo_bars or q.get("is_demo"))

    # Features & A/B trend structure
    feat = v1r.compute_v1_5d_low_features(bars, today_quote=q if quote_fresh else None, now_bj=now, require_fresh_quote=False)
    prior_l5 = float(feat.get("prior_l5") or (min(b["low"] for b in bars[-5:]) if len(bars) >= 5 else 0.0))
    eff_support = float(feat.get("effective_support") or prior_l5 or 0.0)
    high60 = max((float(b["high"]) for b in bars[-60:]), default=0.0) if len(bars) >= 60 else 0.0
    res20 = float(feat.get("resistance_20d") or (max((float(b["high"]) for b in bars[-20:]), default=0.0) if bars else 0.0))
    insufficient_60 = len(bars) < 60

    # Market & real exposure
    mkt = strategies.get_shared_market_state(max_age_sec=30.0, allow_live_fetch=False)
    used_mv, same_mv = strategies.get_real_portfolio_exposure(code_for_same=code)
    cash_info = db.ledger_cash(official_acct)
    avail_cash = float(cash_info.get("cash") or 0.0)
    reserved_cash, _ = db.get_active_reserved_cash(day)
    eff_cash = max(0.0, avail_cash - reserved_cash)
    open_holdings = [t for t in db.list_trades("open", "real") if t["code"] == code]
    actual_fills = [{"trade_id": t["id"], "buy_date": t["buy_date"], "buy_price": t["buy_price"], "shares": t["shares"]} for t in open_holdings]

    # ---- §6.4 Expiry & state-change verification (especially when opened from an alert) ----
    verification_warnings: list[str] = []
    expired = False
    alert_id = payload.get("alert_id")
    expected_code = str(payload.get("expected_code") or "").strip()
    if expected_code and db.valid_code(expected_code) != code:
        expired = True
        verification_warnings.append(f"股票代码身份不一致（提醒为 {expected_code}，当前为 {code}）")
    if not quote_fresh:
        verification_warnings.append(f"实时行情未确认新鲜（{quote_fresh_reason}）")
    if is_demo:
        expired = True
        verification_warnings.append("当前为演示数据，禁止作为正式可执行方案")
    if payload.get("alert_created_at"):
        try:
            a_dt = dt.datetime.fromisoformat(str(payload["alert_created_at"]).replace(" ", "T"))
            if a_dt.tzinfo is None:
                a_dt = a_dt.replace(tzinfo=BJ_TZ)
            age_min = (now - a_dt).total_seconds() / 60.0
            if a_dt.date().isoformat() != day or age_min > 30:
                expired = True
                verification_warnings.append(f"原提醒已超过有效期（产生于 {payload['alert_created_at']}，距今 {age_min:.0f} 分钟），须按最新行情重核")
        except ValueError:
            pass
    if payload.get("alert_market_level") and str(payload["alert_market_level"]) != str(mkt.get("level") or ""):
        verification_warnings.append(f"大盘状态已变化（原 {payload['alert_market_level']} → 现 {mkt.get('level')}）")
    if payload.get("alert_plan_version"):
        cur_ver = trade_plan.current_version(code, day, now)
        if not cur_ver or str(cur_ver.get("version")) != str(payload["alert_plan_version"]):
            expired = True
            verification_warnings.append("原交易计划版本已变更或过期，不得无提示恢复为正式可执行方案")
    if db.is_code_voided_today(day, code):
        expired = True
        verification_warnings.append("该股今日已触发高开/作废规则，正式方案已作废")
    if prior_l5 > 0 and cur_price > 0 and cur_price < prior_l5 * 0.99:
        expired = True
        verification_warnings.append(f"现价 {cur_price:.2f} 已跌破前5日低点支撑结构({prior_l5:.2f})，原结构已失效")

    # Determine structural plan prices
    buy_p = float(payload.get("buy_price") or cur_price or 0.0)
    pullback_low = float(q.get("low") or cur_price or prior_l5 or 0.0)
    struct = strategies.build_structural_opportunity_plan(
        buy_p, pullback_low, prior_l5, high60 if high60 > 0 else None, insufficient_60,
        official_acct, used_mv=used_mv, same_code_mv=same_mv, available_cash=eff_cash,
        market=mkt, is_demo_data=is_demo, allow_red_countertrend_alert=False,
    )
    # Build planned trade prices (never fabricate a target when history < 60 or target <= buy)
    hard_s = float(payload.get("hard_stop") or struct.get("hard_stop") or 0.0)
    soft_s = float(payload.get("soft_stop") or struct.get("soft_stop") or 0.0)
    target_p = float(payload.get("target_price") or struct.get("target_price") or 0.0)
    target_source = "用户自定义目标价" if payload.get("target_price") else (
        f"前60日真实高点({high60:.2f})×0.99" if (high60 > 0 and not insufficient_60) else "无有效历史前高依据"
    )

    # Fallback stop calculation only for trial display when structure invalid (clearly flagged infeasible)
    if hard_s <= 0 and buy_p > 0:
        hard_s = round(buy_p * (1.0 - float(official_acct.get("hard_stop_pct", 5.0)) / 100.0), 2)
    if soft_s <= 0 and buy_p > 0:
        soft_s = round(buy_p * (1.0 - float(official_acct.get("soft_stop_pct", 3.0)) / 100.0), 2)

    custom_shares = payload.get("shares")
    if custom_shares is not None and str(custom_shares).strip() != "":
        custom_shares = int(custom_shares)
    else:
        custom_shares = None

    formal_eval = strategies.calculate_position_plan(
        buy_p, soft_s, hard_s, target_p, official_acct,
        used_mv=used_mv, same_code_mv=same_mv, available_cash=eff_cash,
        custom_shares=custom_shares, market=mkt, is_demo_data=is_demo,
    )
    trial_eval = strategies.calculate_position_plan(
        buy_p, soft_s, hard_s, target_p, trial_acct,
        used_mv=used_mv, same_code_mv=same_mv, available_cash=eff_cash,
        custom_shares=custom_shares, market=mkt, is_demo_data=is_demo,
    ) if is_research_trial else formal_eval

    # Max reasonable buy price (reverse-solved from hard_stop, target, risk budget & min net RR)
    ceiling = strategies.compute_max_buy_price_ceiling(
        hard_s, target_p, max(100, int(formal_eval.get("rec_shares") or 100)),
        official_acct, used_mv=used_mv, same_code_mv=same_mv, available_cash=eff_cash,
    ) if (hard_s > 0 and target_p > hard_s) else {"max_buy_price": None, "rr_fee_max_buy": None}
    max_buy = ceiling.get("max_buy_price") or ceiling.get("rr_fee_max_buy")

    # Formal feasibility determination (never force 100 shares or fake a target!)
    unmet_risk: list[str] = list(struct.get("reasons") or []) + list(formal_eval.get("warnings") or [])
    if target_p <= buy_p or insufficient_60:
        unmet_risk.append("目标价缺乏有效上方前高依据")
    if int(formal_eval.get("rec_shares") or 0) < 100:
        unmet_risk.append("推荐股数不足最小交易单位(100股)，无可行正式方案")
    if expired:
        unmet_risk.append("原提醒/计划已过期或结构失效，须重核")
    unmet_risk = list(dict.fromkeys(x for x in unmet_risk if x))
    feasible_formal = (
        (not expired)
        and (not is_demo)
        and bool(struct.get("formal_allowed"))
        and bool(formal_eval.get("all_ok"))
        and int(formal_eval.get("rec_shares") or 0) >= 100
        and target_p > buy_p
    )

    # Read-only quant forecast reference (strictly separated from planned/structural prices)
    forecast_ref: dict[str, Any] = {"daily_t1": None, "rolling_5m": None, "note": "量化模型预测价仅供参考，不替代结构价与计划交易价"}
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'").fetchone():
                r = c.execute(
                    "SELECT model_name, pred_close, target_date FROM daily_model_predictions WHERE code=? ORDER BY id DESC LIMIT 1",
                    (code,),
                ).fetchone()
                if r:
                    forecast_ref["daily_t1"] = {"model": r[0], "pred_price": r[1], "target_date": r[2]}
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rolling_predictions'").fetchone():
                r = c.execute(
                    "SELECT model_family, pred_price, target_time FROM rolling_predictions WHERE code=? AND horizon_min=5 ORDER BY id DESC LIMIT 1",
                    (code,),
                ).fetchone()
                if r:
                    forecast_ref["rolling_5m"] = {"model": r[0], "pred_price": r[1], "target_time": r[2]}
    except Exception:
        pass

    # ---- §6.3 Multi-scenario comparison ----
    scenarios: list[dict[str, Any]] = []

    def _add_scenario(label: str, sc_buy: float, sc_target: float, sc_shares: int | None, note: str = "") -> None:
        if sc_buy <= 0 or sc_target <= sc_buy or hard_s <= 0 or hard_s >= sc_buy:
            scenarios.append({
                "label": label, "feasible": False, "buy_price": round(sc_buy, 2),
                "hard_stop": round(hard_s, 2), "target_price": round(sc_target, 2),
                "shares": sc_shares or 0, "reason": "无可行正式方案（买价/止损/目标关系不满足或缺少依据）", "note": note,
            })
            return
        sc_soft = round(sc_buy - (sc_buy - hard_s) * 0.6, 2)
        ev = strategies.calculate_position_plan(
            sc_buy, sc_soft, hard_s, sc_target, trial_acct,
            used_mv=used_mv, same_code_mv=same_mv, available_cash=eff_cash,
            custom_shares=sc_shares, market=mkt, is_demo_data=is_demo,
        )
        sh = int(ev.get("shares") or ev.get("rec_shares") or 0)
        ok = bool(ev.get("all_ok")) and sh >= 100 and (sh % 100 == 0)
        scenarios.append({
            "label": label,
            "feasible": ok,
            "buy_price": round(sc_buy, 2),
            "soft_stop": sc_soft,
            "hard_stop": round(hard_s, 2),
            "target_price": round(sc_target, 2),
            "shares": sh,
            "buy_amt": ev.get("buy_amt"),
            "total_fee": ev.get("total_fee"),
            "breakeven_price": ev.get("breakeven_price"),
            "hard_net_loss": ev.get("hard_net_loss"),
            "target_net_profit": ev.get("target_net_profit"),
            "net_rr": ev.get("net_rr"),
            "single_pos_pct": ev.get("single_pos_pct"),
            "reason": "可行" if ok else ("；".join(ev.get("warnings") or []) or "无可行正式方案"),
            "note": note,
        })

    _add_scenario("当前价试算", cur_price, target_p, None, "按当前最新价与推荐股数")
    wait_low = round(max(eff_support * 1.005, hard_s * 1.035), 2) if (eff_support > 0 and hard_s > 0) else 0.0
    if wait_low > 0:
        _add_scenario("等待低位试算", wait_low, target_p, None, "靠近前5日低点/支撑带上方")
    if max_buy and max_buy > hard_s:
        _add_scenario("反推最高合理买价", float(max_buy), target_p, None, "固定支撑+目标按预算与盈亏比反推")
    for lot in (100, 200, 300):
        _add_scenario(f"{lot}股试算", buy_p, target_p, lot, f"固定 {lot} 股（校验100股整数倍/现金/风险）")
    if custom_shares and custom_shares not in (100, 200, 300):
        _add_scenario(f"自定义{custom_shares}股", buy_p, target_p, custom_shares, "用户输入股数")
    if res20 > buy_p and abs(res20 - target_p) >= 0.05:
        _add_scenario("20日压力位目标", buy_p, round(res20 * 0.99, 2), None, f"20日高点({res20:.2f})×0.99")

    # T+1 status
    next_td = ledger.next_day(day)
    slippage_est = round(float(trial_eval.get("buy_amt") or 0.0) * 0.001, 2)
    ab_state = v1r.get_persisted_state(day, code, "dynamic") or v1r.get_persisted_state(day, code, "watchlist") or {}

    return {
        "ok": True,
        "code": code,
        "name": str(q.get("name") or payload.get("name") or code),
        "entry_source": str(payload.get("entry_source") or "manual"),
        "alert_id": alert_id,
        "non_mutating": True,
        "trial_only_note": "一键填入仅写入临时试算，绝不改写持仓、成交账本、正式风险预算或已保存提醒计划。",
        "budget_isolation": {
            "official_max_risk_yuan": float(official_acct.get("max_risk_yuan") or 0.0),
            "trial_max_risk_yuan": float(trial_acct.get("max_risk_yuan") or 0.0),
            "is_research_trial": is_research_trial,
        },
        "market": {"level": mkt.get("level"), "light": mkt.get("light")},
        "quote": {"price": cur_price, "time": quote_time, "fresh": quote_fresh, "fresh_reason": quote_fresh_reason, "is_demo": is_demo},
        "verification": {"expired": expired, "warnings": verification_warnings, "reverified_at": now.strftime("%Y-%m-%d %H:%M:%S")},
        "prices_strictly_separated": {
            "structural_ref": {
                "prior_l5": round(prior_l5, 2) if prior_l5 else None,
                "effective_support": round(eff_support, 2) if eff_support else None,
                "resistance_20d": round(res20, 2) if res20 else None,
                "high_60d": round(high60, 2) if high60 else None,
                "ref_buy_zone": [round(struct.get("min_price") or eff_support, 2), round(max_buy or buy_p, 2)] if (eff_support or buy_p) else None,
            },
            "forecast_ref": forecast_ref,
            "planned_trade": {
                "buy_price": round(buy_p, 2),
                "max_reasonable_buy_price": round(float(max_buy), 2) if max_buy else None,
                "soft_stop": round(soft_s, 2),
                "hard_stop": round(hard_s, 2),
                "target_price": round(target_p, 2),
                "target_source": target_source,
            },
            "actual_fills": actual_fills,
        },
        "trend": {
            "ab_type": ab_state.get("ab_type") or feat.get("ab_type") or "insufficient_evidence",
            "stage": ab_state.get("current_stage") or "unknown",
            "stabilized": ab_state.get("current_stage") in ("stabilizing", "condition_met_obs", "breakout_retest"),
        },
        "plan": {
            "feasible_formal": feasible_formal,
            "feasible_label": "可行正式方案" if feasible_formal else "无可行正式方案",
            "rec_shares": int(formal_eval.get("rec_shares") or 0) if feasible_formal else 0,
            "trial_shares": int(trial_eval.get("shares") or trial_eval.get("rec_shares") or 0),
            "buy_amt": trial_eval.get("buy_amt"),
            "single_pos_pct": trial_eval.get("single_pos_pct"),
            "total_pos_pct": trial_eval.get("total_pos_pct"),
            "buy_fee": trial_eval.get("buy_fee"),
            "sell_fee_hard": trial_eval.get("sell_fee_hard"),
            "sell_fee_target": trial_eval.get("sell_fee_target"),
            "total_fee": trial_eval.get("total_fee"),
            "estimated_slippage_yuan": slippage_est,
            "breakeven_price": trial_eval.get("breakeven_price"),
            "planned_risk_yuan": trial_eval.get("hard_net_loss"),
            "target_net_profit_yuan": trial_eval.get("target_net_profit"),
            "net_rr": trial_eval.get("net_rr"),
            "t1_lock_note": f"A股 T+1：当日买入不可当日卖出，最早可卖日 {next_td}",
            "plan_valid_until": f"{day} 14:55:00",
            "unmet_risk_conditions": unmet_risk,
        },
        "fill_fields": {
            "code": code,
            "buy_price": round(buy_p, 2),
            "soft_stop": round(soft_s, 2),
            "hard_stop": round(hard_s, 2),
            "target_price": round(target_p, 2) if target_p > 0 else 0.0,
            "max_risk_yuan": float(trial_acct.get("max_risk_yuan") or 80.0),
            "shares": int(formal_eval.get("rec_shares") or 0) if feasible_formal else 0,
        },
        "scenarios": scenarios,
    }


# ==========================================================================================================
# §9 Trade & alert review closed loop (independent research version; never modifies frozen 2027 protocol)
# ==========================================================================================================
def alert_review_stats(
    *,
    day: str | None = None,
    priority: str | None = None,
    ab_type: str | None = None,
    stage: str | None = None,
    cycle_filter: str = "all",  # all | first | repeat
    limit: int = 200,
) -> dict[str, Any]:
    alert_policy.ensure_schema()
    where = ["1=1"]
    params: list[Any] = []
    if day:
        where.append("l.trade_date=?")
        params.append(day[:10])
    if priority and priority in alert_policy.PRIORITIES:
        where.append("l.priority=?")
        params.append(priority)
    if cycle_filter == "first":
        where.append("l.cycle_id <= 1")
    elif cycle_filter == "repeat":
        where.append("l.cycle_id >= 2")

    with db.get_conn() as c:
        rows = [dict(r) for r in c.execute(
            f"""SELECT l.*, a.trigger_price AS alert_price, a.title AS alert_title, a.alert_type
                FROM alert_event_log l
                LEFT JOIN alerts a ON a.id = l.alert_id
                WHERE {' AND '.join(where)}
                ORDER BY l.created_at DESC LIMIT ?""",
            (*params, int(limit)),
        ).fetchall()]
        trades = [dict(r) for r in c.execute("SELECT id, code, buy_date, sell_date, buy_price, sell_price, shares, status, account_type FROM trades WHERE account_type='real'").fetchall()]
        opp_map: dict[tuple[str, str], list[dict]] = {}
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='opportunity_events'").fetchone():
            for r in c.execute("SELECT trade_date, code, payload_json, created_at FROM opportunity_events ORDER BY id DESC LIMIT 1000"):
                opp_map.setdefault((str(r["trade_date"]), str(r["code"])), []).append(dict(r))

    acct = db.get_settings().get("account") or {}
    events: list[dict[str, Any]] = []
    m1_cache: dict[tuple[str, str], list[dict]] = {}
    daily_cache: dict[str, list[dict]] = {}

    for r in rows:
        code = str(r.get("code") or "")
        td = str(r.get("trade_date") or "")
        if not code:
            continue
        opps = opp_map.get((td, code)) or []
        opp_payload = {}
        ev_stage = ""
        for o in opps:
            try:
                p = json.loads(o.get("payload_json") or "{}")
            except Exception:
                p = {}
            if int(p.get("research_cycle") or p.get("cycle_id") or 1) == int(r.get("cycle_id") or 1):
                opp_payload = p
                ev_stage = str(o.get("event_stage") or p.get("v1_research_stage") or "")
                break
        ev_ab = str(opp_payload.get("ab_type") or "unclassified")
        if ab_type and ab_type != "all" and ev_ab != ab_type:
            continue
        if stage and stage != "all" and ev_stage != stage:
            continue

        px = float(r.get("alert_price") or 0.0)
        created_hhmm = str(r.get("created_at") or "")[11:16]

        # Post-alert intraday 1/5/15/30/60m actual behavior from minute_archive
        if (code, td) not in m1_cache:
            m1_cache[(code, td)] = minute_archive.get_bars(code, td)
        m1_bars = [b for b in m1_cache[(code, td)] if b.get("complete") in (1, True)]
        after_m1 = [b for b in m1_bars if str(b.get("time") or "") > created_hhmm]
        intraday_ret: dict[str, float | None] = {}
        for h in (1, 5, 15, 30, 60):
            if px > 0 and len(after_m1) >= h:
                c_h = float(after_m1[h - 1]["close"])
                intraday_ret[f"{h}m"] = round((c_h / px - 1.0) * 100.0, 3)
            else:
                intraday_ret[f"{h}m"] = None
        max_up = round(max(((float(b["high"]) / px - 1.0) * 100.0 for b in after_m1), default=0.0), 3) if (px > 0 and after_m1) else None
        max_dn = round(min(((float(b["low"]) / px - 1.0) * 100.0 for b in after_m1), default=0.0), 3) if (px > 0 and after_m1) else None

        # Post-alert 1/2/3 trading days from local daily bars (cache-only)
        if code not in daily_cache:
            with md.daily_cache_only():
                dbars, ddemo = md.load_stock_bars(code, limit=120)
                daily_cache[code] = [] if ddemo else dbars
        after_d = [b for b in daily_cache[code] if str(b.get("date") or "") > td]
        daily_ret: dict[str, float | None] = {}
        exec_sim_net_pct: float | None = None
        untradable_flags: list[str] = []
        for d_i in (1, 2, 3):
            if px > 0 and len(after_d) >= d_i:
                b_d = after_d[d_i - 1]
                daily_ret[f"T+{d_i}"] = round((float(b_d["close"]) / px - 1.0) * 100.0, 3)
                if float(b_d.get("volume") or 0) <= 0:
                    untradable_flags.append(f"T+{d_i}停牌/无成交")
            else:
                daily_ret[f"T+{d_i}"] = None
        # Executable rule simulation: enter at alert price (100 shares), exit at T+1 close net of real fees
        if px > 0 and len(after_d) >= 1 and float(after_d[0].get("volume") or 0) > 0:
            exit_p = float(after_d[0]["close"])
            buy_amt = px * 100.0
            sell_amt = exit_p * 100.0
            comm_rate = float(acct.get("commission_wan", 2.5)) / 10000.0
            min5 = bool(acct.get("min_commission_5", True))
            buy_fee = max(5.0, buy_amt * comm_rate) if min5 else buy_amt * comm_rate
            buy_fee += buy_amt * 0.00001
            sell_fee = (max(5.0, sell_amt * comm_rate) if min5 else sell_amt * comm_rate) + sell_amt * 0.00051
            exec_sim_net_pct = round(((sell_amt - buy_amt - buy_fee - sell_fee) / (buy_amt + buy_fee)) * 100.0, 3)

        # Linked real trade?
        linked = [t for t in trades if t["code"] == code and str(t["buy_date"])[:10] == td]
        real_pnl_pct = None
        if linked and linked[0].get("sell_price") and linked[0].get("buy_price"):
            real_pnl_pct = round((float(linked[0]["sell_price"]) / float(linked[0]["buy_price"]) - 1.0) * 100.0, 3)

        events.append({
            "event_uid": r["event_uid"],
            "trade_date": td,
            "created_at": r["created_at"],
            "code": code,
            "priority": r["priority"],
            "event_key": r["event_key"],
            "decision": r["decision"],
            "cycle_id": int(r.get("cycle_id") or 1),
            "ab_type": ev_ab,
            "stage": ev_stage,
            "alert_price": px,
            "template_fingerprint": r.get("template_fingerprint") or "",
            "post_alert_intraday_pct": intraday_ret,
            "post_alert_daily_pct": daily_ret,
            "observable_max_up_pct": max_up,
            "observable_max_down_pct": max_dn,
            "executable_rule_sim_t1_net_pct": exec_sim_net_pct,
            "untradable_flags": untradable_flags,
            "linked_real_trade_ids": [t["id"] for t in linked],
            "linked_real_pnl_pct": real_pnl_pct,
        })

    by_priority: dict[str, int] = {}
    by_ab: dict[str, int] = {}
    by_cycle: dict[str, int] = {"first": 0, "repeat": 0}
    for e in events:
        by_priority[e["priority"]] = by_priority.get(e["priority"], 0) + 1
        by_ab[e["ab_type"]] = by_ab.get(e["ab_type"], 0) + 1
        by_cycle["repeat" if e["cycle_id"] >= 2 else "first"] += 1

    return {
        "research_version": ALERT_REVIEW_VERSION,
        "frozen_2027_protocol_unchanged": True,
        "metric_definitions": {
            "model_forecast_error": "见量化研究中心（2027-forward-protocol-v1 冻结协议，与本统计严格分离）",
            "post_alert_price_behavior": "提醒后 1/5/15/30/60 分钟与 T+1/T+2/T+3 实际涨跌幅",
            "pure_touch_range": "提醒后可观察最大上涨/下跌幅度（绝不假设能以最高价成交，不宣称为错过盈利）",
            "executable_rule_sim": "规则模拟（按提醒价100股买入、T+1收盘卖出并扣除佣金/过户费/印花税）",
            "user_real_trade_pnl": "仅关联用户真实登记的实盘成交记录",
        },
        "total_events": len(events),
        "by_priority": by_priority,
        "by_ab_type": by_ab,
        "by_cycle": by_cycle,
        "events": events,
    }


# ==========================================================================================================
# §10.2 Scheduler health: explicit 'why no alert' diagnostics
# ==========================================================================================================
def why_no_alert_diagnostics(*, now_bj: dt.datetime | None = None) -> dict[str, Any]:
    now = now_bj or md.now_beijing()
    day = now.date().isoformat()
    sess = strategies.get_market_session_info(now_bj=now)
    scan_st = intraday_scanner.get_scanner_status(trade_date=day)
    mon_st = monitor.get_monitor_state()
    pol_stats = alert_policy.daily_stats(day)
    mt_cfg = monitor_templates.get_monitor_config()
    pol = alert_policy.get_policy()
    pool = scan_st.get("v1_research_pool") or {}

    reasons: list[dict[str, str]] = []
    if not sess.get("is_open"):
        reasons.append({"category": "market_closed", "label": "当前非交易时段/休市/午休", "detail": str(sess.get("status") or "休市中")})
    if scan_st.get("degrade_reason"):
        reasons.append({"category": "quote_or_degraded", "label": "行情异常或覆盖率不足降级", "detail": str(scan_st["degrade_reason"])})
    if not scan_st.get("running") and not mon_st.get("running"):
        reasons.append({"category": "scheduler_stopped", "label": "后台调度线程未启动", "detail": "请检查后台监控/扫描开关或重启工作台"})
    if int(scan_st.get("auto_rounds_total") or 0) == 0 and int(scan_st.get("manual_rounds_total") or 0) == 0:
        reasons.append({"category": "not_yet_scanned", "label": "今日尚未完成首轮扫描", "detail": "可达池尚未执行盘中扫描"})
    if pol_stats.get("suppressed", 0) > 0:
        reasons.append({
            "category": "policy_filtered",
            "label": "被提醒管理表或冷却/次数规则过滤",
            "detail": f"今日策略拦截 {pol_stats['suppressed']} 条（当前快捷模式：{pol['mode_label']}；筛选模式：{mt_cfg['alert_mode_label']}）",
        })
    if not reasons and int(pol_stats.get("delivered") or 0) == 0:
        reasons.append({
            "category": "no_qualifying_opportunity",
            "label": "当前暂无符合所选模板与门槛的候选机会",
            "detail": f"已扫描 {pool.get('scanned_this_round', 0)}/{pool.get('pool_total', 0)}（累计覆盖 {pool.get('cumulative_coverage_pct', 0)}%），无标的通过全部已启用条件",
        })

    return {
        "trade_date": day,
        "checked_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "today_alert_counts": pol_stats,
        "reasons": reasons,
        "coverage_note": f"五日低点轮转池实际已扫 {pool.get('cumulative_scanned', 0)}/{pool.get('pool_total', 0)}（{pool.get('cumulative_coverage_pct', 0)}%），绝不将部分轮转展示为全市场已完成。",
        "runtime_conditions": [
            "桌面弹窗与中文语音依赖浏览器页面保持打开。",
            "Windows 休眠、断网或关机期间无法保证后台扫描、预测、核验与手机推送。",
            "钉钉/飞书/QQ邮箱「平台接受」不等于手机真机已送达，须以手机实际收到为准。",
        ],
    }
