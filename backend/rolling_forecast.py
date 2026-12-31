"""v1.9.4 Rolling Intraday 1/3/5/15/30m Forecast Engine, Obstacle Hit-Order, Deviation Attribution & Model Leaderboard.

Implements Chapters 4.2, 4.3, 5, 6, 7, and 8 of the v1.9.4 unified specification:
- Log-return forecasting r(t,h) = ln(P(t+h)/P(t)), P_pred(t+h) = P(t)*exp(r_pred(t,h)),
  computed independently per horizon h in (1, 3, 5, 15, 30) minutes.
- EWMA dynamic volatility sigma^2(t) = lambda*sigma^2(t-1) + (1-lambda)*r^2(t) with versioned lambda.
- Empirical intraday session volatility (open/morning/afternoon/tail) estimated from real local minute bars
  without assuming a hardcoded U-curve when history is insufficient.
- Unit-verified VWAP (real amount / real shares, NULL when amount missing) & Orderbook Imbalance (OBI).
- Future High/Low reference band & obstacle hit-order verification (hit_resistance_first / hit_support_first /
  both_same_bar_unknown / neither) with Brier score tracking & T+1 awareness.
- Strict causal verification (no cross-lunch leakage, no lookahead, baseline_mae==0 handled cleanly without inf),
  Interval Score, Skill, date-grouped OOS evaluation, and multi-horizon Model Leaderboard & lifecycle registry.
- Objective deviation attribution (market / sector / volume / VWAP / structure / data delay / invalidation;
  explicitly labels unknown when unsupported, never fabricating '主力吸筹/洗盘/出货').
"""

import datetime as dt
import json
import math
import uuid
from statistics import fmean

from . import db, ledger, minute_archive
from .model_config import MODEL_CONFIG_VERSION, ROLLING_CONFIG

HORIZONS_ALL = (1, 3, 5, 15, 30)
HORIZONS_ROLLING = (5, 15, 30)
HORIZONS_EXPERIMENTAL = (1, 3)

