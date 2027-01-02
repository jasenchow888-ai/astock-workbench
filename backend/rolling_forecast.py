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
import hashlib
import json
import math
import random
import uuid
from statistics import fmean
import threading
import time

from . import db, ledger, minute_archive, rolling_models
from .market_data import BJ_TZ, parse_quote_timestamp_bj
from .model_config import MODEL_CONFIG_VERSION, ROLLING_CONFIG

ROLLING_MODEL_VERSION = "v1.9.4-rolling-2"

HORIZONS_ALL = (1, 3, 5, 15, 30)
HORIZONS_EXTENDED = (1, 3, 5, 15, 30, 60)
HORIZONS_ROLLING = (5, 15, 30, 60)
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
    """CREATE TABLE IF NOT EXISTS rolling_prediction_audit (
        pred_id TEXT PRIMARY KEY, reason TEXT NOT NULL, recorded_at TEXT NOT NULL
    )""",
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
    ("rolling_60m_ewma", 60, "intraday_rolling", "ewma_log_return", "experimental", "60分钟对数收益率+EWMA动态波动基线"),
    ("micro_1m_ewma", 1, "experimental_micro", "ewma_log_return", "experimental", "1分钟实验性精细研究模型（不作实盘信号）"),
    ("micro_3m_ewma", 3, "experimental_micro", "ewma_log_return", "experimental", "3分钟实验性精细研究模型（不作实盘信号）"),
    ("momentum_reversion_research", 15, "intraday_rolling", "momentum_reversion", "experimental", "动量与均值回归，固定参数待验证"),
    ("kalman_local_trend_research", 15, "intraday_rolling", "kalman_local_trend", "experimental", "卡尔曼局部趋势，固定参数待验证"),
    ("ridge_ext", 15, "research_framework", "ridge_regression", "data_insufficient", "正则化回归待训练"),
    ("kalman_trend_ext", 15, "research_framework", "kalman_filter", "data_insufficient", "Kalman Filter 动态趋势框架（待≥30交易日真实分钟训练）"),
    ("minute_knn_ext", 15, "research_framework", "minute_knn", "data_insufficient", "分钟相似路径 KNN 框架（待≥30交易日真实分钟训练）"),
    ("quantile_reg_ext", 15, "research_framework", "quantile_regression", "data_insufficient", "分位数回归框架（待≥30交易日真实分钟训练）"),
    ("lightgbm_ext", 15, "research_framework", "lightgbm", "data_insufficient", "LightGBM 多特征融合框架（待≥30交易日真实分钟训练）"),
)


_RF_SCHEMA_READY: set[tuple] = set()


