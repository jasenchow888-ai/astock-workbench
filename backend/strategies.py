"""策略选股引擎、市场温度计、5盏体检灯与仓位盈亏比测算（v1.6.2 严格硬止损风控版）"""
import bisect
import datetime as dt
import glob
import math
import os
import statistics
from decimal import Decimal

from backend.db import (
    BUILTIN_STRATEGY_IDS,
    CURRENT_PLAN_SCHEMA_VERSION,
    calc_a_share_fee, real_cash_limit,
    get_settings, get_meta,
    get_strategy,
    is_valid_cn_trading_date,
    list_trades,
    save_scan_history,
)
from backend.market_data import (
    DEMO_STOCKS,
    batch_fetch_announcements,
    fetch_batch_real_turnovers,
    fetch_realtime_quotes,
    fetch_recent_announcements,
    is_demo_mode,
    is_quote_fresh_for_live,
    load_float_shares_map,
    load_fundamentals_map,
    load_index_bars_with_status,
    load_stock_bars,
    load_universe_map,
    now_beijing,
    resolve_data_dir,
)


def _sma(vals: list[float], period: int) -> float:
    if len(vals) < period or period <= 0:
        return vals[-1] if vals else 0.0
    return sum(vals[-period:]) / period


def _std_pct_change(closes: list[float], period: int = 20) -> float:
    if len(closes) < period + 1:
        return 0.0
    sub = closes[-(period + 1) :]
    rets = [(sub[i] / sub[i - 1] - 1.0) for i in range(1, len(sub)) if sub[i - 1] > 0]
    if len(rets) < 2:
        return 0.0
    return statistics.stdev(rets) * 100.0


def is_trading_day(d: dt.date | None = None) -> bool:
    d = d or now_beijing().date()
    return is_valid_cn_trading_date(d.isoformat())


