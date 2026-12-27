"""策略选股引擎、市场温度计、5盏体检灯与仓位盈亏比测算"""
import bisect
import datetime as dt
import glob
import math
import os
import statistics

from backend.db import calc_a_share_fee, get_settings, get_strategy, save_scan_history
from backend.market_data import (
    DEMO_STOCKS,
    batch_fetch_announcements,
    fetch_batch_real_turnovers,
    fetch_realtime_quotes,
    fetch_recent_announcements,
    is_demo_mode,
    load_float_shares_map,
    load_fundamentals_map,
    load_index_bars,
    load_stock_bars,
    load_universe_map,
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
    d = d or dt.date.today()
    return d.weekday() < 5


def get_market_session_info() -> dict:
    now = dt.datetime.now()
    t = now.hour * 60 + now.minute
    weekday = now.weekday()
    if weekday >= 5:
        return {
            "status": "休市（周末）",
            "is_open": False,
            "morning_guard": False,
            "is_tail_confirm": False,
            "is_open_auction_check": False,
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
        }
    if 9 * 60 + 30 <= t < 9 * 60 + 55:
        return {
            "status": "早盘观察期（前25分钟假动作多）",
            "is_open": True,
            "morning_guard": True,
            "is_tail_confirm": False,
            "is_open_auction_check": is_open_check,
        }
    if is_tail:
        return {
            "status": "尾盘确认期（14:40–14:57 核查软止损/破MA5）",
            "is_open": True,
            "morning_guard": False,
            "is_tail_confirm": True,
            "is_open_auction_check": False,
        }
    if (9 * 60 + 55 <= t <= 11 * 60 + 30) or (13 * 60 <= t <= 15 * 60):
        return {
            "status": "交易时段",
            "is_open": True,
            "morning_guard": False,
            "is_tail_confirm": False,
            "is_open_auction_check": False,
        }
    if 11 * 60 + 30 < t < 13 * 60:
        return {
            "status": "午间休市",
            "is_open": False,
            "morning_guard": False,
            "is_tail_confirm": False,
            "is_open_auction_check": False,
        }
    return {
        "status": "已收盘（适合晚间选股与复盘）",
        "is_open": False,
        "morning_guard": False,
        "is_tail_confirm": False,
        "is_open_auction_check": False,
    }


def get_market_thermometer() -> dict:
    bars, demo = load_index_bars()
    closes = [b["close"] for b in bars]
    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last
    ma20 = round(_sma(closes, 20), 2)
    ma60 = round(_sma(closes, 60), 2)
    chg_pct = round((last["close"] / prev["close"] - 1.0) * 100.0, 2) if prev["close"] > 0 else 0.0
    ok20 = last["close"] >= ma20
    ok60 = last["close"] >= ma60

    if ok20:
        light = "绿灯"
        level = "green"
        mode_suggest = "建议策略：V2.1 低波波段 / VCP 缩量蓄势"
        advice = "上证站稳 20 日线，趋势健康，可按计划仓位正常执行波段或强势回调。"
    elif ok60:
        light = "黄灯"
        level = "yellow"
        mode_suggest = "建议策略：V1 震荡短线（控制出手频率，见好就收）"
        advice = "上证跌破 20 日线但在 60 日线上方，属存量震荡市，严控追高，只做高胜率缩量回踩。"
    else:
        light = "红灯"
        level = "red"
        mode_suggest = "建议策略：全部策略防守观望（暂停实盘新开仓）"
        advice = "上证跌破 20 日与 60 日线，所有策略（V1 / V2.1 / VCP / RPS）统一进入防守状态：暂停实盘新开仓，优先管好现有持仓，仅可做模拟盘测试。"

    session = get_market_session_info()
    return {
        "date": last["date"],
        "close": last["close"],
        "chg_pct": chg_pct,
        "ma20": ma20,
        "ma60": ma60,
        "light": light,
        "level": level,
        "mode_suggest": mode_suggest,
        "advice": advice,
        "is_demo": demo,
        "session": session,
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
) -> dict:
    total_asset = float(acct_cfg.get("total_asset", 7700))
    max_risk = float(acct_cfg.get("max_risk_yuan", 80))
    min_rr = float(acct_cfg.get("min_rr", 1.5))
    comm_wan = float(acct_cfg.get("commission_wan", 2.5))
    min5 = bool(acct_cfg.get("min_commission_5", True))
    max_single_pct = float(acct_cfg.get("max_single_pos_pct", 40.0)) / 100.0
    max_total_pct = float(acct_cfg.get("max_total_pos_pct", 80.0)) / 100.0

    cap = min(max(0.0, total_asset * max_total_pct - used_mv), total_asset * max_single_pct)
    rec_shares = 100
    if buy_price > 0 and soft_stop < buy_price:
        for sh in range(100, 100000, 100):
            if buy_price * sh > cap:
                break
            fee_b = calc_a_share_fee(buy_price * sh, False, comm_wan, min5)
            fee_s = calc_a_share_fee(soft_stop * sh, True, comm_wan, min5)
            loss = (buy_price - soft_stop) * sh + fee_b + fee_s
            if loss <= max_risk:
                rec_shares = sh
            else:
                break

    min_lot_over_risk = False
    if buy_price > 0 and soft_stop < buy_price:
        fee_b100 = calc_a_share_fee(buy_price * 100, False, comm_wan, min5)
        fee_s100 = calc_a_share_fee(soft_stop * 100, True, comm_wan, min5)
        loss_100 = (buy_price - soft_stop) * 100 + fee_b100 + fee_s100
        min_lot_over_risk = loss_100 > max_risk

    shares = int(custom_shares) if (custom_shares and custom_shares >= 100) else rec_shares
    buy_amt = round(buy_price * shares, 2)
    buy_fee = calc_a_share_fee(buy_amt, False, comm_wan, min5)
    sell_fee_stop = calc_a_share_fee(soft_stop * shares, True, comm_wan, min5)
    sell_fee_hard = calc_a_share_fee(hard_stop * shares, True, comm_wan, min5)
    sell_fee_target = calc_a_share_fee(target_price * shares, True, comm_wan, min5)

    total_fee_round = round(buy_fee + sell_fee_target, 2)
    soft_net_loss = round((buy_price - soft_stop) * shares + buy_fee + sell_fee_stop, 2)
    hard_net_loss = round((buy_price - hard_stop) * shares + buy_fee + sell_fee_hard, 2)
    target_net_profit = round((target_price - buy_price) * shares - buy_fee - sell_fee_target, 2)
    net_rr = round(target_net_profit / soft_net_loss, 2) if soft_net_loss > 0 else 0.0
    breakeven = round((buy_amt + buy_fee + sell_fee_stop) / shares, 3) if shares > 0 else buy_price
    fee_pct = round((total_fee_round / buy_amt) * 100.0, 2) if buy_amt > 0 else 0.0
    pos_pct = round((buy_amt / total_asset) * 100.0, 1) if total_asset > 0 else 0.0
    total_pos_pct = round(((used_mv + buy_amt) / total_asset) * 100.0, 1) if total_asset > 0 else 0.0
    trail_start = round(buy_price * 1.06, 2) if buy_price > 0 else 0.0

    mkt = market if market is not None else get_market_thermometer()
    market_level = mkt.get("level", "green")
    market_light = mkt.get("light", "绿灯")
    market_blocked = market_level == "red"

    invalid_reason = ""
    if buy_price <= 0:
        invalid_reason = "请填入有效计划买价"
    elif soft_stop >= buy_price:
        invalid_reason = "软止损价须低于计划买价"
    elif target_price <= buy_price:
        invalid_reason = "目标止盈价须高于计划买价"

    if invalid_reason:
        risk_ok = False
        rr_ok = False
        net_rr = 0.0
    else:
        risk_ok = soft_net_loss <= max_risk
        rr_ok = net_rr >= min_rr
    single_pos_ok = buy_amt <= total_asset * max_single_pct + 0.01 if total_asset > 0 else True
    total_pos_ok = (used_mv + buy_amt) <= total_asset * max_total_pct + 0.01 if total_asset > 0 else True
    pos_ok = single_pos_ok and total_pos_ok

    # 反推达标埋伏买价：保持当前软止损与目标止盈不变，同时满足「净盈亏比 >= min_rr」与「软止损净亏 <= max_risk」的最高买入价
    ideal_buy_price = None
    if soft_stop > 0 and target_price > soft_stop and shares >= 100:
        fee_stop_est = buy_fee + sell_fee_stop
        fee_tp_est = buy_fee + sell_fee_target
        p_for_risk = soft_stop + (max_risk - fee_stop_est) / shares
        p_for_rr = (target_price * shares - fee_tp_est + min_rr * (soft_stop * shares - fee_stop_est)) / ((1.0 + min_rr) * shares)
        cand = math.floor(min(p_for_risk, p_for_rr) * 100.0) / 100.0
        if soft_stop + 0.02 < cand < target_price - 0.02:
            ideal_buy_price = round(cand, 2)

    warnings: list[str] = []
    if soft_stop >= buy_price:
        warnings.append("软止损价必须低于计划买入价")
    if target_price <= buy_price:
        warnings.append("目标止盈价必须高于计划买入价")
    if min_lot_over_risk:
        warnings.append(f"该股单价偏高：即使只买最小 100 股，软止损净亏已达 {round(loss_100, 0):.0f} 元（超 {max_risk:.0f} 元上限）")
    elif not risk_ok and not invalid_reason:
        warnings.append(f"软止损净亏 {soft_net_loss:.0f} 元超上限 {max_risk:.0f} 元，建议点「推荐」减至 {rec_shares} 股")
    if not rr_ok and not invalid_reason:
        warnings.append(f"扣费盈亏比 {net_rr:.2f}:1 低于 {min_rr:.1f}:1 门槛（目标空间偏小或单笔费用占比过高）")
    if not single_pos_ok:
        warnings.append(f"单只仓位 {pos_pct:.1f}% 超过 {max_single_pct * 100:.0f}% 上限")
    if not total_pos_ok:
        warnings.append(f"买后总仓位 {total_pos_pct:.1f}% 超过 {max_total_pct * 100:.0f}% 上限")
    if fee_pct > 0.8:
        warnings.append(f"往返费用磨损 {fee_pct:.2f}% 偏高（小金额受最低 5 元佣金影响大）")

    if invalid_reason:
        verdict_level = "bad"
        verdict = invalid_reason
    elif market_blocked:
        verdict_level = "red"
        verdict = "大盘红灯：纪律禁止实盘开新仓，仅可记入模拟盘观察"
    elif risk_ok and rr_ok and pos_ok and soft_stop < buy_price:
        verdict_level = "ok"
        verdict = "符合纪律，可纳入执行"
    else:
        verdict_level = "bad"
        if min_lot_over_risk or not risk_ok:
            verdict = "亏损超预算上限"
        elif not pos_ok:
            verdict = "仓位超上限"
        else:
            verdict = "扣费盈亏比偏低"

    return {
        "buy_price": round(buy_price, 2),
        "soft_stop": round(soft_stop, 2),
        "hard_stop": round(hard_stop, 2),
        "target_price": round(target_price, 2),
        "trail_start": trail_start,
        "ideal_buy_price": ideal_buy_price,
        "rec_shares": rec_shares,
        "shares": shares,
        "buy_amt": buy_amt,
        "pos_pct": pos_pct,
        "total_pos_pct": total_pos_pct,
        "total_fee": total_fee_round,
        "fee_pct": fee_pct,
        "soft_net_loss": soft_net_loss,
        "hard_net_loss": hard_net_loss,
        "target_net_profit": target_net_profit,
        "net_rr": net_rr,
        "breakeven": breakeven,
        "risk_ok": risk_ok,
        "rr_ok": rr_ok,
        "pos_ok": pos_ok,
        "min_lot_over_risk": min_lot_over_risk,
        "warnings": warnings,
        "market_level": market_level,
        "market_light": market_light,
        "market_blocked": market_blocked,
        "verdict_level": verdict_level,
        "verdict": verdict,
    }


def compute_indicators(
    bars: list[dict],
    float_shares: float | None = None,
    live_turnover: float | None = None,
    live_v_ratio: float | None = None,
) -> dict:
    """计算单只股票所有技术指标与关键价位（换手率与量比均采用真实官方口径，严禁公式估算）"""
    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    vols = [b["volume"] for b in bars]
    amts = [b["amount"] for b in bars]
    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last

    ma5 = round(_sma(closes, 5), 2)
    ma10 = round(_sma(closes, 10), 2)
    ma20 = round(_sma(closes, 20), 2)
    ma60 = round(_sma(closes, 60), 2)
    vol20_pct = round(_std_pct_change(closes, 20), 2)
    amt20_yi = round((sum(amts[-20:]) / min(len(amts), 20)) / 1e8, 2)
    # 统一采用 A 股券商标准量比口径：优先腾讯实时官方量比，其次当日量 ÷ 前 5 日均量
    if live_v_ratio is not None and live_v_ratio > 0:
        v_ratio = round(float(live_v_ratio), 2)
    else:
        prev5_vols = vols[-6:-1] if len(vols) >= 6 else vols[:-1]
        avg5 = (sum(prev5_vols) / len(prev5_vols)) if prev5_vols else (vols[-1] if vols else 0)
        v_ratio = round(last["volume"] / avg5, 2) if avg5 > 0 else 1.0
    chg_pct = round((last["close"] / prev["close"] - 1.0) * 100.0, 2) if prev["close"] > 0 else 0.0
    body_pct = round((last["close"] / last["open"] - 1.0) * 100.0, 2) if last["open"] > 0 else 0.0

    # Key support & resistance
    hi20_prev = max(highs[-21:-1]) if len(highs) >= 21 else max(highs)
    hi60 = max(highs[-60:]) if len(highs) >= 60 else max(highs)
    lo10 = min(lows[-10:]) if len(lows) >= 10 else min(lows)
    support = round(max(min(ma10, ma20), lo10 * 0.995), 2)
    if support >= last["close"]:
        support = round(min(ma20, lo10), 2)
    resistance = round(max(hi20_prev, hi60), 2)
    if resistance <= last["close"] * 1.015:
        resistance = round(last["close"] * 1.08, 2)
    dist_to_high_pct = round((resistance / last["close"] - 1.0) * 100.0, 2) if last["close"] > 0 else 0.0

    # VCP volatility contraction check: last 10d amplitude vs previous 20d amplitude
    if len(bars) >= 30:
        r_recent = (max(highs[-10:]) - min(lows[-10:])) / max(min(lows[-10:]), 0.01)
        r_prev = (max(highs[-30:-10]) - min(lows[-30:-10])) / max(min(lows[-30:-10]), 0.01)
        vcp_ratio = round(r_recent / r_prev, 2) if r_prev > 0 else 1.0
    else:
        vcp_ratio = 1.0

    ret60 = round((closes[-1] / closes[-60] - 1.0) * 100.0, 2) if len(closes) >= 60 and closes[-60] > 0 else 0.0

    # Real turnover priority: live quote turnover -> real CSV turnover -> real volume/float_shares -> None (NEVER estimate!)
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
        "ma20_bias_pct": ma20_bias_pct,
        "ma60_bias_pct": ma60_bias_pct,
        "vol20_pct": vol20_pct,
        "amt20_yi": amt20_yi,
        "v_ratio": v_ratio,
        "turnover": turnover,
        "hi20_prev": round(hi20_prev, 2),
        "support": support,
        "resistance": resistance,
        "dist_to_high_pct": dist_to_high_pct,
        "vcp_ratio": vcp_ratio,
        "ret60": ret60,
    }


