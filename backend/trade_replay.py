"""Private, read-only FIFO execution review against raw, complete local minute sessions."""
from collections import Counter
import datetime as dt

from . import db, ledger, minute_study


def _net_at(px,qty,basis,cfg):
    gross=ledger.cents(px)*qty
    return gross-ledger.fee(gross,True,cfg)-basis


def _touch(rows, level):
    match=next((r for r in rows if r["high"]>=level),None)
    return match["time"] if match else None


def _causal_first_wave_peak(bars):
    """P1-B: Strictly causal opening first-wave local peak in 09:31-10:30 (NOT hindsight full-day high).
    Confirmed only at bar i+1 when bar i has local high >= bar i-1 and bar i+1 closes below bar i high.
    """
    am = [b for b in bars if "09:31" <= b["time"] <= "10:30"]
    for i in range(1, len(am) - 1):
        if am[i]["high"] >= am[i - 1]["high"] and am[i]["high"] > am[i + 1]["high"] and am[i + 1]["close"] < am[i]["close"]:
            return {"price": am[i]["high"], "peak_time": am[i]["time"], "confirmed_at": am[i + 1]["time"]}
    return None


def _window_touch_summary(bars, level):
    """Compare breakeven touch across opening 60m, 10:00 stabilization window, and afternoon/tail."""
    return {
        "morning_first_60m": _touch([b for b in bars if "09:31" <= b["time"] <= "10:30"], level),
        "ten_oclock_window": _touch([b for b in bars if "09:50" <= b["time"] <= "10:30"], level),
        "afternoon_tail": _touch([b for b in bars if "13:01" <= b["time"] <= "15:00"], level),
    }


def _is_limit_down_locked(bar, limit_down):
    """Conservative A-share limit-down lock check: entire 1m bar stuck at limit-down has no bid above limit."""
    if limit_down is None or limit_down <= 0:
        return False
    return float(bar["high"]) <= float(limit_down) + 1e-6 and float(bar["low"]) <= float(limit_down) + 1e-6


def _limit_down_px(prev_close, limit_pct=0.10):
    if prev_close is None or float(prev_close) <= 0:
        return None
    return round(float(prev_close) * (1.0 - float(limit_pct)), 2)


def _gap_label(pct):
    if pct is None:
        return "unknown"
    if pct > 0.5:
        return "high_open"
    if pct < -0.5:
        return "low_open"
    return "flat_open"


def _stop_fill_price(bar, stop_px, slip, limit_down=None, from_lock=False):
    """Never fill a stop-loss above bar open on a gap-down; apply conservative slippage."""
    open_p = float(bar["open"])
    if from_lock or open_p < float(stop_px) - 1e-9:
        raw = open_p - slip
    else:
        raw = min(float(stop_px), open_p) - slip
    if limit_down is not None and limit_down > 0 and open_p > limit_down:
        raw = max(limit_down, raw)
    return max(0.01, round(raw, 2))


