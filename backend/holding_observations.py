"""Opt-in descriptive holding observations. No order, plan, or quota mutation."""
import datetime as dt
import math
from typing import Any
from . import ledger, minute_study, rolling_forecast

def valid_px(x):
    try:
        x=float(x)
        return x if math.isfinite(x) and x>=.01 else None
    except (TypeError,ValueError):
        return None

def exit_observations(trade,bid,previous_bid,peak,cfg,*,locked=False):
    """Use bid rather than last trade; exclude the buy-day/T+1 observation."""
    bid=valid_px(bid)
    hard=valid_px(trade.get("hard_stop"))
    soft=valid_px(trade.get("soft_stop"))
    if locked or not bid or not hard or not soft or bid<=max(hard,soft):
        return []
    qty=int(trade["shares"])
    if qty<=0 or trade.get("buy_fee") is None:
        return []
    basis=ledger.cents(trade["buy_price"])*qty+ledger.cents(trade["buy_fee"])
    level=ledger.breakeven(qty,basis,cfg)
    old=valid_px(previous_bid)
    peak=valid_px(peak)
    events=[]
    if old and old<level<=bid:
        events.append(("holding_cost_recovered","持仓回本观察",f"买一 {bid:.2f} 已从估算净保本价下方回到 {level:.2f} 以上。"))
    if peak and old and peak>=level*1.01 and bid>=level and bid<=peak*.9925<old:
        events.append(("holding_peak_retreat","持仓冲高回落观察",f"今日已观测峰值 {peak:.2f}，买一 {bid:.2f} 回落超过0.75%，仍不低于估算保本 {level:.2f}。"))
    return events

def stabilization(bars,now,bid,ask):
    """Require six consecutive completed real same-session bars with verified volume units."""
    bid,ask=valid_px(bid),valid_px(ask)
    if not bid or not ask or ask<bid or len(bars)<6:
        return None
    day=now.date().isoformat()
    end=now.strftime("%H:%M")
    eligible=[b for b in bars if b.get("time","")<=end]
    rows=eligible[-6:]
    if len(rows)!=6:
        return None
    times=[b.get("time") for b in rows]
    if not any(all(t in s for t in times) and list(s[s.index(times[0]):s.index(times[0])+6])==times for s in minute_study.MINUTES_BY_SESSION):
        return None
    stamp=dt.datetime.combine(now.date(),dt.time.fromisoformat(times[-1]),tzinfo=now.tzinfo)
    if not 0<=(now-stamp).total_seconds()<=90:
        return None
    for b in rows:
        if b.get("complete")!=1 or b.get("source")!=minute_study.SOURCE or b.get("trade_date")!=day or b.get("is_demo"):
            return None
        values=[valid_px(b.get(k)) for k in ("open","high","low","close")]
        if not all(values) or not values[2]<=min(values[0],values[3])<=max(values[0],values[3])<=values[1]:
            return None
    closes=[float(b["close"]) for b in rows]
    lows=[float(b["low"]) for b in rows]
    if not (closes[-3]<closes[-2]<closes[-1] and lows[-3]<=lows[-2]<=lows[-1] and
            closes[-1]>=min(lows[:3])+.01-1e-9 and bid>=closes[-1] and ask<=closes[-1]*1.003):
        return None
    v=rolling_forecast.compute_vwap_verified(rows,volume_in_lots=False)
    if v["status"]!="verified" or closes[-1]<v["vwap"]:
        return None
    return {"vwap":v["vwap"],"last_close":closes[-1],"ask":ask,"last_minute":times[-1]}