def build_health_lights(code: str, ind: dict, fund: dict, plan: dict, market: dict, ann: dict | None = None) -> list[dict]:
    """5 盏体检灯：大盘环境 / 基本面 / 均线与空间 / 扣费盈亏比 / 消息排雷"""
    # 1. Market
    m_color = market["level"]
    m_desc = f"{market['light']}（上证 {market['close']}）"

    # 2. Fundamentals
    ocf = fund.get("ocf")
    yoy = fund.get("deduct_yoy")
    if ocf is None or yoy is None:
        f_color, f_desc = "gray", "暂无财报缓存，建议点「更新财务」"
    elif ocf > 0 and yoy >= 10:
        f_color, f_desc = "green", f"现金流为正，扣非同比 +{yoy:.1f}%"
    elif ocf > 0:
        f_color, f_desc = "yellow", f"现金流为正，扣非同比 {yoy:+.1f}%（偏弱）"
    else:
        f_color, f_desc = "red", f"经营现金流为负（{ocf:.1f}），注意质量风险"

    # 3. Moving average trend + Distance to resistance / chasing check
    close = ind["close"]
    ma20 = ind["ma20"]
    ma60 = ind["ma60"]
    if ma60 > 0 and close < ma60:
        p_color, p_desc = "red", f"跌破60日生命线(MA60 {ma60:.2f})，弱势趋势不宜抄底"
    elif ind["chg_pct"] > 3.0:
        p_color, p_desc = "red", f"当日已涨 +{ind['chg_pct']:.2f}%（超+3%红线），按方案0不宜追高"
    elif ma20 > 0 and close < ma20 * 0.99:
        p_color, p_desc = "yellow", f"跌破20日线(MA20 {ma20:.2f})，短线偏弱待重新站稳"
    elif ind["dist_to_high_pct"] < 2.0:
        p_color, p_desc = "yellow", f"距前高压力位仅 {ind['dist_to_high_pct']:.1f}%，空间偏窄"
    else:
        p_color, p_desc = "green", f"站稳MA20/MA60，距前高空间 {ind['dist_to_high_pct']:.1f}%，位置合理"

    # 4. Net Risk-Reward after fees
    if plan.get("market_blocked"):
        extra = f"；100股软止损亏{plan['soft_net_loss']:.0f}元超预算" if not plan["risk_ok"] else ""
        r_color, r_desc = "red", f"大盘红灯禁实盘新仓（盈亏比 {plan['net_rr']}:1{extra}）"
    elif plan["risk_ok"] and plan["rr_ok"] and plan.get("pos_ok", True):
        r_color, r_desc = "green", f"扣费盈亏比 {plan['net_rr']}:1，预估亏 {plan['soft_net_loss']}元"
    elif not plan["risk_ok"]:
        r_color, r_desc = "red", f"软止损净亏 {plan['soft_net_loss']}元，超预算上限"
    elif not plan.get("pos_ok", True):
        r_color, r_desc = "red", f"买后仓位超上限（单{plan['pos_pct']}%/总{plan.get('total_pos_pct', plan['pos_pct'])}%）"
    else:
        r_color, r_desc = "yellow", f"扣费盈亏比 {plan['net_rr']}:1，低于目标门槛"

    # 5. Announcements / Risk check (strictly distinguish error vs clean vs risk)
    if ann is None:
        a_color, a_desc = "gray", "点击「一键排雷」查近30天公告与AI审风险"
    elif ann.get("status") == "error" or not ann.get("live"):
        a_color, a_desc = "yellow", "公告拉取失败/待核查，请点击重试或人工核查"
    elif ann.get("has_risk"):
        a_color, a_desc = "red", f"发现 {ann['risk_count']} 条含风险关键词公告，务必核查"
    else:
        a_color, a_desc = "green", f"近30天共 {ann['total']} 条公告，未命中高危关键词"

    return [
        {"key": "market", "label": "大盘环境", "color": m_color, "desc": m_desc},
        {"key": "fundamental", "label": "基本面", "color": f_color, "desc": f_desc},
        {"key": "position", "label": "均线与空间", "color": p_color, "desc": p_desc},
        {"key": "rr", "label": "扣费盈亏比", "color": r_color, "desc": r_desc},
        {"key": "news", "label": "消息排雷", "color": a_color, "desc": a_desc},
    ]