def replay_allocation(
    row,
    days,
    day_bars,
    cfg,
    *,
    corporate=False,
    incomplete_review=False,
    hard_stop=None,
    hard_stop_source=None,
    prev_closes=None,
    limit_pct=0.10,
    sellable_qty=None,
    slippage_yuan=0.01,
):
    """Observe the three legal post-buy dates with realistic gap-down/limit-down & T+1 execution constraints."""
    r = dict(row)
    qty, basis = int(r["qty"]), int(r["cost"])
    if qty <= 0 or basis <= 0:
        raise ValueError("成交数量或成本无效")
    eff_sellable = qty if sellable_qty is None else max(0, min(qty, int(sellable_qty)))
    break_even = ledger.breakeven(qty, basis, cfg)
    actual = ledger.money(r["realized"])
    buy_px = ledger.money(r["buy_price"])
    if hard_stop is not None and float(hard_stop) > 0:
        stop_px = round(float(hard_stop), 2)
        stop_source = hard_stop_source or "frozen_lot"
        stop_assumed = stop_source == "assumed_account_default"
    else:
        stop_px = round(buy_px * (1.0 - float(cfg.get("hard_stop_pct", 7.5)) / 100.0), 2)
        stop_source = "assumed_account_default"
        stop_assumed = True
    stop_note = (
        "原交易缺少冻结硬止损记录，以下止损对照系按现行账户参数假设，不代表历史事实。"
        if stop_assumed
        else f"采用历史原始冻结保护价（来源：{stop_source}）。"
    )
    prev_close_map = dict(prev_closes or {})

    result = dict(
        code=r["code"],
        buy_date=r["buy_day"],
        sell_date=r["sell_day"],
        shares=qty,
        sellable_shares=eff_sellable,
        buy_price=buy_px,
        sell_price=ledger.money(r["sell_price"]),
        realized_net=actual,
        breakeven_estimate=break_even,
        hard_stop_ref=stop_px,
        hard_stop_source=stop_source,
        hard_stop_assumed=stop_assumed,
        hard_stop_note=stop_note,
        buy_id=r["buy_id"],
        sell_id=r["sell_id"],
        fee_basis=r.get("fee_basis"),
        status="data_insufficient",
        days=[],
        first_touch=None,
        after_sell_touch=None,
        same_day_after_sell_touch=None,
        same_day_after_sell_status="unknown",
        all_three_touch=None,
        mfe_net_estimate=None,
        mae_net_estimate=None,
        mfe_pct=None,
        mae_pct=None,
        first_barrier_outcome="data_insufficient",
        frozen_stop_triggered=None,
        early_sell_outcome="unknown",
        buy_day_intraday={
            "status": "minute_data_missing",
            "max_float_gain_pct": None,
            "max_float_loss_pct": None,
            "max_float_gain_yuan": None,
            "max_float_loss_yuan": None,
            "high_time": None,
            "low_time": None,
            "note": "缺少买入当日完整 1 分钟归档，无法验证买入当天最大浮盈/浮亏（严禁以日线伪造盘中路径）。",
        },
        rule_simulations={},
        rebound_vs_rule_note="区分「卖出后曾触及保本」与「按事先因果规则持有可获得更高扣费净收益」；已触发风险止损后的反弹不证明原卖出错误。",
    )
    if corporate or incomplete_review:
        result["status"] = "ledger_review_required"
        result["reason"] = "涉及公司行动、未核成交或非有效 T+1 成交，暂停价格路径比较"
        return result

    verified = 0
    known_first = None
    all_highs, all_lows = [], []
    seq_bars = []  # tuples of (day, bar, prev_close, limit_down)
    last_verified_close = prev_close_map.get(days[0]) if days else None
    if r.get("buy_day") in day_bars:
        buy_day_valid = minute_study.validate_day(day_bars.get(r["buy_day"], []), r["buy_day"])
        if buy_day_valid:
            if last_verified_close is None:
                last_verified_close = buy_day_valid[-1]["close"]
            # P2-11: Compute buy-day max floating gain & max floating loss (strictly after buy_clock if available)
            b_rows = buy_day_valid
            buy_clock = str(r.get("buy_clock") or "").strip()
            clock_scoped = False
            if len(buy_clock) >= 5 and ":" in buy_clock:
                try:
                    bc = dt.time.fromisoformat(buy_clock[:5])
                    b_cut = bc.hour * 60 + bc.minute
                    after_b = [b for b in buy_day_valid if int(b["time"][:2]) * 60 + int(b["time"][3:]) >= b_cut]
                    if after_b:
                        b_rows = after_b
                        clock_scoped = True
                except ValueError:
                    pass
            bd_hi = max(b["high"] for b in b_rows)
            bd_lo = min(b["low"] for b in b_rows)
            result["buy_day_intraday"] = {
                "status": "complete",
                "clock_scoped": clock_scoped,
                "max_float_gain_pct": round((bd_hi / buy_px - 1.0) * 100.0, 3) if buy_px > 0 else None,
                "max_float_loss_pct": round((bd_lo / buy_px - 1.0) * 100.0, 3) if buy_px > 0 else None,
                "max_float_gain_yuan": ledger.money(_net_at(bd_hi, qty, basis, cfg)),
                "max_float_loss_yuan": ledger.money(_net_at(bd_lo, qty, basis, cfg)),
                "high_time": next(b["time"] for b in b_rows if b["high"] == bd_hi),
                "low_time": next(b["time"] for b in b_rows if b["low"] == bd_lo),
                "note": "基于买入当日真实完整 1m 归档" + ("（自买入时刻起）" if clock_scoped else "（无买入时刻，按全日参考）"),
            }

    for i, day in enumerate(days, 1):
        bars = minute_study.validate_day(day_bars.get(day, []), day) if day else None
        if bars is None:
            result["days"].append(dict(day=day, offset=i, status="missing_or_incomplete", touch=None))
            last_verified_close = None
            continue
        verified += 1
        high = max(b["high"] for b in bars)
        low = min(b["low"] for b in bars)
        all_highs.append(high)
        all_lows.append(low)
        day_prev_close = prev_close_map.get(day)
        if day_prev_close is None and i > 1 and last_verified_close is not None:
            day_prev_close = last_verified_close
        elif day_prev_close is None and i == 1 and last_verified_close is not None:
            day_prev_close = last_verified_close
        ld_px = _limit_down_px(day_prev_close, limit_pct)
        seq_bars.extend((day, b, day_prev_close, ld_px) for b in bars)
        t = _touch(bars, break_even)
        open_p = bars[0]["open"]
        gap_vs_buy_pct = round((open_p / buy_px - 1.0) * 100.0, 3) if buy_px > 0 else None
        gap_vs_prev_close_pct = (
            round((open_p / float(day_prev_close) - 1.0) * 100.0, 3)
            if day_prev_close is not None and float(day_prev_close) > 0
            else None
        )
        gap_vs_breakeven_pct = (
            round((open_p / float(break_even) - 1.0) * 100.0, 3)
            if break_even is not None and float(break_even) > 0
            else None
        )
        gap_vs_prev_close_kind = _gap_label(gap_vs_prev_close_pct)
        gap_vs_breakeven_kind = (
            "above_breakeven" if (gap_vs_breakeven_pct is not None and gap_vs_breakeven_pct >= 0) else "below_breakeven"
        )
        limit_down_locked_bars = sum(1 for b in bars if _is_limit_down_locked(b, ld_px))
        result["days"].append(
            dict(
                day=day,
                offset=i,
                status="complete",
                open=open_p,
                close=bars[-1]["close"],
                high=high,
                low=low,
                prev_close_ref=round(float(day_prev_close), 2) if day_prev_close is not None else None,
                limit_down_ref=ld_px,
                limit_down_locked_bars=limit_down_locked_bars,
                gap_vs_prev_close_pct=gap_vs_prev_close_pct,
                gap_vs_prev_close_kind=gap_vs_prev_close_kind,
                gap_vs_breakeven_pct=gap_vs_breakeven_pct,
                gap_vs_breakeven_kind=gap_vs_breakeven_kind,
                gap_vs_buy_pct=gap_vs_buy_pct,
                gap_kind=gap_vs_prev_close_kind if gap_vs_prev_close_pct is not None else _gap_label(gap_vs_buy_pct),
                high_time=next(b["time"] for b in bars if b["high"] == high),
                first_touch_time=t,
                touch=bool(t),
                high_net_estimate=ledger.money(_net_at(high, qty, basis, cfg)),
                low_net_estimate=ledger.money(_net_at(low, qty, basis, cfg)),
                first_wave_local_peak=_causal_first_wave_peak(bars),
                window_touches=_window_touch_summary(bars, break_even),
            )
        )
        last_verified_close = bars[-1]["close"]
        if t and known_first is None and all(x["status"] == "complete" for x in result["days"]):
            known_first = f"{day} {t}"
        if day == r["sell_day"]:
            # An end-labelled minute may contain trades before the fill. Discard its
            # entire minute and the following partial minute, never infer order within a bar.
            try:
                clock = dt.time.fromisoformat(r.get("sell_clock", ""))
                cutoff = clock.hour * 60 + clock.minute + 1
                continuous = 570 <= clock.hour * 60 + clock.minute < 690 or 780 <= clock.hour * 60 + clock.minute < 900
                later = [b for b in bars if int(b["time"][:2]) * 60 + int(b["time"][3:]) > cutoff]
                if continuous and later:
                    result["same_day_after_sell_touch"] = _touch(later, break_even)
                    result["same_day_after_sell_status"] = "verified"
            except (TypeError, ValueError):
                pass
        if result["after_sell_touch"] is None and r["sell_day"] < day and t:
            # Strictly later date; not ambiguous inside an unknown sale-minute.
            result["after_sell_touch"] = f"{day} {t}"

    result["first_touch"] = known_first
    result["covered_days"] = verified
    if all_highs and all_lows:
        max_h, min_l = max(all_highs), min(all_lows)
        result["mfe_net_estimate"] = ledger.money(_net_at(max_h, qty, basis, cfg))
        result["mae_net_estimate"] = ledger.money(_net_at(min_l, qty, basis, cfg))
        result["mfe_pct"] = round((max_h / buy_px - 1.0) * 100.0, 3) if buy_px > 0 else None
        result["mae_pct"] = round((min_l / buy_px - 1.0) * 100.0, 3) if buy_px > 0 else None

    if len(days) == 3 and verified == 3:
        result["status"] = "complete"
        result["all_three_touch"] = any(x["touch"] for x in result["days"])
        # First-hit barrier order strictly across T+1..T+3 sequential completed 1m bars
        bar_outcome = "neither"
        bar_time = None
        for d_str, b, _, _ in seq_bars:
            hu = b["high"] >= break_even - 1e-9
            hl = b["low"] <= stop_px + 1e-9
            if hu and hl:
                bar_outcome, bar_time = "both_same_bar_unknown", f"{d_str} {b['time']}"
                break
            if hu:
                bar_outcome, bar_time = "hit_breakeven_first", f"{d_str} {b['time']}"
                break
            if hl:
                bar_outcome, bar_time = "hit_stop_first", f"{d_str} {b['time']}"
                break
        result["first_barrier_outcome"] = bar_outcome
        result["first_barrier_time"] = bar_time

        slip = max(0.0, float(slippage_yuan or 0.0))

        # Helper to check if a day's closing exit is blocked by limit-down lock or zero sellable shares
        def _close_exit_sim(day_idx, label):
            d_obj = result["days"][day_idx]
            day_bars_list = [(d, b, pc, ld) for d, b, pc, ld in seq_bars if d == d_obj["day"]]
            last_bar = day_bars_list[-1][1]
            last_ld = day_bars_list[-1][3]
            if eff_sellable <= 0:
                return {
                    "exit_price": None,
                    "net_pnl": None,
                    "vs_actual": None,
                    "better_than_actual": False,
                    "exit_status": "sellable_zero_blocked",
                    "note": "可卖股数为 0（如受 T+1 或冻结限制），无法卖出",
                }
            if _is_limit_down_locked(last_bar, last_ld):
                mtm = ledger.money(_net_at(last_bar["close"], qty, basis, cfg))
                return {
                    "exit_price": last_bar["close"],
                    "net_pnl": mtm,
                    "vs_actual": round(mtm - actual, 2),
                    "better_than_actual": False,
                    "exit_status": "unfillable_limit_down",
                    "limit_down_blocked": True,
                    "note": f"{label}尾盘跌停封死，无法保证成交（仅按收盘价做未成交盯市估算）",
                }
            px = max(0.01, round(d_obj["close"] - slip, 2))
            if last_ld is not None and d_obj["close"] > last_ld:
                px = max(last_ld, px)
            pnl = ledger.money(_net_at(px, qty, basis, cfg))
            return {
                "exit_price": px,
                "net_pnl": pnl,
                "vs_actual": round(pnl - actual, 2),
                "better_than_actual": pnl > actual + 0.005,
                "exit_status": "filled",
                "limit_down_blocked": False,
            }

        t1_sim = _close_exit_sim(0, "T+1")
        t3_sim = _close_exit_sim(2, "T+3")

        # Rule 2: Stop-loss or Breakeven Limit (strictly respecting gap-down below stop & limit-down lock!)
        be_fill_px = None
        be_fill_at = None
        be_exit_status = "filled"
        gap_through_stop = False
        locked_bars_count = 0
        pending_stop_exit = False

        if eff_sellable <= 0:
            be_exit_status = "sellable_zero_blocked"
            be_fill_at = "可卖股数为 0，无法卖出"
        else:
            for d_str, b, pc, ld in seq_bars:
                locked = _is_limit_down_locked(b, ld)
                if pending_stop_exit:
                    if locked:
                        locked_bars_count += 1
                        continue
                    be_fill_px = _stop_fill_price(b, stop_px, slip, limit_down=ld, from_lock=True)
                    be_fill_at = f"{d_str} {b['time']} (跌停开板后按实际开盘/滑点止损成交，此前锁仓 {locked_bars_count} 分钟)"
                    gap_through_stop = True
                    be_exit_status = "filled_after_limit_down_lock"
                    break
                if b["low"] <= stop_px + 1e-9:
                    if locked:
                        pending_stop_exit = True
                        locked_bars_count += 1
                        continue
                    be_fill_px = _stop_fill_price(b, stop_px, slip, limit_down=ld, from_lock=False)
                    if b["open"] < stop_px - 1e-9:
                        gap_through_stop = True
                        be_fill_at = f"{d_str} {b['time']} (跳空跌破硬止损，按实际开盘 {b['open']:.2f} 扣滑点成交)"
                        be_exit_status = "filled_gap_below_stop"
                    else:
                        be_fill_at = f"{d_str} {b['time']} (硬止损先触发)"
                    break
                if b["high"] >= break_even + 0.01 - 1e-9:
                    be_fill_px = break_even
                    be_fill_at = f"{d_str} {b['time']} (限价保本穿价成交估算)"
                    break
            if be_fill_px is None:
                if pending_stop_exit:
                    last_c = seq_bars[-1][1]["close"]
                    be_fill_px = last_c
                    be_exit_status = "unfillable_limit_down"
                    be_fill_at = f"{result['days'][2]['day']} 15:00 (触及止损后连续跌停封死至T+3收盘，未成交仅盯市估算)"
                    gap_through_stop = True
                elif t3_sim.get("limit_down_blocked"):
                    be_fill_px = t3_sim["exit_price"]
                    be_exit_status = "unfillable_limit_down"
                    be_fill_at = f"{result['days'][2]['day']} 15:00 (T+3尾盘跌停封死，未成交仅盯市估算)"
                else:
                    be_fill_px = t3_sim["exit_price"]
                    be_fill_at = f"{result['days'][2]['day']} 15:00 (T+3收盘退出)"

        be_rule_net = ledger.money(_net_at(be_fill_px, qty, basis, cfg)) if be_fill_px is not None else None

        # Rule 3: Causal profit-protection trailing exit (arms strictly AFTER bar closes >= breakeven*1.02)
        trail_armed = False
        trail_peak = 0.0
        trail_stop = stop_px
        trail_px = None
        trail_at = None
        trail_status = "filled"
        trail_pending = False
        trail_locked = 0
        if eff_sellable <= 0:
            trail_status = "sellable_zero_blocked"
        else:
            for d_str, b, pc, ld in seq_bars:
                locked = _is_limit_down_locked(b, ld)
                if trail_pending:
                    if locked:
                        trail_locked += 1
                        continue
                    trail_px = _stop_fill_price(b, trail_stop, slip, limit_down=ld, from_lock=True)
                    trail_at = f"{d_str} {b['time']} (跌停开板后移动止盈/止损成交)"
                    trail_status = "filled_after_limit_down_lock"
                    break
                if b["low"] <= trail_stop + 1e-9:
                    if locked:
                        trail_pending = True
                        trail_locked += 1
                        continue
                    trail_px = _stop_fill_price(b, trail_stop, slip, limit_down=ld, from_lock=False)
                    tag = "利润保护回撤触发" if trail_armed else "硬止损触发"
                    trail_at = f"{d_str} {b['time']} ({tag})"
                    if b["open"] < trail_stop - 1e-9:
                        trail_status = "filled_gap_below_stop"
                    break
                # Update trailing state ONLY after bar completes (strictly causal for NEXT bar!)
                if b["close"] >= round(break_even * 1.02, 2):
                    trail_armed = True
                    trail_peak = max(trail_peak, b["close"])
                    trail_stop = max(trail_stop, break_even, round(trail_peak * 0.99, 2))
            if trail_px is None:
                if trail_pending or t3_sim.get("limit_down_blocked"):
                    trail_px = seq_bars[-1][1]["close"]
                    trail_status = "unfillable_limit_down"
                    trail_at = f"{result['days'][2]['day']} 15:00 (跌停封死未成交，仅盯市估算)"
                else:
                    trail_px = t3_sim["exit_price"]
                    trail_at = f"{result['days'][2]['day']} 15:00 (T+3收盘退出)"
        trail_net = ledger.money(_net_at(trail_px, qty, basis, cfg)) if trail_px is not None else None

        # Rule 4: Hypothetical bounded +100 share add-on at T+1 14:45 (strictly enforcing T+1 lock on added lot!)
        addon_sim = {"triggered": False, "note": "未满足 T+1 尾盘企稳在硬止损上方且非跌停的条件，保持不加仓。"}
        d1_bars = [(d, b, pc, ld) for d, b, pc, ld in seq_bars if d == result["days"][0]["day"]]
        bar_1445 = next((item for item in d1_bars if item[1]["time"] == "14:45"), None)
        if bar_1445 and not _is_limit_down_locked(bar_1445[1], bar_1445[3]) and bar_1445[1]["close"] > stop_px and eff_sellable > 0:
            add_qty = 100
            add_px = round(bar_1445[1]["close"] + slip, 2)
            add_gross = ledger.cents(add_px) * add_qty
            add_basis = add_gross + ledger.fee(add_gross, False, cfg)
            # Base lot can exit anytime from T+2 onward; added lot is T+1 locked on T+1 and sellable from T+2 onward
            comb_qty = qty + add_qty
            comb_basis = basis + add_basis
            if t3_sim.get("exit_price") is not None:
                comb_net = ledger.money(_net_at(t3_sim["exit_price"], comb_qty, comb_basis, cfg))
                addon_sim = {
                    "triggered": True,
                    "addon_at": f"{result['days'][0]['day']} 14:45",
                    "addon_shares": add_qty,
                    "addon_price": add_px,
                    "addon_t1_unlock_day": result["days"][1]["day"],
                    "t3_close_net_pnl": comb_net,
                    "vs_no_addon_t3": round(comb_net - t3_sim["net_pnl"], 2) if t3_sim.get("net_pnl") is not None else None,
                    "exit_status": t3_sim.get("exit_status"),
                    "note": "情景假设：T+1 14:45 有限加仓100股（加仓筹码严格遵守T+1，至T+2起可卖），按T+3收盘含往返税费与滑点估算，绝不作为自动补仓建议。",
                }

        result["frozen_stop_triggered"] = bool(
            (not stop_assumed) and any(b["low"] <= stop_px + 1e-9 for _, b, _, _ in seq_bars)
        )
        t3_net_val = t3_sim.get("net_pnl")
        if r["sell_day"] < result["days"][2]["day"] and t3_net_val is not None:
            if actual > t3_net_val + 0.01:
                result["early_sell_outcome"] = "avoided_drop"
            elif t3_net_val > actual + 0.01:
                result["early_sell_outcome"] = "missed_opportunity"
            else:
                result["early_sell_outcome"] = "neutral"
        else:
            result["early_sell_outcome"] = "held_to_t3_or_later"

        result["rule_simulations"] = {
            "actual_realized_net": actual,
            "hold_t1_close": t1_sim,
            "hold_t3_close": t3_sim,
            "stop_or_breakeven_limit_t3": {
                "exit_price": be_fill_px,
                "exit_at": be_fill_at,
                "net_pnl": be_rule_net,
                "vs_actual": round(be_rule_net - actual, 2) if be_rule_net is not None else None,
                "better_than_actual": bool(be_rule_net is not None and be_exit_status not in ("unfillable_limit_down", "sellable_zero_blocked") and be_rule_net > actual + 0.005),
                "exit_status": be_exit_status,
                "gap_through_stop": gap_through_stop,
                "limit_down_locked_bars": locked_bars_count,
                "hard_stop_assumed": stop_assumed,
            },
            "causal_profit_protection_t3": {
                "exit_price": trail_px,
                "exit_at": trail_at,
                "net_pnl": trail_net,
                "vs_actual": round(trail_net - actual, 2) if trail_net is not None else None,
                "better_than_actual": bool(trail_net is not None and trail_status not in ("unfillable_limit_down", "sellable_zero_blocked") and trail_net > actual + 0.005),
                "exit_status": trail_status,
                "profit_protection_armed": trail_armed,
                "hard_stop_assumed": stop_assumed,
            },
            "hypothetical_bounded_addon_t3": addon_sim,
            "slippage_yuan_assumed": slip,
            "hard_stop_source": stop_source,
            "hard_stop_assumed": stop_assumed,
            "caveat": "情景对照基于固定因果规则+保守滑点+往返税费，已纳入跳空破止损按实际开盘成交与跌停封死不可成交约束；未含真实逐笔盘口深度，仅作事后复盘参考。",
        }
    elif any(x.get("touch") is True for x in result["days"]):
        result["observed_touch_partial"] = True
    return result