_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS rolling_predictions (
        pred_id TEXT PRIMARY KEY,
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        horizon_min INTEGER NOT NULL,
        tier TEXT NOT NULL DEFAULT 'intraday_rolling',
        model_name TEXT NOT NULL DEFAULT 'ewma_log_return',
        model_version TEXT NOT NULL,
        issued_at TEXT NOT NULL,
        data_cutoff_time TEXT NOT NULL,
        target_time TEXT NOT NULL,
        ref_price REAL NOT NULL,
        pred_return REAL NOT NULL DEFAULT 0.0,
        pred_price REAL NOT NULL,
        pred_low REAL NOT NULL,
        pred_high REAL NOT NULL,
        pred_max_high REAL,
        pred_min_low REAL,
        ewma_vol REAL,
        ewma_lambda REAL,
        session_bucket TEXT NOT NULL DEFAULT '',
        vwap REAL,
        obi REAL,
        direction TEXT NOT NULL DEFAULT 'flat',
        support_level REAL,
        resistance_level REAL,
        invalidation_price REAL,
        credibility_status TEXT NOT NULL DEFAULT 'research_baseline',
        status TEXT NOT NULL DEFAULT 'pending',
        is_cross_session INTEGER NOT NULL DEFAULT 0,
        actual_price REAL,
        actual_high REAL,
        actual_low REAL,
        abs_error REAL,
        rel_error REAL,
        baseline_abs_error REAL,
        in_band INTEGER,
        direction_hit INTEGER,
        interval_score REAL,
        obstacle_outcome TEXT NOT NULL DEFAULT '',
        verify_note TEXT NOT NULL DEFAULT '',
        verified_at TEXT NOT NULL DEFAULT '',
        UNIQUE(code, trade_date, horizon_min, data_cutoff_time, model_name)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_rp_code_date ON rolling_predictions(code, trade_date, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_rp_status_date ON rolling_predictions(status, trade_date)",
    """CREATE TABLE IF NOT EXISTS model_registry (
        model_id TEXT PRIMARY KEY,
        horizon_min INTEGER NOT NULL,
        tier TEXT NOT NULL,
        family TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'data_insufficient',
        version TEXT NOT NULL,
        params_json TEXT NOT NULL DEFAULT '{}',
        sample_days INTEGER NOT NULL DEFAULT 0,
        sample_count INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
)

_DEFAULT_MODELS = (
    ("daily_v0_knn", 240, "daily", "knn_similarity", "experimental", "全天盘前历史相似形态匹配（V0）"),
    ("daily_v1_auction", 240, "daily", "knn_similarity", "experimental", "竞价修正全天推演（V1）"),
    ("rolling_5m_ewma", 5, "intraday_rolling", "ewma_log_return", "experimental", "5分钟对数收益率+EWMA动态波动基线"),
    ("rolling_15m_ewma", 15, "intraday_rolling", "ewma_log_return", "experimental", "15分钟对数收益率+EWMA动态波动基线"),
    ("rolling_30m_ewma", 30, "intraday_rolling", "ewma_log_return", "experimental", "30分钟对数收益率+EWMA动态波动基线"),
    ("micro_1m_ewma", 1, "experimental_micro", "ewma_log_return", "experimental", "1分钟实验性精细研究模型（不作实盘信号）"),
    ("micro_3m_ewma", 3, "experimental_micro", "ewma_log_return", "experimental", "3分钟实验性精细研究模型（不作实盘信号）"),
    ("kalman_trend_ext", 15, "research_framework", "kalman_filter", "data_insufficient", "Kalman Filter 动态趋势框架（待≥30交易日真实分钟训练）"),
    ("minute_knn_ext", 15, "research_framework", "minute_knn", "data_insufficient", "分钟相似路径 KNN 框架（待≥30交易日真实分钟训练）"),
    ("quantile_reg_ext", 15, "research_framework", "quantile_regression", "data_insufficient", "分位数回归框架（待≥30交易日真实分钟训练）"),
    ("lightgbm_ext", 15, "research_framework", "lightgbm", "data_insufficient", "LightGBM 多特征融合框架（待≥30交易日真实分钟训练）"),
)


def ensure_schema(conn=None):
    def _init(c):
        for sql in _SCHEMA_SQL:
            c.execute(sql)
        for mid, hmin, tier, fam, st, note in _DEFAULT_MODELS:
            c.execute(
                """INSERT OR IGNORE INTO model_registry
                   (model_id, horizon_min, tier, family, status, version, params_json, note)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (mid, hmin, tier, fam, st, MODEL_CONFIG_VERSION, json.dumps({"ewma_lambda": ROLLING_CONFIG["ewma_lambda"]}), note),
            )
    if conn is not None:
        _init(conn)
        return
    with db.get_conn() as c:
        _init(c)


def _hhmm_to_min(hhmm: str) -> int | None:
    try:
        s = str(hhmm or "").strip()
        if len(s) >= 5 and s[2] == ":":
            return int(s[:2]) * 60 + int(s[3:5])
    except Exception:
        pass
    return None


def _min_to_hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def resolve_target_minute(cutoff_hhmm: str, horizon_min: int) -> tuple[str | None, bool, str]:
    """Compute exact target HH:MM strictly within the SAME continuous trading session (no cross-lunch!)."""
    m = _hhmm_to_min(cutoff_hhmm)
    if m is None:
        return None, True, "时间格式无效"
    target = m + int(horizon_min)
    # Morning session: 09:31..11:30
    if 9 * 60 + 30 <= m <= 11 * 60 + 30:
        if target <= 11 * 60 + 30:
            return _min_to_hhmm(target), False, ""
        return None, True, f"目标时间跨午休(截止 {cutoff_hhmm} + {horizon_min}m > 11:30)，标记跨时段不混评"
    # Afternoon session: 13:00..15:00
    if 13 * 60 <= m <= 15 * 60:
        if target <= 15 * 60:
            return _min_to_hhmm(target), False, ""
        return None, True, f"目标时间超收盘(截止 {cutoff_hhmm} + {horizon_min}m > 15:00)，标记跨日不混评"
    return None, True, "非连续交易时段"


def classify_intraday_session(hhmm: str) -> str:
    m = _hhmm_to_min(hhmm)
    if m is None:
        return "unknown"
    if m <= 10 * 60:
        return "open_30m"
    if m <= 11 * 60 + 30:
        return "morning"
    if m <= 14 * 60 + 30:
        return "afternoon"
    return "tail"


def compute_ewma_volatility(closes: list[float], lam: float | None = None) -> dict:
    """Chapter 5.3: sigma^2(t) = lambda * sigma^2(t-1) + (1 - lambda) * r^2(t) using log returns."""
    lam_v = float(ROLLING_CONFIG["ewma_lambda"] if lam is None else lam)
    lam_v = max(0.5, min(0.995, lam_v))
    valid = [float(x) for x in (closes or []) if x is not None and math.isfinite(float(x)) and float(x) > 0]
    if len(valid) < 2:
        return {"sigma_1m": None, "lambda": lam_v, "returns_count": 0, "status": "insufficient_bars"}
    rets = [math.log(valid[i] / valid[i - 1]) for i in range(1, len(valid))]
    var = rets[0] ** 2
    for r in rets[1:]:
        var = lam_v * var + (1.0 - lam_v) * (r ** 2)
    sigma = math.sqrt(max(var, 1e-10))
    return {
        "sigma_1m": round(sigma, 6),
        "lambda": lam_v,
        "returns_count": len(rets),
        "status": "ready" if len(rets) >= int(ROLLING_CONFIG["ewma_min_bars"]) else "warmup",
    }


def compute_vwap_verified(bars_1m: list[dict], *, volume_in_lots: bool = True) -> dict:
    """Chapter 5.5: VWAP = cumulative real amount / cumulative real shares (NULL if any real amount missing)."""
    if not bars_1m:
        return {"vwap": None, "status": "no_bars"}
    if any(b.get("amount") is None or b.get("volume") is None for b in bars_1m):
        return {"vwap": None, "status": "amount_or_volume_missing"}
    tot_amt = sum(float(b["amount"]) for b in bars_1m)
    tot_vol = sum(float(b["volume"]) for b in bars_1m)
    if tot_amt <= 0 or tot_vol <= 0:
        return {"vwap": None, "status": "zero_turnover"}
    last_close = float(bars_1m[-1]["close"])
    shares = tot_vol * 100.0 if volume_in_lots else tot_vol
    vwap_cand = tot_amt / shares
    # Self-check unit consistency against last close (if source already sent shares instead of lots)
    if last_close > 0 and (vwap_cand < last_close * 0.2 or vwap_cand > last_close * 5.0):
        alt = tot_amt / tot_vol
        if last_close * 0.5 <= alt <= last_close * 2.0:
            vwap_cand = alt
        else:
            return {"vwap": None, "status": "unit_mismatch"}
    return {"vwap": round(vwap_cand, 4), "status": "verified"}


def compute_obi(orderbook: dict | None) -> dict:
    """Chapter 5.5: OBI = (sum(bid_vol) - sum(ask_vol)) / (sum(bid_vol) + sum(ask_vol))."""
    if not isinstance(orderbook, dict):
        return {"obi": None, "status": "unavailable", "note": "无实时五档盘口快照"}
    bids = orderbook.get("bids") or []
    asks = orderbook.get("asks") or []
    b_sum = sum(float(x.get("vol") or x.get("volume") or 0) for x in bids if isinstance(x, dict))
    a_sum = sum(float(x.get("vol") or x.get("volume") or 0) for x in asks if isinstance(x, dict))
    if b_sum + a_sum <= 0:
        return {"obi": None, "status": "unavailable", "note": "五档挂单量为零或缺失"}
    obi = (b_sum - a_sum) / (b_sum + a_sum)
    return {
        "obi": round(obi, 4),
        "bid_vol": b_sum,
        "ask_vol": a_sum,
        "status": "verified",
        "note": "仅反映当前挂单失衡，挂单可撤单，不等同于上涨概率",
    }


def estimate_session_vol_multiplier(code: str, session_bucket: str, as_of_date: str) -> dict:
    """Chapter 5.4: Empirical intraday session volatility multiplier from real archived 1m history (never hardcoded U-curve)."""
    code = db.valid_code(code)
    with db.get_conn() as c:
        minute_archive.ensure_schema(c)
        rows = c.execute(
            """SELECT trade_date, minute_time, close FROM minute_bars
               WHERE code=? AND trade_date < ? AND bar_kind='minute_ohlc' AND complete=1
               ORDER BY trade_date ASC, minute_time ASC""",
            (code, as_of_date),
        ).fetchall()
    by_day: dict[str, list[tuple[str, float]]] = {}
    for d, mt, cl in rows:
        if cl and float(cl) > 0:
            by_day.setdefault(str(d), []).append((str(mt), float(cl)))
    if len(by_day) < 5:
        return {"multiplier": 1.0, "history_days": len(by_day), "status": "insufficient_history"}
    all_r2: list[float] = []
    sess_r2: list[float] = []
    for d, pts in by_day.items():
        for i in range(1, len(pts)):
            t_prev, p_prev = pts[i - 1]
            t_cur, p_cur = pts[i]
            # Never compute return across lunch break
            if t_prev <= "11:30" and t_cur >= "13:00":
                continue
            r2 = math.log(p_cur / p_prev) ** 2
            all_r2.append(r2)
            if classify_intraday_session(t_cur) == session_bucket:
                sess_r2.append(r2)
    if len(sess_r2) < 20 or not all_r2 or fmean(all_r2) <= 0:
        return {"multiplier": 1.0, "history_days": len(by_day), "status": "insufficient_history"}
    mult = math.sqrt(fmean(sess_r2) / fmean(all_r2))
    mult = round(max(0.6, min(1.8, mult)), 3)
    return {"multiplier": mult, "history_days": len(by_day), "status": "empirical"}


def generate_rolling_forecasts(
    code: str,
    trade_date: str,
    bars_1m: list[dict],
    *,
    now_bj: dt.datetime | None = None,
    support_level: float | None = None,
    resistance_level: float | None = None,
    orderbook: dict | None = None,
    horizons: tuple[int, ...] = HORIZONS_ALL,
    ewma_lambda: float | None = None,
) -> list[dict]:
    """Generate & persist immutable 1/3/5/15/30m rolling predictions from completed real 1m bars.

    - Strictly causal: only uses completed 1m bars up to latest bar time (data_cutoff_time).
    - Zero-drift unbiased research baseline until >=30 trading days OOS training validates any drift model.
    - Independent horizon volatility scaling + empirical session volatility multiplier.
    - Rejects cross-lunch or post-close horizons with is_cross_session=1 & status='unverifiable'.
    """
    code = db.valid_code(code)
    completed = [b for b in (bars_1m or []) if b.get("complete", True) and b.get("close") and float(b["close"]) > 0]
    if not completed:
        return []
    completed.sort(key=lambda x: str(x.get("time") or ""))
    latest = completed[-1]
    cutoff = str(latest["time"])[:5]
    ref_price = float(latest["close"])
    issued_at = (now_bj or dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")

    closes = [float(b["close"]) for b in completed]
    ew = compute_ewma_volatility(closes, lam=ewma_lambda)
    # Fallback conservative 1m sigma if fewer than 2 bars (0.15% per minute research floor)
    sigma_1m = float(ew["sigma_1m"]) if ew["sigma_1m"] is not None else 0.0015
    sigma_1m = max(0.0005, min(0.02, sigma_1m))
    sess = classify_intraday_session(cutoff)
    sess_vol = estimate_session_vol_multiplier(code, sess, trade_date)
    vwap_info = compute_vwap_verified(completed)
    obi_info = compute_obi(orderbook)

    # Support / Resistance fallback from completed intraday extremes if not provided
    day_high = max(float(b.get("high") or b["close"]) for b in completed)
    day_low = min(float(b.get("low") or b["close"]) for b in completed)
    sup = round(float(support_level), 2) if (support_level and support_level > 0) else round(day_low, 2)
    res = round(float(resistance_level), 2) if (resistance_level and resistance_level > 0) else round(day_high, 2)

    z80 = float(ROLLING_CONFIG["band_z_80"])
    results: list[dict] = []

    with db.get_conn() as c:
        ensure_schema(c)
        for h in horizons:
            h_int = int(h)
            tier = "experimental_micro" if h_int in HORIZONS_EXPERIMENTAL else "intraday_rolling"
            target_hhmm, is_cross, cross_note = resolve_target_minute(cutoff, h_int)

            # Independent horizon sigma (with empirical session adjustment; never splitting 30m into 1m!)
            sigma_h = sigma_1m * math.sqrt(h_int) * float(sess_vol["multiplier"])
            # Initial research baseline: zero drift r_pred = 0 (never fabricates momentum without OOS proof!)
            r_pred = 0.0
            p_pred = round(ref_price * math.exp(r_pred), 2)
            p_low = round(ref_price * math.exp(r_pred - z80 * sigma_h), 2)
            p_high = round(ref_price * math.exp(r_pred + z80 * sigma_h), 2)
            if p_high <= p_low:
                p_low = round(ref_price - 0.01, 2)
                p_high = round(ref_price + 0.01, 2)
            # Extreme high/low envelope within [t, t+h] (~1.65 sigma_h reflection principle reference)
            p_max_high = round(ref_price * math.exp(1.65 * sigma_h), 2)
            p_min_low = round(ref_price * math.exp(-1.65 * sigma_h), 2)
            inval = round(min(p_low, sup) * 0.995, 2) if sup > 0 else round(p_low * 0.995, 2)

            status = "unverifiable" if is_cross else "pending"
            cred = "experimental_uncalibrated" if tier == "experimental_micro" else "research_baseline_uncalibrated"
            pred_id = f"rp_{code}_{trade_date}_{cutoff.replace(':', '')}_{h_int}m_{uuid.uuid4().hex[:6]}"
            model_name = f"ewma_log_return_{h_int}m"

            rec = {
                "pred_id": pred_id,
                "code": code,
                "trade_date": trade_date,
                "horizon_min": h_int,
                "tier": tier,
                "model_name": model_name,
                "model_version": MODEL_CONFIG_VERSION,
                "issued_at": issued_at,
                "data_cutoff_time": cutoff,
                "target_time": target_hhmm or "CROSS_SESSION",
                "ref_price": ref_price,
                "pred_return": r_pred,
                "pred_price": p_pred,
                "pred_low": p_low,
                "pred_high": p_high,
                "pred_max_high": p_max_high,
                "pred_min_low": p_min_low,
                "ewma_vol": round(sigma_h, 6),
                "ewma_lambda": ew["lambda"],
                "session_bucket": sess,
                "vwap": vwap_info["vwap"],
                "obi": obi_info["obi"],
                "direction": "flat",
                "support_level": sup,
                "resistance_level": res,
                "invalidation_price": inval,
                "credibility_status": cred,
                "status": status,
                "is_cross_session": 1 if is_cross else 0,
                "verify_note": cross_note,
            }
            c.execute(
                """INSERT OR IGNORE INTO rolling_predictions (
                    pred_id, code, trade_date, horizon_min, tier, model_name, model_version,
                    issued_at, data_cutoff_time, target_time, ref_price, pred_return, pred_price,
                    pred_low, pred_high, pred_max_high, pred_min_low, ewma_vol, ewma_lambda,
                    session_bucket, vwap, obi, direction, support_level, resistance_level,
                    invalidation_price, credibility_status, status, is_cross_session, verify_note
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec["pred_id"], rec["code"], rec["trade_date"], rec["horizon_min"], rec["tier"],
                    rec["model_name"], rec["model_version"], rec["issued_at"], rec["data_cutoff_time"],
                    rec["target_time"], rec["ref_price"], rec["pred_return"], rec["pred_price"],
                    rec["pred_low"], rec["pred_high"], rec["pred_max_high"], rec["pred_min_low"],
                    rec["ewma_vol"], rec["ewma_lambda"], rec["session_bucket"], rec["vwap"], rec["obi"],
                    rec["direction"], rec["support_level"], rec["resistance_level"], rec["invalidation_price"],
                    rec["credibility_status"], rec["status"], rec["is_cross_session"], rec["verify_note"],
                ),
            )
            results.append(rec)
    return results


def _classify_obstacle_hit_order(window_bars: list[dict], support: float | None, resistance: float | None) -> str:
    """Chapter 6: Determine which barrier was touched first on completed 1m bars in (t, t+h].
    If a single 1m candle touches BOTH resistance and support, explicitly returns 'both_same_bar_unknown'!
    """
    if not window_bars or (not support and not resistance):
        return "neither"
    for b in window_bars:
        hi = float(b.get("high") or b.get("close") or 0)
        lo = float(b.get("low") or b.get("close") or 0)
        hit_r = bool(resistance and resistance > 0 and hi >= resistance)
        hit_s = bool(support and support > 0 and lo <= support)
        if hit_r and hit_s:
            return "both_same_bar_unknown"
        if hit_r:
            return "hit_resistance_first"
        if hit_s:
            return "hit_support_first"
    return "neither"


def _interval_score(actual: float, low: float, high: float, alpha: float = 0.20) -> float:
    """Proper scoring rule for prediction intervals (lower is better; penalizes both over-wide & misses)."""
    width = max(0.0, high - low)
    below = max(0.0, low - actual)
    above = max(0.0, actual - high)
    return round(width + (2.0 / alpha) * (below + above), 4)


def verify_pending_predictions(code: str, trade_date: str, bars_1m: list[dict], *, now_bj: dt.datetime | None = None) -> dict:
    """Causally verify pending rolling predictions once target_time bar is completed (never overwrites verified rows)."""
    code = db.valid_code(code)
    completed = [b for b in (bars_1m or []) if b.get("complete", True) and b.get("close") and float(b["close"]) > 0]
    bar_map = {str(b["time"])[:5]: b for b in completed}
    verified_at = (now_bj or dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    verified_n = 0
    alpha = float(ROLLING_CONFIG["interval_alpha"])

    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            """SELECT * FROM rolling_predictions
               WHERE code=? AND trade_date=? AND status='pending' AND is_cross_session=0
               ORDER BY data_cutoff_time ASC""",
            (code, trade_date),
        ).fetchall()
        for r in rows:
            d = dict(r)
            target_t = str(d["target_time"])
            cutoff_t = str(d["data_cutoff_time"])
            # Strict causal check: target_time MUST be strictly later than data_cutoff_time!
            if target_t <= cutoff_t:
                c.execute(
                    "UPDATE rolling_predictions SET status='unverifiable', verify_note='因果时间异常(target<=cutoff)', verified_at=? WHERE pred_id=?",
                    (verified_at, d["pred_id"]),
                )
                continue
            t_bar = bar_map.get(target_t)
            if not t_bar:
                continue
            actual_p = float(t_bar["close"])
            if not math.isfinite(actual_p) or actual_p <= 0:
                continue
            win_bars = [
                bar_map[t]
                for t in sorted(bar_map.keys())
                if cutoff_t < t <= target_t
            ]
            actual_hi = max(float(b.get("high") or b["close"]) for b in win_bars) if win_bars else actual_p
            actual_lo = min(float(b.get("low") or b["close"]) for b in win_bars) if win_bars else actual_p

            pred_p = float(d["pred_price"])
            ref_p = float(d["ref_price"])
            p_low = float(d["pred_low"])
            p_high = float(d["pred_high"])
            abs_err = round(abs(actual_p - pred_p), 4)
            rel_err = round(abs_err / actual_p, 6)
            base_err = round(abs(actual_p - ref_p), 4)
            in_band = 1 if (p_low <= actual_p <= p_high) else 0
            # Direction hit: flat counts as hit if |actual - ref| / ref <= 0.1%
            act_dir = "up" if actual_p > ref_p * 1.001 else ("down" if actual_p < ref_p * 0.999 else "flat")
            dir_hit = 1 if act_dir == str(d["direction"]) else 0
            iscore = _interval_score(actual_p, p_low, p_high, alpha=alpha)
            obs_out = _classify_obstacle_hit_order(win_bars, d.get("support_level"), d.get("resistance_level"))

            c.execute(
                """UPDATE rolling_predictions
                   SET status='verified', actual_price=?, actual_high=?, actual_low=?,
                       abs_error=?, rel_error=?, baseline_abs_error=?, in_band=?,
                       direction_hit=?, interval_score=?, obstacle_outcome=?,
                       verify_note='真实完成分钟K线核验', verified_at=?
                   WHERE pred_id=? AND status='pending'""",
                (
                    actual_p, actual_hi, actual_lo, abs_err, rel_err, base_err,
                    in_band, dir_hit, iscore, obs_out, verified_at, d["pred_id"],
                ),
            )
            verified_n += 1
    return {"code": code, "trade_date": trade_date, "verified": verified_n}


def get_stock_rolling_summary(code: str, trade_date: str) -> dict:
    """Return latest 1/3/5/15/30m predictions, full history for the day, and accuracy breakdown."""
    code = db.valid_code(code)
    with db.get_conn() as c:
        ensure_schema(c)
        rows = [
            dict(r)
            for r in c.execute(
                """SELECT * FROM rolling_predictions
                   WHERE code=? AND trade_date=?
                   ORDER BY data_cutoff_time DESC, horizon_min ASC""",
                (code, trade_date),
            ).fetchall()
        ]
    latest_by_h: dict[int, dict] = {}
    for r in rows:
        h = int(r["horizon_min"])
        if h not in latest_by_h:
            latest_by_h[h] = r
    return {
        "code": code,
        "trade_date": trade_date,
        "latest_by_horizon": latest_by_h,
        "history": rows[:120],
        "verified_count": sum(1 for r in rows if r["status"] == "verified"),
        "pending_count": sum(1 for r in rows if r["status"] == "pending"),
    }


def compute_leaderboard(*, window_days: int | None = None, code: str | None = None) -> dict:
    """Chapter 7.3: Long-term multi-horizon (daily + 1/3/5/15/30m) model leaderboard with date-grouped OOS metrics.
    Handles baseline_mae == 0 cleanly (returns skill=None, never inf!).
    """
    with db.get_conn() as c:
        ensure_schema(c)
        reg_rows = [dict(r) for r in c.execute("SELECT * FROM model_registry ORDER BY horizon_min ASC, model_id ASC").fetchall()]
        date_clause = ""
        params: list = []
        if code:
            date_clause += " AND code = ?"
            params.append(db.valid_code(code))
        if window_days and int(window_days) > 0:
            recent_dates = [
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT trade_date FROM rolling_predictions WHERE status='verified' ORDER BY trade_date DESC LIMIT ?",
                    (int(window_days),),
                ).fetchall()
            ]
            if recent_dates:
                ph = ",".join("?" for _ in recent_dates)
                date_clause += f" AND trade_date IN ({ph})"
                params.extend(recent_dates)
            else:
                date_clause += " AND 1=0"

        ver_rows = [
            dict(r)
            for r in c.execute(
                f"SELECT * FROM rolling_predictions WHERE status='verified'{date_clause} ORDER BY trade_date ASC, data_cutoff_time ASC",
                params,
            ).fetchall()
        ]

    # Group by (horizon_min, model_name, tier) AND date-grouped stats (to avoid overlapping rolling window inflation!)
    grouped: dict[tuple[int, str, str], list[dict]] = {}
    for r in ver_rows:
        key = (int(r["horizon_min"]), str(r["model_name"]), str(r["tier"]))
        grouped.setdefault(key, []).append(r)

    entries: list[dict] = []
    for h in HORIZONS_ALL:
        tier = "experimental_micro" if h in HORIZONS_EXPERIMENTAL else "intraday_rolling"
        mname = f"ewma_log_return_{h}m"
        items = grouped.get((h, mname, tier), [])
        distinct_days = sorted({x["trade_date"] for x in items})
        n = len(items)
        if n == 0:
            entries.append(
                {
                    "horizon_min": h,
                    "label": f"{h}分钟{'（实验）' if tier == 'experimental_micro' else '（滚动）'}",
                    "model_name": mname,
                    "tier": tier,
                    "status": "data_insufficient",
                    "status_label": "数据不足（研究观察中）",
                    "verified_samples": 0,
                    "distinct_days": 0,
                    "mae": None,
                    "baseline_mae": None,
                    "rel_error_pct": None,
                    "skill": None,
                    "baseline_zero_error": False,
                    "band_hit_rate_pct": None,
                    "avg_band_width_pct": None,
                    "direction_hit_rate_pct": None,
                    "interval_score": None,
                    "max_error": None,
                    "obstacle_counts": {"hit_resistance_first": 0, "hit_support_first": 0, "both_same_bar_unknown": 0, "neither": 0},
                }
            )
            continue

        # Date-grouped averaging prevents overlapping 15m/30m predictions on one noisy day from dominating
        by_day: dict[str, list[dict]] = {}
        for x in items:
            by_day.setdefault(x["trade_date"], []).append(x)
        day_maes = [fmean(float(x["abs_error"]) for x in dlist) for dlist in by_day.values()]
        day_bmaes = [fmean(float(x["baseline_abs_error"]) for x in dlist) for dlist in by_day.values()]
        mae = round(fmean(day_maes), 4)
        bmae = round(fmean(day_bmaes), 4)
        rel_pct = round(100.0 * fmean(float(x["rel_error"]) for x in items), 3)
        if bmae <= 1e-12:
            skill = None
            base_zero = True
        else:
            skill = round(1.0 - (mae / bmae), 4)
            base_zero = False
        band_hit = round(100.0 * fmean(int(x["in_band"] or 0) for x in items), 1)
        band_w = round(100.0 * fmean((float(x["pred_high"]) - float(x["pred_low"])) / max(0.01, float(x["ref_price"])) for x in items), 2)
        dir_hit = round(100.0 * fmean(int(x["direction_hit"] or 0) for x in items), 1)
        iscore = round(fmean(float(x["interval_score"] or 0.0) for x in items), 4)
        max_err = round(max(float(x["abs_error"]) for x in items), 4)

        obs_counts = {"hit_resistance_first": 0, "hit_support_first": 0, "both_same_bar_unknown": 0, "neither": 0}
        for x in items:
            oc = str(x.get("obstacle_outcome") or "neither")
            if oc in obs_counts:
                obs_counts[oc] += 1

        days_n = len(distinct_days)
        if days_n < int(ROLLING_CONFIG["min_training_days"]):
            st_code, st_lbl = "experimental", f"实验研究（已积累 {days_n}/{ROLLING_CONFIG['min_training_days']} 交易日）"
        elif skill is not None and skill > 0.02 and 70.0 <= band_hit <= 90.0:
            st_code, st_lbl = "candidate", "候选模型（待独立样本外终验）"
        else:
            st_code, st_lbl = "pending_validation", "待验证（尚未跑赢朴素基准）"

        entries.append(
            {
                "horizon_min": h,
                "label": f"{h}分钟{'（实验）' if tier == 'experimental_micro' else '（滚动）'}",
                "model_name": mname,
                "tier": tier,
                "status": st_code,
                "status_label": st_lbl,
                "verified_samples": n,
                "distinct_days": days_n,
                "mae": mae,
                "baseline_mae": bmae,
                "rel_error_pct": rel_pct,
                "skill": skill,
                "baseline_zero_error": base_zero,
                "band_hit_rate_pct": band_hit,
                "avg_band_width_pct": band_w,
                "direction_hit_rate_pct": dir_hit,
                "interval_score": iscore,
                "max_error": max_err,
                "obstacle_counts": obs_counts,
            }
        )

    return {
        "window_days": window_days or "all",
        "model_version": MODEL_CONFIG_VERSION,
        "horizons": entries,
        "registry": reg_rows,
        "note": "所有短周期模型默认处于研究观察模式；采用按交易日分组均值评估防止重叠窗口虚增样本；绝不自动修改实盘交易纪律。",
    }


def analyze_deviation(
    *,
    actual_price: float | None,
    pred_price: float | None,
    pred_low: float | None,
    pred_high: float | None,
    market_chg_pct: float | None = None,
    sector_chg_pct: float | None = None,
    v_ratio: float | None = None,
    vwap: float | None = None,
    support: float | None = None,
    resistance: float | None = None,
    quote_age_sec: float | None = None,
    invalidation_price: float | None = None,
) -> dict:
    """Chapter 8 / GPT Section 4: Objective deviation attribution (NEVER fabricates '主力吸筹/洗盘/出货')."""
    if actual_price is None or pred_price is None or actual_price <= 0 or pred_price <= 0:
        return {
            "deviated": False,
            "severity": "none",
            "factors": [],
            "summary": "缺少有效现价或预测基线，暂不触发偏差分析。",
            "reassess_needed": False,
        }
    diff = round(actual_price - pred_price, 4)
    diff_pct = round((diff / pred_price) * 100.0, 2)
    outside_band = bool(
        (pred_low is not None and actual_price < pred_low)
        or (pred_high is not None and actual_price > pred_high)
    )
    factors: list[str] = []
    if quote_age_sec is not None and quote_age_sec > 30.0:
        factors.append(f"行情数据延迟约 {quote_age_sec:.0f} 秒（先排除数据源滞后）")
    if invalidation_price is not None and actual_price <= invalidation_price:
        factors.append(f"已跌破原剧本失效位 {invalidation_price:.2f} 元（严禁因预测反弹放宽硬止损）")
    if market_chg_pct is not None and abs(market_chg_pct) >= 0.8:
        factors.append(f"大盘同步大幅波动({market_chg_pct:+.2f}%)")
    if sector_chg_pct is not None and abs(sector_chg_pct) >= 1.2:
        factors.append(f"所属板块联动显著({sector_chg_pct:+.2f}%)")
    if v_ratio is not None and v_ratio >= 2.0:
        factors.append(f"成交量异常放大(量比 {v_ratio:.2f})")
    elif v_ratio is not None and 0 < v_ratio <= 0.5:
        factors.append(f"成交量显著萎缩(量比 {v_ratio:.2f})")
    if vwap is not None and vwap > 0:
        vwap_dev = ((actual_price / vwap) - 1.0) * 100.0
        if abs(vwap_dev) >= 1.0:
            factors.append(f"偏离当日真实分时均价 VWAP {vwap:.2f} ({vwap_dev:+.2f}%)")
    if resistance is not None and actual_price >= resistance:
        factors.append(f"触及或突破参考压力位 {resistance:.2f}")
    if support is not None and actual_price <= support:
        factors.append(f"触及或跌破参考支撑位 {support:.2f}")

    if not outside_band and abs(diff_pct) < 0.8:
        return {
            "deviated": False,
            "severity": "normal",
            "diff": diff,
            "diff_pct": diff_pct,
            "factors": factors,
            "summary": f"现价 {actual_price:.2f} 位于预测区间内（偏差 {diff:+.2f} / {diff_pct:+.2f}%），走势与预期一致。",
            "reassess_needed": False,
        }

    if not factors:
        factors.append("客观数据未见显著大盘/板块/量能/关键位归因，原因标记为未知（严禁主观臆测主力吸筹、洗盘或出货）")

    return {
        "deviated": True,
        "severity": "high" if (invalidation_price and actual_price <= invalidation_price) else "medium",
        "diff": diff,
        "diff_pct": diff_pct,
        "factors": factors,
        "summary": f"现价 {actual_price:.2f} 偏离预测中位 {pred_price:.2f}（{diff:+.2f} / {diff_pct:+.2f}%）：{'；'.join(factors)}。",
        "reassess_needed": True,
    }