def get_stock_detail(code: str, with_announcements: bool = False, period: str = "day") -> dict:
    from backend.market_data import load_stock_period_bars

    c = str(code).zfill(6)
    p_mode = period if period in ("day", "week", "month") else "day"
    bars, is_demo = load_stock_period_bars(c, period=p_mode, limit=160)
    u_map = load_universe_map()
    f_map = load_fundamentals_map()
    float_map = load_float_shares_map()
    live_q = fetch_realtime_quotes([c]).get(c, {})
    live_turn = live_q.get("turnover") if live_q.get("is_live") else None
    live_vr = live_q.get("v_ratio") if live_q.get("is_live") else None
    fs = live_q.get("float_shares") or float_map.get(c)

    # Stitch live trading bar onto daily K-line so intraday chart is always real-time!
    if p_mode == "day" and live_q.get("is_live") and (live_q.get("price") or 0) > 0 and bars:
        t_raw = str(live_q.get("time") or "")
        q_date = f"{t_raw[:4]}-{t_raw[4:6]}-{t_raw[6:8]}" if len(t_raw) >= 8 and t_raw[:8].isdigit() else ""
        if q_date:
            live_bar = {
                "date": q_date,
                "open": round(float(live_q.get("open") or live_q["price"]), 2),
                "high": round(float(live_q.get("high") or live_q["price"]), 2),
                "low": round(float(live_q.get("low") or live_q["price"]), 2),
                "close": round(float(live_q["price"]), 2),
                "volume": int(live_q.get("volume") or 0),
                "amount": round(float(live_q.get("amount") or 0), 2),
                "turnover": round(float(live_turn), 2) if live_turn else 0.0,
            }
            if bars[-1]["date"] == q_date:
                bars = [*bars[:-1], live_bar]
            elif q_date > bars[-1]["date"] and live_bar["volume"] > 0:
                bars = [*bars, live_bar][-160:]

    # Always compute strategy indicators/plan on daily bars for accuracy even when viewing week/month K-line
    if p_mode == "day":
        daily_bars = bars
    else:
        daily_bars, _ = load_stock_bars(c, limit=120)

    meta = u_map.get(c, {"code": c, "name": live_q.get("name") or c, "sector": "沪深主板"})
    fund = f_map.get(c, {"ocf": None, "deduct_yoy": None, "pe": None, "sector": meta.get("sector", "沪深主板")})
    ind = compute_indicators(daily_bars, float_shares=fs, live_turnover=live_turn, live_v_ratio=live_vr)
    market = get_market_thermometer()
    acct = get_settings()["account"]

    buy_p = ind["close"]
    soft_s = round(min(ind["support"], buy_p * (1 - acct["soft_stop_pct"] / 100.0)), 2)
    if soft_s >= buy_p * 0.99:
        soft_s = round(buy_p * (1 - acct["soft_stop_pct"] / 100.0), 2)
    hard_s = round(buy_p * (1 - acct["hard_stop_pct"] / 100.0), 2)
    target_p = round(max(ind["resistance"] * 0.99, buy_p * (1 + acct["target_pct"] / 100.0)), 2)

    plan = calculate_position_plan(buy_p, soft_s, hard_s, target_p, acct, market=market)
    ann = fetch_recent_announcements(c, days=30) if with_announcements else None
    lights = build_health_lights(c, ind, fund, plan, market, ann)

    # Precompute MA, VOL MA5/10, and MACD (12, 26, 9) series for current period bars
    closes = [b["close"] for b in bars]
    vols = [b["volume"] for b in bars]
    ma_series = {"ma5": [], "ma10": [], "ma20": [], "ma60": [], "vma5": [], "vma10": []}
    for i in range(len(bars)):
        for p, key in ((5, "ma5"), (10, "ma10"), (20, "ma20"), (60, "ma60")):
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
        "indicators": ind,
        "fundamentals": fund,
        "plan": plan,
        "lights": lights,
        "announcements": ann,
        "bars": bars,
        "ma": ma_series,
        "macd": {"dif": macd_dif, "dea": macd_dea, "hist": macd_hist},
    }