def review(*, limit=100, account_type="real", now=None, since_date="2026-12-15"):
    if account_type not in ("real", "paper"):
        raise ValueError("账本类型无效")
    limit = min(200, max(1, int(limit)))
    now = now or ledger.now_beijing()
    today = now.date().isoformat()
    cfg = db.get_settings()["account"]
    out = []
    with db.get_conn() as c:
        # Single read snapshot; no network, writes, or schema changes.
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        has_trades = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trades'").fetchone())
        if has_trades:
            sales_sql = """SELECT a.buy_id,a.sell_id,a.qty,a.cost,a.realized,a.closed_id,
                   b.code,b.day AS buy_day,b.clock AS buy_clock,b.price AS buy_price,b.basis AS fee_basis,b.legacy_id AS buy_legacy_id,
                   s.day AS sell_day,s.clock AS sell_clock,s.price AS sell_price,b.account,b.account_type,
                   t.hard_stop AS frozen_hard_stop, t.soft_stop AS frozen_soft_stop
            FROM allocations a
            JOIN current_fills b ON b.id=a.buy_id
            JOIN current_fills s ON s.id=a.sell_id
            LEFT JOIN trades t ON t.id=b.legacy_id
            WHERE b.account_type=? AND b.side='buy' AND s.side='sell'
             AND b.account=s.account AND b.code=s.code AND b.account_type=s.account_type
            ORDER BY b.day DESC,a.sell_id DESC,a.buy_id DESC LIMIT ?"""
        else:
            sales_sql = """SELECT a.buy_id,a.sell_id,a.qty,a.cost,a.realized,a.closed_id,
                   b.code,b.day AS buy_day,b.clock AS buy_clock,b.price AS buy_price,b.basis AS fee_basis,b.legacy_id AS buy_legacy_id,
                   s.day AS sell_day,s.clock AS sell_clock,s.price AS sell_price,b.account,b.account_type,
                   NULL AS frozen_hard_stop, NULL AS frozen_soft_stop
            FROM allocations a
            JOIN current_fills b ON b.id=a.buy_id
            JOIN current_fills s ON s.id=a.sell_id
            WHERE b.account_type=? AND b.side='buy' AND s.side='sell'
             AND b.account=s.account AND b.code=s.code AND b.account_type=s.account_type
            ORDER BY b.day DESC,a.sell_id DESC,a.buy_id DESC LIMIT ?"""
        sales = [dict(r) for r in c.execute(sales_sql, (account_type, limit))]
        has_minutes = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='minute_bars'").fetchone())
        has_plans = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_plan_versions'").fetchone())
        cache = {}
        daily_close_cache = {}
        daily_bars_cache = {}
        for row in sales:
            days = []
            last = row["buy_day"]
            for _ in range(3):
                last = ledger.next_day(last) if last and ledger.trading(last) else None
                days.append(last)
            end = max([d for d in days if d] or [row["sell_day"]])
            corp = bool(
                c.execute(
                    """SELECT 1 FROM corporate_actions
                WHERE account_type=? AND account=? AND code=? AND day BETWEEN ? AND ? LIMIT 1""",
                    (account_type, row["account"], row["code"], row["buy_day"], end),
                ).fetchone()
            )
            unsolved = bool(
                c.execute(
                    """SELECT 1 FROM ledger_review WHERE resolved=0 AND
                trade_id IN (SELECT legacy_id FROM current_fills WHERE id IN (?,?)) LIMIT 1""",
                    (row["buy_id"], row["sell_id"]),
                ).fetchone()
            )
            invalid = (
                unsolved
                or not ledger.trading(row["buy_day"])
                or not ledger.trading(row["sell_day"])
                or row["sell_day"] <= row["buy_day"]
            )
            orig_stop = None
            orig_stop_source = None
            if row.get("frozen_hard_stop") is not None and float(row["frozen_hard_stop"]) > 0:
                orig_stop = float(row["frozen_hard_stop"])
                orig_stop_source = "frozen_lot"
            elif has_plans:
                plan_row = c.execute(
                    """SELECT hard_stop FROM trade_plan_versions
                       WHERE code=? AND trade_date=? AND hard_stop IS NOT NULL AND hard_stop > 0
                       ORDER BY version ASC LIMIT 1""",
                    (row["code"], row["buy_day"]),
                ).fetchone()
                if plan_row and plan_row["hard_stop"]:
                    orig_stop = ledger.money(plan_row["hard_stop"])
                    orig_stop_source = "frozen_plan"

            data = {}
            for day in [row["buy_day"], *days]:
                if not day or day > today or (day == today and (now.hour, now.minute) < (15, 5)) or not has_minutes:
                    continue
                key = (row["code"], day)
                if key not in cache:
                    cache[key] = [
                        dict(r)
                        for r in c.execute(
                            """SELECT minute_time AS time,open,high,low,close,complete,source,trade_date,bar_kind
                        FROM minute_bars WHERE code=? AND trade_date=? AND bar_kind='minute_ohlc'""",
                            key,
                        )
                        if r["time"] in minute_study.MINUTE_SET
                    ]
                data[day] = cache[key]

            code_str = row["code"]
            if code_str not in daily_close_cache:
                daily_close_cache[code_str] = {}
                daily_bars_cache[code_str] = []
                try:
                    from . import market_data
                    d_bars, is_demo = market_data.load_stock_bars(code_str)
                    if not is_demo and d_bars:
                        daily_bars_cache[code_str] = list(d_bars)
                        for idx_b in range(1, len(d_bars)):
                            daily_close_cache[code_str][str(d_bars[idx_b]["date"])[:10]] = float(d_bars[idx_b - 1]["close"])
                except Exception:
                    pass
            prev_closes = {d: daily_close_cache[code_str][d] for d in days if d and d in daily_close_cache[code_str]}

            rep = replay_allocation(
                row,
                days,
                data,
                cfg,
                corporate=corp,
                incomplete_review=invalid,
                hard_stop=orig_stop,
                hard_stop_source=orig_stop_source,
                prev_closes=prev_closes,
            )
            # P1-09: Pre-buy A/B case classification + post-sell path + plan execution diagnosis (strictly causal!)
            rep["case_analysis"] = _analyze_personal_trade_case(
                row, rep, daily_bars_cache.get(code_str) or [], data.get(row["buy_day"]) or [], cfg
            )
            out.append(rep)
    complete = [r for r in out if r["status"] == "complete"]
    touched = sum(r["all_three_touch"] is True for r in complete)
    assumed_stop_count = sum(1 for r in out if r.get("hard_stop_assumed"))
    personal_summary = build_personal_diagnostics(out, cfg=cfg, since_date=since_date)
    return dict(
        account_type=account_type,
        since_date=since_date,
        allocation_count=len(out),
        complete_count=len(complete),
        incomplete_count=len(out) - len(complete),
        assumed_stop_count=assumed_stop_count,
        touch_count=touched,
        touch_rate=None if not complete else touched / len(complete),
        independent_buy_dates=len({r["buy_date"] for r in complete}),
        distinct_buys=len({r["buy_id"] for r in complete}),
        status_counts=dict(Counter(r["status"] for r in out)),
        personal_summary=personal_summary,
        rows=out,
        note="同一买入被分批卖出时可有多条 FIFO 分配，不能当独立交易样本。仅统计买入次日起连续三个已归档完整交易日；高低开分别计算「相对昨收」与「相对扣费保本价」；原硬止损缺失时已显式标注为现行参数假设。止损仿真已约束跳空破止损按开盘扣滑点、跌停封死不假定成交。",
    )


