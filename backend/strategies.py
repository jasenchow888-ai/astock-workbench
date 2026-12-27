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
    calc_a_share_fee,
    get_settings,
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


def get_market_thermometer(now_bj: dt.datetime | None = None, allow_live_fetch: bool = True) -> dict:
    """计算上证指数红黄绿灯，并严格区分数据新鲜度（confirmed_close / intraday_live / prev_close / stale / demo）。
    - 当日只计入一次均线（不重复计数）。
    - 过期、演示或盘中未获取当日实时数据时，entry_blocked=True，禁止实盘新开仓。
    """
    bars, demo, meta = load_index_bars_with_status(now_bj=now_bj, allow_live_fetch=allow_live_fetch)
    closes = [b["close"] for b in bars]
    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last
    ma20 = round(_sma(closes, 20), 2)
    ma60 = round(_sma(closes, 60), 2)
    chg_pct = round((last["close"] / prev["close"] - 1.0) * 100.0, 2) if prev["close"] > 0 else 0.0
    ok20 = last["close"] >= ma20
    ok60 = last["close"] >= ma60

    freshness = meta.get("freshness", "demo" if demo else "stale")
    freshness_labels = {
        "confirmed_close": "已确认收盘",
        "intraday_live": "盘中实时观察",
        "prev_close": "仅前日收盘（盘中未确认）",
        "stale": "指数缓存过期（未确认）",
        "demo": "演示数据（不可实盘）",
    }
    freshness_label = freshness_labels.get(freshness, freshness)
    is_data_valid_for_entry = freshness in ("confirmed_close", "intraday_live") and (not demo)

    if not is_data_valid_for_entry:
        raw_level = "green" if ok20 else ("yellow" if ok60 else "red")
        light = "数据未确认"
        level = "unconfirmed"
        mode_suggest = "大盘数据未确认：暂停实盘新开仓（持仓风控照常运行）"
        advice = meta.get("reason") or "指数数据过期或为演示数据，无法确认大盘是否站稳均线，纪律禁止据此实盘开新仓。"
        entry_blocked = True
        v2_eligible = False
    elif ok20:
        raw_level = "green"
        light = "绿灯"
        level = "green"
        if freshness == "intraday_live":
            mode_suggest = "盘中绿灯观察：V2.1 / VCP（最终以 15:00 收盘确认为准）"
            advice = "盘中上证暂位于 20 日线上方（未收盘确认，14:45 仅作观察），可按纪律核对计划后谨慎执行。"
        else:
            mode_suggest = "建议策略：V2.1 低波波段 / VCP 缩量蓄势"
            advice = "上证已确认站稳 20 日线，趋势健康，可按计划仓位正常执行波段或强势回调。"
        entry_blocked = False
        v2_eligible = True
    elif ok60:
        raw_level = "yellow"
        light = "黄灯"
        level = "yellow"
        mode_suggest = "建议策略：V1 震荡模拟/轻仓观察（V2.1 需大盘绿灯）"
        advice = "上证跌破 20 日线但在 60 日线上方，属存量震荡市，V2.1 波段不具备绿灯资格，严控追高。"
        entry_blocked = False
        v2_eligible = False
    else:
        raw_level = "red"
        light = "红灯"
        level = "red"
        mode_suggest = "建议策略：全部策略防守观望（暂停实盘新开仓）"
        advice = "上证跌破 20 日与 60 日线，所有策略（V1 / V2.1 / VCP / RPS）统一进入防守状态：暂停实盘新开仓，优先管好现有持仓，仅可做模拟盘测试。"
        entry_blocked = True
        v2_eligible = False

    session = get_market_session_info(now_bj=now_bj)
    return {
        "date": last["date"],
        "close": last["close"],
        "chg_pct": chg_pct,
        "ma20": ma20,
        "ma60": ma60,
        "light": light,
        "level": level,
        "raw_level": raw_level,
        "freshness": freshness,
        "freshness_label": freshness_label,
        "freshness_reason": meta.get("reason", ""),
        "is_confirmed": bool(meta.get("is_confirmed", False)),
        "is_intraday": bool(meta.get("is_intraday", False)),
        "entry_blocked": entry_blocked,
        "v2_eligible": v2_eligible,
        "mode_suggest": mode_suggest,
        "advice": advice,
        "is_demo": demo,
        "session": session,
    }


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
    eff_cash = max(0.0, round(total_asset - used_mv, 2)) if cash_is_estimated else max(0.0, float(available_cash))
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
    breakeven = round((buy_amt + buy_fee + metrics["sell_fee_soft"]) / trial_shares, 3) if (trial_shares > 0 and buy_amt > 0) else buy_price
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
    cash_note = "可用资金按本地账户净值与持仓市值估算（未接入券商真实余额，请以券商 App 为准）。" if cash_is_estimated else ""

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
        "quote_fresh": q_fresh,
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
    engine_type = st.get("engine_type") or (strategy_id if strategy_id in BUILTIN_STRATEGY_IDS else "generic")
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
    for c in codes:
        bars, is_demo_bar = load_stock_bars(c, limit=120)
        if has_real and is_demo_bar:
            continue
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
    if not missing_fundamentals:
        for c, meta, fund, ind in analyzed:
            sector_name = fund.get("sector") or meta.get("sector", "沪深主板")
            if inc_sectors and sector_name not in inc_sectors:
                continue
            if exc_sectors and any(ex in sector_name for ex in exc_sectors):
                continue

            close = ind["close"]
            if not (params.get("min_price", 0) <= close <= params.get("max_price", 9999)):
                continue
            if min_amt > 0:
                if ind["amt20_yi"] is None or ind["amt20_yi"] < min_amt:
                    continue
            if not (params.get("min_day_chg", -20) <= ind["chg_pct"] <= params.get("max_day_chg", 20)):
                continue
            if params.get("require_above_ma60", True) and close < ind["ma60"]:
                continue
            if ind["vol20_pct"] > params.get("max_vol20_pct", 100):
                continue

            vr = ind["v_ratio"]
            if max_vr < 99.0:
                if vr is None or vr > max_vr:
                    continue

            dist_h = ind["dist_to_high_pct"]
            if min_dist > 0:
                if dist_h is None or dist_h < min_dist:
                    continue

            rps = rps_lookup.get(c, 50.0)
            if rps < params.get("min_rps", 0):
                continue

            # Strict fundamental gates: NEVER bypass when cache empty or unverified
            if need_ocf:
                ocf_v = fund.get("ocf")
                if ocf_v is None or ocf_v <= 0:
                    continue
            if need_deduct_yoy:
                yoy_v = fund.get("deduct_yoy")
                if (not fund.get("deduct_verified")) or yoy_v is None or yoy_v < min_yoy:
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
                    continue
                if not (ind["ma20"] >= ind["ma60"] * 0.98 and (near_ma or vr <= 1.05)):
                    continue
                pattern_tag = "突破后缩量回踩" if vr < 0.9 else "上升趋势回踩企稳"
                score = 70 + max(0.0, 1.2 - vr) * 20 + dist_score
            elif engine_type == "v2_slowbull":
                is_mode_a = ind["ma20"] > ind["ma60"] and near_ma and close >= ind["open"]
                hi20_p = ind.get("hi20_prev")
                is_mode_b = (hi20_p is not None) and (close > hi20_p) and (vr is not None) and (1.2 <= vr <= 2.5)
                if not (is_mode_a or is_mode_b):
                    continue
                pattern_tag = "模式A·低波回踩(主力)" if is_mode_a else "模式B·温和突破(辅)"
                score = (88 if is_mode_a else 78) - ind["vol20_pct"] * 5
            elif engine_type == "minervini_vcp":
                if ind["vcp_ratio"] > 0.85 or ind["ma20"] < ind["ma60"]:
                    continue
                pattern_tag = f"VCP 收缩比 {ind['vcp_ratio']}"
                vr_bonus = (1.0 - min(vr, 1.0)) * 20 if vr is not None else 0.0
                score = 85 + (1.0 - ind["vcp_ratio"]) * 30 + vr_bonus
            elif engine_type == "rps_leader_dip":
                # Keep RPS original rule: MA10 >= MA20 * 0.98 (do NOT alter RPS design)
                if ind["ma10"] < ind["ma20"] * 0.98:
                    continue
                pattern_tag = f"RPS {rps:.0f} 强势低吸"
                vr_bonus = max(0.0, 1.1 - vr) * 20 if vr is not None else 0.0
                score = rps * 0.8 + vr_bonus
            else:
                if not near_ma and vr_num > 1.2:
                    continue
                pattern_tag = "自定义条件命中"
                score = 70 + rps * 0.2

            pre_candidates.append((c, meta, fund, ind, rps, pattern_tag, score))

    # Step 4: Batch fetch real live turnover & float_shares for pre-candidates (never estimate!)
    live_turn_map = fetch_batch_real_turnovers([x[0] for x in pre_candidates]) if pre_candidates else {}

    # Compute current real portfolio MV once for accurate candidate risk-plan evaluation
    used_mv, _ = get_real_portfolio_exposure()
    open_real = list_trades("open", account_type="real")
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
                continue
            if not (min_turn <= real_turnover <= max_turn):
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

    save_scan_history(strategy_id, st["name"], market["date"], market["light"], top_candidates)
    return {
        "schema_version": CURRENT_PLAN_SCHEMA_VERSION,
        "strategy_id": strategy_id,
        "engine_type": engine_type,
        "strategy_name": st["name"],
        "scan_date": market["date"],
        "market_light": market["light"],
        "market_level": market["level"],
        "market_freshness": market.get("freshness", ""),
        "is_demo": demo_flag,
        "missing_fundamentals": missing_fundamentals,
        "data_warning": data_warning,
        "scanned_count": len(analyzed),
        "matched_count": len(candidates),
        "results": top_candidates,
    }