def get_market_session_info(now_bj: dt.datetime | None = None) -> dict:
    now = now_bj or now_beijing()
    t = now.hour * 60 + now.minute
    d_str = now.date().isoformat()
    if not is_valid_cn_trading_date(d_str):
        lbl = "休市（周末）" if now.weekday() >= 5 else "休市（法定节假日）"
        return {
            "status": lbl,
            "is_open": False,
            "morning_guard": False,
            "is_tail_confirm": False,
            "is_open_auction_check": False,
            "beijing_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
    is_tail = 14 * 60 + 40 <= t <= 14 * 60 + 57
    is_open_check = 9 * 60 + 25 <= t <= 9 * 60 + 35
    if 9 * 60 + 25 <= t < 9 * 60 + 30:
        return {
            "status": "集合竞价结束（检查高开是否>3%）",
            "is_open": True,
            "morning_guard": True,
            "is_tail_confirm": False,
            "is_open_auction_check": True,
            "beijing_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
    if 9 * 60 + 30 <= t < 9 * 60 + 55:
        return {
            "status": "早盘观察期（前25分钟假动作多）",
            "is_open": True,
            "morning_guard": True,
            "is_tail_confirm": False,
            "is_open_auction_check": is_open_check,
            "beijing_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
    if is_tail:
        return {
            "status": "尾盘确认期（14:40–14:57 核查软止损/破MA5）",
            "is_open": True,
            "morning_guard": False,
            "is_tail_confirm": True,
            "is_open_auction_check": False,
            "beijing_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
    if (9 * 60 + 55 <= t <= 11 * 60 + 30) or (13 * 60 <= t <= 15 * 60):
        return {
            "status": "交易时段",
            "is_open": True,
            "morning_guard": False,
            "is_tail_confirm": False,
            "is_open_auction_check": False,
            "beijing_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
    if 11 * 60 + 30 < t < 13 * 60:
        return {
            "status": "午间休市",
            "is_open": False,
            "morning_guard": False,
            "is_tail_confirm": False,
            "is_open_auction_check": False,
            "beijing_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
    return {
        "status": "已收盘（适合晚间选股与复盘）",
        "is_open": False,
        "morning_guard": False,
        "is_tail_confirm": False,
        "is_open_auction_check": False,
        "beijing_time": now.strftime("%Y-%m-%d %H:%M:%S"),
    }


def get_market_thermometer(
    now_bj: dt.datetime | None = None,
    allow_live_fetch: bool = True,
    max_stale_seconds: int = 300,
    require_afternoon_fresh: bool = False,
    live_index_quote: dict | None = None,
) -> dict:
    """计算上证指数红黄绿灯（v1.7 双均线严控版）：
    - 绿灯：指数同时 >= MA20 且 >= MA60；
    - 黄灯：仅站上 MA20 或仅站上 MA60（明确标注具体均线关系）；
    - 红灯：同时跌破 MA20 与 MA60；
    - 未确认：数据过期/演示/午后未获午后新报价等（禁止新开仓，持仓风控独立运行）。
    - 同时返回 prev_close（上一完整交易日确认收盘）与当日盘中状态，严格区分 V1 与 V2.1 资格。
    """
    bars, demo, meta = load_index_bars_with_status(
        now_bj=now_bj,
        allow_live_fetch=allow_live_fetch,
        max_stale_seconds=max_stale_seconds,
        require_afternoon_fresh=require_afternoon_fresh,
        live_index_quote=live_index_quote,
    )
    closes = [b["close"] for b in bars]
    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last
    ma20 = round(_sma(closes, 20), 2)
    ma60 = round(_sma(closes, 60), 2)
    chg_pct = round((last["close"] / prev["close"] - 1.0) * 100.0, 2) if prev["close"] > 0 else 0.0
    ok20 = last["close"] >= ma20
    ok60 = last["close"] >= ma60

    if ok20 and ok60:
        raw_level = "green"
        ma_relation = "站上MA20与MA60"
    elif ok20:
        raw_level = "yellow"
        ma_relation = "站上MA20但压在MA60下方"
    elif ok60:
        raw_level = "yellow"
        ma_relation = "跌破MA20但守住MA60"
    else:
        raw_level = "red"
        ma_relation = "跌破MA20与MA60"

    freshness = meta.get("freshness", "demo" if demo else "stale")
    freshness_labels = {
        "confirmed_close": "已确认收盘",
        "intraday_live": "盘中实时观察",
        "prev_close": "仅前日收盘（盘中待确认）",
        "stale": "指数缓存过期（未确认）",
        "demo": "演示数据（不可实盘）",
    }
    freshness_label = freshness_labels.get(freshness, freshness)
    is_data_valid_for_entry = freshness in ("confirmed_close", "intraday_live") and (not demo)

    prev_close_summary = meta.get("prev_close_summary")
    prev_level = (prev_close_summary or {}).get("level", "")

    if not is_data_valid_for_entry:
        light = "数据未确认"
        level = "unconfirmed"
        mode_suggest = "大盘数据未确认：暂停实盘新开仓（持仓风控照常运行）"
        advice = meta.get("reason") or "指数数据过期或为演示数据，无法确认大盘是否站稳均线，纪律禁止据此实盘开新仓。"
        entry_blocked = True
        v1_eligible = False
        v2_eligible = False
        v2_status_text = "数据未确认，暂停"
    elif raw_level == "green":
        light = "绿灯"
        level = "green"
        entry_blocked = False
        v1_eligible = True
        if freshness == "intraday_live":
            # 盘中绿灯：V2.1 仅允许复核上一交易日已确认绿灯的计划，当日新发现须等收盘确认
            v2_eligible = prev_level == "green"
            v2_status_text = "可复核昨日已确认计划（今日新发现待收盘确认）" if v2_eligible else "昨收非绿，今日新发现等待收盘确认"
            mode_suggest = f"盘中绿灯（{ma_relation}）：V1 可复核 ｜ V2.1 {v2_status_text}"
            advice = "盘中上证暂同时站上 20 日与 60 日线（未收盘确认）；V1 可按终审纪律复核，V2.1 不因盘中翻绿直接开新仓。"
        else:
            v2_eligible = True
            v2_status_text = "已确认收盘绿灯，可生成次日计划"
            mode_suggest = f"建议策略：V2.1 低波波段 / V1 回踩（{ma_relation}）"
            advice = "上证已确认同时站上 20 日与 60 日线，趋势健康，可按计划仓位正常执行。"
    elif raw_level == "yellow":
        light = "黄灯"
        level = "yellow"
        entry_blocked = False
        v1_eligible = True
        v2_eligible = False
        v2_status_text = "大盘黄灯，仅观察不开新仓"
        mode_suggest = f"大盘黄灯（{ma_relation}）：V1 可进入终审 ｜ V2.1 只观察"
        advice = f"上证处于两线之间（{ma_relation}），属存量震荡市：V1 可按严格终审复核，V2.1 暂停新开仓。"
    else:
        light = "红灯"
        level = "red"
        entry_blocked = True
        v1_eligible = False
        v2_eligible = False
        v2_status_text = "大盘红灯，禁止新开仓"
        mode_suggest = f"建议策略：全部策略防守观望（{ma_relation}，暂停实盘新开仓）"
        advice = "上证同时跌破 20 日与 60 日线，所有策略（V1 / V2.1 / VCP / RPS）统一进入防守状态：禁止新入场提醒，优先管好现有持仓。"

    session = get_market_session_info(now_bj=now_bj)
    return {
        "date": last["date"],
        "close": last["close"],
        "chg_pct": chg_pct,
        "ma20": ma20,
        "ma60": ma60,
        "ok20": ok20,
        "ok60": ok60,
        "ma_relation": ma_relation,
        "light": light,
        "level": level,
        "raw_level": raw_level,
        "freshness": freshness,
        "freshness_label": freshness_label,
        "freshness_reason": meta.get("reason", ""),
        "quote_time": meta.get("quote_time", ""),
        "fetched_at": meta.get("fetched_at", ""),
        "live_quote": meta.get("live_quote"),
        "prev_close": prev_close_summary,
        "is_confirmed": bool(meta.get("is_confirmed", False)),
        "is_intraday": bool(meta.get("is_intraday", False)),
        "entry_blocked": entry_blocked,
        "v1_eligible": v1_eligible,
        "v2_eligible": v2_eligible,
        "v2_status_text": v2_status_text,
        "mode_suggest": mode_suggest,
        "advice": advice,
        "is_demo": demo,
        "session": session,
    }


_SHARED_MKT_LOCK = __import__("threading").Lock()
_SHARED_MKT_CACHE: dict = {"ts": 0.0, "data": None}


def update_shared_market_state(mkt: dict) -> dict:
    with _SHARED_MKT_LOCK:
        def stamp(value):
            return str(((value or {}).get("live_quote") or {}).get("time",""))
        if stamp(mkt) and stamp(mkt)<stamp(_SHARED_MKT_CACHE.get("data")):
            return _SHARED_MKT_CACHE["data"]
        _SHARED_MKT_CACHE["ts"] = __import__("time").time()
        _SHARED_MKT_CACHE["data"] = mkt
    return mkt


def get_shared_market_state(
    max_age_sec: float = 12.0,
    *,
    force: bool = False,
    now_bj: dt.datetime | None = None,
    allow_live_fetch: bool = True,
) -> dict:
    """全端（顶部栏/首页/看图/计算器/推送）共享的单飞市场状态缓存。
    - allow_live_fetch=False（如 /api/live-status 只读轮询）：绝不发起任何外网请求，且绝不延长旧报价源时间戳寿命；
      若缓存的盘中报价已过期，立即基于本地历史重算为未确认状态。
    """
    now_t = __import__("time").time()
    check_dt = now_bj or now_beijing()
    with _SHARED_MKT_LOCK:
        cached = _SHARED_MKT_CACHE.get("data")
        age = now_t - float(_SHARED_MKT_CACHE.get("ts") or 0.0)
        if (not force) and cached is not None and (age <= max_age_sec or not allow_live_fetch):
            lq = cached.get("live_quote")
            if cached.get("freshness") == "intraday_live" and lq:
                ok_q, _ = is_quote_fresh_for_live(lq, now_bj=check_dt, max_stale_seconds=300, require_afternoon_fresh=True)
                if ok_q:
                    return dict(cached)
            elif not allow_live_fetch:
                # Re-verify cached non-live state without network (in case trading session opened since cache write)
                if age <= max_age_sec and now_bj is None:
                    return dict(cached)
            elif now_bj is None:
                return dict(cached)

    mkt = get_market_thermometer(now_bj=now_bj, allow_live_fetch=allow_live_fetch, require_afternoon_fresh=True)
    if now_bj is None and allow_live_fetch:
        update_shared_market_state(mkt)
    return mkt


def _to_cents(val: float) -> int:
    return int(round(val * 100))


def _eval_lot_metrics(
    buy_price: float,
    soft_stop: float,
    hard_stop: float,
    target_price: float,
    shares: int,
    comm_wan: float,
    min5: bool,
    min_rr: float,
    max_risk: float,
) -> dict:
    """单手/指定股数的精确费用、软硬止损净亏、目标净赚与精确 Decimal/分单位盈亏比判定"""
    buy_amt = round(buy_price * shares, 2)
    buy_fee = calc_a_share_fee(buy_amt, False, comm_wan, min5)
    sell_fee_soft = calc_a_share_fee(round(soft_stop * shares, 2), True, comm_wan, min5)
    sell_fee_hard = calc_a_share_fee(round(hard_stop * shares, 2), True, comm_wan, min5)
    sell_fee_target = calc_a_share_fee(round(target_price * shares, 2), True, comm_wan, min5)

    soft_net_loss = round((buy_price - soft_stop) * shares + buy_fee + sell_fee_soft, 2)
    hard_net_loss = round((buy_price - hard_stop) * shares + buy_fee + sell_fee_hard, 2)
    target_net_profit = round((target_price - buy_price) * shares - buy_fee - sell_fee_target, 2)
    total_fee_round = round(buy_fee + sell_fee_target, 2)

    # Exact Decimal comparison (zero float rounding illusion: e.g. 117.46 < 1.5 * 78.44 = 117.66 -> False)
    d_hard_loss = Decimal(f"{hard_net_loss:.2f}")
    d_target_profit = Decimal(f"{target_net_profit:.2f}")
    d_max_risk = Decimal(f"{max_risk:.2f}")
    d_min_rr = Decimal(str(min_rr))
    d_min_required_profit = (d_min_rr * d_hard_loss).quantize(Decimal("0.01"))

    hard_risk_ok = d_hard_loss > 0 and d_hard_loss <= d_max_risk
    hard_rr_ok = d_hard_loss > 0 and d_target_profit >= d_min_rr * d_hard_loss

    exact_rr = round(float(d_target_profit / d_hard_loss), 4) if d_hard_loss > 0 else 0.0
    net_rr = round(exact_rr, 2)
    soft_net_rr = round(target_net_profit / soft_net_loss, 2) if soft_net_loss > 0 else 0.0

    return {
        "buy_amt": buy_amt,
        "buy_fee": buy_fee,
        "sell_fee_soft": sell_fee_soft,
        "sell_fee_hard": sell_fee_hard,
        "sell_fee_target": sell_fee_target,
        "total_fee": total_fee_round,
        "soft_net_loss": soft_net_loss,
        "hard_net_loss": hard_net_loss,
        "target_net_profit": target_net_profit,
        "min_required_profit": float(d_min_required_profit),
        "exact_rr": exact_rr,
        "net_rr": net_rr,
        "soft_net_rr": soft_net_rr,
        "risk_ok": hard_risk_ok,
        "rr_ok": hard_rr_ok,
    }


def calculate_position_plan(
    buy_price: float,
    soft_stop: float,
    hard_stop: float,
    target_price: float,
    acct_cfg: dict,
    used_mv: float = 0.0,
    custom_shares: int | None = None,
    market: dict | None = None,
    same_code_mv: float = 0.0,
    available_cash: float | None = None,
    used_mv_loaded: bool = True,
    is_demo_data: bool = False,
) -> dict:
    """v1.6.2 严格硬止损风控计算器（执行用户确认的 1-A + 2-B 规则）：
    - 1-A：按硬止损成交（含买入+硬止损卖出全费用）净亏 <= max_risk_yuan 校验预算；软止损作尾盘提前退出参考。
    - 2-B：实盘净盈亏比用精确 Decimal 比较 target_net_profit >= min_rr * hard_net_loss，严禁用展示两位小数反判。
    - 价格严格校验：0 < 硬止损 < 软止损 < 买价 < 目标价；股数必须为正整手（100 股整数倍）。
    - 无可行手数时 rec_shares=0，保留一手（100 股）试算金额和原因，绝不显示零亏损通过或静默回填 100。
    - 仓位比例（含同代码已有实盘持仓）与本地估算可用资金（买入额+买入费 <= 可用资金）分开校验。
    """
    total_asset = float(acct_cfg.get("total_asset", 7700))
    max_risk = float(acct_cfg.get("max_risk_yuan", 80))
    min_rr = float(acct_cfg.get("min_rr", 1.5))
    comm_wan = float(acct_cfg.get("commission_wan", 2.5))
    min5 = bool(acct_cfg.get("min_commission_5", True))
    max_single_pct = float(acct_cfg.get("max_single_pos_pct", 40.0)) / 100.0
    max_total_pct = float(acct_cfg.get("max_total_pos_pct", 80.0)) / 100.0

    cash_is_estimated = available_cash is None
    eff_cash = real_cash_limit(acct_cfg) if cash_is_estimated else max(0.0, float(available_cash))
    single_mv_cap = max(0.0, round(total_asset * max_single_pct - same_code_mv, 2))
    total_mv_cap = max(0.0, round(total_asset * max_total_pct - used_mv, 2))
    mv_cap = min(single_mv_cap, total_mv_cap)

    # Strict input validation (NEVER coerce explicit 0 or invalid values to defaults)
    invalid_reasons: list[str] = []
    if buy_price is None or buy_price <= 0:
        invalid_reasons.append("计划买价必须大于 0")
    if hard_stop is None or hard_stop <= 0:
        invalid_reasons.append("硬止损价必须大于 0")
    if soft_stop is None or soft_stop <= 0:
        invalid_reasons.append("软止损价必须大于 0")
    if target_price is None or target_price <= 0:
        invalid_reasons.append("目标止盈价必须大于 0")

    if not invalid_reasons:
        if not (hard_stop < soft_stop):
            invalid_reasons.append(f"硬止损价({hard_stop:.2f})必须严格低于软止损价({soft_stop:.2f})")
        if not (soft_stop < buy_price):
            invalid_reasons.append(f"软止损价({soft_stop:.2f})必须严格低于计划买价({buy_price:.2f})")
        if not (buy_price < target_price):
            invalid_reasons.append(f"目标止盈价({target_price:.2f})必须严格高于计划买价({buy_price:.2f})")

    custom_shares_invalid = False
    parsed_custom_shares: int | None = None
    if custom_shares is not None:
        try:
            cs_int = int(custom_shares)
            if float(custom_shares) != float(cs_int) or cs_int <= 0 or (cs_int % 100 != 0):
                custom_shares_invalid = True
                invalid_reasons.append(f"买入股数({custom_shares})必须为 100 股的正整数倍")
            else:
                parsed_custom_shares = cs_int
        except Exception:
            custom_shares_invalid = True
            invalid_reasons.append("买入股数格式无效，须为 100 股正整数倍")

    if not used_mv_loaded:
        invalid_reasons.append("尚未加载现有实盘持仓市值，禁止按空仓放行")
    if is_demo_data:
        invalid_reasons.append("当前为演示行情数据，禁止用于实盘开仓判定")

    invalid_reason = "；".join(invalid_reasons)

    # Search maximum feasible whole-lot shares under 1-A (hard stop <= max_risk), MV caps, and cash
    rec_shares = 0
    if not invalid_reasons:
        for sh in range(100, 100000, 100):
            amt_sh = round(buy_price * sh, 2)
            fee_b_sh = calc_a_share_fee(amt_sh, False, comm_wan, min5)
            if amt_sh > mv_cap + 0.005:
                break
            if amt_sh + fee_b_sh > eff_cash + 0.005:
                break
            m_sh = _eval_lot_metrics(buy_price, soft_stop, hard_stop, target_price, sh, comm_wan, min5, min_rr, max_risk)
            if m_sh["risk_ok"]:
                rec_shares = sh
            else:
                break

    no_feasible_lot = (not invalid_reasons) and (rec_shares == 0)

    # Always compute 1-lot trial metrics so user sees why 100 shares failed (NEVER show 0-loss passing!)
    trial_shares = parsed_custom_shares if parsed_custom_shares is not None else (rec_shares if rec_shares >= 100 else 100)
    if buy_price > 0 and soft_stop > 0 and hard_stop > 0 and target_price > 0 and not custom_shares_invalid:
        metrics = _eval_lot_metrics(
            buy_price, soft_stop, hard_stop, target_price, trial_shares, comm_wan, min5, min_rr, max_risk
        )
        m100 = _eval_lot_metrics(buy_price, soft_stop, hard_stop, target_price, 100, comm_wan, min5, min_rr, max_risk)
        min_lot_over_risk = not m100["risk_ok"]
        loss_100_hard = m100["hard_net_loss"]
    else:
        metrics = {
            "buy_amt": 0.0,
            "buy_fee": 0.0,
            "sell_fee_soft": 0.0,
            "sell_fee_hard": 0.0,
            "sell_fee_target": 0.0,
            "total_fee": 0.0,
            "soft_net_loss": 0.0,
            "hard_net_loss": 0.0,
            "target_net_profit": 0.0,
            "min_required_profit": 0.0,
            "exact_rr": 0.0,
            "net_rr": 0.0,
            "soft_net_rr": 0.0,
            "risk_ok": False,
            "rr_ok": False,
        }
        min_lot_over_risk = False
        loss_100_hard = 0.0

    shares_display = parsed_custom_shares if parsed_custom_shares is not None else rec_shares
    buy_amt = metrics["buy_amt"]
    buy_fee = metrics["buy_fee"]
    total_cash_needed = round(buy_amt + buy_fee, 2)
    breakeven = buy_price
    if trial_shares > 0 and buy_amt > 0 and 0 <= comm_wan < 1000:
        cents = math.ceil(total_cash_needed * 100 / trial_shares - 1e-8)
        while True:
            proceeds = round(cents * trial_shares / 100, 2)
            if proceeds - calc_a_share_fee(proceeds, True, comm_wan, min5) >= total_cash_needed - 1e-8:
                breakeven = cents / 100
                break
            cents += 1
    fee_pct = round((metrics["total_fee"] / buy_amt) * 100.0, 2) if buy_amt > 0 else 0.0
    pos_pct = round(((same_code_mv + buy_amt) / total_asset) * 100.0, 1) if total_asset > 0 else 0.0
    total_pos_pct = round(((used_mv + buy_amt) / total_asset) * 100.0, 1) if total_asset > 0 else 0.0
    trail_start = round(buy_price * 1.06, 2) if buy_price > 0 else 0.0

    mkt = market if market is not None else get_market_thermometer()
    market_level = mkt.get("level", "unconfirmed")
    market_light = mkt.get("light", "数据未确认")
    market_freshness = mkt.get("freshness", "stale")
    market_blocked = bool(mkt.get("entry_blocked", market_level in ("red", "unconfirmed")))

    if invalid_reason:
        risk_ok = False
        rr_ok = False
        single_pos_ok = False
        total_pos_ok = False
        cash_ok = False
        pos_ok = False
    else:
        risk_ok = bool(metrics["risk_ok"]) and (not no_feasible_lot)
        rr_ok = bool(metrics["rr_ok"])
        single_pos_ok = (same_code_mv + buy_amt) <= total_asset * max_single_pct + 0.005 if total_asset > 0 else True
        total_pos_ok = (used_mv + buy_amt) <= total_asset * max_total_pct + 0.005 if total_asset > 0 else True
        cash_ok = total_cash_needed <= eff_cash + 0.005
        pos_ok = single_pos_ok and total_pos_ok and cash_ok

    # Fixed-price ambush buy price solver: keep current hard_stop & target_price fixed,
    # find highest buy price (0.01 step) that passes BOTH 1-A (hard_net_loss <= max_risk) & 2-B (target >= min_rr * hard_loss)
    # and re-verify with exact fees and caps!
    ideal_buy_price = None
    ideal_buy_shares = None
    if (not invalid_reasons) and hard_stop > 0 and target_price > hard_stop + 0.05:
        solve_sh = parsed_custom_shares if parsed_custom_shares is not None else 100
        fee_h_est = metrics["buy_fee"] + metrics["sell_fee_hard"]
        fee_t_est = metrics["buy_fee"] + metrics["sell_fee_target"]
        p_for_risk = hard_stop + (max_risk - fee_h_est) / solve_sh
        p_for_rr = (
            target_price * solve_sh - fee_t_est + min_rr * (hard_stop * solve_sh - fee_h_est)
        ) / ((1.0 + min_rr) * solve_sh)
        upper = min(p_for_risk, p_for_rr, target_price - 0.02)
        cand_cents = int(math.floor(upper * 100.0)) + 2  # +2 cents margin then exact step-down verify
        min_cents = int(math.floor(hard_stop * 100.0)) + 2
        for c_val in range(min(cand_cents, int(round(target_price * 100)) - 2), min_cents - 1, -1):
            p_cand = round(c_val / 100.0, 2)
            # Keep soft_stop strictly between hard_stop and p_cand for verification
            s_cand = soft_stop if (hard_stop < soft_stop < p_cand) else round((hard_stop + p_cand) / 2.0, 2)
            if not (hard_stop < s_cand < p_cand < target_price):
                continue
            amt_c = round(p_cand * solve_sh, 2)
            fb_c = calc_a_share_fee(amt_c, False, comm_wan, min5)
            if amt_c > mv_cap + 0.005 or amt_c + fb_c > eff_cash + 0.005:
                continue
            m_c = _eval_lot_metrics(p_cand, s_cand, hard_stop, target_price, solve_sh, comm_wan, min5, min_rr, max_risk)
            if m_c["risk_ok"] and m_c["rr_ok"]:
                ideal_buy_price = p_cand
                ideal_buy_shares = solve_sh
                break

    warnings: list[str] = []
    if invalid_reasons:
        warnings.extend(invalid_reasons)
    else:
        if no_feasible_lot:
            if min_lot_over_risk:
                warnings.append(
                    f"无可行整手（推荐 0 股）：按 100 股试算，硬止损净亏已达 {loss_100_hard:.2f} 元（超 {max_risk:.0f} 元计划预算）"
                )
            elif not cash_ok:
                warnings.append(
                    f"无可行整手（推荐 0 股）：买 100 股含手续费需 {total_cash_needed:.2f} 元，超出本地估算可用资金 {eff_cash:.2f} 元"
                )
            else:
                warnings.append("无可行整手（推荐 0 股）：单股或总仓位剩余额度不足买入 100 股")
        elif not risk_ok:
            warnings.append(
                f"硬止损净亏 {metrics['hard_net_loss']:.2f} 元超预算上限 {max_risk:.0f} 元，建议减至 {rec_shares} 股"
            )

        if not rr_ok:
            if metrics["net_rr"] >= min_rr:
                warnings.append(
                    f"精确扣费盈亏比 {metrics['exact_rr']:.4f}:1 低于 {min_rr:.2f}:1 门槛"
                    f"（目标净赚 {metrics['target_net_profit']:.2f} 元 < 所需 {metrics['min_required_profit']:.2f} 元，不可按展示值 {metrics['net_rr']:.2f} 放行）"
                )
            else:
                warnings.append(
                    f"按硬止损扣费盈亏比 {metrics['exact_rr']:.2f}:1（展示 {metrics['net_rr']:.2f}:1）低于 {min_rr:.1f}:1 门槛"
                )

        if not single_pos_ok:
            warnings.append(f"含同股已有持仓后单只仓位 {pos_pct:.1f}% 超过 {max_single_pct * 100:.0f}% 上限")
        if not total_pos_ok:
            warnings.append(f"买后总仓位 {total_pos_pct:.1f}% 超过 {max_total_pct * 100:.0f}% 上限")
        if not cash_ok and not no_feasible_lot:
            warnings.append(f"买入金额+费用 {total_cash_needed:.2f} 元超过本地估算可用资金 {eff_cash:.2f} 元")
        if fee_pct > 0.8:
            warnings.append(f"往返费用磨损 {fee_pct:.2f}% 偏高（小金额受单边最低 5 元佣金影响大）")

    if invalid_reason:
        verdict_level = "bad"
        verdict = invalid_reason
    elif market_blocked:
        verdict_level = "red"
        if market_level == "unconfirmed":
            verdict = "大盘数据未确认：暂停实盘新开仓（仅可模拟观察）"
        else:
            verdict = "大盘红灯：纪律禁止实盘开新仓，仅可记入模拟盘观察"
    elif risk_ok and rr_ok and pos_ok and rec_shares >= 100:
        verdict_level = "ok"
        verdict = "符合纪律，可纳入执行"
    else:
        verdict_level = "bad"
        if no_feasible_lot or not risk_ok:
            verdict = "硬止损亏损超预算或无可行整手（推荐 0 股）" if no_feasible_lot else "硬止损净亏超预算上限"
        elif not pos_ok:
            verdict = "仓位或可用资金超上限"
        else:
            verdict = f"硬止损扣费盈亏比偏低（精确 {metrics['exact_rr']:.4f}:1）"

    budget_disclaimer = "注：80元等单笔预算仅按硬止损计划价估算，实际遇到隔夜跳空、跌停或流动性不足时亏损可能超出预算。"
    cash_note = "现金根据本地已核对流水估算，未接入券商。未确认账本完整时可用现金待核，不放行。" if cash_is_estimated else ""

    return {
        "schema_version": CURRENT_PLAN_SCHEMA_VERSION,
        "buy_price": round(buy_price, 2) if buy_price else 0.0,
        "soft_stop": round(soft_stop, 2) if soft_stop else 0.0,
        "hard_stop": round(hard_stop, 2) if hard_stop else 0.0,
        "target_price": round(target_price, 2) if target_price else 0.0,
        "trail_start": trail_start,
        "ideal_buy_price": ideal_buy_price,
        "ideal_buy_shares": ideal_buy_shares,
        "ideal_buy_mode": "fixed_price",
        "rec_shares": rec_shares,
        "shares": shares_display,
        "trial_shares": trial_shares,
        "no_feasible_lot": no_feasible_lot,
        "is_trial_one_lot": no_feasible_lot,
        "prices_valid": bool(buy_price and soft_stop and hard_stop and target_price and (0 < hard_stop < soft_stop < buy_price < target_price)),
        "shares_valid": not custom_shares_invalid,
        "buy_amt": buy_amt,
        "buy_fee": buy_fee,
        "total_cash_needed": total_cash_needed,
        "available_cash": round(eff_cash, 2),
        "cash_is_estimated": cash_is_estimated,
        "same_code_mv": round(same_code_mv, 2),
        "pos_pct": pos_pct,
        "total_pos_pct": total_pos_pct,
        "total_fee": metrics["total_fee"],
        "fee_pct": fee_pct,
        "soft_net_loss": metrics["soft_net_loss"],
        "hard_net_loss": metrics["hard_net_loss"],
        "target_net_profit": metrics["target_net_profit"],
        "min_required_profit": metrics["min_required_profit"],
        "max_risk_yuan": round(max_risk, 2),
        "min_rr": min_rr,
        "net_rr": metrics["net_rr"],
        "exact_rr": metrics["exact_rr"],
        "soft_net_rr": metrics["soft_net_rr"],
        "breakeven": breakeven,
        "risk_ok": risk_ok,
        "rr_ok": rr_ok,
        "pos_ok": pos_ok,
        "cash_ok": cash_ok,
        "single_pos_ok": single_pos_ok,
        "total_pos_ok": total_pos_ok,
        "min_lot_over_risk": min_lot_over_risk,
        "executable": (not invalid_reason) and (not market_blocked) and risk_ok and rr_ok and pos_ok and rec_shares >= 100,
        "warnings": warnings,
        "budget_disclaimer": budget_disclaimer,
        "cash_note": cash_note,
        "market_level": market_level,
        "market_light": market_light,
        "market_freshness": market_freshness,
        "market_blocked": market_blocked,
        "verdict_level": verdict_level,
        "verdict": verdict,
    }


def pullback_research_features(bars: list[dict]) -> dict | None:
    """Descriptive V1 research overlay, never a formal gate or a probability.
    Compare the signal close to the PREVIOUS five lows, keeping breaches separate;
    the slope uses unrounded trailing means, with no future data.
    """
    if len(bars) < 23:
        return None
    data = bars[-23:]
    try:
        if len({b["date"] for b in data}) != len(data) or any(
            x["date"] >= y["date"] for x, y in zip(data, data[1:])
        ):
            return None
        closes = [float(b["close"]) for b in data]
        lows = [float(b["low"]) for b in data[-6:-1]]
        if any(not math.isfinite(x) or x <= 0 for x in closes + lows):
            return None
        low = min(lows)
        slopes = {}
        for n in (5, 10, 20):
            current = sum(closes[-n:]) / n
            previous = sum(closes[-n-3:-3]) / n
            slopes[str(n)] = round((current / previous - 1) * 100, 5)
        return {"date": data[-1]["date"], "prior_low5": low,
                "distance_pct": round((closes[-1] / low - 1) * 100, 5),
                "ma_slope_3d_pct": slopes,
                "close_below_prior_low": closes[-1] < low}
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def compute_indicators(
    bars: list[dict],
    float_shares: float | None = None,
    live_turnover: float | None = None,
    live_v_ratio: float | None = None,
) -> dict:
    """计算单只股票技术指标与真实历史关键价位（v1.6.2）：
    - 严禁替换历史前高为 close*1.08；历史压力位严格排除当日高点，取参照日前 60 根完整交易日最高价。
    - 区分收盘突破、盘中刺破回落、恰好等于前高；无上方历史压力时 dist_to_high_pct=None。
    - 前 5 日均量为 0 时 v_ratio 返回 None（绝不伪造 1.0）。
    - 原始成交额缺失/估算时 amt20_yi 返回 None（绝不让收盘价×量冒充真实成交额）。
    """
    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    vols = [b["volume"] for b in bars]
    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last

    ma5 = round(_sma(closes, 5), 2)
    ma10 = round(_sma(closes, 10), 2)
    ma20 = round(_sma(closes, 20), 2)
    ma60 = round(_sma(closes, 60), 2)
    vol20_pct = round(_std_pct_change(closes, 20), 2)

    # Real 20d avg amount ONLY from verified non-estimated amounts
    recent20 = bars[-20:]
    real_amts = [
        float(b["amount"])
        for b in recent20
        if (b.get("amount") is not None and float(b["amount"]) > 0 and not b.get("amount_estimated"))
    ]
    amt20_yi: float | None = round((sum(real_amts) / len(real_amts)) / 1e8, 2) if len(real_amts) >= max(1, int(len(recent20) * 0.8)) else None

    # Volume ratio: live official quote -> today vol / prev 5d avg -> None (NEVER fabricate 1.0!)
    if live_v_ratio is not None and live_v_ratio > 0:
        v_ratio: float | None = round(float(live_v_ratio), 2)
        v_ratio_source = "live_official"
    else:
        prev5_vols = vols[-6:-1] if len(vols) >= 6 else vols[:-1]
        avg5 = (sum(prev5_vols) / len(prev5_vols)) if prev5_vols else 0.0
        if avg5 > 0 and last.get("volume", 0) > 0:
            v_ratio = round(last["volume"] / avg5, 2)
            v_ratio_source = "5d_daily_ratio"
        else:
            v_ratio = None
            v_ratio_source = "missing"

    chg_pct = round((last["close"] / prev["close"] - 1.0) * 100.0, 2) if prev["close"] > 0 else 0.0
    body_pct = round((last["close"] / last["open"] - 1.0) * 100.0, 2) if last["open"] > 0 else 0.0

    # Key support & REAL historical resistance (strictly excluding today's high: prior 60 complete trading days)
    prior_bars = bars[:-1]
    prior_highs_60 = [b["high"] for b in prior_bars[-60:]]
    prior_highs_20 = [b["high"] for b in prior_bars[-20:]]
    hist_days_for_high = len(prior_highs_60)
    insufficient_history_60 = hist_days_for_high < 60

    hi20_prev = round(max(prior_highs_20), 2) if prior_highs_20 else None
    hi60_prev = round(max(prior_highs_60), 2) if prior_highs_60 else None

    lo10 = min(lows[-10:]) if len(lows) >= 10 else min(lows)
    support = round(max(min(ma10, ma20), lo10 * 0.995), 2)
    if support >= last["close"]:
        support = round(min(ma20, lo10), 2)

    raw_resistance = hi60_prev  # Real historical prior 60d high (excludes today!)
    is_breakout_close = False
    is_intraday_pierce = False
    is_at_high = False
    has_overhead_resistance = False
    dist_to_high_pct: float | None = None

    if raw_resistance is not None and last["close"] > 0:
        if last["close"] > raw_resistance:
            is_breakout_close = True
            has_overhead_resistance = False
            dist_to_high_pct = None
        elif last["close"] == raw_resistance:
            is_at_high = True
            has_overhead_resistance = True
            dist_to_high_pct = 0.0
            if last["high"] > raw_resistance:
                is_intraday_pierce = True
        else:
            has_overhead_resistance = True
            dist_to_high_pct = round((raw_resistance / last["close"] - 1.0) * 100.0, 2)
            if last["high"] > raw_resistance:
                is_intraday_pierce = True

    # VCP volatility contraction check
    if len(bars) >= 30:
        r_recent = (max(highs[-10:]) - min(lows[-10:])) / max(min(lows[-10:]), 0.01)
        r_prev = (max(highs[-30:-10]) - min(lows[-30:-10])) / max(min(lows[-30:-10]), 0.01)
        vcp_ratio = round(r_recent / r_prev, 2) if r_prev > 0 else 1.0
    else:
        vcp_ratio = 1.0

    ret60 = round((closes[-1] / closes[-60] - 1.0) * 100.0, 2) if len(closes) >= 60 and closes[-60] > 0 else 0.0

    # Real turnover priority: live quote turnover -> real CSV turnover -> real volume/float_shares -> None
    turnover: float | None = None
    if live_turnover is not None and live_turnover > 0:
        turnover = round(float(live_turnover), 2)
    else:
        csv_turn = last.get("turnover")
        if csv_turn is not None and float(csv_turn) > 0:
            turnover = round(float(csv_turn), 2)
        elif float_shares and float_shares > 0 and last.get("volume", 0) > 0:
            turnover = round((float(last["volume"]) / float(float_shares)) * 100.0, 2)

    ma20_bias_pct = round((last["close"] / ma20 - 1.0) * 100.0, 2) if ma20 > 0 else 0.0
    ma60_bias_pct = round((last["close"] / ma60 - 1.0) * 100.0, 2) if ma60 > 0 else 0.0

    return {
        "date": last["date"],
        "close": last["close"],
        "open": last["open"],
        "high": last["high"],
        "low": last["low"],
        "chg_pct": chg_pct,
        "body_pct": body_pct,
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "ma60": ma60,
        "pullback_research": pullback_research_features(bars),
        "ma20_bias_pct": ma20_bias_pct,
        "ma60_bias_pct": ma60_bias_pct,
        "vol20_pct": vol20_pct,
        "amt20_yi": amt20_yi,
        "v_ratio": v_ratio,
        "v_ratio_source": v_ratio_source,
        "turnover": turnover,
        "hi20_prev": hi20_prev,
        "hi60_prev": hi60_prev,
        "hist_days_for_high": hist_days_for_high,
        "insufficient_history_60": insufficient_history_60,
        "support": support,
        "resistance": raw_resistance,
        "has_overhead_resistance": has_overhead_resistance,
        "is_breakout_close": is_breakout_close,
        "is_intraday_pierce": is_intraday_pierce,
        "is_at_high": is_at_high,
        "dist_to_high_pct": dist_to_high_pct,
        "vcp_ratio": vcp_ratio,
        "ret60": ret60,
    }


def build_health_lights(code: str, ind: dict, fund: dict, plan: dict, market: dict, ann: dict | None = None) -> list[dict]:
    """5 盏体检灯：大盘环境 / 基本面（已核验扣非同比） / 均线与真实历史空间 / 硬止损扣费盈亏比 / 消息排雷"""
    # 1. Market
    if market.get("level") == "unconfirmed":
        m_color = "red"
        m_desc = f"大盘未确认（{market.get('freshness_label', '数据异常')}，暂停实盘新开仓）"
    else:
        m_color = market["level"]
        m_desc = f"{market['light']}（上证 {market['close']} · {market.get('freshness_label', '')}）"

    # 2. Fundamentals (strictly verified deduct_yoy per 3-B)
    ocf = fund.get("ocf")
    yoy = fund.get("deduct_yoy")
    verified = bool(fund.get("deduct_verified"))
    rdate = fund.get("report_date") or ""
    rdate_tag = f"[{rdate}]" if rdate else ""
    if ocf is None or yoy is None or not verified:
        f_color, f_desc = "gray", "缺少已核验扣非季报缓存，请点「更新财务」（启用门槛时不可放行）"
    elif ocf > 0 and yoy >= 10:
        f_color, f_desc = "green", f"{rdate_tag} 现金流为正，已核验扣非同比 +{yoy:.1f}%"
    elif ocf > 0:
        f_color, f_desc = "yellow", f"{rdate_tag} 现金流为正，已核验扣非同比 {yoy:+.1f}%（偏弱）"
    else:
        f_color, f_desc = "red", f"{rdate_tag} 经营现金流为负（{ocf:.2f}），注意质量风险"

    # 3. Moving average trend + REAL Distance to prior 60d high
    close = ind["close"]
    ma20 = ind["ma20"]
    ma60 = ind["ma60"]
    dist_h = ind.get("dist_to_high_pct")
    if ma60 > 0 and close < ma60:
        p_color, p_desc = "red", f"跌破60日生命线(MA60 {ma60:.2f})，弱势趋势不宜抄底"
    elif ind["chg_pct"] > 3.0:
        p_color, p_desc = "red", f"当日已涨 +{ind['chg_pct']:.2f}%（超+3%红线），按纪律不宜追高"
    elif ma20 > 0 and close < ma20 * 0.99:
        p_color, p_desc = "yellow", f"跌破20日线(MA20 {ma20:.2f})，短线偏弱待重新站稳"
    elif ind.get("is_breakout_close"):
        p_color, p_desc = "yellow", f"收盘已突破前{ind.get('hist_days_for_high', 60)}日高点({ind.get('resistance')})，上方无历史前高参考（属突破形态）"
    elif ind.get("is_intraday_pierce"):
        p_color, p_desc = "yellow", f"盘中刺破前高({ind.get('resistance')})后回落，距前高仅 {dist_h:.1f}%，防假突破"
    elif dist_h is None:
        p_color, p_desc = "yellow", "历史样本不足或无上方压力参考，位置空间未知"
    elif dist_h < 2.0:
        p_color, p_desc = "yellow", f"距前{ind.get('hist_days_for_high', 60)}日真实高点({ind.get('resistance')})仅 {dist_h:.1f}%，上方空间偏窄"
    else:
        hist_warn = f"（仅{ind.get('hist_days_for_high')}日历史）" if ind.get("insufficient_history_60") else ""
        p_color, p_desc = "green", f"站稳MA20/MA60，距真实前高({ind.get('resistance')})空间 {dist_h:.1f}%{hist_warn}"

    # 4. Hard-stop Budget & Exact Net Risk-Reward after fees (1-A + 2-B)
    if plan.get("market_blocked"):
        r_color, r_desc = "red", f"{plan.get('verdict')}（硬止损盈亏比 {plan['exact_rr']:.2f}:1）"
    elif plan.get("executable"):
        r_color, r_desc = "green", f"硬止损净亏 {plan['hard_net_loss']:.2f}元 ≤ 预算，精确盈亏比 {plan['exact_rr']:.2f}:1"
    elif plan.get("no_feasible_lot") or not plan.get("risk_ok"):
        r_color, r_desc = "red", f"硬止损净亏 {plan['hard_net_loss']:.2f}元超预算或无可行整手（推荐 {plan['rec_shares']} 股）"
    elif not plan.get("pos_ok", True):
        r_color, r_desc = "red", f"仓位或估算可用资金超限（单{plan['pos_pct']}%/总{plan.get('total_pos_pct', plan['pos_pct'])}%）"
    else:
        r_color, r_desc = "yellow", f"硬止损精确盈亏比 {plan['exact_rr']:.4f}:1 低于 {plan.get('min_rr', 1.5)}:1 门槛"

    # 5. Announcements / Risk check (strictly distinguish clean vs risk vs risk_incomplete vs incomplete vs error)
    if ann is None:
        a_color, a_desc = "gray", "点击「一键排雷」查近30天完整窗口公告"
    elif ann.get("status") == "risk_incomplete":
        a_color, a_desc = "red", f"已命中 {ann['risk_count']} 条风险公告且窗口未拉全，务必人工核查"
    elif ann.get("status") == "risk" or ann.get("has_risk"):
        a_color, a_desc = "red", f"发现 {ann['risk_count']} 条含风险关键词公告，务必核查"
    elif ann.get("status") in ("error", "incomplete") or not ann.get("live") or not ann.get("complete", True):
        a_color, a_desc = "yellow", f"公告未完整拉取/待核查（{ann.get('error_msg') or '请点击重试'}）"
    else:
        a_color, a_desc = "green", f"近{ann.get('days', 30)}天共 {ann['total']} 条公告完整扫描，未命中高危关键词（标题初筛）"

    return [
        {"key": "market", "label": "大盘环境", "color": m_color, "desc": m_desc},
        {"key": "fundamental", "label": "基本面", "color": f_color, "desc": f_desc},
        {"key": "position", "label": "均线与空间", "color": p_color, "desc": p_desc},
        {"key": "rr", "label": "硬止损盈亏比", "color": r_color, "desc": r_desc},
        {"key": "news", "label": "消息排雷", "color": a_color, "desc": a_desc},
    ]


def get_real_portfolio_exposure(exclude_code: str | None = None, code_for_same: str | None = None) -> tuple[float, float]:
    """从本地实盘未平仓交易计算真实 used_mv 与指定标的 same_code_mv（不依赖前端可能未加载的缓存）。"""
    open_real = list_trades("open", account_type="real")
    if not open_real:
        return 0.0, 0.0
    codes = list(dict.fromkeys(t["code"] for t in open_real))
    quotes = fetch_realtime_quotes(codes) if codes else {}
    now_bj = now_beijing()
    used_mv = 0.0
    same_mv = 0.0
    target_c = str(code_for_same).zfill(6) if code_for_same else None
    for t in open_real:
        q = quotes.get(t["code"])
        q_ok, _ = is_quote_fresh_for_live(q, now_bj=now_bj, allow_post_close=True)
        # Fallback to buy_price rather than demo price if live quote invalid
        px = float(q["price"]) if (q_ok and q) else float(t["buy_price"])
        mv = round(px * int(t["shares"]), 2)
        used_mv += mv
        if target_c and t["code"] == target_c:
            same_mv += mv
    return round(used_mv, 2), round(same_mv, 2)


def confirmed_bar(bar_date, market, finalized_date, demo):
    return bool(not demo and market.get("freshness")=="confirmed_close"
                and finalized_date==bar_date==market.get("date"))


def get_stock_detail(code: str, with_announcements: bool = False, period: str = "day") -> dict:
    from backend.market_data import load_stock_period_bars

    c = str(code).zfill(6)
    p_mode = period if period in ("day", "week", "month") else "day"
    bars, is_demo = load_stock_period_bars(c, period=p_mode, limit=160)
    u_map = load_universe_map()
    f_map = load_fundamentals_map()
    float_map = load_float_shares_map()
    live_q = fetch_realtime_quotes([c]).get(c, {})
    now_bj = now_beijing()
    q_fresh, _ = is_quote_fresh_for_live(live_q, now_bj=now_bj, allow_post_close=True)
    live_turn = live_q.get("turnover") if q_fresh else None
    live_vr = live_q.get("v_ratio") if q_fresh else None
    fs = (live_q.get("float_shares") if q_fresh else None) or float_map.get(c)

    # Stitch live trading bar onto daily K-line ONLY when quote is genuinely fresh & not demo
    if p_mode == "day" and q_fresh and (live_q.get("price") or 0) > 0 and bars:
        t_raw = str(live_q.get("time") or "")
        q_date = f"{t_raw[:4]}-{t_raw[4:6]}-{t_raw[6:8]}" if len(t_raw) >= 8 and t_raw[:8].isdigit() else ""
        if q_date:
            raw_amt = live_q.get("amount")
            live_bar = {
                "date": q_date,
                "open": round(float(live_q.get("open") or live_q["price"]), 2),
                "high": round(float(live_q.get("high") or live_q["price"]), 2),
                "low": round(float(live_q.get("low") or live_q["price"]), 2),
                "close": round(float(live_q["price"]), 2),
                "volume": int(live_q.get("volume") or 0),
                "amount": round(float(raw_amt), 2) if (raw_amt and float(raw_amt) > 0) else None,
                "amount_estimated": not (raw_amt and float(raw_amt) > 0),
                "turnover": round(float(live_turn), 2) if live_turn else None,
            }
            if bars[-1]["date"] == q_date:
                bars = [*bars[:-1], live_bar]
            elif q_date > bars[-1]["date"] and live_bar["volume"] > 0:
                bars = [*bars, live_bar][-160:]

    if p_mode == "day":
        daily_bars = bars
    else:
        daily_bars, _ = load_stock_bars(c, limit=120)

    meta = u_map.get(c, {"code": c, "name": (live_q.get("name") if live_q.get("is_live") else None) or c, "sector": "沪深主板"})
    fund = f_map.get(
        c,
        {"ocf": None, "deduct_yoy": None, "deduct_verified": False, "roe": None, "report_date": "", "sector": meta.get("sector", "沪深主板")},
    )
    ind = compute_indicators(daily_bars, float_shares=fs, live_turnover=live_turn, live_v_ratio=live_vr)
    market = get_market_thermometer()
    acct = get_settings()["account"]

    # Default fixed-percentage plan (NEVER silently inflate target using resistance*0.99 vs fixed_pct max!)
    buy_p = ind["close"]
    soft_s = round(buy_p * (1 - acct["soft_stop_pct"] / 100.0), 2)
    hard_s = round(buy_p * (1 - acct["hard_stop_pct"] / 100.0), 2)
    target_p = round(buy_p * (1 + acct["target_pct"] / 100.0), 2)

    used_mv, same_mv = get_real_portfolio_exposure(code_for_same=c)
    plan = calculate_position_plan(
        buy_p,
        soft_s,
        hard_s,
        target_p,
        acct,
        used_mv=used_mv,
        same_code_mv=same_mv,
        market=market,
        is_demo_data=is_demo,
    )
    plan["default_target_source"] = "fixed_pct"

    ann = fetch_recent_announcements(c, days=30) if with_announcements else None
    lights = build_health_lights(c, ind, fund, plan, market, ann)

    # Precompute MA, VOL MA5/10, and MACD (12, 26, 9) series for current period bars
    closes = [b["close"] for b in bars]
    vols = [b["volume"] for b in bars]
    ma_series = {"ma5": [], "ma10": [], "ma20": [], "ma30": [], "ma60": [], "vma5": [], "vma10": []}
    for i in range(len(bars)):
        for p, key in ((5, "ma5"), (10, "ma10"), (20, "ma20"), (30, "ma30"), (60, "ma60")):
            ma_series[key].append(round(sum(closes[i + 1 - p : i + 1]) / p, 2) if i + 1 >= p else None)
        ma_series["vma5"].append(int(sum(vols[i + 1 - 5 : i + 1]) / 5) if i + 1 >= 5 else None)
        ma_series["vma10"].append(int(sum(vols[i + 1 - 10 : i + 1]) / 10) if i + 1 >= 10 else None)

    macd_dif, macd_dea, macd_hist = [], [], []
    ema12 = closes[0] if closes else 0.0
    ema26 = closes[0] if closes else 0.0
    dea = 0.0
    for i, cl in enumerate(closes):
        if i == 0:
            ema12 = cl
            ema26 = cl
            dif = 0.0
            dea = 0.0
        else:
            ema12 = ema12 * (11.0 / 13.0) + cl * (2.0 / 13.0)
            ema26 = ema26 * (25.0 / 27.0) + cl * (2.0 / 27.0)
            dif = ema12 - ema26
            dea = dea * (8.0 / 10.0) + dif * (2.0 / 10.0)
        hist = (dif - dea) * 2.0
        macd_dif.append(round(dif, 3))
        macd_dea.append(round(dea, 3))
        macd_hist.append(round(hist, 3))

    return {
        "code": c,
        "name": meta.get("name", c),
        "sector": fund.get("sector") or meta.get("sector", "沪深主板"),
        "period": p_mode,
        "is_demo": is_demo,
        "quote_fresh": q_fresh,
        "quote_time": live_q.get("time") if q_fresh else None,
        "confirmed_close_date": (get_meta("kline_finalized_dates",{}) or {}).get(c) if not is_demo else None,
        "holdings": [t for t in list_trades("open","real") if t["code"] == c],
        "indicators": ind,
        "fundamentals": fund,
        "plan": plan,
        "lights": lights,
        "announcements": ann,
        "bars": bars,
        "ma": ma_series,
        "macd": {"dif": macd_dif, "dea": macd_dea, "hist": macd_hist},
    }


def _run_v1_5d_research_scan(st: dict, params: dict) -> dict:
    """P0-B: 4-layer transparent research scan for V1 5-day-low pullback variant."""
    from . import v1_research_chain as v1r

    market = get_market_thermometer()
    acct = get_settings()["account"]
    u_map = load_universe_map()
    f_map = load_fundamentals_map()
    data_dir, has_real = resolve_data_dir()
    demo_flag = is_demo_mode()
    raw_codes = sorted(
        os.path.splitext(os.path.basename(p))[0]
        for p in glob.glob(os.path.join(data_dir, "*.csv"))
    ) if has_real else sorted(u_map.keys())
    raw_codes = [c for c in raw_codes if c.isdigit() and len(c) == 6]

    used_mv, _ = get_real_portfolio_exposure()
    open_real = list_trades("open", account_type="real")
    scan_cash = real_cash_limit(acct)
    finalized = get_meta("kline_finalized_dates", {}) or {}
    same_mv_by_code: dict[str, float] = {}
    for t in open_real:
        same_mv_by_code[t["code"]] = same_mv_by_code.get(t["code"], 0.0) + round(float(t["buy_price"]) * int(t["shares"]), 2)

    hard_reasons: dict[str, int] = {}
    filter_reasons: dict[str, int] = {}
    rejects: list[dict] = []
    missing_data_count = 0
    after_hard = 0
    after_filter = 0
    formal_ready = 0
    candidates: list[dict] = []

    pre_cands: list[tuple] = []
    for c in raw_codes:
        meta = u_map.get(c, {"code": c, "name": c, "sector": "沪深主板"})
        fund = f_map.get(c, {})
        from . import market_data as _md_ab
        ab_raw = _md_ab.load_stock_bars_for_ab_research(
            c, limit=160, allow_remote_refresh=False, enqueue_async_backfill=True
        )
        bars_demo = bool(ab_raw.get("is_demo"))
        bars = ab_raw.get("bars") if ab_raw.get("basis_provenance_verified") else ab_raw.get("trend_bars")
        if not bars or len(bars) < 23 or bars_demo:
            missing_data_count += 1
            hard_reasons["历史日线不足或演示数据"] = hard_reasons.get("历史日线不足或演示数据", 0) + 1
            continue
        amt20_vals = [float(b.get("amount") or 0.0) for b in bars[-20:]]
        amt20_yi = round((sum(amt20_vals) / len(amt20_vals)) / 1e8, 3) if amt20_vals and sum(amt20_vals) > 0 else None
        feat = v1r.compute_v1_5d_low_features(bars, is_demo_daily=bars_demo, trend_bars=ab_raw.get("trend_bars") or None)
        if not feat.get("ok"):
            missing_data_count += 1
        close = feat.get("ref_price") or float(bars[-1]["close"])
        soft_s = round(close * (1 - acct["soft_stop_pct"] / 100.0), 2)
        hard_s = round(close * (1 - acct["hard_stop_pct"] / 100.0), 2)
        target_p = round(close * (1 + acct["target_pct"] / 100.0), 2)
        plan = calculate_position_plan(
            close, soft_s, hard_s, target_p, acct,
            used_mv=used_mv, same_code_mv=same_mv_by_code.get(c, 0.0),
            available_cash=scan_cash, market=market, is_demo_data=demo_flag,
        )
        # Stage 1-3: hard exclusion & configurable filters BEFORE announcement fetch
        pre_funnel = v1r.evaluate_v1_5d_low_funnel(
            c, meta.get("name", c), feat,
            params=params, plan=plan, ann_clean=None, fundamentals=fund,
            market_level=market.get("level", "unknown"),
            is_st=("ST" in str(meta.get("name", "")).upper()),
            amt20_yi=amt20_yi,
        )
        if pre_funnel["stage_passed"] == "excluded_hard":
            for ex in pre_funnel["hard_exclusions"]:
                hard_reasons[ex["label"]] = hard_reasons.get(ex["label"], 0) + 1
            if len(rejects) < 60:
                rejects.append({"code": c, "name": meta.get("name", c), "reason": pre_funnel["hard_exclusions"][0]["reason"]})
            continue
        after_hard += 1
        if pre_funnel["stage_passed"] == "filtered_out":
            for flt in pre_funnel["configurable_filters"]:
                if flt["enabled"] and not flt["passed"]:
                    filter_reasons[flt["label"]] = filter_reasons.get(flt["label"], 0) + 1
            if len(rejects) < 60:
                first_fail = next((f["reason"] for f in pre_funnel["configurable_filters"] if f["enabled"] and not f["passed"]), "条件未满足")
                rejects.append({"code": c, "name": meta.get("name", c), "reason": first_fail})
            continue
        after_filter += 1
        pre_cands.append((c, meta, fund, bars, amt20_yi, feat, close, soft_s, hard_s, target_p, plan, pre_funnel["research_score"]))

    pre_cands.sort(key=lambda x: x[11], reverse=True)
    top_slice = pre_cands[:30]
    ann_map = batch_fetch_announcements([x[0] for x in top_slice], days=30) if top_slice else {}

    # Stage 4 (P0-3): Independent final audit AFTER real 30-day announcements are fetched!
    for c, meta, fund, bars, amt20_yi, feat, close, soft_s, hard_s, target_p, plan, _ in top_slice:
        risk_info = ann_map.get(c)
        ann_clean: bool | None = None
        if isinstance(risk_info, dict):
            if risk_info.get("fetch_ok") is False or risk_info.get("status") in ("error", "unverified", "failed"):
                ann_clean = False
            elif risk_info.get("has_high_risk") or risk_info.get("high_risk"):
                ann_clean = False
            elif risk_info.get("fetch_ok") is True or risk_info.get("status") == "clean":
                ann_clean = True
        funnel = v1r.evaluate_v1_5d_low_funnel(
            c, meta.get("name", c), feat,
            params=params, plan=plan, ann_clean=ann_clean, fundamentals=fund,
            market_level=market.get("level", "unknown"),
            is_st=("ST" in str(meta.get("name", "")).upper()),
            amt20_yi=amt20_yi,
        )
        formal_ok = bool(funnel["risk_final_audit"]["formal_allowed"])
        if formal_ok:
            formal_ready += 1
        bar_date = feat["completed_last_date"]
        conf = confirmed_bar(bar_date, market, finalized.get(c), demo_flag)
        candidates.append({
            "schema_version": CURRENT_PLAN_SCHEMA_VERSION,
            "code": c,
            "name": meta.get("name", c),
            "sector": fund.get("sector") or meta.get("sector", "沪深主板"),
            "close": close,
            "bar_date": bar_date,
            "confirmed_close": conf,
            "chg_pct": round((float(bars[-1]["close"]) / float(bars[-2]["close"]) - 1.0) * 100.0, 2) if len(bars) >= 2 and float(bars[-2]["close"]) > 0 else 0.0,
            "turnover": None,
            "amt20_yi": amt20_yi,
            "v_ratio": feat.get("daily_vol_ratio"),
            "rps": None,
            "support": feat["prior_l5"],
            "resistance": feat["high60"] or round(close * 1.1, 2),
            "dist_to_high_pct": feat["space_to_high60_pct"],
            "soft_stop": soft_s,
            "hard_stop": hard_s,
            "target_price": target_p,
            "net_rr": plan["net_rr"],
            "exact_rr": plan["exact_rr"],
            "rr_ok": plan["rr_ok"],
            "risk_ok": plan["risk_ok"],
            "pos_ok": plan["pos_ok"],
            "formal_allowed": formal_ok,
            "executable": formal_ok,
            "rec_shares": plan["rec_shares"] if formal_ok else 0,
            "trial_shares": plan["rec_shares"],
            "soft_net_loss": plan["soft_net_loss"],
            "hard_net_loss": plan["hard_net_loss"],
            "pattern_tag": f"距L5 +{feat['d5_pct']:.2f}% · 研分{funnel['research_score']:.0f}",
            "score": funnel["research_score"],
            "risk": risk_info,
            "pullback_research": {
                "date": bar_date,
                "prior_low5": feat["prior_l5"],
                "distance_pct": feat["d5_pct"],
                "ma_slope_3d_pct": feat["ma_slope_3d_pct"],
                "close_below_prior_low": feat["broken_l5"],
            } if conf else None,
            "v1_research_features": feat,
            "v1_research_funnel": funnel,
        })

    top_candidates = candidates
    stamp = now_beijing()
    return {
        "schema_version": CURRENT_PLAN_SCHEMA_VERSION,
        "strategy_id": st["id"],
        "engine_type": "v1_5d_low_research",
        "strategy_name": st["name"],
        "research_only": True,
        "scan_date": stamp.date().isoformat(),
        "index_date": market["date"],
        "market_light": market["light"],
        "market_level": market["level"],
        "market_freshness": market.get("freshness", ""),
        "is_demo": demo_flag,
        "scanned_count": len(raw_codes),
        "matched_count": len(candidates),
        "results": top_candidates,
        "rejects": rejects,
        "reject_counts": {**hard_reasons, **filter_reasons},
        "funnel_stages": {
            "total_universe": len(raw_codes),
            "missing_data_count": missing_data_count,
            "after_hard_exclusions": after_hard,
            "after_configurable_filters": after_filter,
            "formal_ready_count": formal_ready,
            "hard_exclusion_reasons": hard_reasons,
            "filter_drop_reasons": filter_reasons,
            "note": "研究对照漏斗：硬排除 / 可配筛选 / 研究排序分 / 独立风控终审分离；研究分不代表胜率或正式放行。",
        },
        "market_evidence": dict(
            light=market.get("light"), level=market.get("level"),
            date=market.get("date"), freshness=market.get("freshness"),
            as_of=stamp.isoformat(timespec="seconds"),
        ),
    }


def run_strategy_scan(strategy_id: str, override_params: dict | None = None) -> dict:
    st = get_strategy(strategy_id)
    if not st:
        raise ValueError(f"未找到策略模板: {strategy_id}")
    params = {**st["params"], **(override_params or {})}
    engine_type = st.get("engine_type") or (strategy_id if strategy_id in BUILTIN_STRATEGY_IDS else "generic")
    if engine_type == "v1_5d_low_research":
        return _run_v1_5d_research_scan(st, params)
    market = get_market_thermometer()
    acct = get_settings()["account"]
    u_map = load_universe_map()
    f_map = load_fundamentals_map()
    float_map = load_float_shares_map()

    inc_sectors = [s.strip() for s in (params.get("include_sectors") or []) if s and s.strip()]
    exc_sectors = [s.strip() for s in (params.get("exclude_sectors") or []) if s and s.strip()]

    data_dir, has_real = resolve_data_dir()
    from backend.market_data import UNIVERSE_CSV
    has_real_universe = os.path.exists(UNIVERSE_CSV) and len(u_map) > 0
    if has_real:
        csv_files = sorted(glob.glob(os.path.join(data_dir, "*.csv")))
        raw_codes = []
        for f in csv_files:
            stem = os.path.splitext(os.path.basename(f))[0]
            if stem.isdigit() and len(stem) == 6:
                raw_codes.append(stem)
        # Strictly restrict scan to current valid universe when universe.csv is present (exclude residual ST/delisted CSVs)
        codes = [c for c in raw_codes if (not has_real_universe or c in u_map)]
    else:
        codes = [s["code"] for s in DEMO_STOCKS]

    # Step 1: Load & compute real indicators for all candidates
    analyzed = []
    rejects = []
    reject_counts = {}

    def drop(code, reason, name="", sector=""):
        reject_counts[reason] = reject_counts.get(reason, 0) + 1
        if len(rejects) < 400:
            rejects.append(
                dict(code=code, name=name or code, sector=sector, reason=reason, first_block=reason)
            )

    for c in codes:
        bars, is_demo_bar = load_stock_bars(c, limit=120)
        meta = u_map.get(c, {"code": c, "name": c, "sector": "沪深主板"})
        if has_real and is_demo_bar:
            drop(c, "演示或缺失日线", meta.get("name"), meta.get("sector"))
            continue
        if len(bars) < 60:
            drop(c, "历史日线不足60根", meta.get("name"), meta.get("sector"))
            continue
        ind = compute_indicators(bars, float_shares=float_map.get(c))
        fund = f_map.get(c, {})
        analyzed.append((c, meta, fund, ind))

    # Step 2: Compute real RPS percentile (0~100) based on 60-day return across all loaded stocks
    rets_sorted = sorted(x[3]["ret60"] for x in analyzed)
    total_n = max(len(rets_sorted), 1)
    rps_lookup = {}
    for c, _, _, ind in analyzed:
        rank = bisect.bisect_right(rets_sorted, ind["ret60"])
        rps_lookup[c] = round((rank / total_n) * 100.0, 1)

    need_ocf = bool(params.get("require_ocf_pos", False))
    min_yoy = float(params.get("min_deduct_profit_yoy", -999))
    need_deduct_yoy = min_yoy > -900

    # Check whether enabled fundamental gates lack verified data (NEVER bypass!)
    has_any_ocf = any(v.get("ocf") is not None for v in f_map.values())
    has_any_verified_deduct = any(v.get("deduct_verified") and v.get("deduct_yoy") is not None for v in f_map.values())
    missing_fundamentals = False
    data_warning = ""
    if need_deduct_yoy and not has_any_verified_deduct:
        missing_fundamentals = True
        data_warning = "当前策略启用了「扣非归母净利同比」门槛，但本地缺少已核验的扣非季报缓存（旧缓存不可沿用），请先点「更新财务」；本次未放行缺失数据。"
    elif need_ocf and not has_any_ocf:
        missing_fundamentals = True
        data_warning = "当前策略启用了「经营现金流为正」门槛，但本地财务缓存为空，请先点「更新财务」；本次未放行缺失数据。"

    min_turn = float(params.get("min_turnover", 0) or 0)
    max_turn = float(params.get("max_turnover", 100) or 100)
    need_turnover_gate = (min_turn > 0) or (max_turn < 100)
    min_amt = float(params.get("min_amt20_yi", 0) or 0)
    min_dist = float(params.get("min_dist_to_high_pct", 0) or 0)
    max_vr = float(params.get("max_vol_ratio", 100) or 100)

    # Step 3: Filter non-turnover gates & strategy patterns
    pre_candidates = []
    if missing_fundamentals:
        for c, meta, fund, ind in analyzed:
            drop(c, "财务门槛已启用但本地资料未核验", meta.get("name"), fund.get("sector") or meta.get("sector"))
    if not missing_fundamentals:
        for c, meta, fund, ind in analyzed:
            sector_name = fund.get("sector") or meta.get("sector", "沪深主板")
            if inc_sectors and sector_name not in inc_sectors:
                drop(c, "不在纳入行业", meta.get("name"), sector_name)
                continue
            if exc_sectors and any(ex in sector_name for ex in exc_sectors):
                drop(c, "行业被排除", meta.get("name"), sector_name)
                continue

            close = ind["close"]
            if not (params.get("min_price", 0) <= close <= params.get("max_price", 9999)):
                drop(c, "价格不在策略区间", meta.get("name"), sector_name)
                continue
            if min_amt > 0:
                if ind["amt20_yi"] is None or ind["amt20_yi"] < min_amt:
                    drop(c, "成交额不足或未知", meta.get("name"), sector_name)
                    continue
            if not (params.get("min_day_chg", -20) <= ind["chg_pct"] <= params.get("max_day_chg", 20)):
                drop(c, "当日涨跌幅超出范围", meta.get("name"), sector_name)
                continue
            if params.get("require_above_ma60", True) and close < ind["ma60"]:
                drop(c, "收盘低于MA60", meta.get("name"), sector_name)
                continue
            if ind["vol20_pct"] > params.get("max_vol20_pct", 100):
                drop(c, "波动超出上限", meta.get("name"), sector_name)
                continue

            vr = ind["v_ratio"]
            if max_vr < 99.0:
                if vr is None or vr > max_vr:
                    drop(c, "量比超限或未知", meta.get("name"), sector_name)
                    continue

            dist_h = ind["dist_to_high_pct"]
            if min_dist > 0:
                if dist_h is None or dist_h < min_dist:
                    drop(c, "距前高空间不足或未知", meta.get("name"), sector_name)
                    continue

            rps = rps_lookup.get(c, 50.0)
            if rps < params.get("min_rps", 0):
                drop(c, "RPS低于门槛", meta.get("name"), sector_name)
                continue

            # Strict fundamental gates: NEVER bypass when cache empty or unverified
            if need_ocf:
                ocf_v = fund.get("ocf")
                if ocf_v is None or ocf_v <= 0:
                    drop(c, "经营现金流未核验或不为正", meta.get("name"), sector_name)
                    continue
            if need_deduct_yoy:
                yoy_v = fund.get("deduct_yoy")
                if (not fund.get("deduct_verified")) or yoy_v is None or yoy_v < min_yoy:
                    drop(c, "扣非同比未核验或低于门槛", meta.get("name"), sector_name)
                    continue

            # Exact MA mapping (07): 5 -> ma5, 10 -> ma10, 20 -> ma20
            pb_ma = int(params.get("pullback_ma", 10))
            ma_ref = {5: ind["ma5"], 10: ind["ma10"], 20: ind["ma20"]}.get(pb_ma, ind["ma10"])
            band = float(params.get("pullback_band_pct", 3.0)) / 100.0
            near_ma = ma_ref > 0 and (ma_ref * (1 - band * 0.6)) <= close <= (ma_ref * (1 + band))

            vr_num = vr if vr is not None else 999.0
            dist_score = min(15.0, dist_h) if dist_h is not None else 0.0

            pattern_tag = "上升回踩"
            score = 60.0
            if engine_type == "v1_ultrashort":
                if vr is None:
                    drop(c, "V1量比未知", meta.get("name"), sector_name)
                    continue
                if not (ind["ma20"] >= ind["ma60"] * 0.98 and (near_ma or vr <= 1.05)):
                    drop(c, "V1回踩形态不匹配", meta.get("name"), sector_name)
                    continue
                pattern_tag = "突破后缩量回踩" if vr < 0.9 else "上升趋势回踩企稳"
                score = 70 + max(0.0, 1.2 - vr) * 20 + dist_score
            elif engine_type == "v2_slowbull":
                is_mode_a = ind["ma20"] > ind["ma60"] and near_ma and close >= ind["open"]
                hi20_p = ind.get("hi20_prev")
                is_mode_b = (hi20_p is not None) and (close > hi20_p) and (vr is not None) and (1.2 <= vr <= 2.5)
                if not (is_mode_a or is_mode_b):
                    drop(c, "V2.1形态不匹配", meta.get("name"), sector_name)
                    continue
                pattern_tag = "模式A·低波回踩(主力)" if is_mode_a else "模式B·温和突破(辅)"
                score = (88 if is_mode_a else 78) - ind["vol20_pct"] * 5
            elif engine_type == "minervini_vcp":
                if ind["vcp_ratio"] > 0.85 or ind["ma20"] < ind["ma60"]:
                    drop(c, "VCP收缩或均线不匹配", meta.get("name"), sector_name)
                    continue
                pattern_tag = f"VCP 收缩比 {ind['vcp_ratio']}"
                vr_bonus = (1.0 - min(vr, 1.0)) * 20 if vr is not None else 0.0
                score = 85 + (1.0 - ind["vcp_ratio"]) * 30 + vr_bonus
            elif engine_type == "rps_leader_dip":
                # Keep RPS original rule: MA10 >= MA20 * 0.98 (do NOT alter RPS design)
                if ind["ma10"] < ind["ma20"] * 0.98:
                    drop(c, "RPS均线结构不匹配", meta.get("name"), sector_name)
                    continue
                pattern_tag = f"RPS {rps:.0f} 强势低吸"
                vr_bonus = max(0.0, 1.1 - vr) * 20 if vr is not None else 0.0
                score = rps * 0.8 + vr_bonus
            else:
                if not near_ma and vr_num > 1.2:
                    drop(c, "自定义条件不匹配", meta.get("name"), sector_name)
                    continue
                pattern_tag = "自定义条件命中"
                score = 70 + rps * 0.2

            pre_candidates.append((c, meta, fund, ind, rps, pattern_tag, score))

    # Step 4: Batch fetch real live turnover & float_shares for pre-candidates (never estimate!)
    live_turn_map = fetch_batch_real_turnovers([x[0] for x in pre_candidates]) if pre_candidates else {}

    # Compute current real portfolio MV once for accurate candidate risk-plan evaluation
    used_mv, _ = get_real_portfolio_exposure()
    open_real = list_trades("open", account_type="real")
    finalized = get_meta("kline_finalized_dates", {}) or {}
    scan_cash = real_cash_limit(acct)
    same_mv_by_code: dict[str, float] = {}
    for t in open_real:
        same_mv_by_code[t["code"]] = same_mv_by_code.get(t["code"], 0.0) + round(float(t["buy_price"]) * int(t["shares"]), 2)

    candidates = []
    demo_flag = is_demo_mode()
    for c, meta, fund, ind, rps, pattern_tag, score in pre_candidates:
        lt_info = live_turn_map.get(c, {})
        real_turnover = lt_info.get("turnover")
        if real_turnover is None:
            real_turnover = ind["turnover"]
        if need_turnover_gate:
            if real_turnover is None:
                drop(c, "换手率未知", meta.get("name"))
                continue
            if not (min_turn <= real_turnover <= max_turn):
                drop(c, "换手率超出范围", meta.get("name"))
                continue

        close = ind["close"]
        # Pure fixed-percentage plan (NEVER inflate target using resistance*0.99 vs fixed_pct max!)
        soft_s = round(close * (1 - acct["soft_stop_pct"] / 100.0), 2)
        hard_s = round(close * (1 - acct["hard_stop_pct"] / 100.0), 2)
        target_p = round(close * (1 + acct["target_pct"] / 100.0), 2)
        plan = calculate_position_plan(
            close,
            soft_s,
            hard_s,
            target_p,
            acct,
            used_mv=used_mv,
            same_code_mv=same_mv_by_code.get(c, 0.0),
            available_cash=scan_cash,
            market=market,
            is_demo_data=demo_flag,
        )

        candidates.append(
            {
                "schema_version": CURRENT_PLAN_SCHEMA_VERSION,
                "code": c,
                "name": meta.get("name", c),
                "sector": fund.get("sector") or meta.get("sector", "沪深主板"),
                "close": close,
                "bar_date": ind["date"],
                "confirmed_close": confirmed_bar(ind["date"],market,finalized.get(c),demo_flag),
                # Research overlay is usable only on a verified close, never for formal entry.
                "pullback_research": ind.get("pullback_research") if confirmed_bar(ind["date"],market,finalized.get(c),demo_flag) else None,
                "chg_pct": ind["chg_pct"],
                "turnover": real_turnover,
                "amt20_yi": ind["amt20_yi"],
                "v_ratio": ind["v_ratio"],
                "vol20_pct": ind["vol20_pct"],
                "rps": rps,
                "vcp_ratio": ind["vcp_ratio"],
                "support": ind["support"],
                "resistance": ind["resistance"],
                "has_overhead_resistance": ind["has_overhead_resistance"],
                "is_breakout_close": ind["is_breakout_close"],
                "dist_to_high_pct": ind["dist_to_high_pct"],
                "soft_stop": soft_s,
                "hard_stop": hard_s,
                "target_price": target_p,
                "default_target_source": "fixed_pct",
                "net_rr": plan["net_rr"],
                "exact_rr": plan["exact_rr"],
                "soft_net_rr": plan["soft_net_rr"],
                "rr_ok": plan["rr_ok"],
                "risk_ok": plan["risk_ok"],
                "pos_ok": plan["pos_ok"],
                "executable": plan["executable"],
                "rec_shares": plan["rec_shares"],
                "soft_net_loss": plan["soft_net_loss"],
                "hard_net_loss": plan["hard_net_loss"],
                "pattern_tag": pattern_tag,
                "score": round(score, 1),
                "ocf": fund.get("ocf"),
                "deduct_yoy": fund.get("deduct_yoy"),
                "deduct_verified": bool(fund.get("deduct_verified")),
                "report_date": fund.get("report_date", ""),
            }
        )

    candidates.sort(key=lambda x: x["score"], reverse=True)
    max_res = int(params.get("max_results", 25))
    top_candidates = candidates[:max_res]

    # Step 5: Automatically scan 30-day complete announcements for final candidates
    if top_candidates:
        ann_map = batch_fetch_announcements([x["code"] for x in top_candidates], days=30)
        for item in top_candidates:
            item["risk"] = ann_map.get(item["code"])

    stamp = now_beijing()
    for item in top_candidates:
        item["saved_at"] = stamp.strftime("%Y-%m-%d %H:%M:%S")
    save_scan_history(strategy_id, st["name"], stamp.date().isoformat(), market["light"], top_candidates)
    return {
        "schema_version": CURRENT_PLAN_SCHEMA_VERSION,
        "strategy_id": strategy_id,
        "engine_type": engine_type,
        "strategy_name": st["name"],
        "scan_date": stamp.date().isoformat(),
        "index_date": market["date"],
        "market_light": market["light"],
        "market_level": market["level"],
        "market_freshness": market.get("freshness", ""),
        "is_demo": demo_flag,
        "missing_fundamentals": missing_fundamentals,
        "data_warning": data_warning,
        "scanned_count": len(analyzed),
        "matched_count": len(candidates),
        "results": top_candidates,
        "rejects": rejects,
        "reject_counts": reject_counts,
        "market_evidence": dict(
            light=market.get("light"),
            level=market.get("level"),
            date=market.get("date"),
            freshness=market.get("freshness"),
            as_of=stamp.isoformat(timespec="seconds"),
        ),
        "industry_evidence": "点时行业取本地财务/名单缓存，缺失标未知，不回填未来分类",
    }


# ---------------- v1.7 盘中实盘候选：反推最高买价上限、结构化计划与无损预筛 ----------------
def compute_max_buy_price_ceiling(
    hard_stop: float,
    target_price: float,
    shares: int,
    acct_cfg: dict,
    *,
    used_mv: float = 0.0,
    same_code_mv: float = 0.0,
    available_cash: float | None = None,
    pattern_upper_bound: float | None = None,
    soft_ratio: float = 0.6,
) -> dict:
    """固定股数、硬止损与目标价，逐分核验最高允许买价上限：
    - 仅按费用、硬止损预算（<= max_risk_yuan）、精确 Decimal 扣费净盈亏比（>= min_rr）、仓位上限与可用资金求得 rr_fee_max_buy；
    - 若外部给出形态上限 pattern_upper_bound（如均线回踩上沿），最终 max_buy_price = min(rr_fee_max_buy, floor_cent(pattern_upper_bound))；
    - 绝不通过下移硬止损或扩大股数凑出更高上限。
    """
    if shares <= 0 or shares % 100 != 0 or hard_stop <= 0 or target_price <= hard_stop + 0.02:
        return {
            "rr_fee_max_buy": None,
            "pattern_upper_bound": pattern_upper_bound,
            "max_buy_price": None,
            "ceiling_metrics": None,
        }

    total_asset = float(acct_cfg.get("total_asset", 7700))
    max_risk = float(acct_cfg.get("max_risk_yuan", 80))
    min_rr = float(acct_cfg.get("min_rr", 1.5))
    comm_wan = float(acct_cfg.get("commission_wan", 2.5))
    min5 = bool(acct_cfg.get("min_commission_5", True))
    max_single_pct = float(acct_cfg.get("max_single_pos_pct", 40.0)) / 100.0
    max_total_pct = float(acct_cfg.get("max_total_pos_pct", 80.0)) / 100.0

    eff_cash = real_cash_limit(acct_cfg) if available_cash is None else max(0.0, float(available_cash))
    single_mv_cap = max(0.0, round(total_asset * max_single_pct - same_code_mv, 2))
    total_mv_cap = max(0.0, round(total_asset * max_total_pct - used_mv, 2))
    mv_cap = min(single_mv_cap, total_mv_cap)

    lo_c = int(round(hard_stop * 100)) + 2
    hi_c = int(round(target_price * 100)) - 1
    if hi_c < lo_c:
        return {
            "rr_fee_max_buy": None,
            "pattern_upper_bound": pattern_upper_bound,
            "max_buy_price": None,
            "ceiling_metrics": None,
        }

    # Exact cent-by-cent binary search (risk & RR & cost are strictly monotonic in buy_price for fixed hard_stop & target)
    def _ok_at_cents(c_val: int) -> tuple[bool, dict]:
        p = c_val / 100.0
        soft_p = round(p - (p - hard_stop) * soft_ratio, 2)
        if not (hard_stop < soft_p < p < target_price):
            soft_p = round((hard_stop + p) / 2.0, 2)
        if not (hard_stop < soft_p < p < target_price):
            return False, {}
        amt = round(p * shares, 2)
        fee_b = calc_a_share_fee(amt, False, comm_wan, min5)
        if amt > mv_cap + 0.005 or (amt + fee_b) > eff_cash + 0.005:
            return False, {}
        m = _eval_lot_metrics(p, soft_p, hard_stop, target_price, shares, comm_wan, min5, min_rr, max_risk)
        return bool(m["risk_ok"] and m["rr_ok"]), m

    best_c = None
    best_m = None
    left, right = lo_c, hi_c
    while left <= right:
        mid = (left + right) // 2
        ok, m = _ok_at_cents(mid)
        if ok:
            best_c = mid
            best_m = m
            left = mid + 1
        else:
            right = mid - 1

    rr_fee_max = round(best_c / 100.0, 2) if best_c is not None else None
    pat_floor = (
        math.floor(float(pattern_upper_bound) * 100.0 + 1e-9) / 100.0
        if (pattern_upper_bound is not None and float(pattern_upper_bound) > 0)
        else None
    )
    if rr_fee_max is None:
        final_max = None
    elif pat_floor is not None:
        final_max = min(rr_fee_max, pat_floor)
        if final_max <= hard_stop:
            final_max = None
    else:
        final_max = rr_fee_max

    final_metrics = best_m
    if final_max is not None and final_max != rr_fee_max:
        ok_f, m_f = _ok_at_cents(int(round(final_max * 100)))
        final_metrics = m_f if ok_f else None
        if not ok_f:
            final_max = None

    return {
        "rr_fee_max_buy": rr_fee_max,
        "pattern_upper_bound": pat_floor,
        "max_buy_price": final_max,
        "ceiling_metrics": final_metrics,
    }


def build_structural_opportunity_plan(
    buy_price: float,
    pullback_low: float,
    prev_5d_low: float,
    prior_60d_high: float | None,
    insufficient_history_60: bool,
    acct_cfg: dict,
    *,
    used_mv: float = 0.0,
    same_code_mv: float = 0.0,
    available_cash: float | None = None,
    market: dict | None = None,
    pattern_upper_bound: float | None = None,
    pattern_lower_bound: float | None = None,
    stop_min_pct: float = 3.0,
    stop_max_pct: float = 7.5,
    soft_ratio: float = 0.6,
    is_demo_data: bool = False,
    allow_red_countertrend_alert: bool = False,
) -> dict:
    """方案 A（结构化硬止损 + 真实前 60 日高点目标，v1.9.3 两层解耦）：
    第一层（个股条件）：硬止损宽度 [3.0%, 7.5%]、真实前 60 日高点目标、严格 Decimal 硬止损预算与 1.5 净比、可用资金与仓位上限；
    第二层（大盘与正式策略准入）：保留红黄绿灯判定，红灯时 formal_allowed=False，但 allow_red_countertrend_alert=True 时允许正常推送逆势观察提醒并显式标注大盘红灯风险。
    """
    reasons: list[str] = []
    if buy_price is None or buy_price <= 0:
        reasons.append("试算买价无效")
    if pullback_low is None or pullback_low <= 0 or prev_5d_low is None or prev_5d_low <= 0:
        reasons.append("缺少有效回踩低点或前5日低点")
    if insufficient_history_60:
        reasons.append("前60日完整交易日历史不足，无法核实真实上方压力位（仅本地观察）")
    if prior_60d_high is None or prior_60d_high <= 0:
        reasons.append("缺少真实前60日历史高点（仅本地观察）")

    hard_stop = 0.0
    soft_stop = 0.0
    target_price = 0.0
    stop_width_pct = 0.0

    if buy_price and buy_price > 0 and pullback_low and pullback_low > 0 and prev_5d_low and prev_5d_low > 0:
        struct_low = min(float(pullback_low), float(prev_5d_low))
        hard_stop = math.floor(struct_low * 0.99 * 100.0 + 1e-9) / 100.0
        stop_width_pct = round((buy_price - hard_stop) / buy_price * 100.0, 2)
        if hard_stop <= 0 or hard_stop >= buy_price:
            reasons.append(f"结构硬止损({hard_stop:.2f})不低于买价({buy_price:.2f})")
        elif stop_width_pct < float(stop_min_pct):
            reasons.append(f"结构止损过窄({stop_width_pct:.2f}% < {stop_min_pct:.1f}%)，易被正常波动扫损，不强行拉宽，仅本地观察")
        elif stop_width_pct > float(stop_max_pct):
            reasons.append(f"结构止损过宽({stop_width_pct:.2f}% > {stop_max_pct:.1f}%)，超出纪律上限，仅本地观察")

        soft_stop = round(buy_price - (buy_price - hard_stop) * float(soft_ratio), 2)
        if hard_stop > 0 and not (hard_stop < soft_stop < buy_price):
            reasons.append(f"软硬止损价差过小（硬{hard_stop:.2f}/软{soft_stop:.2f}/买{buy_price:.2f}）")

    if (not insufficient_history_60) and prior_60d_high and prior_60d_high > 0:
        target_price = round(float(prior_60d_high) * 0.99, 2)
        if buy_price and target_price <= buy_price:
            reasons.append(f"真实前高×0.99({target_price:.2f})不高于买价({buy_price:.2f})，上方空间不足，仅本地观察")

    plan = None
    min_price = 0.0
    ceiling = {"rr_fee_max_buy": None, "pattern_upper_bound": pattern_upper_bound, "max_buy_price": None, "ceiling_metrics": None}
    red_countertrend = False
    formal_block_reason = ""
    stock_eligible = False
    formal_allowed = False

    if not reasons:
        plan = calculate_position_plan(
            buy_price,
            soft_stop,
            hard_stop,
            target_price,
            acct_cfg,
            used_mv=used_mv,
            same_code_mv=same_code_mv,
            available_cash=available_cash,
            market=market,
            is_demo_data=is_demo_data,
        )
        lot_for_ceil = plan["rec_shares"] if plan["rec_shares"] >= 100 else 100
        ceiling = compute_max_buy_price_ceiling(
            hard_stop,
            target_price,
            lot_for_ceil,
            acct_cfg,
            used_mv=used_mv,
            same_code_mv=same_code_mv,
            available_cash=available_cash,
            pattern_upper_bound=pattern_upper_bound,
            soft_ratio=soft_ratio,
        )
        min_price = math.ceil(hard_stop * 100 / (1 - stop_min_pct / 100) - 1e-8) / 100
        max_price = math.floor(hard_stop * 100 / (1 - stop_max_pct / 100) + 1e-8) / 100
        min_price = max(min_price, math.ceil((pattern_lower_bound or 0) * 100 - 1e-8) / 100)
        if ceiling["max_buy_price"] and ceiling["max_buy_price"] > max_price:
            clipped = compute_max_buy_price_ceiling(
                hard_stop, target_price, lot_for_ceil, acct_cfg,
                used_mv=used_mv, same_code_mv=same_code_mv, available_cash=available_cash,
                pattern_upper_bound=max_price, soft_ratio=soft_ratio,
            )
            ceiling.update(max_buy_price=clipped["max_buy_price"], ceiling_metrics=clipped["ceiling_metrics"])
        if buy_price < min_price or buy_price > max_price or abs(buy_price * 100 - round(buy_price * 100)) > 1e-6:
            reasons.append("卖一不在有效形态、止损宽度与价格档交集")

        # Layer 1 (Stock-level checks independent of market red light)
        stock_ok_core = (
            (not is_demo_data)
            and bool(plan["risk_ok"])
            and bool(plan["rr_ok"])
            and bool(plan["pos_ok"])
            and int(plan["rec_shares"] or 0) >= 100
        )
        is_red_only = bool(plan.get("market_blocked")) and (plan.get("market_level") == "red")
        if ceiling["max_buy_price"] is None or buy_price > ceiling["max_buy_price"] + 1e-6:
            reasons.append(f"当前试算价({buy_price:.2f})高于最高允许买价({ceiling['max_buy_price'] or '--'})")
        elif not stock_ok_core:
            reasons.append(plan["verdict"])
        elif plan["market_blocked"]:
            if is_red_only and allow_red_countertrend_alert:
                red_countertrend = True
                formal_block_reason = "大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行。"
            else:
                reasons.append(plan["verdict"])
                formal_block_reason = plan["verdict"]

        stock_eligible = (len(reasons) == 0) and stock_ok_core
        formal_allowed = stock_eligible and bool(plan["executable"])

    eligible = (len(reasons) == 0) and (plan is not None) and (bool(plan["executable"]) or (red_countertrend and stock_eligible))
    return {
        "eligible": eligible,
        "stock_eligible": stock_eligible,
        "formal_allowed": formal_allowed,
        "red_countertrend": red_countertrend,
        "formal_block_reason": formal_block_reason,
        "observe_only": not formal_allowed,
        "reject_reason": "；".join(reasons),
        "buy_price": round(float(buy_price or 0), 2),
        "pullback_low": round(float(pullback_low or 0), 2),
        "prev_5d_low": round(float(prev_5d_low or 0), 2),
        "prior_60d_high": round(float(prior_60d_high), 2) if prior_60d_high is not None else None,
        "hard_stop": hard_stop,
        "soft_stop": soft_stop,
        "soft_stop_ratio": float(soft_ratio),
        "target_price": target_price,
        "stop_width_pct": stop_width_pct,
        "min_buy_price": min_price if plan and ceiling["max_buy_price"] and min_price <= ceiling["max_buy_price"] else None,
        "ceiling_metrics": ceiling["ceiling_metrics"],
        "rr_fee_max_buy": ceiling["rr_fee_max_buy"],
        "pattern_upper_bound": ceiling["pattern_upper_bound"],
        "max_buy_price": ceiling["max_buy_price"],
        "plan": plan,
    }


def _min_vol20_pct_lower_bound(prev19_rets: list[float]) -> float:
    """给定前 19 个日收益率，求任意第 20 个收益率下 20 日样本标准差（百分比）的严格数学下界。
    数学证明：sum_{i=1..20}(r_i - mu)^2 在 r_20 = mean(r_1..r_19) 时达到全局最小值 sum_{i=1..19}(r_i - m_19)^2，
    因此 min_stdev = sqrt(S_19 / 19) * 100。
    调用方须与 compute_indicators 一致使用 round(lb, 2) > max_vol20_pct 比较，绝不因未舍入精度误删边界票。
    """
    if len(prev19_rets) < 19:
        return 0.0
    sub = prev19_rets[-19:]
    m19 = sum(sub) / 19.0
    s19 = sum((r - m19) ** 2 for r in sub)
    return math.sqrt(s19 / 19.0) * 100.0


def build_daily_reachable_universe(
    strategy_ids: list[str] | None = None,
    trade_date: str | None = None,
) -> dict:
    """盘前/启动无损动态可达池（B-Lite）：
    - 严禁使用任何经验成交额倍数剪枝（如 amt20 5倍假设），amt20 保留 sum_amt_prev19 到盘中实时精确算；
    - V1 与 V2.1 按各自最新保存的策略参数独立预筛后取并集，绝不交叉污染；
    - vol20_pct 仅用严格数学下界 + 与 compute_indicators 完全一致的 round(lb, 2) 比较，杜绝边界误删；
    - 前 60 根完整交易日不足的股票不静默放行，单独记录到 pending_review。
    """
    from backend.market_data import UNIVERSE_CSV

    t_date = trade_date or now_beijing().date().isoformat()
    cfg_disc = get_settings().get("discovery", {})
    s_ids = list(strategy_ids or cfg_disc.get("strategies") or ["v1_ultrashort", "v2_slowbull"])
    if not strategy_ids:
        # v1.10.5 §3.2: user-selected monitoring templates (VCP / RPS / custom) join the reachable pre-filter so the
        # scanner can run their causal intraday check. The 5-day-low research template has its own rotation pool.
        try:
            tpl_cfg = get_settings().get("monitor_templates") or {}
            for sid in tpl_cfg.get("templates") or []:
                if sid and sid != "v1_5d_low_research" and sid not in s_ids:
                    s_ids.append(sid)
        except Exception:
            pass
    strat_objs: dict[str, dict] = {}
    for sid in s_ids:
        st = get_strategy(sid)
        if st:
            strat_objs[sid] = st

    u_map = load_universe_map()
    f_map = load_fundamentals_map()
    float_map = load_float_shares_map()
    data_dir, has_real = resolve_data_dir()
    has_real_universe = os.path.exists(UNIVERSE_CSV) and len(u_map) > 0

    if has_real_universe:
        all_codes = sorted(c for c in u_map.keys() if c.isdigit() and len(c) == 6)
    elif has_real:
        csv_files = sorted(glob.glob(os.path.join(data_dir, "*.csv")))
        all_codes = sorted(
            os.path.splitext(os.path.basename(f))[0]
            for f in csv_files
            if os.path.splitext(os.path.basename(f))[0].isdigit() and len(os.path.splitext(os.path.basename(f))[0]) == 6
        )
    else:
        all_codes = []

    reachable_map: dict[str, dict] = {}
    pending_review: list[dict] = []
    strategy_counts: dict[str, int] = {sid: 0 for sid in strat_objs}
    missing_fundamental_warnings: dict[str, str] = {}
    kline_complete_count = 0
    kline_missing_count = 0
    all_ret60_prev: dict[str, float] = {}

    has_any_ocf = any(v.get("ocf") is not None for v in f_map.values())
    has_any_verified_deduct = any(v.get("deduct_verified") and v.get("deduct_yoy") is not None for v in f_map.values())
    for sid, st in strat_objs.items():
        p = st["params"]
        if float(p.get("min_deduct_profit_yoy", -999)) > -900 and not has_any_verified_deduct:
            missing_fundamental_warnings[sid] = "缺少已核验的扣非同比缓存"
        elif bool(p.get("require_ocf_pos", False)) and not has_any_ocf:
            missing_fundamental_warnings[sid] = "缺少经营现金流缓存"

    for c in all_codes:
        csv_path = os.path.join(data_dir, f"{c}.csv") if has_real else ""
        if not csv_path or not os.path.exists(csv_path):
            kline_missing_count += 1
            pending_review.append({"code": c, "reason": "本地缺少日线CSV文件"})
            continue
        bars_raw, is_demo_bar = load_stock_bars(c, limit=120)
        if is_demo_bar:
            kline_missing_count += 1
            pending_review.append({"code": c, "reason": "日线读取降级为演示数据"})
            continue
        # Strictly exclude today's row so prior indicators only use completed prior trading days
        prior_bars = [b for b in bars_raw if str(b.get("date", "")) < t_date]
        if len(prior_bars) < 60:
            kline_missing_count += 1
            pending_review.append({"code": c, "reason": f"完整日线不足60根({len(prior_bars)}根)"})
            continue
        kline_complete_count += 1

        meta = u_map.get(c, {"code": c, "name": c, "sector": "沪深主板"})
        fund = f_map.get(c, {})
        sector_name = fund.get("sector") or meta.get("sector", "沪深主板")

        closes = [float(b["close"]) for b in prior_bars]
        highs = [float(b["high"]) for b in prior_bars]
        lows = [float(b["low"]) for b in prior_bars]
        vols = [float(b["volume"]) for b in prior_bars]
        prev_close = closes[-1]
        if prev_close <= 0:
            pending_review.append({"code": c, "reason": "昨收价无效"})
            continue

        # Exact prior-day return series (last 19 returns) for algebraic vol20 lower bound
        prev20_closes = closes[-20:]
        prev19_rets = [
            (prev20_closes[i] / prev20_closes[i - 1] - 1.0)
            for i in range(1, len(prev20_closes))
            if prev20_closes[i - 1] > 0
        ]
        vol20_lb = _min_vol20_pct_lower_bound(prev19_rets) if len(prev19_rets) >= 19 else 0.0
        vol20_lb_round2 = round(vol20_lb, 2)

        sum_prev59 = sum(closes[-59:])
        sum_prev19 = sum(closes[-19:])
        sum_prev9 = sum(closes[-9:])
        sum_prev4 = sum(closes[-4:])
        prev_5d_low = min(lows[-5:])
        prior_60d_high = max(highs[-60:])
        hi20_prev = max(highs[-20:])
        avg_vol5 = sum(vols[-5:]) / 5.0 if len(vols) >= 5 else 0.0
        # v1.10.5 §3.2: pre-market-known (completed prior bars only) VCP ratio & 60d return, same formula as compute_indicators
        if len(prior_bars) >= 30:
            _rr = (max(highs[-10:]) - min(lows[-10:])) / max(min(lows[-10:]), 0.01)
            _rp = (max(highs[-30:-10]) - min(lows[-30:-10])) / max(min(lows[-30:-10]), 0.01)
            vcp_ratio_prev = round(_rr / _rp, 2) if _rp > 0 else 1.0
        else:
            vcp_ratio_prev = 1.0
        ret60_prev = round((closes[-1] / closes[-60] - 1.0) * 100.0, 2) if len(closes) >= 60 and closes[-60] > 0 else 0.0
        all_ret60_prev[c] = ret60_prev

        # Real amount sum of previous 19 completed trading days (NO synthetic fallback!)
        prev19_bars = prior_bars[-19:]
        sum_amt_prev19 = 0.0
        real_amt_days_prev19 = 0
        for b in prev19_bars:
            if (not b.get("amount_estimated")) and (b.get("amount") is not None) and float(b["amount"]) > 0:
                sum_amt_prev19 += float(b["amount"])
                real_amt_days_prev19 += 1

        # Conservative ±12% intraday price envelope (ordinary mainboard is ±10%, extra ±2% cushion)
        p_lo = prev_close * 0.88
        p_hi = prev_close * 1.12
        ma60_at_hi = (sum_prev59 + p_hi) / 60.0
        ma20_at_hi = (sum_prev19 + p_hi) / 20.0

        eligible_strats: list[str] = []
        for sid, st in strat_objs.items():
            if sid in missing_fundamental_warnings:
                continue
            p = st["params"]
            inc_sectors = [s.strip() for s in (p.get("include_sectors") or []) if s and s.strip()]
            exc_sectors = [s.strip() for s in (p.get("exclude_sectors") or []) if s and s.strip()]
            if inc_sectors and sector_name not in inc_sectors:
                continue
            if exc_sectors and any(ex in sector_name for ex in exc_sectors):
                continue

            min_price = float(p.get("min_price", 0) or 0)
            max_price = float(p.get("max_price", 9999) or 9999)
            if p_hi < min_price or p_lo > max_price:
                continue

            # Fundamental gates (strict — never bypass missing/unverified!)
            if bool(p.get("require_ocf_pos", False)):
                ocf_v = fund.get("ocf")
                if ocf_v is None or float(ocf_v) <= 0:
                    continue
            min_yoy = float(p.get("min_deduct_profit_yoy", -999))
            if min_yoy > -900:
                yoy_v = fund.get("deduct_yoy")
                if (not fund.get("deduct_verified")) or yoy_v is None or float(yoy_v) < min_yoy:
                    continue

            # Exact algebraic vol20 lower bound with IDENTICAL 2-decimal rounding parity!
            max_vol20 = float(p.get("max_vol20_pct", 100) or 100)
            if vol20_lb_round2 > max_vol20:
                continue

            # MA60 reachability (if require_above_ma60)
            if bool(p.get("require_above_ma60", True)):
                if p_hi < ma60_at_hi * 0.995:
                    continue

            # Trend MA20 >= MA60 * 0.98 reachability for V1 / V2.1
            et = st.get("engine_type") or (sid if sid in BUILTIN_STRATEGY_IDS else "generic")
            if et in ("v1_ultrashort", "v2_slowbull"):
                # At p_hi, ma20 - 0.98 * ma60 attains its maximum on [p_lo, p_hi]
                if ma20_at_hi < ma60_at_hi * 0.975:
                    continue

            eligible_strats.append(sid)
            strategy_counts[sid] = strategy_counts.get(sid, 0) + 1

        if eligible_strats:
            reachable_map[c] = {
                "code": c,
                "name": meta.get("name", c),
                "sector": sector_name,
                "strategies": eligible_strats,
                "prev_close_local": prev_close,
                "sum_prev59": sum_prev59,
                "sum_prev19": sum_prev19,
                "sum_prev9": sum_prev9,
                "sum_prev4": sum_prev4,
                "prev19_rets": prev19_rets,
                "vol20_lb_round2": vol20_lb_round2,
                "sum_amt_prev19": sum_amt_prev19,
                "real_amt_days_prev19": real_amt_days_prev19,
                "prev_5d_low": prev_5d_low,
                "prior_60d_high": prior_60d_high,
                "hi20_prev": hi20_prev,
                "avg_vol5": avg_vol5,
                "float_shares": float_map.get(c),
                "insufficient_history_60": False,
                "fund": fund,
                "vcp_ratio_prev": vcp_ratio_prev,
                "ret60_prev": ret60_prev,
            }

    # v1.10.5 §3.2: RPS percentile from the PRIOR completed trading day (pre-market known, causal; same
    # bisect formula as the daily screen). Intraday RPS is NOT recomputed from live prices.
    if all_ret60_prev:
        _rets_sorted = sorted(all_ret60_prev.values())
        _tot = max(len(_rets_sorted), 1)
        for _c, _m in reachable_map.items():
            _r = all_ret60_prev.get(_c)
            _m["rps_prev"] = round((bisect.bisect_right(_rets_sorted, _r) / _tot) * 100.0, 1) if _r is not None else None

    full_universe_count = len(all_codes)
    kline_complete_pct = round((kline_complete_count / full_universe_count) * 100.0, 1) if full_universe_count > 0 else 0.0
    return {
        "trade_date": t_date,
        "total_universe": full_universe_count,
        "full_universe_count": full_universe_count,
        "kline_complete_count": kline_complete_count,
        "kline_missing_count": kline_missing_count,
        "kline_complete_pct": kline_complete_pct,
        "reachable_count": len(reachable_map),
        "pending_review_count": len(pending_review),
        "reachable_map": reachable_map,
        "pending_review": pending_review[:50],
        "strategy_counts": strategy_counts,
        "strategy_params": {sid: st["params"] for sid, st in strat_objs.items()},
        "strategy_engines": {sid: (st.get("engine_type") or sid) for sid, st in strat_objs.items()},
        "missing_fundamental_warnings": missing_fundamental_warnings,
        "built_at": now_beijing().strftime("%Y-%m-%d %H:%M:%S"),
    }