PERSONAL_TRADE_TYPES = {
    "type_a_trade": "A型交易（上涨趋势五日低点回踩）",
    "type_b_trade": "B型交易（调整后五日低点企稳修复）",
    "unconfirmed_stabilization_trade": "未确认企稳交易",
    "chase_high_trade": "追涨交易（远离前5日低点 > 6%）",
    "trend_broken_trade": "结构破坏交易（跌破L5或空头破位）",
    "unclassifiable_trade": "无法分类交易（缺历史数据或口径不全）",
}


def _analyze_personal_trade_case(
    raw_row: dict,
    replay_row: dict,
    daily_bars: list[dict],
    buy_day_m1: list[dict],
    cfg: dict,
) -> dict:
    """P1-09: Strictly causal pre-buy A/B trade attribution, post-sell path, and plan execution check.
    NEVER fabricates buy time or pre-buy stabilization when local minute history or clock is missing!
    """
    from . import v1_research_chain as v1r

    buy_day = str(raw_row.get("buy_day") or "")[:10]
    sell_day = str(raw_row.get("sell_day") or "")[:10]
    buy_px = float(replay_row.get("buy_price") or 0.0)
    sell_px = float(replay_row.get("sell_price") or 0.0)
    buy_clock = str(raw_row.get("buy_clock") or "").strip()

    pre_bars = [b for b in (daily_bars or []) if str(b.get("date") or "")[:10] < buy_day]
    post_sell_bars = [b for b in (daily_bars or []) if str(b.get("date") or "")[:10] > sell_day][:3]
    post_sell_path = [
        {
            "date": str(b.get("date") or "")[:10],
            "close": round(float(b.get("close") or 0.0), 2),
            "high": round(float(b.get("high") or 0.0), 2),
            "low": round(float(b.get("low") or 0.0), 2),
            "chg_vs_sell_pct": round((float(b.get("close") or 0.0) / sell_px - 1.0) * 100.0, 2) if sell_px > 0 else None,
        }
        for b in post_sell_bars
    ]

    # Check whether we actually have real pre-buy 1m bars AND a real buy clock
    has_clock = len(buy_clock) >= 5 and ":" in buy_clock
    pre_m1_stab = "missing_clock_or_minutes"
    pre_m1_note = "缺少精确买入时刻或买入前真实 1 分钟归档，严禁事后假定买入前已出现企稳信号。"
    if has_clock and buy_day_m1:
        pre_m1 = [b for b in buy_day_m1 if str(b.get("time") or "")[:5] < buy_clock[:5]]
        if len(pre_m1) >= 3:
            tail3 = sorted(pre_m1, key=lambda x: str(x["time"]))[-3:]
            if float(tail3[0]["low"]) <= float(tail3[1]["low"]) + 1e-9 and float(tail3[1]["low"]) <= float(tail3[2]["low"]) + 1e-9 and float(tail3[-1]["close"]) >= float(tail3[0]["close"]):
                pre_m1_stab = "pre_buy_m1_stabilized"
                pre_m1_note = f"买入前({tail3[0]['time']}~{tail3[-1]['time']})存在连续3根1m低点不降且收阳结构"
            else:
                pre_m1_stab = "pre_buy_m1_not_stabilized"
                pre_m1_note = f"买入前({tail3[0]['time']}~{tail3[-1]['time']})1m结构尚未确认企稳"

    # Evaluate pre-buy daily features strictly on bars < buy_day (anchored to actual buy_px)
    if len(pre_bars) < 23 or buy_px <= 0:
        return {
            "personal_trade_type": "unclassifiable_trade",
            "personal_trade_type_label": PERSONAL_TRADE_TYPES["unclassifiable_trade"],
            "pre_buy_ab_type": "insufficient_evidence",
            "pre_buy_ab_label": "证据不足（买入前历史日线不足23根）",
            "pre_buy_l5": None,
            "pre_buy_l5_date": "",
            "buy_dist_to_l5_pct": None,
            "pre_buy_trend_intact": None,
            "pre_buy_stabilization_status": pre_m1_stab,
            "pre_buy_stabilization_note": pre_m1_note,
            "post_sell_path": post_sell_path,
            "plan_execution_notes": ["缺少足够买入前日线，无法归类A/B形态，不编造结论。"],
        }

    pseudo_q = {
        "price": buy_px,
        "date": buy_day,
        "time": f"{buy_clock[:5]}:00" if has_clock else "10:00:00",
        "is_demo": False,
    }
    feat = v1r.compute_v1_5d_low_features(pre_bars, today_quote=pseudo_q, require_fresh_quote=False)
    ab_c = feat.get("ab_classification") or {}
    ab_code = str(ab_c.get("ab_type") or "insufficient_evidence")
    d5_buy = feat.get("d5_pct")

    # Map into the 6 personal attribution categories
    if ab_code == "trend_broken" or feat.get("broken_l5"):
        pt_code = "trend_broken_trade"
    elif d5_buy is not None and float(d5_buy) > 6.0:
        pt_code = "chase_high_trade"
    elif ab_code == "type_a_uptrend_pullback":
        pt_code = "unconfirmed_stabilization_trade" if pre_m1_stab == "pre_buy_m1_not_stabilized" else "type_a_trade"
    elif ab_code == "type_b_post_correction_repair":
        pt_code = "unconfirmed_stabilization_trade" if pre_m1_stab == "pre_buy_m1_not_stabilized" else "type_b_trade"
    elif ab_code == "mixed_pattern":
        pt_code = "unconfirmed_stabilization_trade"
    else:
        pt_code = "unclassifiable_trade"

    exec_notes: list[str] = []
    max_r = float((cfg or {}).get("max_risk_yuan") or 500.0)
    stp = float(replay_row.get("hard_stop_ref") or 0.0)
    qty = int(replay_row.get("shares") or 0)
    if stp > 0 and qty > 0 and (buy_px - stp) * qty > max_r + 1e-6:
        exec_notes.append(f"初始硬止损敞口约 {(buy_px - stp) * qty:.0f} 元，超出单笔预算 {max_r:.0f} 元")
    if replay_row.get("hard_stop_assumed"):
        exec_notes.append("原交易未留存冻结硬止损计划（按账户默认参数假设对照）")
    if post_sell_path:
        max_after = max(x["high"] for x in post_sell_path)
        min_after = min(x["low"] for x in post_sell_path)
        if sell_px > 0 and max_after >= sell_px * 1.02:
            exec_notes.append(f"卖出后3日最高触及 {max_after:.2f}（较卖价 +{(max_after/sell_px-1)*100:.2f}%）")
        elif sell_px > 0 and min_after <= sell_px * 0.98:
            exec_notes.append(f"卖出后3日最低回落至 {min_after:.2f}（提前规避 {(min_after/sell_px-1)*100:.2f}% 回撤）")

    return {
        "personal_trade_type": pt_code,
        "personal_trade_type_label": PERSONAL_TRADE_TYPES[pt_code],
        "pre_buy_ab_type": ab_code,
        "pre_buy_ab_label": ab_c.get("ab_label") or "",
        "pre_buy_l5": feat.get("prior_l5"),
        "pre_buy_l5_date": feat.get("prior_l5_date") or "",
        "buy_dist_to_l5_pct": d5_buy,
        "pre_buy_support": feat.get("recent_support"),
        "pre_buy_trend_intact": bool(feat.get("ma20_sustained_up") and feat.get("swing_structure_status") in ("higher_high_higher_low", "higher_low_intact")),
        "pre_buy_stabilization_status": pre_m1_stab,
        "pre_buy_stabilization_note": pre_m1_note,
        "post_sell_path": post_sell_path,
        "plan_execution_notes": exec_notes,
    }