def run_strategy_scan(strategy_id: str, override_params: dict | None = None) -> dict:
    st = get_strategy(strategy_id)
    if not st:
        raise ValueError(f"未找到策略模板: {strategy_id}")
    params = {**st["params"], **(override_params or {})}
    market = get_market_thermometer()
    acct = get_settings()["account"]
    u_map = load_universe_map()
    f_map = load_fundamentals_map()
    float_map = load_float_shares_map()

    inc_sectors = [s.strip() for s in (params.get("include_sectors") or []) if s and s.strip()]
    exc_sectors = [s.strip() for s in (params.get("exclude_sectors") or []) if s and s.strip()]

    data_dir, has_real = resolve_data_dir()
    if has_real:
        csv_files = sorted(glob.glob(os.path.join(data_dir, "*.csv")))
        codes = [os.path.basename(f)[:-4].zfill(6) for f in csv_files]
    else:
        codes = [s["code"] for s in DEMO_STOCKS]

    # Step 1: Load & compute real indicators for all candidates
    analyzed = []
    for c in codes:
        bars, _ = load_stock_bars(c, limit=120)
        if len(bars) < 60:
            continue
        ind = compute_indicators(bars, float_shares=float_map.get(c))
        meta = u_map.get(c, {"code": c, "name": c, "sector": "沪深主板"})
        fund = f_map.get(c, {})
        analyzed.append((c, meta, fund, ind))

    # Step 2: Compute real RPS percentile (0~100) based on 60-day return across all loaded stocks
    rets_sorted = sorted(x[3]["ret60"] for x in analyzed)
    total_n = max(len(rets_sorted), 1)
    rps_lookup = {}
    for c, _, _, ind in analyzed:
        rank = bisect.bisect_right(rets_sorted, ind["ret60"])
        rps_lookup[c] = round((rank / total_n) * 100.0, 1)

    has_fund_cache = len(f_map) > 0
    min_turn = float(params.get("min_turnover", 0) or 0)
    max_turn = float(params.get("max_turnover", 100) or 100)
    need_turnover_gate = (min_turn > 0) or (max_turn < 100)

    # Step 3: Filter non-turnover gates & strategy patterns first so we can fetch real live turnover cleanly
    pre_candidates = []
    for c, meta, fund, ind in analyzed:
        sector_name = fund.get("sector") or meta.get("sector", "沪深主板")
        if inc_sectors and sector_name not in inc_sectors:
            continue
        if exc_sectors and any(ex in sector_name for ex in exc_sectors):
            continue

        close = ind["close"]
        if not (params.get("min_price", 0) <= close <= params.get("max_price", 9999)):
            continue
        if ind["amt20_yi"] < params.get("min_amt20_yi", 0):
            continue
        if not (params.get("min_day_chg", -20) <= ind["chg_pct"] <= params.get("max_day_chg", 20)):
            continue
        if params.get("require_above_ma60", True) and close < ind["ma60"]:
            continue
        if ind["vol20_pct"] > params.get("max_vol20_pct", 100):
            continue
        if ind["v_ratio"] > params.get("max_vol_ratio", 100):
            continue
        if ind["dist_to_high_pct"] < params.get("min_dist_to_high_pct", 0):
            continue

        rps = rps_lookup.get(c, 50.0)
        if rps < params.get("min_rps", 0):
            continue

        # Real fundamental gates (skip gracefully only if user has not downloaded fundamentals cache yet)
        if has_fund_cache:
            ocf_v = fund.get("ocf")
            yoy_v = fund.get("deduct_yoy")
            if params.get("require_ocf_pos", False):
                if ocf_v is None or ocf_v <= 0:
                    continue
            min_yoy = float(params.get("min_deduct_profit_yoy", -999))
            if min_yoy > -900:
                if yoy_v is None or yoy_v < min_yoy:
                    continue

        # Strategy-specific pattern scoring & tagging
        ma_ref = ind["ma10"] if int(params.get("pullback_ma", 10)) <= 10 else ind["ma20"]
        band = float(params.get("pullback_band_pct", 3.0)) / 100.0
        near_ma = (ma_ref * (1 - band * 0.6)) <= close <= (ma_ref * (1 + band))

        pattern_tag = "上升回踩"
        score = 60.0
        if strategy_id == "v1_ultrashort":
            if not (ind["ma20"] >= ind["ma60"] * 0.98 and (near_ma or ind["v_ratio"] <= 1.05)):
                continue
            pattern_tag = "突破后缩量回踩" if ind["v_ratio"] < 0.9 else "上升趋势回踩企稳"
            score = 70 + max(0, 1.2 - ind["v_ratio"]) * 20 + min(15, ind["dist_to_high_pct"])
        elif strategy_id == "v2_slowbull":
            is_mode_a = ind["ma20"] > ind["ma60"] and near_ma and close >= ind["open"]
            is_mode_b = close > ind["hi20_prev"] and 1.2 <= ind["v_ratio"] <= 2.5
            if not (is_mode_a or is_mode_b):
                continue
            pattern_tag = "模式A·低波回踩(主力)" if is_mode_a else "模式B·温和突破(辅)"
            score = (88 if is_mode_a else 78) - ind["vol20_pct"] * 5
        elif strategy_id == "minervini_vcp":
            if ind["vcp_ratio"] > 0.85 or ind["ma20"] < ind["ma60"]:
                continue
            pattern_tag = f"VCP 收缩比 {ind['vcp_ratio']}"
            score = 85 + (1.0 - ind["vcp_ratio"]) * 30 + (1.0 - min(ind["v_ratio"], 1.0)) * 20
        elif strategy_id == "rps_leader_dip":
            if ind["ma10"] < ind["ma20"] * 0.98:
                continue
            pattern_tag = f"RPS {rps:.0f} 强势低吸"
            score = rps * 0.8 + max(0, 1.1 - ind["v_ratio"]) * 20
        else:
            if not near_ma and ind["v_ratio"] > 1.2:
                continue
            pattern_tag = "自定义条件命中"
            score = 70 + rps * 0.2

        pre_candidates.append((c, meta, fund, ind, rps, pattern_tag, score))

    # Step 4: Batch fetch real live turnover & float_shares for pre-candidates (never estimate!)
    live_turn_map = fetch_batch_real_turnovers([x[0] for x in pre_candidates]) if pre_candidates else {}

    candidates = []
    for c, meta, fund, ind, rps, pattern_tag, score in pre_candidates:
        lt_info = live_turn_map.get(c, {})
        real_turnover = lt_info.get("turnover")
        if real_turnover is None:
            real_turnover = ind["turnover"]
        if need_turnover_gate:
            if real_turnover is None:
                # 缺失真实流通股本与换手率时直接跳过，绝不估算
                continue
            if not (min_turn <= real_turnover <= max_turn):
                continue

        close = ind["close"]
        soft_s = round(min(ind["support"], close * (1 - acct["soft_stop_pct"] / 100.0)), 2)
        if soft_s >= close * 0.99:
            soft_s = round(close * (1 - acct["soft_stop_pct"] / 100.0), 2)
        hard_s = round(close * (1 - acct["hard_stop_pct"] / 100.0), 2)
        target_p = round(max(ind["resistance"] * 0.99, close * (1 + acct["target_pct"] / 100.0)), 2)
        plan = calculate_position_plan(close, soft_s, hard_s, target_p, acct, market=market)

        candidates.append(
            {
                "code": c,
                "name": meta.get("name", c),
                "sector": fund.get("sector") or meta.get("sector", "沪深主板"),
                "close": close,
                "chg_pct": ind["chg_pct"],
                "turnover": real_turnover,
                "amt20_yi": ind["amt20_yi"],
                "v_ratio": ind["v_ratio"],
                "vol20_pct": ind["vol20_pct"],
                "rps": rps,
                "vcp_ratio": ind["vcp_ratio"],
                "support": ind["support"],
                "resistance": ind["resistance"],
                "dist_to_high_pct": ind["dist_to_high_pct"],
                "soft_stop": soft_s,
                "hard_stop": hard_s,
                "target_price": target_p,
                "net_rr": plan["net_rr"],
                "rec_shares": plan["rec_shares"],
                "soft_net_loss": plan["soft_net_loss"],
                "pattern_tag": pattern_tag,
                "score": round(score, 1),
                "ocf": fund.get("ocf"),
                "deduct_yoy": fund.get("deduct_yoy"),
            }
        )

    candidates.sort(key=lambda x: x["score"], reverse=True)
    max_res = int(params.get("max_results", 25))
    top_candidates = candidates[:max_res]

    # Step 5: Automatically scan 30-day announcements for final candidates so Screener & Dashboard stay 100% synced
    if top_candidates:
        ann_map = batch_fetch_announcements([x["code"] for x in top_candidates], days=30)
        for item in top_candidates:
            item["risk"] = ann_map.get(item["code"])

    save_scan_history(strategy_id, st["name"], market["date"], market["light"], top_candidates)
    return {
        "strategy_id": strategy_id,
        "strategy_name": st["name"],
        "scan_date": market["date"],
        "market_light": market["light"],
        "is_demo": is_demo_mode(),
        "scanned_count": len(analyzed),
        "matched_count": len(candidates),
        "results": top_candidates,
    }