def ensure_schema(conn=None):
    def _init(c):
        for sql in _SCHEMA_SQL:
            c.execute(sql)
        columns = {r[1] for r in c.execute("PRAGMA table_info(rolling_predictions)")}
        defaults = {
            "config_fingerprint": "",
            "run_mode": "legacy",
            "model_family": "ewma_log_return",
            "cutoff_ab_type": "",
            "cutoff_ab_evidence": "",
            "cutoff_ab_ts": "",
            "cutoff_ab_provenance": "",
        }
        if not defaults.keys() <= columns and not c.in_transaction:
            c.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in c.execute("PRAGMA table_info(rolling_predictions)")}
        for column, default in defaults.items():
            if column not in columns:
                c.execute(f"ALTER TABLE rolling_predictions ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'")
        existing = {r[0] for r in c.execute("SELECT model_id FROM model_registry")}
        missing = [model for model in _DEFAULT_MODELS if model[0] not in existing]
        for mid, hmin, tier, fam, st, note in missing:
            c.execute(
                """INSERT OR IGNORE INTO model_registry
                   (model_id, horizon_min, tier, family, status, version, params_json, note)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (mid, hmin, tier, fam, st, MODEL_CONFIG_VERSION, json.dumps({"ewma_lambda": ROLLING_CONFIG["ewma_lambda"]}), note),
            )
    if conn is not None:
        _init(conn)
        return
    key = db.schema_cache_key()
    if key[2] and key in _RF_SCHEMA_READY:
        return
    with db.get_conn() as c:
        _init(c)
    key_after = db.schema_cache_key()
    if key_after[2]:
        _RF_SCHEMA_READY.add(key_after)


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
    tot_amt = shares = 0.0
    for bar in bars_1m:
        # Legacy unlabelled production archives cannot establish the input unit.
        implicit = ("lots" if volume_in_lots else "shares") if not bar.get("source") else None
        volume_unit = bar.get("volume_unit") or implicit
        amount_unit = bar.get("amount_unit") or ("yuan" if not bar.get("source") else None)
        if volume_unit not in {"shares", "lots"} or amount_unit != "yuan":
            return {"vwap": None, "status": "unit_unverified"}
        amount = minute_archive._opt_nonneg_num(bar["amount"])
        volume = minute_archive._opt_nonneg_num(bar["volume"])
        if amount is None or volume is None:
            return {"vwap": None, "status": "invalid_amount_or_volume"}
        tot_amt += amount
        shares += volume * (100 if volume_unit == "lots" else 1)
    if tot_amt <= 0 or shares <= 0:
        return {"vwap": None, "status": "zero_turnover"}
    return {"vwap": round(tot_amt / shares, 4), "status": "verified"}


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
            if not _adjacent(t_prev, t_cur):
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


def _market_clock(now):
    if now is None:
        return dt.datetime.now(BJ_TZ)
    return now.astimezone(BJ_TZ) if now.tzinfo else now.replace(tzinfo=BJ_TZ)


def _adjacent(first, second):
    a, b = _hhmm_to_min(first), _hhmm_to_min(second)
    return a is not None and b is not None and b == a + 1


def completed_minute_bars(rows, day, now):
    """Only finite, date-aligned exchange minute ends visible at the as-of time."""
    if not ledger.trading(day) or day > now.date().isoformat():
        return []
    buffer_sec = ROLLING_CONFIG["minute_close_buffer_sec"]
    cutoff = now - dt.timedelta(seconds=buffer_sec)
    bars = {}
    for bar in rows or ():
        minute = str(bar.get("time", ""))[:5]
        raw_stamp = bar.get("source_time") or bar.get("ts")
        if raw_stamp:
            timestamp = "".join(ch for ch in str(raw_stamp) if ch.isdigit())
            if len(timestamp) == 12:
                timestamp += "00"
            source_at = parse_quote_timestamp_bj(timestamp)
            if source_at is not None and (source_at.date().isoformat() != day or source_at > cutoff):
                continue
        if (
            minute not in minute_archive._TRADING_MINUTES_240
            or not bar.get("complete", True)
            or bar.get("is_demo")
            or bar.get("suspended")
            or bar.get("bar_kind", "minute_ohlc") != "minute_ohlc"
            or any(bar.get(key) not in (None, "", day) for key in ("date", "trade_date"))
            or dt.datetime.fromisoformat(f"{day} {minute}:00").replace(tzinfo=BJ_TZ) > cutoff
        ):
            continue
        prices = [bar.get(key) for key in ("open", "high", "low", "close")]
        if not all(minute_archive._valid_num(price) for price in prices):
            continue
        opening, high, low, close = prices
        if low <= min(opening, close) <= max(opening, close) <= high:
            bars[minute] = bar
    return [bars[minute] for minute in sorted(bars)]


def _continuous_tail(completed):
    start = len(completed) - 1
    while start > 0:
        a, b = completed[start - 1:start + 1]
        if not _adjacent(a["time"][:5], b["time"][:5]) or a.get("source") != b.get("source"):
            break
        start -= 1
    return completed[start:]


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
    run_mode: str = "live",
    families: tuple[str, ...] = ("ewma_log_return",),
    clock_fn=None,
    cutoff_ab_type: str | None = None,
    cutoff_ab_evidence: str | None = None,
    cutoff_ab_evidence_at: str | None = None,
) -> list[dict]:
    """Freeze research signals. The live mode records only fresh, future-target cases."""
    code = db.valid_code(code)
    now = _market_clock(now_bj)
    if run_mode not in ("live", "research"):
        raise ValueError("未知预测运行模式")
    if run_mode == "live" and trade_date != now.date().isoformat():
        return []
    completed = completed_minute_bars(bars_1m, trade_date, now)
    if not completed:
        return []
    latest = completed[-1]
    cutoff = latest["time"][:5]
    ref_price = float(latest["close"])
    cutoff_dt = dt.datetime.fromisoformat(f"{trade_date} {cutoff}:00").replace(tzinfo=BJ_TZ)
    if run_mode == "live" and (now - cutoff_dt).total_seconds() > ROLLING_CONFIG["max_cutoff_age_sec"]:
        return []
    closes = [float(b["close"]) for b in _continuous_tail(completed)]
    ew = compute_ewma_volatility(closes, lam=ewma_lambda)
    # Fallback conservative 1m sigma if fewer than 2 bars (0.15% per minute research floor)
    sigma_1m = float(ew["sigma_1m"]) if ew["sigma_1m"] is not None else 0.0015
    sigma_1m = max(0.0005, min(0.02, sigma_1m))
    sess = classify_intraday_session(cutoff)
    sess_vol = estimate_session_vol_multiplier(code, sess, trade_date)
    vwap_info = compute_vwap_verified(completed, volume_in_lots=not latest.get("source"))
    obi_info = compute_obi(orderbook)

    # Support / Resistance fallback from completed intraday extremes if not provided
    day_high = max(float(b.get("high") or b["close"]) for b in completed)
    day_low = min(float(b.get("low") or b["close"]) for b in completed)
    sup = round(float(support_level), 2) if (support_level and support_level > 0) else round(day_low, 2)
    res = round(float(resistance_level), 2) if (resistance_level and resistance_level > 0) else round(day_high, 2)

    z80 = float(ROLLING_CONFIG["band_z_80"])
    results: list[dict] = []

    db.yield_if_patrol_active(max_wait=0.05)
    with db.get_conn() as c:
        ensure_schema(c)
        if not c.in_transaction:
            c.execute("BEGIN IMMEDIATE")
        issue_clock = _market_clock(clock_fn()) if run_mode == "live" and clock_fn else now
        if run_mode == "live" and not (0 <= (issue_clock - cutoff_dt).total_seconds() <= ROLLING_CONFIG["max_cutoff_age_sec"]):
            return []
        issued_at = issue_clock.strftime("%Y-%m-%d %H:%M:%S")
        # v1.10.4.9 Item 2: Strict second-level causal A/B freeze at EXACT HH:MM:00 (NEVER HH:MM:59!).
        # NEVER rely solely on state_changed_at — ab_type & evidence_json actual update time MUST be <= HH:MM:00!
        cutoff_strict = f"{trade_date} {cutoff}:00"
        frozen_ab_type = ""
        frozen_ab_ev = ""
        frozen_ab_ts = ""
        frozen_ab_prov = ""
        if cutoff_ab_type is not None:
            cand_ab = str(cutoff_ab_type or "").strip()
            ev_at = str(cutoff_ab_evidence_at or "").strip()[:19]
            if cand_ab and cand_ab != "unclassified" and ev_at and ev_at <= cutoff_strict:
                # v1.10.5 §8.4: an explicit label is only causal when the caller proves WHEN it was known.
                frozen_ab_type = cand_ab
                frozen_ab_ev = str(cutoff_ab_evidence or "").strip()[:400]
                frozen_ab_ts = ev_at
                frozen_ab_prov = "explicit_caller_time_verified"
            elif cand_ab and cand_ab != "unclassified":
                # Never forge the cutoff time as the evidence time (pre-v1.10.5 behaviour).
                frozen_ab_type = "unclassified"
                frozen_ab_prov = "unclassified_explicit_no_time_evidence"
            else:
                frozen_ab_type = "unclassified"
                frozen_ab_prov = "explicit_unclassified"
        else:
            # Step 1: Prefer immutable append-only historical snapshot strictly <= HH:MM:00
            has_snap_tbl = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v1_research_ab_snapshots'").fetchone())
            snap_cols = {r[1] for r in c.execute("PRAGMA table_info(v1_research_ab_snapshots)")} if has_snap_tbl else set()
            if has_snap_tbl and "persisted_at" in snap_cols:
                # v1.10.5 §8.4: the snapshot must have been PERSISTED (effective write clock) by the cutoff —
                # recorded_at alone is the round start and can precede the real write by up to a whole round.
                # Legacy rows without persisted_at are never treated as proof.
                snap_row = c.execute(
                    """SELECT ab_type, evidence_json, persisted_at FROM v1_research_ab_snapshots
                       WHERE trade_date=? AND code=? AND COALESCE(ab_type,'')!=''
                         AND COALESCE(persisted_at,'')!='' AND persisted_at <= ? AND recorded_at <= ?
                       ORDER BY persisted_at DESC, id DESC LIMIT 1""",
                    (trade_date, code, cutoff_strict, cutoff_strict),
                ).fetchone()
                if snap_row:
                    frozen_ab_type = str(snap_row[0] or "").strip()
                    frozen_ab_ev = str(snap_row[1] or "")[:400]
                    frozen_ab_ts = str(snap_row[2] or "").strip()
                    frozen_ab_prov = "snapshot_verified"

            # Step 2: If no snapshot found, only accept v1_research_signal_states when ALL actual update timestamps <= HH:MM:00!
            if not frozen_ab_type:
                has_ab_tbl = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v1_research_signal_states'").fetchone())
                if has_ab_tbl:
                    ab_cols = {r[1] for r in c.execute("PRAGMA table_info(v1_research_signal_states)")}
                    if "ab_type" in ab_cols and "updated_at" in ab_cols:
                        ev_col = "evidence_json" if "evidence_json" in ab_cols else "''"
                        ab_upd_col = "ab_updated_at" if "ab_updated_at" in ab_cols else "''"
                        st_chg_col = "state_changed_at" if "state_changed_at" in ab_cols else "''"
                        pers_col = "persisted_at" if "persisted_at" in ab_cols else "''"
                        st_rows = c.execute(
                            f"SELECT ab_type, {ev_col}, updated_at, {ab_upd_col}, {st_chg_col}, {pers_col} "
                            f"FROM v1_research_signal_states WHERE trade_date=? AND code=? AND COALESCE(ab_type,'')!='' "
                            f"ORDER BY updated_at DESC",
                            (trade_date, code),
                        ).fetchall()
                        # Find a row provably NOT mutated after cutoff_strict
                        provable = None
                        saw_post_cutoff = False
                        saw_missing_ts = False
                        for sr in st_rows:
                            upd_ts = str(sr[2] or "").strip()
                            ab_ts = str(sr[3] or "").strip()
                            chg_ts = str(sr[4] or "").strip()
                            if not upd_ts or upd_ts > cutoff_strict:
                                saw_post_cutoff = True
                                continue
                            if ab_ts and ab_ts > cutoff_strict:
                                saw_post_cutoff = True
                                continue
                            if chg_ts and chg_ts > cutoff_strict:
                                saw_post_cutoff = True
                                continue
                            pers_ts = str(sr[5] or "").strip()
                            if pers_ts and pers_ts > cutoff_strict:
                                saw_post_cutoff = True
                                continue
                            if not (ab_ts and chg_ts and pers_ts):
                                # v1.10.5 §8.4: a missing timestamp is NOT evidence of being pre-cutoff.
                                saw_missing_ts = True
                                continue
                            provable = sr
                            break
                        if provable is not None:
                            frozen_ab_type = str(provable[0] or "").strip()
                            frozen_ab_ev = str(provable[1] or "")[:400]
                            frozen_ab_ts = max(t for t in (str(provable[2] or ""), str(provable[3] or ""), str(provable[4] or ""), str(provable[5] or "")) if t)
                            frozen_ab_prov = "state_verified"
                        elif saw_post_cutoff:
                            frozen_ab_type = "unclassified"
                            frozen_ab_prov = "unclassified_post_cutoff_mutated"
                        elif saw_missing_ts:
                            frozen_ab_type = "unclassified"
                            frozen_ab_prov = "unclassified_legacy_missing_timestamp"
                        else:
                            frozen_ab_type = "unclassified"
                            frozen_ab_prov = "unclassified_no_snapshot"
                if not frozen_ab_type:
                    frozen_ab_type = "unclassified"
                    frozen_ab_prov = "unclassified_no_snapshot"

        fingerprint = hashlib.sha256(json.dumps(
            {"config": ROLLING_CONFIG, "lambda": ew["lambda"]}, sort_keys=True,
        ).encode()).hexdigest()
        for h, family in ((h, family) for family in families for h in horizons):
            h_int = int(h)
            tier = "experimental_micro" if h_int in HORIZONS_EXPERIMENTAL else "intraday_rolling"
            target_hhmm, is_cross, cross_note = resolve_target_minute(cutoff, h_int)

            # Independent horizon sigma (with empirical session adjustment; never splitting 30m into 1m!)
            sigma_h = sigma_1m * math.sqrt(h_int) * float(sess_vol["multiplier"])
            if target_hhmm and issue_clock >= dt.datetime.fromisoformat(f"{trade_date} {target_hhmm}:00").replace(tzinfo=BJ_TZ):
                continue
            r_pred = rolling_models.MODELS[family](closes, h_int)
            if r_pred is None:
                continue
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
            # Qualify the storage key without rewriting old immutable rows.
            model_name = f"{family}_{h_int}m@{ROLLING_MODEL_VERSION}@{fingerprint}@{run_mode}"
            if family != "ewma_log_return":
                cred = "research_candidate_uncalibrated"

            rec = {
                "pred_id": pred_id,
                "code": code,
                "trade_date": trade_date,
                "horizon_min": h_int,
                "tier": tier,
                "model_name": model_name,
                "model_version": ROLLING_MODEL_VERSION,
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
                "direction": "up" if p_pred > ref_price * 1.001 else "down" if p_pred < ref_price * 0.999 else "flat",
                "model_family": family,
                "run_mode": run_mode,
                "config_fingerprint": fingerprint,
                "cutoff_ab_type": frozen_ab_type,
                "cutoff_ab_evidence": frozen_ab_ev,
                "cutoff_ab_ts": frozen_ab_ts,
                "cutoff_ab_provenance": frozen_ab_prov,
                "support_level": sup,
                "resistance_level": res,
                "invalidation_price": inval,
                "credibility_status": cred,
                "status": status,
                "is_cross_session": 1 if is_cross else 0,
                "verify_note": cross_note,
            }
            inserted = c.execute(
                """INSERT OR IGNORE INTO rolling_predictions (
                    pred_id, code, trade_date, horizon_min, tier, model_name, model_version,
                    issued_at, data_cutoff_time, target_time, ref_price, pred_return, pred_price,
                    pred_low, pred_high, pred_max_high, pred_min_low, ewma_vol, ewma_lambda,
                    session_bucket, vwap, obi, direction, support_level, resistance_level,
                    invalidation_price, credibility_status, status, is_cross_session, verify_note,
                    model_family, run_mode, config_fingerprint, cutoff_ab_type, cutoff_ab_evidence,
                    cutoff_ab_ts, cutoff_ab_provenance
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec["pred_id"], rec["code"], rec["trade_date"], rec["horizon_min"], rec["tier"],
                    rec["model_name"], rec["model_version"], rec["issued_at"], rec["data_cutoff_time"],
                    rec["target_time"], rec["ref_price"], rec["pred_return"], rec["pred_price"],
                    rec["pred_low"], rec["pred_high"], rec["pred_max_high"], rec["pred_min_low"],
                    rec["ewma_vol"], rec["ewma_lambda"], rec["session_bucket"], rec["vwap"], rec["obi"],
                    rec["direction"], rec["support_level"], rec["resistance_level"], rec["invalidation_price"],
                    rec["credibility_status"], rec["status"], rec["is_cross_session"], rec["verify_note"],
                    rec["model_family"], rec["run_mode"], rec["config_fingerprint"],
                    rec["cutoff_ab_type"], rec["cutoff_ab_evidence"],
                    rec["cutoff_ab_ts"], rec["cutoff_ab_provenance"],
                ),
            )
            if inserted.rowcount:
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
    now = _market_clock(now_bj)
    completed = completed_minute_bars(bars_1m, trade_date, now)
    bar_map = {str(b["time"])[:5]: b for b in completed}
    verified_at = now.strftime("%Y-%m-%d %H:%M:%S")
    verified_n = 0
    alpha = float(ROLLING_CONFIG["interval_alpha"])

    db.yield_if_patrol_active(max_wait=0.05)
    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            """SELECT * FROM rolling_predictions
               WHERE code=? AND trade_date=? AND status='pending' AND is_cross_session=0
               AND NOT EXISTS (SELECT 1 FROM rolling_prediction_audit a WHERE a.pred_id=rolling_predictions.pred_id)
               ORDER BY data_cutoff_time ASC""",
            (code, trade_date),
        ).fetchall()
        for r in rows:
            d = dict(r)
            target_t = str(d["target_time"])
            cutoff_t = str(d["data_cutoff_time"])
            cutoff_at = f"{trade_date} {cutoff_t}:00"
            target_at = f"{trade_date} {target_t}:00"
            expected_target, crosses_session, _ = resolve_target_minute(cutoff_t, d["horizon_min"])
            if crosses_session or target_t != expected_target or not cutoff_at <= d["issued_at"] < target_at:
                c.execute(
                    "INSERT OR IGNORE INTO rolling_prediction_audit VALUES (?, ?, ?)",
                    (d["pred_id"], "预测生成时间不在数据截止与目标之间", verified_at),
                )
                continue
            t_bar = bar_map.get(target_t)
            if not t_bar:
                continue
            actual_p = float(t_bar["close"])
            if not math.isfinite(actual_p) or actual_p <= 0:
                continue
            expected = [t for t in minute_archive._TRADING_MINUTES_240 if cutoff_t < t <= target_t]
            # Target close is useful even when there is no evidence for the entire path.
            full_window = len(expected) == d["horizon_min"] and all(t in bar_map for t in expected)
            win_bars = [bar_map[t] for t in expected] if full_window else []
            actual_hi = max(b["high"] for b in win_bars) if full_window else None
            actual_lo = min(b["low"] for b in win_bars) if full_window else None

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
            obs_out = _classify_obstacle_hit_order(win_bars, d.get("support_level"), d.get("resistance_level")) if full_window else "unknown_missing_minutes"

            updated = c.execute(
                """UPDATE rolling_predictions
                   SET status='verified', actual_price=?, actual_high=?, actual_low=?,
                       abs_error=?, rel_error=?, baseline_abs_error=?, in_band=?,
                       direction_hit=?, interval_score=?, obstacle_outcome=?,
                       verify_note=?, verified_at=?
                   WHERE pred_id=? AND status='pending'""",
                (
                    actual_p, actual_hi, actual_lo, abs_err, rel_err, base_err,
                    in_band, dir_hit, iscore, obs_out,
                    "真实完成分钟K线核验" if full_window else "仅目标收盘价可核验，预测窗口缺分钟", verified_at, d["pred_id"],
                ),
            )
            verified_n += updated.rowcount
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
                   AND NOT EXISTS (SELECT 1 FROM rolling_prediction_audit a WHERE a.pred_id=rolling_predictions.pred_id)
                   ORDER BY data_cutoff_time DESC, horizon_min ASC, (model_family != 'ewma_log_return'), (run_mode != 'live')""",
                (code, trade_date),
            ).fetchall()
        ]
    return _build_stock_rolling_summary(code, trade_date, rows)


def _build_stock_rolling_summary(code: str, trade_date: str, rows: list[dict]) -> dict:
    latest_by_h: dict[int, dict] = {}
    latest_by_family: dict[str, dict[int, dict]] = {}
    # Group rows by (horizon_min, data_cutoff_time, target_time) for strict same-cutoff 3-model comparison!
    by_h_cutoff: dict[int, dict[tuple[str, str], dict[str, dict]]] = {}
    for r in sorted(rows, key=lambda x: (x.get("run_mode") != "live", str(x.get("data_cutoff_time") or "")), reverse=False):
        h = int(r["horizon_min"])
        fam = str(r.get("model_family") or r.get("model_name") or "ewma_log_return")
        by_horizon = latest_by_family.setdefault(fam, {})
        if h not in by_horizon or str(r.get("data_cutoff_time") or "") > str(by_horizon[h].get("data_cutoff_time") or ""):
            by_horizon[h] = r
        if fam == "ewma_log_return":
            if h not in latest_by_h or str(r.get("data_cutoff_time") or "") > str(latest_by_h[h].get("data_cutoff_time") or ""):
                latest_by_h[h] = r
        ckey = (str(r.get("data_cutoff_time") or ""), str(r.get("target_time") or ""))
        bucket = by_h_cutoff.setdefault(h, {}).setdefault(ckey, {})
        if fam not in bucket or (bucket[fam].get("run_mode") != "live" and r.get("run_mode") == "live"):
            bucket[fam] = r

    # Build strict same-cutoff comparison per horizon (1/3/5/15/30/60m)
    same_cutoff_comparison: dict[str, dict] = {}
    for h in HORIZONS_EXTENDED:
        cand_map = by_h_cutoff.get(h) or {}
        if not cand_map:
            same_cutoff_comparison[str(h)] = {
                "horizon_min": h,
                "data_cutoff_time": "",
                "target_time": "",
                "aligned_models_count": 0,
                "models": {
                    fam: {
                        "model_family": fam,
                        "label": rolling_models.LABELS.get(fam, fam),
                        "description": rolling_models.DESCRIPTIONS.get(fam, ""),
                        "available": False,
                    }
                    for fam in rolling_models.MODEL_ORDER
                },
            }
            continue
        # Pick the latest cutoff that has live predictions (preferring latest cutoff time, then most models aligned)
        best_ckey = max(
            cand_map.keys(),
            key=lambda ck: (
                any(m.get("run_mode") == "live" for m in cand_map[ck].values()),
                ck[0],
                len(cand_map[ck]),
            ),
        )
        m_bucket = cand_map[best_ckey]
        m_out = {}
        for fam in rolling_models.MODEL_ORDER:
            rec = m_bucket.get(fam)
            if rec:
                m_out[fam] = {
                    "model_family": fam,
                    "label": rolling_models.LABELS.get(fam, fam),
                    "description": rolling_models.DESCRIPTIONS.get(fam, ""),
                    "available": True,
                    "pred_id": rec.get("pred_id"),
                    "issued_at": rec.get("issued_at"),
                    "data_cutoff_time": rec.get("data_cutoff_time"),
                    "target_time": rec.get("target_time"),
                    "ref_price": rec.get("ref_price"),
                    "pred_price": rec.get("pred_price"),
                    "pred_low": rec.get("pred_low"),
                    "pred_high": rec.get("pred_high"),
                    "pred_return": rec.get("pred_return"),
                    "direction": rec.get("direction"),
                    "status": rec.get("status"),
                    "actual_price": rec.get("actual_price"),
                    "abs_error": rec.get("abs_error"),
                    "in_band": rec.get("in_band"),
                    "run_mode": rec.get("run_mode"),
                }
            else:
                m_out[fam] = {
                    "model_family": fam,
                    "label": rolling_models.LABELS.get(fam, fam),
                    "description": rolling_models.DESCRIPTIONS.get(fam, ""),
                    "available": False,
                }
        same_cutoff_comparison[str(h)] = {
            "horizon_min": h,
            "data_cutoff_time": best_ckey[0],
            "target_time": best_ckey[1],
            "aligned_models_count": sum(1 for v in m_out.values() if v.get("available")),
            "models": m_out,
        }

    # Part II §7: Strictly descriptive 3-model consensus & divergence stats per horizon (same cutoff only!)
    consensus_by_h: dict[str, dict] = {}
    for hk, grp in same_cutoff_comparison.items():
        pts, los, his = [], [], []
        up_n = dn_n = fl_n = 0
        ref_p_val = None
        for fam in rolling_models.MODEL_ORDER:
            rec = (grp.get("models") or {}).get(fam)
            if not rec or rec.get("pred_price") is None:
                continue
            pp = float(rec["pred_price"])
            pts.append(pp)
            if ref_p_val is None and rec.get("ref_price"):
                ref_p_val = float(rec["ref_price"])
            d_s = str(rec.get("direction") or "flat")
            if d_s == "up":
                up_n += 1
            elif d_s == "down":
                dn_n += 1
            else:
                fl_n += 1
            if rec.get("pred_low") is not None and rec.get("pred_high") is not None:
                los.append(float(rec["pred_low"]))
                his.append(float(rec["pred_high"]))
        n_m = len(pts)
        spread = round(max(pts) - min(pts), 4) if n_m >= 2 else (0.0 if n_m == 1 else None)
        std_v = round(math.sqrt(sum((x - sum(pts) / n_m) ** 2 for x in pts) / n_m), 4) if n_m >= 2 else (0.0 if n_m == 1 else None)
        ov_pct = None
        if len(los) >= 2:
            u_w = max(his) - min(los)
            i_w = max(0.0, min(his) - max(los))
            ov_pct = round(100.0 * i_w / u_w, 1) if u_w > 1e-9 else 100.0
        consensus_by_h[hk] = {
            "horizon_min": int(hk),
            "aligned_model_count": n_m,
            "bullish_count": up_n,
            "bearish_count": dn_n,
            "flat_count": fl_n,
            "same_direction_count": max(up_n, dn_n, fl_n) if n_m > 0 else 0,
            "opposite_direction_count": min(up_n, dn_n) if (up_n > 0 and dn_n > 0) else 0,
            "max_price_diff_yuan": spread,
            "max_price_diff_pct": round(100.0 * spread / ref_p_val, 3) if (spread is not None and ref_p_val and ref_p_val > 0) else None,
            "price_std_yuan": std_v,
            "band_overlap_pct": ov_pct,
        }

    return {
        "code": code,
        "trade_date": trade_date,
        "horizons": list(HORIZONS_EXTENDED),
        "model_meta": [
            {
                "family": fam,
                "label": rolling_models.LABELS.get(fam, fam),
                "description": rolling_models.DESCRIPTIONS.get(fam, ""),
            }
            for fam in rolling_models.MODEL_ORDER
        ],
        "band_notice": "分钟预测参考带尚未完成实盘校准，仅作未校准研究波动参考，不代表真实 80%/90% 覆盖概率。",
        "latest_by_horizon": latest_by_h,
        "latest_by_family": latest_by_family,
        "same_cutoff_comparison": same_cutoff_comparison,
        "consensus_divergence": {
            "by_horizon": consensus_by_h,
            "disclaimer": "三分钟模型方向一致不等于真实上涨概率，不虚构综合置信分数。",
        },
        "history": rows[:150],
        "verified_count": sum(1 for r in rows if r["status"] == "verified"),
        "pending_count": sum(1 for r in rows if r["status"] == "pending"),
    }


def get_stock_rolling_summary_readonly(code: str, trade_date: str) -> dict:
    """v1.10.4.6: Strictly read-only (?mode=ro) version of get_stock_rolling_summary (ZERO SQLite writes)."""
    import sqlite3
    from pathlib import Path
    code = db.valid_code(code)
    p = Path(str(db.DB_PATH))
    if not p.is_file():
        return _build_stock_rolling_summary(code, trade_date, [])
    conn = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
    conn.row_factory = sqlite3.Row
    try:
        has_rp = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rolling_predictions'").fetchone())
        if not has_rp:
            return _build_stock_rolling_summary(code, trade_date, [])
        has_ra = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rolling_prediction_audit'").fetchone())
        sql = (
            "SELECT * FROM rolling_predictions WHERE code=? AND trade_date=? "
            + ("AND NOT EXISTS (SELECT 1 FROM rolling_prediction_audit a WHERE a.pred_id=rolling_predictions.pred_id) " if has_ra else "")
            + "ORDER BY data_cutoff_time DESC, horizon_min ASC, (model_family != 'ewma_log_return'), (run_mode != 'live')"
        )
        rows = [dict(r) for r in conn.execute(sql, (code, trade_date)).fetchall()]
    finally:
        conn.close()
    return _build_stock_rolling_summary(code, trade_date, rows)


_BOARD_LOCK = threading.Lock()
_BOARD_CACHE = {}


def cached_leaderboard(*, window_days=None, code=None, cohort: str = "all"):
    """Reuse the default and requested summaries across tabs and quotes."""
    key = (db.DB_PATH, window_days, code, cohort)
    with _BOARD_LOCK:
        stored = _BOARD_CACHE.get(key)
        if stored and time.monotonic() - stored[0] < 60:
            return dict(stored[1])
    computed = compute_leaderboard(window_days=window_days, code=code, cohort=cohort)
    with _BOARD_LOCK:
        if len(_BOARD_CACHE) >= 32:
            oldest = min(_BOARD_CACHE, key=lambda k: _BOARD_CACHE[k][0])
            _BOARD_CACHE.pop(oldest)
        _BOARD_CACHE[key] = (time.monotonic(), computed)
    return dict(computed)


def _day_block_skill_ci95(by_day: dict[str, list[dict]], n_boot: int = 500, seed: int = 42) -> list[float] | None:
    """Deterministic day-blocked bootstrap 95% CI for Skill (%) = (1 - MAE/BMAE) * 100.
    Returns None when fewer than 5 distinct trading days exist.
    """
    day_pairs: list[tuple[float, float]] = []
    for dl in by_day.values():
        if not dl:
            continue
        dm = fmean(float(x["abs_error"]) for x in dl)
        dbm = fmean(float(x["baseline_abs_error"]) for x in dl)
        day_pairs.append((dm, dbm))
    k = len(day_pairs)
    if k < 5:
        return None
    rng = random.Random(seed)
    boots: list[float] = []
    for _ in range(n_boot):
        sm = 0.0
        sb = 0.0
        for _ in range(k):
            dm, dbm = day_pairs[rng.randrange(k)]
            sm += dm
            sb += dbm
        if sb > 1e-12:
            boots.append((1.0 - sm / sb) * 100.0)
    if len(boots) < 50:
        return None
    boots.sort()
    lo_idx = max(0, int(0.025 * len(boots)))
    hi_idx = min(len(boots) - 1, int(0.975 * len(boots)))
    return [round(boots[lo_idx], 2), round(boots[hi_idx], 2)]


def compute_leaderboard(*, window_days: int | None = None, code: str | None = None, cohort: str = "all") -> dict:
    """Chapter 7.3 + Part II §6 + v1.10.4.8 #5: Long-term multi-horizon (1/3/5/15/30/60m) 3-model competition
    leaderboard with:
    - Strictly causal frozen cutoff_ab_type (NEVER reads post-hoc mutable v1_research_signal_states!)
    - Strict cohort isolation (forward_2027 strictly trade_date >= '2027-01-01', never mixes 2026!)
    - Full 4-tuple (horizon_min, model_family, model_version, config_fingerprint) numerator & denominator isolation
    - Comparable-event intersection across all 3 models on identical (code, trade_date, data_cutoff_time, target_time)
    - Day-blocked bootstrap 95% CI on Skill (never claims beating baseline without statistical significance).
    """
    coh = "forward_2027" if str(cohort or "").strip().lower() in ("forward_2027", "2027") else "all"
    with db.get_conn() as c:
        ensure_schema(c)
        reg_rows = [dict(r) for r in c.execute("SELECT * FROM model_registry ORDER BY horizon_min ASC, model_id ASC").fetchall()]
        base_clause = ""
        base_params: list = []
        if code:
            base_clause += " AND code = ?"
            base_params.append(db.valid_code(code))
        if coh == "forward_2027":
            base_clause += " AND trade_date >= '2027-01-01'"

        date_clause = base_clause
        params: list = list(base_params)
        if window_days is not None and int(window_days) > 0:
            recent_dates = [
                r[0]
                for r in c.execute(
                    f"SELECT DISTINCT trade_date FROM rolling_predictions WHERE run_mode='live' {base_clause} ORDER BY trade_date DESC LIMIT ?",
                    [*base_params, int(window_days)],
                ).fetchall()
            ]
            if recent_dates:
                ph = ",".join("?" for _ in recent_dates)
                date_clause += f" AND trade_date IN ({ph})"
                params.extend(recent_dates)
            else:
                date_clause += " AND 1=0"

        all_live_rows = [
            dict(r)
            for r in c.execute(
                f"SELECT pred_id, code, trade_date, horizon_min, model_family, model_version, config_fingerprint, status, is_cross_session FROM rolling_predictions WHERE run_mode='live' {date_clause}",
                params,
            ).fetchall()
        ]
        audited_ids = {
            str(r[0]) for r in c.execute("SELECT pred_id FROM rolling_prediction_audit").fetchall()
        }

        raw_ver_rows = [
            dict(r)
            for r in c.execute(
                f"""SELECT * FROM rolling_predictions WHERE run_mode='live' AND status='verified'
                     AND NOT EXISTS (SELECT 1 FROM rolling_prediction_audit a WHERE a.pred_id=rolling_predictions.pred_id)
                     {date_clause} ORDER BY trade_date ASC, data_cutoff_time ASC""",
                params,
            ).fetchall()
        ]

    # Denominator & exclusion counters strictly isolated by full 4-tuple (horizon_min, model_family, model_version, config_fingerprint)
    denom_by_key: dict[tuple[int, str, str, str], dict[str, int]] = {}
    for ar in all_live_rows:
        hk4 = (
            int(ar["horizon_min"]),
            str(ar["model_family"] or ""),
            str(ar["model_version"] or ""),
            str(ar["config_fingerprint"] or ""),
        )
        d = denom_by_key.setdefault(hk4, {"generated_total": 0, "cross_session_excluded": 0, "audit_excluded": 0, "pending": 0, "verified_raw": 0})
        d["generated_total"] += 1
        if str(ar["pred_id"]) in audited_ids:
            d["audit_excluded"] += 1
        elif int(ar.get("is_cross_session") or 0) == 1 or ar.get("status") == "unverifiable":
            d["cross_session_excluded"] += 1
        elif ar.get("status") == "verified":
            d["verified_raw"] += 1
        else:
            d["pending"] += 1

    # P0-1.10: Independent time-admissibility check at leaderboard read time
    ver_rows = []
    time_excluded_by_key: dict[tuple[int, str, str, str], int] = {}
    max_age = float(ROLLING_CONFIG.get("max_cutoff_age_sec", 90))
    for r in raw_ver_rows:
        td = str(r.get("trade_date") or "")
        cut_t = str(r.get("data_cutoff_time") or "")[:5]
        tgt_t = str(r.get("target_time") or "")[:5]
        iss = str(r.get("issued_at") or "")
        exp_t, cross_s, _ = resolve_target_minute(cut_t, int(r.get("horizon_min") or 0))
        hk4 = (
            int(r["horizon_min"]),
            str(r.get("model_family") or ""),
            str(r.get("model_version") or ""),
            str(r.get("config_fingerprint") or ""),
        )
        if cross_s or tgt_t != exp_t or not (f"{td} {cut_t}:00" <= iss < f"{td} {tgt_t}:00"):
            time_excluded_by_key[hk4] = time_excluded_by_key.get(hk4, 0) + 1
            continue
        try:
            iss_dt = dt.datetime.fromisoformat(iss).replace(tzinfo=BJ_TZ)
            cut_dt = dt.datetime.fromisoformat(f"{td} {cut_t}:00").replace(tzinfo=BJ_TZ)
            if (iss_dt - cut_dt).total_seconds() > max_age:
                time_excluded_by_key[hk4] = time_excluded_by_key.get(hk4, 0) + 1
                continue
        except ValueError:
            time_excluded_by_key[hk4] = time_excluded_by_key.get(hk4, 0) + 1
            continue
        ver_rows.append(r)

    # Different model versions / configuration fingerprints NEVER share a score or denominator group!
    groups: dict[tuple[int, str, str, str], list[dict]] = {}
    for record in ver_rows:
        key = (
            int(record["horizon_min"]),
            str(record.get("model_family") or ""),
            str(record.get("model_version") or ""),
            str(record.get("config_fingerprint") or ""),
        )
        groups.setdefault(key, []).append(record)

    # Build comparable-event intersection across all 3 models on identical (code, trade_date, data_cutoff_time, target_time)
    events_by_h: dict[int, dict[tuple[str, str, str, str], dict[str, dict]]] = {}
    for rec in ver_rows:
        h_i = int(rec["horizon_min"])
        ekey = (str(rec["code"]), str(rec["trade_date"]), str(rec["data_cutoff_time"])[:5], str(rec["target_time"])[:5])
        fam = str(rec.get("model_family") or "")
        # Latest config/version wins within same family for cross-model event alignment
        events_by_h.setdefault(h_i, {}).setdefault(ekey, {})[fam] = rec

    comparable_comparison: dict[str, dict] = {}
    for h in HORIZONS_EXTENDED:
        ev_map = events_by_h.get(h) or {}
        paired_ev_keys = [ek for ek, fm in ev_map.items() if all(f in fm for f in rolling_models.MODEL_ORDER)]
        paired_days = sorted({ek[1] for ek in paired_ev_keys})
        fam_stats: dict[str, dict] = {}
        for fam in rolling_models.MODEL_ORDER:
            p_items = [ev_map[ek][fam] for ek in paired_ev_keys]
            if not p_items:
                fam_stats[fam] = {
                    "model_family": fam,
                    "label": rolling_models.LABELS.get(fam, fam),
                    "n": 0,
                    "distinct_days": 0,
                    "mae": None,
                    "baseline_mae": None,
                    "skill": None,
                    "skill_ci95_pct": None,
                    "beats_baseline_95ci": False,
                    "ref_band_hit_pct": None,
                    "ref_band_width_pct": None,
                    "interval_score": None,
                }
                continue
            p_by_day: dict[str, list[dict]] = {}
            for x in p_items:
                p_by_day.setdefault(x["trade_date"], []).append(x)
            p_mae = round(fmean(fmean(float(x["abs_error"]) for x in dl) for dl in p_by_day.values()), 4)
            p_bmae = round(fmean(fmean(float(x["baseline_abs_error"]) for x in dl) for dl in p_by_day.values()), 4)
            p_skill = round(1.0 - p_mae / p_bmae, 4) if p_bmae > 1e-12 else None
            p_ci95 = _day_block_skill_ci95(p_by_day)
            p_beats = bool(len(p_by_day) >= 30 and p_skill is not None and p_skill > 0 and p_ci95 is not None and p_ci95[0] > 0.0)
            fam_stats[fam] = {
                "model_family": fam,
                "label": rolling_models.LABELS.get(fam, fam),
                "n": len(p_items),
                "distinct_days": len(p_by_day),
                "mae": p_mae,
                "baseline_mae": p_bmae,
                "skill": p_skill,
                "skill_ci95_pct": p_ci95,
                "beats_baseline_95ci": p_beats,
                "ref_band_hit_pct": round(100.0 * fmean(int(x["in_band"] or 0) for x in p_items), 1),
                "ref_band_width_pct": round(100.0 * fmean((float(x["pred_high"]) - float(x["pred_low"])) / max(0.01, float(x["ref_price"])) for x in p_items), 2),
                "interval_score": round(fmean(float(x["interval_score"] or 0.0) for x in p_items), 4),
            }
        comparable_comparison[str(h)] = {
            "horizon_min": h,
            "paired_events_n": len(paired_ev_keys),
            "paired_distinct_days": len(paired_days),
            "models": fam_stats,
        }

    entries = []
    keys = sorted(set(groups.keys()) | set(denom_by_key.keys()), key=lambda x: (x[1] != "ewma_log_return", x))
    iter_horizons = HORIZONS_EXTENDED
    for h in iter_horizons:
        for fam in rolling_models.MODEL_ORDER:
            if not any(item[0] == h and item[1] == fam for item in keys):
                keys.append((h, fam, ROLLING_MODEL_VERSION, ""))
    keys.sort(key=lambda x: (x[0], rolling_models.MODEL_ORDER.index(x[1]) if x[1] in rolling_models.MODEL_ORDER else 99, x[2], x[3]))

    def _dir3_stats(rows_s: list[dict]) -> dict:
        if not rows_s:
            return {"n": 0}
        lbls = ("down", "flat", "up")
        cm = {a: {b: 0 for b in lbls} for a in lbls}
        for x in rows_s:
            rp = float(x.get("ref_price") or 0)
            ap = float(x.get("actual_price") or 0)
            act_d = "up" if (rp > 0 and ap > rp * 1.001) else ("down" if (rp > 0 and ap < rp * 0.999) else "flat")
            pr_d = str(x.get("direction") or "flat")
            if pr_d not in lbls:
                pr_d = "flat"
            cm[act_d][pr_d] += 1
        per_c = {}
        recs = []
        tot_ok = 0
        for lb in lbls:
            tp = cm[lb][lb]
            tot_ok += tp
            sup = sum(cm[lb].values())
            pred_n = sum(cm[a][lb] for a in lbls)
            prec = tp / pred_n if pred_n > 0 else 0.0
            rec = tp / sup if sup > 0 else 0.0
            f1 = 2 * prec * rec / (prec + rec) if (prec + rec) > 0 else 0.0
            if sup > 0:
                recs.append(rec)
            per_c[lb] = {"support": sup, "precision_pct": round(prec * 100.0, 1), "recall_pct": round(rec * 100.0, 1), "f1_pct": round(f1 * 100.0, 1)}
        return {
            "n": len(rows_s),
            "overall_accuracy_pct": round(100.0 * tot_ok / len(rows_s), 1),
            "balanced_accuracy_pct": round(100.0 * fmean(recs), 1) if recs else None,
            "per_class": per_c,
        }

    for h, family, version, fingerprint in keys:
        tier = "experimental_micro" if h in HORIZONS_EXPERIMENTAL else "intraday_rolling"
        mname = f"{family}_{h}m"
        hk4 = (h, family, version, fingerprint)
        items = groups.get(hk4, [])
        distinct_days = sorted({x["trade_date"] for x in items})
        n = len(items)
        dm = denom_by_key.get(hk4, {"generated_total": 0, "cross_session_excluded": 0, "audit_excluded": 0, "pending": 0, "verified_raw": 0})
        t_excl = time_excluded_by_key.get(hk4, 0)
        excl_total = dm["cross_session_excluded"] + dm["audit_excluded"] + t_excl
        verifiable_denom = max(0, dm["generated_total"] - excl_total)
        ver_rate_pct = round(100.0 * n / verifiable_denom, 1) if verifiable_denom > 0 else None

        cov_info = {
            "generated_total": dm["generated_total"],
            "verified_n": n,
            "pending_n": dm["pending"],
            "excluded_total": excl_total,
            "cross_session_excluded": dm["cross_session_excluded"],
            "audit_or_time_excluded": dm["audit_excluded"] + t_excl,
            "verification_rate_pct": ver_rate_pct,
        }

        if n == 0:
            entries.append(
                {
                    "horizon_min": h,
                    "label": f"{h}分钟 · {rolling_models.LABELS.get(family, family)}",
                    "model_family": family,
                    "model_version": version,
                    "config_fingerprint": fingerprint,
                    "model_name": mname,
                    "tier": tier,
                    "status": "data_insufficient",
                    "status_label": "数据不足（研究观察中）",
                    "verified_samples": 0,
                    "distinct_days": 0,
                    "coverage": cov_info,
                    "mae": None,
                    "rmse": None,
                    "baseline_mae": None,
                    "rel_error_pct": None,
                    "skill": None,
                    "skill_ci95_pct": None,
                    "beats_baseline_95ci": False,
                    "baseline_zero_error": False,
                    "is_uncalibrated_ref_band": True,
                    "band_hit_rate_pct": None,
                    "avg_band_width_pct": None,
                    "direction_hit_rate_pct": None,
                    "three_class": {"n": 0},
                    "interval_score": None,
                    "max_error": None,
                    "by_session": {},
                    "by_volatility": {},
                    "by_ab_type": {},
                    "legacy_without_cutoff_ab_n": 0,
                    "obstacle_counts": {"hit_resistance_first": 0, "hit_support_first": 0, "both_same_bar_unknown": 0, "neither": 0},
                }
            )
            continue

        # Date-grouped averaging prevents overlapping 15m/30m/60m predictions on one noisy day from dominating
        by_day: dict[str, list[dict]] = {}
        for x in items:
            by_day.setdefault(x["trade_date"], []).append(x)
        day_maes = [fmean(float(x["abs_error"]) for x in dlist) for dlist in by_day.values()]
        day_bmaes = [fmean(float(x["baseline_abs_error"]) for x in dlist) for dlist in by_day.values()]
        mae = round(fmean(day_maes), 4)
        bmae = round(fmean(day_bmaes), 4)
        rmse = round(math.sqrt(fmean(fmean(x["abs_error"] ** 2 for x in group) for group in by_day.values())), 4)
        rel_pct = round(100.0 * fmean(float(x["rel_error"]) for x in items), 3)
        if bmae <= 1e-12:
            skill = None
            base_zero = True
        else:
            skill = round(1.0 - (mae / bmae), 4)
            base_zero = False
        skill_ci95 = _day_block_skill_ci95(by_day)
        days_n = len(distinct_days)
        beats_baseline_95ci = bool(
            days_n >= int(ROLLING_CONFIG["min_training_days"])
            and skill is not None
            and skill > 0.0
            and skill_ci95 is not None
            and skill_ci95[0] > 0.0
        )

        band_hit = round(100.0 * fmean(int(x["in_band"] or 0) for x in items), 1)
        band_w = round(100.0 * fmean((float(x["pred_high"]) - float(x["pred_low"])) / max(0.01, float(x["ref_price"])) for x in items), 2)
        dir_hit = round(100.0 * fmean(int(x["direction_hit"] or 0) for x in items), 1)
        iscore = round(fmean(float(x["interval_score"] or 0.0) for x in items), 4)
        max_err = round(max(float(x["abs_error"]) for x in items), 4)

        # Breakdown by session, volatility, and strictly frozen causal cutoff_ab_type (NEVER mutable post-hoc state!)
        def _slice_summary(sub_items: list[dict]) -> dict:
            if not sub_items:
                return {"n": 0, "distinct_days": 0}
            bd: dict[str, list[dict]] = {}
            for s in sub_items:
                bd.setdefault(s["trade_date"], []).append(s)
            dm_s = fmean(fmean(float(z["abs_error"]) for z in dl) for dl in bd.values())
            db_s = fmean(fmean(float(z["baseline_abs_error"]) for z in dl) for dl in bd.values())
            sk_s = round(1.0 - dm_s / db_s, 4) if db_s > 1e-12 else None
            ci_s = _day_block_skill_ci95(bd)
            return {
                "n": len(sub_items),
                "distinct_days": len(bd),
                "mae": round(dm_s, 4),
                "baseline_mae": round(db_s, 4),
                "rel_error_pct": round(100.0 * fmean(float(z["rel_error"]) for z in sub_items), 3),
                "skill": sk_s,
                "skill_ci95_pct": ci_s,
                "beats_baseline_95ci": bool(len(bd) >= 30 and sk_s is not None and sk_s > 0 and ci_s is not None and ci_s[0] > 0.0),
                "band_hit_pct": round(100.0 * fmean(int(z["in_band"] or 0) for z in sub_items), 1),
                "avg_band_width_pct": round(100.0 * fmean((float(z["pred_high"]) - float(z["pred_low"])) / max(0.01, float(z["ref_price"])) for z in sub_items), 2),
                "direction_hit_rate_pct": round(100.0 * fmean(int(z["direction_hit"] or 0) for z in sub_items), 1),
                "interval_score": round(fmean(float(z["interval_score"] or 0.0) for z in sub_items), 4),
            }

        vols_all = sorted(float(x.get("ewma_vol") or 0.0) for x in items if x.get("ewma_vol") is not None)
        vol_med = vols_all[len(vols_all) // 2] if vols_all else 0.002
        by_sess = {}
        for sb in ("opening", "morning", "afternoon", "tail"):
            si = [x for x in items if str(x.get("session_bucket") or "") == sb]
            if si:
                by_sess[sb] = _slice_summary(si)
        by_vol = {
            "low_vol": _slice_summary([x for x in items if float(x.get("ewma_vol") or 0.0) <= vol_med]),
            "high_vol": _slice_summary([x for x in items if float(x.get("ewma_vol") or 0.0) > vol_med]),
        }
        _VALID_AB_CLASSES = (
            "type_a_uptrend_pullback",
            "type_b_post_correction_repair",
            "mixed_pattern",
            "trend_broken",
            "insufficient_evidence",
        )
        # v1.10.5 §8.4: legacy 'explicit_caller' rows (cutoff time forged as evidence time) move to pending-audit.
        _PROVED_AB_PROVS = {"snapshot_verified", "state_verified", "explicit_caller_time_verified"}

        def _ab_bucket_for_row(x: dict) -> str:
            abt = str(x.get("cutoff_ab_type") or "").strip()
            if not abt or abt == "unclassified":
                return "unclassified_or_legacy_no_cutoff_ab"
            if abt not in _VALID_AB_CLASSES:
                return "pending_audit_unproved_cutoff_ab"
            prov = str(x.get("cutoff_ab_provenance") or "").strip()
            ab_ts = str(x.get("cutoff_ab_ts") or "").strip()
            cut_strict = f"{str(x.get('trade_date') or '')[:10]} {str(x.get('data_cutoff_time') or '')[:5]}:00"
            if prov in _PROVED_AB_PROVS and ab_ts and ab_ts <= cut_strict:
                return abt
            # Preserve existing row verbatim, mark pending-audit, and EXCLUDE from strict causal A/B scoring!
            return "pending_audit_unproved_cutoff_ab"

        by_ab: dict[str, dict] = {}
        ab_partition: dict[str, list[dict]] = {}
        for x in items:
            ab_partition.setdefault(_ab_bucket_for_row(x), []).append(x)

        for abt in _VALID_AB_CLASSES:
            ai = ab_partition.get(abt) or []
            if ai:
                by_ab[abt] = _slice_summary(ai)
        pending_audit_ab = ab_partition.get("pending_audit_unproved_cutoff_ab") or []
        if pending_audit_ab:
            by_ab["pending_audit_unproved_cutoff_ab"] = {
                **_slice_summary(pending_audit_ab),
                "causal_status": "pending_audit_unproved_cutoff_ab",
                "excluded_from_strict_ab_scoring": True,
                "note": "既有记录缺少严格秒级(<=HH:MM:00)快照或实际更新时间戳证明，保留原文但标注待审计并排除严格A/B评分",
            }
        legacy_no_ab = ab_partition.get("unclassified_or_legacy_no_cutoff_ab") or []
        if legacy_no_ab:
            by_ab["unclassified_or_legacy_no_cutoff_ab"] = {
                **_slice_summary(legacy_no_ab),
                "causal_status": "unclassified_or_missing_pre_cutoff_snapshot",
                "note": "预测截止时无事前快照、截止后已变更或未冻结A/B标签的记录，归入unclassified且绝不事后回填",
            }

        obs_counts = {"hit_resistance_first": 0, "hit_support_first": 0, "both_same_bar_unknown": 0, "neither": 0}
        for x in items:
            oc = str(x.get("obstacle_outcome") or "neither")
            if oc in obs_counts:
                obs_counts[oc] += 1

        if days_n < int(ROLLING_CONFIG["min_training_days"]):
            st_code, st_lbl = "experimental", f"实验研究（已积累 {days_n}/{ROLLING_CONFIG['min_training_days']} 交易日）"
        elif beats_baseline_95ci and skill is not None and skill > 0.02 and 70.0 <= band_hit <= 90.0:
            st_code, st_lbl = "candidate", "候选模型（95%CI显著优于基准，待样本外终验）"
        else:
            st_code, st_lbl = "pending_validation", "待验证（未通过95%CI显著优于朴素基准检验）"

        entries.append(
            {
                "horizon_min": h,
                "label": f"{h}分钟 · {rolling_models.LABELS.get(family, family)}",
                "model_family": family,
                "model_version": version,
                "config_fingerprint": fingerprint,
                "model_name": mname,
                "tier": tier,
                "status": st_code,
                "status_label": st_lbl,
                "verified_samples": n,
                "distinct_days": days_n,
                "coverage": cov_info,
                "mae": mae,
                "rmse": rmse,
                "baseline_mae": bmae,
                "rel_error_pct": rel_pct,
                "skill": skill,
                "skill_ci95_pct": skill_ci95,
                "beats_baseline_95ci": beats_baseline_95ci,
                "baseline_zero_error": base_zero,
                "is_uncalibrated_ref_band": True,
                "band_hit_rate_pct": band_hit,
                "avg_band_width_pct": band_w,
                "direction_hit_rate_pct": dir_hit,
                "three_class": _dir3_stats(items),
                "interval_score": iscore,
                "max_error": max_err,
                "by_session": by_sess,
                "by_volatility": by_vol,
                "by_ab_type": by_ab,
                "legacy_without_cutoff_ab_n": len(legacy_no_ab),
                "pending_audit_cutoff_ab_n": len(pending_audit_ab),
                "obstacle_counts": obs_counts,
            }
        )

    return {
        "window_days": window_days if (window_days is not None and int(window_days) > 0) else "all",
        "cohort": coh,
        "model_version": ROLLING_MODEL_VERSION,
        "horizons": entries,
        "comparable_comparison": comparable_comparison,
        "registry": reg_rows,
        "note": (
            "所有短周期模型默认处于研究观察模式；严格按(周期,模型族,版本,配置指纹)四元组隔离分子分母；"
            "三模型横向竞争严格对齐相同(股票,交易日,截止时间,目标时刻)可比事件；"
            "A/B切片仅使用预测信息截止时冻结的cutoff_ab_type，绝不读取事后状态；"
            "参考带均为未校准研究带，且须经按日分块95%CI显著检验方可宣称优于基准。"
        ),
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


def daily_scorecard(trade_date):
    """Date-local research metrics for the report. Does not expose account data."""
    with db.get_conn() as connection:
        ensure_schema(connection)
        rows = connection.execute(
            """SELECT model_family, horizon_min, model_version, config_fingerprint,
                      COUNT(*) total, COUNT(abs_error) verified, AVG(abs_error) mae,
                      AVG(baseline_abs_error) baseline_mae, AVG(in_band) coverage,
                      SUM(CASE WHEN obstacle_outcome='unknown_missing_minutes' THEN 1 ELSE 0 END) path_missing
                 FROM rolling_predictions r
                WHERE trade_date=? AND run_mode='live'
                  AND NOT EXISTS (SELECT 1 FROM rolling_prediction_audit a WHERE a.pred_id=r.pred_id)
                GROUP BY model_family,horizon_min,model_version,config_fingerprint
                ORDER BY horizon_min,model_family""",
            (trade_date,),
        ).fetchall()
    return [dict(row) for row in rows]