def build_personal_diagnostics(rows: list[dict], *, cfg: dict | None = None, since_date: str = "2026-12-15") -> dict:
    """§8 & P1-09 & P2-11: Summarize personal real-trade patterns strictly from local/imported FIFO rows.
    Includes 6-type personal A/B attribution and explicit small-sample disclaimer.
    """
    scoped = [r for r in rows if not since_date or str(r.get("buy_day") or r.get("buy_date") or "") >= since_date]
    complete = [r for r in scoped if r.get("status") == "complete"]
    max_risk_budget = float((cfg or {}).get("max_risk_yuan") or 500.0)

    all_n = len(scoped)
    all_net = round(sum(float(r.get("realized_net") or 0.0) for r in scoped), 2) if scoped else 0.0
    assumed_stops = sum(1 for r in scoped if r.get("hard_stop_assumed"))
    frozen_plan_matched = sum(1 for r in scoped if not r.get("hard_stop_assumed"))
    risk_over_budget = 0
    est_fees_total = 0.0
    gross_profit_sum = 0.0

    # P1-09: 6-type personal attribution across ALL closed allocations in window (wins AND losses!)
    attr_buckets: dict[str, list[dict]] = {k: [] for k in PERSONAL_TRADE_TYPES}
    for r in scoped:
        qty = int(r.get("shares") or 0)
        bpx = float(r.get("buy_price") or 0.0)
        spx = float(r.get("sell_price") or 0.0)
        stp = float(r.get("hard_stop_ref") or 0.0)
        if qty > 0 and bpx > 0:
            gross_b = qty * bpx
            gross_s = qty * spx
            if gross_s > gross_b:
                gross_profit_sum += (gross_s - gross_b)
            est_fees_total += max(5.0, gross_b * 0.00025) + max(5.0, gross_s * 0.00025) + gross_s * 0.0005 + (gross_b + gross_s) * 0.00001
            if stp > 0 and (bpx - stp) * qty > max_risk_budget + 1e-6:
                risk_over_budget += 1
        pt = str((r.get("case_analysis") or {}).get("personal_trade_type") or "unclassifiable_trade")
        attr_buckets.setdefault(pt, []).append(r)

    personal_attribution_by_type = {}
    for pt_k, pt_lbl in PERSONAL_TRADE_TYPES.items():
        items = attr_buckets.get(pt_k) or []
        cnt = len(items)
        net_s = round(sum(float(x.get("realized_net") or 0.0) for x in items), 2)
        win_c = sum(1 for x in items if float(x.get("realized_net") or 0.0) > 0)
        loss_c = sum(1 for x in items if float(x.get("realized_net") or 0.0) < 0)
        personal_attribution_by_type[pt_k] = {
            "label": pt_lbl,
            "count": cnt,
            "win_count": win_c,
            "loss_count": loss_c,
            "win_rate_pct": round(100.0 * win_c / cnt, 1) if cnt > 0 else None,
            "realized_net_sum": net_s,
            "sample_sufficient": cnt >= 20,
            "sample_note": "样本充足" if cnt >= 20 else f"样本量不足（仅 {cnt} 笔，严禁过早判定该类打法优劣）",
        }

    fee_to_gross_profit_pct = round(est_fees_total / gross_profit_sum * 100.0, 2) if gross_profit_sum > 0 else None
    bd_avail = sum(1 for r in scoped if (r.get("buy_day_intraday") or {}).get("status") == "complete")
    bd_miss = all_n - bd_avail

    if not complete:
        return {
            "status": "data_insufficient",
            "since_date": since_date,
            "total_allocations_in_window": all_n,
            "complete_allocations": 0,
            "actual_realized_net_sum": all_net,
            "estimated_fee_drag_yuan": round(est_fees_total, 2),
            "fee_to_gross_profit_pct": fee_to_gross_profit_pct,
            "buy_day_minute_available_count": bd_avail,
            "buy_day_minute_missing_count": bd_miss,
            "frozen_plan_matched_count": frozen_plan_matched,
            "missing_stop_record_count": assumed_stops,
            "risk_budget_exceeded_count": risk_over_budget,
            "personal_attribution_by_type": personal_attribution_by_type,
            "sample_warning": "样本量不足（严禁仅凭少量盈利或亏损个例判定打法优劣）" if all_n < 20 else "",
            "note": (
                f"自 {since_date} 起检测到 {all_n} 笔已平仓分配，但尚无满足完整三日分钟归档的记录；"
                "已如实标注历史分钟缺失，绝不编造交割单或盘中路径。请在本机导入脱敏交割单并持续归档真实分钟后复盘。"
                if all_n > 0
                else f"当前账本自 {since_date} 起尚无已平仓真实交割记录；请在本机导入申万宏源脱敏交割单后再进行个人交易规律诊断，绝不虚构数据。"
            ),
            "improvement_directions": [],
        }
    n = len(complete)
    actual_net = round(sum(float(r.get("realized_net") or 0.0) for r in complete), 2)
    wins = sum(1 for r in complete if float(r.get("realized_net") or 0.0) > 0)
    mfe_vals = [float(r["mfe_pct"]) for r in complete if r.get("mfe_pct") is not None]
    mae_vals = [float(r["mae_pct"]) for r in complete if r.get("mae_pct") is not None]
    touch_be = sum(1 for r in complete if r.get("all_three_touch") is True)
    rebound_after_exit = sum(
        1 for r in complete if r.get("after_sell_touch") or r.get("same_day_after_sell_touch")
    )
    premature_exits = sum(
        1
        for r in complete
        if float(r.get("realized_net") or 0.0) < 0
        and r.get("first_barrier_outcome") == "hit_breakeven_first"
        and (r.get("after_sell_touch") or r.get("same_day_after_sell_touch"))
    )
    early_avoided_drop = sum(1 for r in complete if r.get("early_sell_outcome") == "avoided_drop")
    early_missed_opp = sum(1 for r in complete if r.get("early_sell_outcome") == "missed_opportunity")
    frozen_stop_hit_cnt = sum(1 for r in complete if r.get("frozen_stop_triggered") is True)
    first_wave_cnt = sum(
        1 for r in complete if any((d.get("first_wave_local_peak") is not None) for d in (r.get("days") or []))
    )
    ten_oclock_cnt = sum(
        1 for r in complete if any(((d.get("window_touches") or {}).get("ten_oclock_window") is not None) for d in (r.get("days") or []))
    )
    gap_dist = Counter(
        (r.get("days") or [{}])[0].get("gap_vs_prev_close_kind", "unknown") for r in complete
    )

    t1_sum = round(sum(float((r.get("rule_simulations") or {}).get("hold_t1_close", {}).get("net_pnl") or 0.0) for r in complete), 2)
    be_rule_sum = round(sum(float((r.get("rule_simulations") or {}).get("stop_or_breakeven_limit_t3", {}).get("net_pnl") or 0.0) for r in complete), 2)
    trail_sum = round(sum(float((r.get("rule_simulations") or {}).get("causal_profit_protection_t3", {}).get("net_pnl") or 0.0) for r in complete), 2)
    addon_diffs = [
        float((r.get("rule_simulations") or {}).get("hypothetical_bounded_addon_t3", {}).get("vs_no_addon_t3"))
        for r in complete
        if (r.get("rule_simulations") or {}).get("hypothetical_bounded_addon_t3", {}).get("triggered")
        and (r.get("rule_simulations") or {}).get("hypothetical_bounded_addon_t3", {}).get("vs_no_addon_t3") is not None
    ]
    wrong_addon_cnt = sum(1 for d in addon_diffs if d < 0)
    addon_only_lowered_avg = sum(
        1
        for r in complete
        if (r.get("rule_simulations") or {}).get("hypothetical_bounded_addon_t3", {}).get("triggered")
        and float((r.get("rule_simulations") or {}).get("hypothetical_bounded_addon_t3", {}).get("addon_price") or 9e9) < float(r.get("buy_price") or 0.0)
        and float((r.get("rule_simulations") or {}).get("hypothetical_bounded_addon_t3", {}).get("vs_no_addon_t3") or 0.0) <= 0.0
    )
    dirs = []
    if premature_exits > 0:
        dirs.append(f"存在 {premature_exits}/{n} 笔亏损卖出后先触保本（未先破硬止损）的过早卖出样本，可结合因果保本/利润保护规则复核。")
    if early_avoided_drop > 0 or early_missed_opp > 0:
        dirs.append(f"早于 T+3 卖出对照：避开后续下跌 {early_avoided_drop} 笔 vs 错失后续上涨 {early_missed_opp} 笔。")
    if be_rule_sum > actual_net + 1.0:
        dirs.append(f"预设因果保本/止损规则合计 {be_rule_sum:.2f} 元优于实际 {actual_net:.2f} 元，说明退出纪律比主观盘中情绪更稳。")
    if risk_over_budget > 0:
        dirs.append(f"有 {risk_over_budget}/{all_n} 笔初始硬止损敞口超过账户单笔风险预算({max_risk_budget:.0f}元)，需先收紧仓位再谈补仓。")
    if addon_diffs and sum(addon_diffs) < 0:
        dirs.append(f"有限补仓情景较不补仓合计 {sum(addon_diffs):+.2f} 元（{wrong_addon_cnt}/{len(addon_diffs)} 笔恶化，{addon_only_lowered_avg} 笔仅摊低均价未改善净收益），严禁因下跌摊薄盲目补仓。")
    if not dirs:
        dirs.append("当前样本量较小，建议继续按统一策略记录实盘与模拟盘交割单并保持分钟归档完整。")
    return {
        "status": "ok",
        "since_date": since_date,
        "total_allocations_in_window": all_n,
        "complete_allocations": n,
        "actual_realized_net_sum": actual_net,
        "estimated_fee_drag_yuan": round(est_fees_total, 2),
        "fee_to_gross_profit_pct": fee_to_gross_profit_pct,
        "buy_day_minute_available_count": bd_avail,
        "buy_day_minute_missing_count": bd_miss,
        "actual_win_rate": round(wins / n, 4),
        "selection_quality_touch_be_rate": round(touch_be / n, 4),
        "t1_gap_distribution": dict(gap_dist),
        "first_wave_peak_observed_count": first_wave_cnt,
        "ten_oclock_stabilization_touch_count": ten_oclock_cnt,
        "rebound_after_exit_count": rebound_after_exit,
        "early_sell_avoided_drop_count": early_avoided_drop,
        "early_sell_missed_opportunity_count": early_missed_opp,
        "frozen_stop_triggered_count": frozen_stop_hit_cnt,
        "frozen_plan_matched_count": frozen_plan_matched,
        "missing_stop_record_count": assumed_stops,
        "risk_budget_exceeded_count": risk_over_budget,
        "mean_mfe_pct": round(sum(mfe_vals) / len(mfe_vals), 3) if mfe_vals else None,
        "mean_mae_pct": round(sum(mae_vals) / len(mae_vals), 3) if mae_vals else None,
        "premature_exit_count": premature_exits,
        "personal_attribution_by_type": personal_attribution_by_type,
        "sample_warning": "样本量不足（严禁仅凭少量盈利或亏损个例判定打法优劣）" if all_n < 20 else "",
        "rule_comparison_net_sum": {
            "actual": actual_net,
            "hold_t1_close": t1_sum,
            "stop_or_breakeven_limit_t3": be_rule_sum,
            "causal_profit_protection_t3": trail_sum,
        },
        "addon_vs_no_addon_sum": round(sum(addon_diffs), 2) if addon_diffs else None,
        "addon_triggered_count": len(addon_diffs),
        "wrong_addon_count": wrong_addon_cnt,
        "addon_only_lowered_avg_cost_count": addon_only_lowered_avg,
        "improvement_directions": dirs,
    }