def _weighted_quantile(pairs: list[tuple[float, float]], q: float) -> float:
    """Weighted quantile on sorted (value, weight) pairs."""
    if not pairs:
        return 0.0
    pairs_s = sorted(pairs, key=lambda x: x[0])
    total_w = sum(w for _, w in pairs_s)
    if total_w <= 0:
        return pairs_s[len(pairs_s) // 2][0]
    target = max(0.0, min(1.0, q)) * total_w
    acc = 0.0
    for val, w in pairs_s:
        acc += w
        if acc >= target:
            return val
    return pairs_s[-1][0]


def compute_future_t1_t3_distribution(
    daily_bars: list[dict],
    *,
    ref_price: float | None = None,
    as_of_date: str | None = None,
    anchor_trading_day: str | None = None,
    breakeven_ref: float | None = None,
    hard_stop_ref: float | None = None,
    target_ref: float | None = None,
    is_demo_daily: bool = False,
    min_samples: int = 30,
) -> dict:
    """P0-6 & v1.10.4 Item #12: Genuine causal future T+1 / T+2 / T+3 trading-day conditional price distribution.

    - Strictly distinct from today's remaining session and intraday V0/V1/V2!
    - Steps future target dates strictly AFTER `max(last_completed_date, anchor_trading_day)` so
      intraday T+1 NEVER mistakenly points to today!
    - Uses ONLY strictly completed daily bars <= as_of_date where t+3 is already 100% realized.
    - Returns explicit `data_insufficient` / unknown when real completed samples < min_samples; NEVER fabricates probabilities.
    """
    if is_demo_daily:
        return {
            "status": "data_insufficient",
            "reason": "拒绝演示日线数据生成未来三日条件分布",
            "horizons": {"T+1": None, "T+2": None, "T+3": None},
            "model_status": "empirical_uncalibrated_research",
        }
    clean = []
    for b in daily_bars or []:
        if b.get("is_demo") or b.get("confirmed_close") is False:
            continue
        d = str(b.get("date") or "")[:10]
        if not d:
            continue
        if as_of_date and d > as_of_date:
            continue
        o, h, l, c = (valid_px(b.get(k)) for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c) or not (l <= min(o, c) <= max(o, c) <= h):
            continue
        clean.append({"date": d, "open": o, "high": h, "low": l, "close": c})
    clean.sort(key=lambda x: x["date"])
    dedup = []
    for b in clean:
        if not dedup or dedup[-1]["date"] != b["date"]:
            dedup.append(b)
    clean = dedup

    if len(clean) < 20 + min_samples + 3:
        return {
            "status": "data_insufficient",
            "reason": f"已完成历史日线样本不足（当前 {len(clean)} 根，至少需 {20 + min_samples + 3} 根以保证 ≥{min_samples} 个完整 T+3 条件样本）",
            "sample_count": max(0, len(clean) - 23),
            "data_as_of": clean[-1]["date"] if clean else None,
            "horizons": {"T+1": None, "T+2": None, "T+3": None},
            "barrier_empirical": {"status": "unknown", "reason": "样本不足，不输出概率"},
            "model_status": "empirical_uncalibrated_research",
            "note": "数据不足时显示未知，绝不用当日 V0/V1/V2 冒充未来三日预测，绝不编造概率。",
        }

    closes = [b["close"] for b in clean]
    highs = [b["high"] for b in clean]
    lows = [b["low"] for b in clean]

    def _state(idx: int) -> tuple[float, float, float]:
        c = closes[idx]
        ma20 = sum(closes[idx - 19 : idx + 1]) / 20.0
        bias20 = (c / ma20 - 1.0) if ma20 > 0 else 0.0
        ret5 = math.log(c / closes[idx - 5]) if closes[idx - 5] > 0 else 0.0
        trs = [max(highs[j] - lows[j], abs(highs[j] - closes[j - 1]), abs(lows[j] - closes[j - 1])) for j in range(idx - 13, idx + 1)]
        atrp = (sum(trs) / len(trs)) / c if c > 0 else 0.02
        return (ret5, bias20, atrp)

    cur_idx = len(clean) - 1
    cur_state = _state(cur_idx)
    p0 = valid_px(ref_price) or closes[cur_idx]
    last_date = clean[cur_idx]["date"]

    hist_states = [(i, _state(i)) for i in range(20, cur_idx - 2)]
    means = [sum(st[j] for _, st in hist_states) / len(hist_states) for j in range(3)]
    stds = [
        max(1e-6, math.sqrt(sum((st[j] - means[j]) ** 2 for _, st in hist_states) / len(hist_states)))
        for j in range(3)
    ]
    z_cur = [(cur_state[j] - means[j]) / stds[j] for j in range(3)]

    scored = []
    for i, st in hist_states:
        z_i = [(st[j] - means[j]) / stds[j] for j in range(3)]
        dist = math.sqrt(sum((z_cur[j] - z_i[j]) ** 2 for j in range(3)))
        w = math.exp(-0.5 * dist)
        scored.append((dist, w, i))
    scored.sort(key=lambda x: x[0])
    top = scored[: min(60, len(scored))]
    w_sum = sum(w for _, w, _ in top)
    w_sq = sum(w * w for _, w, _ in top)
    ess = round((w_sum * w_sum) / w_sq, 2) if w_sq > 0 else 0.0

    # Fix v1.10.4 Item #12: anchor future trading days strictly AFTER today (if today is a trading day)!
    anchor = last_date
    if anchor_trading_day and anchor_trading_day > last_date:
        anchor = anchor_trading_day
    t_dates = []
    d_cursor = anchor
    for _ in range(3):
        if d_cursor:
            d_cursor = ledger.next_day(d_cursor) if ledger.trading(d_cursor) else ledger.next_day(last_date)
        t_dates.append(d_cursor)

    horizons_out = {}
    for h in (1, 2, 3):
        close_pairs, high_pairs, low_pairs = [], [], []
        for _, w, i in top:
            c_i = closes[i]
            c_h = closes[i + h]
            max_h = max(highs[i + 1 : i + h + 1])
            min_l = min(lows[i + 1 : i + h + 1])
            close_pairs.append((math.log(c_h / c_i), w))
            high_pairs.append((math.log(max_h / c_i), w))
            low_pairs.append((math.log(min_l / c_i), w))
        lim_up = round(p0 * ((1.10) ** h), 2)
        lim_dn = max(0.01, round(p0 * ((0.90) ** h), 2))
        def _proj(lr):
            return max(lim_dn, min(lim_up, round(p0 * math.exp(lr), 2)))

        q10 = _proj(_weighted_quantile(close_pairs, 0.10))
        q25 = _proj(_weighted_quantile(close_pairs, 0.25))
        q50 = _proj(_weighted_quantile(close_pairs, 0.50))
        q75 = _proj(_weighted_quantile(close_pairs, 0.75))
        q90 = _proj(_weighted_quantile(close_pairs, 0.90))
        mfe_p50 = _proj(_weighted_quantile(high_pairs, 0.50))
        mae_p10 = _proj(_weighted_quantile(low_pairs, 0.10))
        horizons_out[f"T+{h}"] = {
            "horizon_days": h,
            "target_date": t_dates[h - 1],
            "p10": q10, "p25": q25, "p50": q50, "p75": q75, "p90": q90,
            "cum_high_p50": mfe_p50,
            "cum_low_p10": mae_p10,
            "median_chg_pct": round((q50 / p0 - 1.0) * 100.0, 2),
            "band_width_pct": round(((q90 - q10) / p0) * 100.0, 2),
        }

    # Empirical uncalibrated barrier reference (strictly labeled uncalibrated; NEVER presented as calibrated probability!)
    barrier_emp: dict = {
        "calibrated": False,
        "status": "uncalibrated_historical_frequency",
        "sample_count": len(top),
        "be_touch_3d_freq": None,
        "target_touch_3d_freq": None,
        "first_hit_counts": {"target_first": 0, "stop_first": 0, "same_day_unknown": 0, "neither": 0},
        "note": "历史相似样本的经验触达频次（未经样本外概率校准，不可当作未来确定概率）。",
    }
    be_lr = math.log(breakeven_ref / p0) if (valid_px(breakeven_ref) and p0 > 0) else None
    tgt_lr = math.log(target_ref / p0) if (valid_px(target_ref) and p0 > 0) else None
    stp_lr = math.log(hard_stop_ref / p0) if (valid_px(hard_stop_ref) and p0 > 0) else None
    if len(top) >= min_samples:
        if be_lr is not None:
            be_hits = sum(1 for _, _, i in top if math.log(max(highs[i + 1 : i + 4]) / closes[i]) >= be_lr)
            barrier_emp["be_touch_3d_freq"] = round(be_hits / len(top), 4)
        if tgt_lr is not None:
            t_hits = sum(1 for _, _, i in top if math.log(max(highs[i + 1 : i + 4]) / closes[i]) >= tgt_lr)
            barrier_emp["target_touch_3d_freq"] = round(t_hits / len(top), 4)
        if tgt_lr is not None and stp_lr is not None:
            for _, _, i in top:
                res_k = "neither"
                for step in (1, 2, 3):
                    hu = math.log(highs[i + step] / closes[i]) >= tgt_lr
                    hl = math.log(lows[i + step] / closes[i]) <= stp_lr
                    if hu and hl:
                        res_k = "same_day_unknown"
                        break
                    if hu:
                        res_k = "target_first"
                        break
                    if hl:
                        res_k = "stop_first"
                        break
                barrier_emp["first_hit_counts"][res_k] += 1

    return {
        "status": "ok",
        "data_as_of": last_date,
        "anchor_trading_day": anchor,
        "ref_price": round(p0, 2),
        "sample_count": len(top),
        "pool_size": len(hist_states),
        "ess": ess,
        "credibility": "medium" if ess >= 25 else "low",
        "model_status": "empirical_uncalibrated_research",
        "horizons": horizons_out,
        "barrier_empirical": barrier_emp,
        "note": "基于已完成历史日线条件相似样本的未来 T+1/T+2/T+3 价格分位数分布（严格从下一交易日起算，与今日剩余走势分离）；未经校准前不承诺盈利概率，不替代硬止损。",
    }


def holding_conditional_outlook(
    code: str,
    *,
    quote: dict | None = None,
    day: str | None = None,
    account_type: str = "real",
    now_bj: dt.datetime | None = None,
    clock_fn: Any = None,
) -> dict:
    """P0-4/5/6 & v1.10.4.5 Item 2: Read-only post-entry holding conditional risk & barrier outlook (5/15/30m + future T+1..T+3).

    - P0-4: Strictly passes `kind=account_type` to `ledger.positions(...)` so real and paper lots never mix!
    - P0-5: Filters out expired, historical backfill, and cross-session 5/15/30m predictions with explicit reasons.
    - P0-6: Computes genuine causal future T+1/T+2/T+3 conditional price distribution (never reuses today's V0/V1/V2!).
    - v1.10.4.5 Item 2: Uses live `clock_fn` and reads already-frozen predictions strictly read-only (`persist_frozen=False`),
      so page refreshes NEVER write extra official forecasts into SQLite!
    """
    from . import db, market_data, minute_archive, v1_research_chain as v1r

    if account_type not in ("real", "paper"):
        raise ValueError("账本类型无效，须为 real 或 paper")
    c6 = db.valid_code(code)
    eff_clock = clock_fn if callable(clock_fn) else (market_data.now_beijing if now_bj is None else (lambda: now_bj))
    now = eff_clock()
    day = day or now.date().isoformat()
    now_hhmm = now.strftime("%H:%M")
    settings = db.get_settings()
    acct = settings["account"]
    sch = settings.get("schedule") or {}

    quotes_map = {c6: quote} if isinstance(quote, dict) else {}
    positions = [p for p in ledger.positions(day, quotes_map, kind=account_type) if p["code"] == c6]
    if not positions:
        return {
            "ok": False,
            "code": c6,
            "account_type": account_type,
            "has_position": False,
            "note": f"当前{'实盘' if account_type == 'real' else '模拟盘'}账本无该股持仓；仅持仓后展示持仓退出与条件风险观察。",
        }
    pos = positions[0]

    q = quote or {}
    q_meta = v1r.parse_quote_point_in_time(q, now_bj=now) if q else {"present": False, "valid": False, "fresh": False}
    use_q = bool(q) and not q_meta.get("is_demo")
    last_px = valid_px(q.get("price")) if use_q else None
    bid1 = valid_px(q.get("bid1")) if use_q else None
    ask1 = valid_px(q.get("ask1")) if use_q else None
    day_high = valid_px(q.get("high")) if use_q else None
    day_low = valid_px(q.get("low")) if use_q else None
    ref_exit_px = bid1 or last_px

    total_qty = int(pos["total"])
    total_basis_c = ledger.cents(pos["base"])
    agg_breakeven = ledger.breakeven(total_qty, total_basis_c, acct) if total_qty > 0 else None

    lots_out = []
    min_hard = None
    max_hard = None
    has_locked = False
    for b in pos["batches"]:
        qty = int(b["shares"])
        buy_fee_c = ledger.cents(b.get("buy_fee") or 0)
        basis_c = ledger.cents(b["buy_price"]) * qty + buy_fee_c
        lot_be = ledger.breakeven(qty, basis_c, acct) if qty > 0 else None
        hard = valid_px(b.get("hard_stop"))
        soft = valid_px(b.get("soft_stop"))
        target = valid_px(b.get("target_price"))
        locked = bool(b.get("locked") or (b.get("buy_date", "") >= day))
        if locked:
            has_locked = True
        if hard:
            min_hard = hard if min_hard is None else min(min_hard, hard)
            max_hard = hard if max_hard is None else max(max_hard, hard)

        net_est = None
        if ref_exit_px and qty > 0:
            gross_c = ledger.cents(ref_exit_px) * qty
            net_est = ledger.money(gross_c - ledger.fee(gross_c, True, acct) - basis_c)

        hard_loss = None
        if hard and qty > 0:
            hg = ledger.cents(hard) * qty
            hard_loss = ledger.money(max(0, basis_c - hg + ledger.fee(hg, True, acct)))
        target_profit = None
        if target and qty > 0:
            tg = ledger.cents(target) * qty
            target_profit = ledger.money(tg - ledger.fee(tg, True, acct) - basis_c)
        exact_rr = (
            round(target_profit / hard_loss, 4)
            if (target_profit is not None and hard_loss is not None and hard_loss > 0)
            else None
        )

        drawdown_pct = None
        if day_high and ref_exit_px and day_high > 0:
            drawdown_pct = round((ref_exit_px / day_high - 1.0) * 100.0, 3)

        lots_out.append({
            "trade_id": b.get("id"),
            "buy_date": b.get("buy_date"),
            "shares": qty,
            "buy_price": b.get("buy_price"),
            "breakeven": lot_be,
            "hard_stop": hard,
            "soft_stop": soft,
            "target_price": target,
            "locked": locked,
            "sellable_shares": 0 if locked else qty,
            "est_net_pnl": net_est,
            "est_price_basis": "bid1" if bid1 else ("last_price_no_depth" if last_px else "missing"),
            "hard_planned_loss": hard_loss,
            "target_net_profit": target_profit,
            "net_rr": exact_rr,
            "intraday_drawdown_pct": drawdown_pct,
        })

    # Pull verified raw daily bars via unified A/B loader (cache-first + non-blocking async backfill) & same-day 1m bars
    ab_raw = market_data.load_stock_bars_for_ab_research(
        c6, limit=160, now_bj=now, allow_remote_refresh=False, enqueue_async_backfill=True
    )
    is_demo_daily = bool(ab_raw.get("is_demo"))
    bars = ab_raw.get("bars") if ab_raw.get("basis_provenance_verified") else ab_raw.get("trend_bars")
    m1_bars = minute_archive.get_bars(c6, day)
    v1_feat = v1r.compute_v1_5d_low_features(
        bars or [], today_quote=q if use_q else None, m1_bars=m1_bars,
        now_bj=now, is_demo_daily=is_demo_daily, trend_bars=ab_raw.get("trend_bars") or None,
    )

    # P0-5 & P2-12: Strictly filter 5/15/30/60m rolling predictions — reject backfill, cross-session, expired, or stale!
    rolling_summ = rolling_forecast.get_stock_rolling_summary(c6, day)
    all_hist = rolling_summ.get("history") or []
    short_horizons = {}
    for h in (5, 15, 30, 60):
        cands = [r for r in all_hist if int(r.get("horizon_min") or 0) == h]
        latest = cands[0] if cands else None
        if not latest:
            short_horizons[str(h)] = {
                "horizon_min": h,
                "status": "unavailable",
                "model_status": "research_uncalibrated",
                "credibility": "insufficient",
                "invalidation_reason": "缺少当日真实已完成 1m K线，暂无滚动预测",
            }
            continue
        inv_reasons = []
        run_mode = str(latest.get("run_mode") or "live").lower()
        if latest.get("is_backfill") or run_mode != "live":
            inv_reasons.append(f"非盘中实时记录(run_mode={run_mode})，不作为盘中观察依据")
        tgt_t = str(latest.get("target_time") or "")
        cut_t = str(latest.get("data_cutoff_time") or "")
        cross_sess = bool(latest.get("is_cross_session")) or latest.get("status") == "unverifiable" or (
            cut_t and tgt_t and ((cut_t <= "11:30" and tgt_t >= "13:00") or tgt_t > "15:00")
        )
        if cross_sess:
            inv_reasons.append("跨午休或跨收盘时段，已排除")
        if tgt_t and now_hhmm > tgt_t:
            inv_reasons.append(f"预测已过期（目标时刻 {tgt_t} 已早于当前 {now_hhmm}）")
        elif cut_t:
            try:
                cm = int(cut_t[:2]) * 60 + int(cut_t[3:5])
                nm = now.hour * 60 + now.minute
                if nm - cm > 15:
                    inv_reasons.append(f"信息截止时间 {cut_t} 距今超 15 分钟，已过时")
            except Exception:
                pass
        gen_ts = latest.get("issued_at") or latest.get("generated_at") or latest.get("created_at")
        if inv_reasons:
            short_horizons[str(h)] = {
                "horizon_min": h,
                "status": "expired_or_filtered",
                "generated_at": gen_ts,
                "data_cutoff_time": cut_t,
                "target_time": tgt_t,
                "model_status": latest.get("model_version") or "research_uncalibrated",
                "credibility": "expired",
                "invalidation_reason": "；".join(inv_reasons),
            }
        else:
            short_horizons[str(h)] = {
                "horizon_min": h,
                "status": "active_research",
                "generated_at": gen_ts,
                "data_cutoff_time": cut_t,
                "target_time": tgt_t,
                "pred_price": latest.get("pred_price"),
                "pred_low": latest.get("pred_low"),
                "pred_high": latest.get("pred_high"),
                "obstacle_outcome": latest.get("obstacle_outcome"),
                "model_status": f"{latest.get('model_version') or 'ewma'} (未校准研究)",
                "credibility": "medium" if (latest.get("sample_count") or 0) >= 15 else "low",
                "invalidation_reason": None,
            }

    # P0-6 & v1.10.4 Item #12: Explicitly separate TODAY's remaining session vs FUTURE T+1/T+2/T+3 trading days!
    as_of_completed = v1_feat.get("completed_last_date") if v1_feat.get("ok") else None
    first_target = next((lot["target_price"] for lot in lots_out if lot.get("target_price")), None)
    future_t1_t3 = compute_future_t1_t3_distribution(
        bars,
        ref_price=ref_exit_px,
        as_of_date=as_of_completed,
        anchor_trading_day=day,
        breakeven_ref=agg_breakeven,
        hard_stop_ref=max_hard,
        target_ref=first_target,
        is_demo_daily=is_demo_daily,
    )
    is_intraday_open = bool(ledger.trading(day) and ("09:15" <= now_hhmm <= "15:00"))
    today_remaining_session = {
        "trade_date": day,
        "is_intraday_active": is_intraday_open,
        "as_of_time": now_hhmm,
        "ref_exit_price": ref_exit_px,
        "day_high": day_high,
        "day_low": day_low,
        "note": "今日剩余走势与未来 T+1/T+2/T+3 交易日严格区分；今日日内参考请看上方 5/15/30/60m 实时滚动预测，未来三日从下一交易日起算。",
    }

    # Item #11 / v1.10.4.4 / v1.10.4.5 Items 1 & 2: Unified raw-price provenance validation + strictly READ-ONLY frozen lookup!
    # Holding observation panel refreshes MUST NEVER write extra official forecasts into SQLite (`persist_frozen=False`)
    # and MUST use live `clock_fn=eff_clock` instead of a fixed `now_bj` snapshot!
    trained_model_parallel = {"ok": False, "reason": "日线不足或演示数据", "read_only_panel": True}
    try:
        from . import model_inference
        fresh_raw = market_data.load_stock_bars_for_forecast(c6, limit=200, now_bj=eff_clock())
        raw_bars_fc = fresh_raw.get("bars") or []
        if (
            not fresh_raw.get("ok")
            or fresh_raw.get("is_demo")
            or fresh_raw.get("status") in ("demo_rejected", "basis_mismatch", "unknown_basis", "unverified_basis_source")
            or len(raw_bars_fc) < 62
        ):
            trained_model_parallel = {
                "ok": False,
                "code": c6,
                "reason_code": fresh_raw.get("status", "insufficient_data"),
                "price_basis": fresh_raw.get("price_basis", market_data.PRICE_BASIS_UNKNOWN),
                "read_only_panel": True,
                "persist_mode": "read_only_frozen_first",
                "reason": fresh_raw.get("reason") or "缺少可追溯的原始未复权确认日线（或不足62根），拒绝执行日线预测",
            }
        else:
            idx_b, idx_demo = market_data.load_index_bars()
            fmap = market_data.load_fundamentals_map() or {}
            umap = market_data.load_universe_map() or {}
            sec = (fmap.get(c6) or {}).get("sector") or (umap.get(c6) or {}).get("sector") or ""
            nm = (umap.get(c6) or {}).get("name") or ""
            trained_model_parallel = model_inference.predict_parallel_t1_t3(
                c6,
                raw_bars_fc,
                index_bars=None if idx_demo else idx_b,
                as_of_date=as_of_completed,
                sector=sec,
                stock_name=nm,
                clock_fn=eff_clock,
                persist_frozen=False,
                read_existing_frozen=True,
                enforce_fresh_daily=False,
                price_basis=fresh_raw.get("price_basis"),
                price_basis_source=fresh_raw.get("price_basis_source"),
                price_basis_evidence=fresh_raw.get("price_basis_evidence"),
                corporate_action_flag=bool(fresh_raw.get("corporate_action_detected")),
            )
            trained_model_parallel["read_only_panel"] = True
            trained_model_parallel["persist_mode"] = "read_only_frozen_first"
            trained_model_parallel["data_freshness"] = {
                "fresh": bool(fresh_raw.get("fresh")),
                "status": fresh_raw.get("status"),
                "source": fresh_raw.get("source"),
                "price_basis": fresh_raw.get("price_basis"),
                "price_basis_source": fresh_raw.get("price_basis_source"),
                "basis_provenance_verified": bool(fresh_raw.get("basis_provenance_verified")),
                "confirmed_close_phase": fresh_raw.get("confirmed_close_phase"),
                "last_date": fresh_raw.get("last_date"),
                "expected_date": fresh_raw.get("expected_date"),
            }
    except Exception as exc:
        from .operations import event as _op_event
        _op_event("forecast", "FAILED", c6, at=eff_clock(), correlation=f"{type(exc).__name__}: {exc}"[:140])
        trained_model_parallel = {"ok": False, "read_only_panel": True, "reason": f"并行研究模型调用失败({type(exc).__name__}: {exc})"}

    barriers = {}
    if ref_exit_px:
        if agg_breakeven:
            barriers["to_breakeven_pct"] = round((agg_breakeven / ref_exit_px - 1.0) * 100.0, 3)
        if max_hard:
            barriers["to_strictest_hard_stop_pct"] = round((max_hard / ref_exit_px - 1.0) * 100.0, 3)

    # P2-12: Explicit support/resistance, invalidation condition, and trend improving/weakening assessment
    prior_l5 = v1_feat.get("prior_l5") if v1_feat.get("ok") else None
    daily_ma20 = (v1_feat.get("ma") or {}).get("20") if v1_feat.get("ok") else None
    ma_dir = v1_feat.get("ma_direction") if v1_feat.get("ok") else {}
    intraday_vwap = v1_feat.get("intraday_vwap") if v1_feat.get("ok") else None
    support_cands = [x for x in (prior_l5, daily_ma20, max_hard) if valid_px(x)]
    support_ref = round(max(support_cands), 2) if support_cands else None
    recent_high_20 = max((float(b["high"]) for b in bars[-20:] if valid_px(b.get("high"))), default=None) if bars else None
    res_cands = [x for x in (first_target, recent_high_20) if valid_px(x)]
    resistance_ref = round(min(res_cands), 2) if res_cands else None
    soft_stops = [lot["soft_stop"] for lot in lots_out if valid_px(lot.get("soft_stop"))]
    strictest_soft = max(soft_stops) if soft_stops else None

    ma20_up = bool((ma_dir or {}).get("ma20_rising") or (ma_dir or {}).get("20") == "up")
    above_ma20 = bool(ref_exit_px and daily_ma20 and ref_exit_px >= daily_ma20)
    above_vwap = bool(ref_exit_px and intraday_vwap and ref_exit_px >= intraday_vwap)
    below_l5 = bool(ref_exit_px and prior_l5 and ref_exit_px < prior_l5)
    if below_l5 or (ref_exit_px and max_hard and ref_exit_px <= max_hard * 1.015):
        trend_status = "weakening"
        trend_status_label = "结构走弱/逼近保护位"
    elif ma20_up and above_ma20 and (intraday_vwap is None or above_vwap):
        trend_status = "improving"
        trend_status_label = "结构改善/均线支撑完好"
    elif not above_ma20 and not ma20_up:
        trend_status = "weakening"
        trend_status_label = "趋势偏弱（位于MA20下方）"
    else:
        trend_status = "neutral"
        trend_status_label = "震荡观察（未确认显著改善或破坏）"

    inv_parts = []
    if max_hard:
        inv_parts.append(f"跌破最严硬止损 {max_hard:.2f}")
    if prior_l5:
        inv_parts.append(f"有效跌破前5日低点 {prior_l5:.2f}")
    if strictest_soft:
        inv_parts.append(f"尾盘跌破软止损 {strictest_soft:.2f}")
    invalidation_condition = "，或 ".join(inv_parts) if inv_parts else "尚未设置批次保护价，请核对持仓风控价位"

    events_notes = []
    if has_locked:
        events_notes.append("存在当日新买 T+1 锁定份额，盘中不可卖出（存在隔夜跳空风险）")
    if q_meta.get("is_demo"):
        events_notes.append("检测到演示报价，已拒绝用于实时估值")
    elif not bid1:
        events_notes.append("当前缺少实时买一盘口，估值按最新价参考，不承诺可按该价成交")
    if not sch.get("holding_exit_observation"):
        events_notes.append("持仓回本/冲高回落提醒当前默认关闭，可在「设置与 AI」中按需开启")
    if not sch.get("holding_add_observation"):
        events_notes.append("持仓企稳复核提醒当前默认关闭，可在「设置与 AI」中按需开启")

    ab_cls = (v1_feat.get("ab_classification") if v1_feat.get("ok") else None) or {}
    # P1-10: Compute where current price sits relative to frozen/readonly T+1..T+3 80%/90% forecast intervals & model spread
    band_positions: dict[str, Any] = {}
    tmp_h = (trained_model_parallel.get("horizons") or {}) if isinstance(trained_model_parallel, dict) else {}
    if ref_exit_px and tmp_h:
        for hk in ("T+1_open", "T+1_close", "T+2_close", "T+3_close"):
            h_obj = tmp_h.get(hk) or {}
            m_map = h_obj.get("models") or {}
            pts, l80s, h80s = [], [], []
            for mk in ("naive_persistence", "ridge", "gbr_l1", "lightgbm_l1"):
                mo = m_map.get(mk) or {}
                if mo.get("pred_price") is not None:
                    pts.append(float(mo["pred_price"]))
                if mo.get("low80") is not None and mo.get("high80") is not None:
                    l80s.append(float(mo["low80"]))
                    h80s.append(float(mo["high80"]))
            if pts:
                lo_ref = min(l80s) if l80s else min(pts)
                hi_ref = max(h80s) if h80s else max(pts)
                if ref_exit_px < lo_ref:
                    pos_lbl = "低于80%预测区间下沿"
                elif ref_exit_px > hi_ref:
                    pos_lbl = "高于80%预测区间上沿"
                else:
                    pct_pos = round(100.0 * (ref_exit_px - lo_ref) / max(hi_ref - lo_ref, 1e-6), 1)
                    pos_lbl = f"位于80%预测区间内（分位约 {pct_pos}%）"
                band_positions[hk] = {
                    "target_date": h_obj.get("target_date") or "",
                    "position_label": pos_lbl,
                    "model_price_min": round(min(pts), 2),
                    "model_price_max": round(max(pts), 2),
                    "model_spread_yuan": round(max(pts) - min(pts), 3),
                    "band80_low_ref": round(lo_ref, 2),
                    "band80_high_ref": round(hi_ref, 2),
                }

    return {
        "ok": True,
        "code": c6,
        "has_position": True,
        "account_type": account_type,
        "as_of": now.isoformat(timespec="seconds"),
        "quote": {
            "last_price": last_px,
            "bid1": bid1,
            "ask1": ask1,
            "day_high": day_high,
            "day_low": day_low,
            "source_time": q_meta.get("quote_time") or q.get("time") or "",
            "fresh": bool(q_meta.get("fresh")),
            "depth_note": "已区分最新价与买一/卖一；缺真实盘口深度时不承诺按买一成交",
        },
        "aggregate": {
            "total_shares": total_qty,
            "sellable_shares": int(pos["sellable"]),
            "locked_shares": int(pos["locked"]),
            "diluted_cost": pos["diluted"],
            "breakeven": agg_breakeven,
            "strictest_hard_stop": max_hard,
            "lowest_hard_stop": min_hard,
            "strictest_soft_stop": strictest_soft,
        },
        "lots": lots_out,
        "barriers": barriers,
        "structure": {
            "prior_l5": prior_l5,
            "prior_l5_date": v1_feat.get("prior_l5_date") if v1_feat.get("ok") else "",
            "d5_pct": v1_feat.get("d5_pct") if v1_feat.get("ok") else None,
            "ab_type": ab_cls.get("ab_type", "insufficient_evidence"),
            "ab_label": ab_cls.get("ab_label", "证据不足"),
            "ab_evidence": ab_cls.get("evidence") or [],
            "ab_risk_notes": ab_cls.get("risk_notes") or [],
            "swing_structure_status": v1_feat.get("swing_structure_status") if v1_feat.get("ok") else "unknown",
            "daily_ma20": daily_ma20,
            "ma_direction": ma_dir,
            "intraday_vwap": intraday_vwap,
            "intraday_vwap_status": v1_feat.get("intraday_vwap_status") if v1_feat.get("ok") else "unknown",
            "support_ref": support_ref,
            "resistance_ref": resistance_ref,
            "trend_status": trend_status,
            "trend_status_label": trend_status_label,
            "invalidation_condition": invalidation_condition,
        },
        "current_price_band_position": band_positions,
        "today_remaining_session": today_remaining_session,
        "short_horizon_5_15_30m": short_horizons,
        "short_horizon_5_15_30_60m": short_horizons,
        "future_t1_t3_distribution": future_t1_t3,
        "trained_model_parallel": trained_model_parallel,
        "opt_in_alerts": {
            "holding_exit_observation": bool(sch.get("holding_exit_observation")),
            "holding_add_observation": bool(sch.get("holding_add_observation")),
        },
        "audit_notes": events_notes,
        "observation_only": True,
        "disclaimer": "持仓条件风险观察仅呈现客观价位、费用、A/B趋势结构与未校准研究参考，绝不因预测反弹或摊低成本自动建议补仓、延迟硬止损或修改原交易计划。",
    }
