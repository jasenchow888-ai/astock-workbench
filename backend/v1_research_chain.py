"""P0-1/2/3: V1 5-day-low pullback research variant, strict point-in-time validation,
layered final audit, and end-to-end persistent 6-stage signal state machine + dispatch.

Strictly research/observation overlay — NEVER replaces official V1/V2.1/VCP/RPS,
never relaxes hard-stop protection, T+1 rules, cash/position budgets, or red-light formal gates.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
import uuid
from typing import Any

from . import db, ledger, market_data, rolling_forecast

V1_5D_RESEARCH_ID = "v1_5d_low_research"
AB_CLASSIFICATION_SPEC_VERSION = "v1.10.4.7-ab-pre-reg-v1"
BJ_TZ = dt.timezone(dt.timedelta(hours=8))

AB_TYPE_META: dict[str, dict[str, str]] = {
    "type_a_uptrend_pullback": {
        "code": "type_a_uptrend_pullback",
        "short": "A型",
        "label": "A型·上涨趋势五日低点回踩",
        "desc": "MA20持续向上且高低点上涨结构未破，股价回踩至前5完整交易日低点附近，非放量破位（研究观察，不替代官方V1）",
    },
    "type_b_post_correction_repair": {
        "code": "type_b_post_correction_repair",
        "short": "B型",
        "label": "B型·调整后五日低点企稳修复",
        "desc": "经历明确回调后低点停止持续下移、短均线走平/转升并尝试站回短均，仍受中长期均线压制，存在反弹回落风险（研究观察）",
    },
    "mixed_pattern": {
        "code": "mixed_pattern",
        "short": "混合",
        "label": "混合形态（部分条件满足）",
        "desc": "接近前5日低点并满足部分宽松均线或修复条件，但未完整满足A型上涨结构或B型调整修复口径",
    },
    "trend_broken": {
        "code": "trend_broken",
        "short": "破位",
        "label": "趋势破坏 / 结构失效",
        "desc": "已跌破前5完整交易日低点、放量破位或均线空头持续下行，不视为有效低吸观察",
    },
    "insufficient_evidence": {
        "code": "insufficient_evidence",
        "short": "待证",
        "label": "证据不足 / 观察区外",
        "desc": "日线/交易日历不完整、价格口径不一致、行情过期或远离前5日低点观察区，不强行归类",
    },
}

BREAKOUT_RETEST_META: dict[str, str] = {
    "not_broken": "尚未突破压力位",
    "first_breakout": "首次突破（未回踩）",
    "waiting_retest": "突破后等待回踩",
    "retest_confirmed": "突破后真实回踩确认",
    "retest_failed": "突破后回踩失败",
    "false_breakout": "假突破（冲高回落）",
    "insufficient_evidence": "突破/回踩证据不足",
}

FUNDAMENTALS_STATUS_META: dict[str, str] = {
    "verified_pass": "已核验通过",
    "verified_fail": "已核验不通过",
    "data_insufficient": "基本面数据不足",
    "unverified": "基本面未核验",
    "filter_disabled": "基本面筛选条件未启用（非已核验无问题）",
}

DEFAULT_V1_5D_PARAMS: dict[str, Any] = {
    "max_price": 45.0,
    "min_amt20_yi": 1.0,
    "exclude_broken_l5": True,
    "d5_min_pct": 0.0,       # P >= L5 (not broken)
    "d5_max_pct": 3.5,       # within +3.5% above prior 5-completed-day low
    "ma_up_mode": "any",     # 'any' (MA5/10/20 >=1 rising) | 'ma20' | 'ma10' | 'ma5' | 'off'
    "atrp_max_pct": 8.0,
    "rsi_min": 25.0,
    "rsi_max": 75.0,
    "enable_vol_shrink_filter": False,  # soft/optional per PHASE1 evidence
    "vol_ratio_max": 0.85,
    "min_space_to_high60_pct": 4.0,
    "max_ma20_bias_pct": 12.0,
    "require_ocf_positive": False,
    "require_deduct_positive": False,
}

SIGNAL_STAGES: tuple[dict[str, Any], ...] = (
    {"id": "approaching", "label": "接近条件", "rank": 10},
    {"id": "pullback", "label": "回踩支撑区", "rank": 20},
    {"id": "stabilizing", "label": "连续确认/企稳", "rank": 30},
    {"id": "condition_met_obs", "label": "条件满足观察", "rank": 40},
    {"id": "breakout_retest", "label": "突破/回踩确认", "rank": 50},
    {"id": "voided", "label": "条件作废", "rank": 90},
)
STAGE_MAP = {s["id"]: s for s in SIGNAL_STAGES}


def _ensure_state_columns(conn) -> None:
    additions = {
        "current_stage": "TEXT NOT NULL DEFAULT ''",
        "current_rank": "INTEGER NOT NULL DEFAULT 0",
        "highest_stage": "TEXT NOT NULL DEFAULT ''",
        "highest_rank": "INTEGER NOT NULL DEFAULT 0",
        "notified_stage": "TEXT NOT NULL DEFAULT ''",
        "notified_rank": "INTEGER NOT NULL DEFAULT 0",
        "event_id": "TEXT NOT NULL DEFAULT ''",
        "ab_type": "TEXT NOT NULL DEFAULT 'insufficient_evidence'",
        "breakout_status": "TEXT NOT NULL DEFAULT 'insufficient_evidence'",
        "state_changed_at": "TEXT NOT NULL DEFAULT ''",
        "ab_updated_at": "TEXT NOT NULL DEFAULT ''",
        "rearm_condition": "TEXT NOT NULL DEFAULT ''",
        "unmet_json": "TEXT NOT NULL DEFAULT '[]'",
        # v1.10.5 §5.2 multi-cycle debounce + §8.4 causal persistence clock ('' on legacy rows => unverified)
        "zone_state": "TEXT NOT NULL DEFAULT ''",
        "left_zone_at": "TEXT NOT NULL DEFAULT ''",
        "persisted_at": "TEXT NOT NULL DEFAULT ''",
    }
    cols = {r[1] for r in conn.execute("PRAGMA table_info(v1_research_signal_states)")}
    for name, ddl in additions.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE v1_research_signal_states ADD COLUMN {name} {ddl}")


def _ensure_snapshot_columns(conn) -> None:
    """v1.10.5 §8.4: recorded_at historically equals the round start; persisted_at is the effective write clock."""
    additions = {
        "data_cutoff_at": "TEXT NOT NULL DEFAULT ''",
        "computed_at": "TEXT NOT NULL DEFAULT ''",
        "persisted_at": "TEXT NOT NULL DEFAULT ''",
    }
    cols = {r[1] for r in conn.execute("PRAGMA table_info(v1_research_ab_snapshots)")}
    for name, ddl in additions.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE v1_research_ab_snapshots ADD COLUMN {name} {ddl}")


_V1R_SCHEMA_READY: set[tuple[str, int]] = set()


def ensure_state_schema(conn=None) -> None:
    """Additive tables for persistent V1-research 6-stage signal states & immutable causal A/B snapshots (zero impact on storage VERSION)."""
    sql_state = """
    CREATE TABLE IF NOT EXISTS v1_research_signal_states (
        trade_date TEXT NOT NULL,
        code TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'dynamic',
        last_stage TEXT NOT NULL DEFAULT '',
        last_rank INTEGER NOT NULL DEFAULT 0,
        cycle_id INTEGER NOT NULL DEFAULT 1,
        last_price REAL,
        formal_allowed INTEGER NOT NULL DEFAULT 0,
        evidence_json TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (trade_date, code, source)
    )
    """
    sql_snap = """
    CREATE TABLE IF NOT EXISTS v1_research_ab_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trade_date TEXT NOT NULL,
        code TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'dynamic',
        recorded_at TEXT NOT NULL,
        ab_type TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT '',
        evidence_json TEXT NOT NULL DEFAULT '[]',
        price REAL
    )
    """
    sql_snap_idx = (
        "CREATE INDEX IF NOT EXISTS idx_v1r_ab_snap_lookup "
        "ON v1_research_ab_snapshots(trade_date, code, recorded_at)"
    )
    if conn is not None:
        conn.execute(sql_state)
        _ensure_state_columns(conn)
        conn.execute(sql_snap)
        _ensure_snapshot_columns(conn)
        conn.execute(sql_snap_idx)
        return
    key = db.schema_cache_key()
    if key[2] and key in _V1R_SCHEMA_READY:
        return
    with db.get_conn() as c:
        c.execute(sql_state)
        _ensure_state_columns(c)
        c.execute(sql_snap)
        _ensure_snapshot_columns(c)
        c.execute(sql_snap_idx)
    key_after = db.schema_cache_key()
    if key_after[2]:
        _V1R_SCHEMA_READY.add(key_after)


def get_persisted_state(trade_date: str, code: str, source: str = "dynamic") -> dict[str, Any] | None:
    ensure_state_schema()
    with db.get_conn() as c:
        row = c.execute(
            """SELECT trade_date, code, source, last_stage, last_rank, cycle_id,
                      last_price, formal_allowed, evidence_json, updated_at,
                      current_stage, current_rank, highest_stage, highest_rank,
                      notified_stage, notified_rank, event_id, ab_type,
                      breakout_status, state_changed_at, rearm_condition, unmet_json,
                      ab_updated_at, zone_state, left_zone_at, persisted_at
               FROM v1_research_signal_states WHERE trade_date=? AND code=? AND source=?""",
            (trade_date, code, source),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        # Back-fill legacy rows cleanly
        if not d.get("current_stage") and d.get("last_stage"):
            d["current_stage"] = d["last_stage"]
            d["current_rank"] = int(d.get("last_rank") or 0)
        if not d.get("highest_stage") and d.get("last_stage"):
            d["highest_stage"] = d["last_stage"]
            d["highest_rank"] = int(d.get("last_rank") or 0)
        if not d.get("notified_stage") and d.get("last_stage"):
            d["notified_stage"] = d["last_stage"]
            d["notified_rank"] = int(d.get("last_rank") or 0)
        return d


def has_cross_pool_notified(trade_date: str, code: str, cycle_id: int, stage: str, rank: int) -> bool:
    """P0-03: Prevent duplicate alerts for the same (trade_date, code, cycle_id, stage/higher-rank) across dynamic & star pools."""
    ensure_state_schema()
    with db.get_conn() as c:
        rows = c.execute(
            """SELECT source, cycle_id, notified_stage, notified_rank
               FROM v1_research_signal_states
               WHERE trade_date=? AND code=?""",
            (trade_date, code),
        ).fetchall()
    for r in rows:
        ns = str(r["notified_stage"] or "")
        nr = int(r["notified_rank"] or 0)
        cid = int(r["cycle_id"] or 1)
        if not ns:
            continue
        if stage == "voided":
            if ns == "voided" and cid == cycle_id:
                return True
        else:
            if cid == cycle_id and ns != "voided" and (ns == stage or nr >= rank):
                return True
    return False


def save_persisted_state(
    trade_date: str,
    code: str,
    source: str,
    *,
    stage: str,
    rank: int,
    cycle_id: int,
    price: float | None,
    formal_allowed: bool,
    evidence: list[str],
    updated_at: str,
    current_stage: str | None = None,
    current_rank: int | None = None,
    highest_stage: str | None = None,
    highest_rank: int | None = None,
    notified_stage: str | None = None,
    notified_rank: int | None = None,
    event_id: str = "",
    ab_type: str = "insufficient_evidence",
    breakout_status: str = "insufficient_evidence",
    state_changed_at: str = "",
    rearm_condition: str = "",
    unmet: list[str] | None = None,
    zone_state: str | None = None,
    left_zone_at: str | None = None,
    persisted_at: str | None = None,
    data_cutoff_at: str = "",
) -> None:
    ensure_state_schema()
    cur_s = current_stage or stage
    cur_r = int(current_rank if current_rank is not None else rank)
    hi_s = highest_stage or stage
    hi_r = int(highest_rank if highest_rank is not None else rank)
    not_s = notified_stage if notified_stage is not None else stage
    not_r = int(notified_rank if notified_rank is not None else rank)
    ev_str = json.dumps(evidence, ensure_ascii=False)
    ab_str = str(ab_type or "insufficient_evidence")
    # §8.4: the production research chain ALWAYS passes the effective write clock (round start + elapsed
    # monotonic seconds). Direct callers without one are treated as asserting updated_at as the write time.
    pers_ts = str(persisted_at or updated_at)
    db.yield_if_patrol_active(max_wait=0.05)
    with db.get_conn() as c:
        prev_row = c.execute(
            "SELECT ab_type, evidence_json, ab_updated_at, zone_state, left_zone_at FROM v1_research_signal_states WHERE trade_date=? AND code=? AND source=?",
            (trade_date, code, source),
        ).fetchone()
        if (
            prev_row is not None
            and str(prev_row[0] or "") == ab_str
            and str(prev_row[1] or "") == ev_str
            and str(prev_row[2] or "").strip() != ""
        ):
            ab_upd_ts = str(prev_row[2])
        else:
            ab_upd_ts = str(updated_at)
        z_state = zone_state if zone_state is not None else (str(prev_row[3] or "") if prev_row is not None else "")
        z_left = left_zone_at if left_zone_at is not None else (str(prev_row[4] or "") if prev_row is not None else "")

        c.execute(
            """INSERT OR REPLACE INTO v1_research_signal_states
               (trade_date, code, source, last_stage, last_rank, cycle_id,
                last_price, formal_allowed, evidence_json, updated_at,
                current_stage, current_rank, highest_stage, highest_rank,
                notified_stage, notified_rank, event_id, ab_type,
                breakout_status, state_changed_at, ab_updated_at, rearm_condition, unmet_json,
                zone_state, left_zone_at, persisted_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trade_date, code, source, cur_s, cur_r, int(cycle_id),
                price, 1 if formal_allowed else 0,
                ev_str, updated_at,
                cur_s, cur_r, hi_s, hi_r,
                not_s, not_r, str(event_id or ""), ab_str,
                str(breakout_status or "insufficient_evidence"),
                str(state_changed_at or updated_at),
                ab_upd_ts,
                str(rearm_condition or ""),
                json.dumps(unmet or [], ensure_ascii=False),
                z_state, z_left, pers_ts,
            ),
        )
        # Append-only immutable causal A/B snapshot (records every change in ab_type/stage/evidence_json!)
        last_snap = c.execute(
            """SELECT ab_type, stage, evidence_json FROM v1_research_ab_snapshots
               WHERE trade_date=? AND code=? AND source=? ORDER BY recorded_at DESC, id DESC LIMIT 1""",
            (trade_date, code, source),
        ).fetchone()
        if (
            last_snap is None
            or str(last_snap[0] or "") != ab_str
            or str(last_snap[1] or "") != str(cur_s)
            or str(last_snap[2] or "") != ev_str
        ):
            c.execute(
                """INSERT INTO v1_research_ab_snapshots
                   (trade_date, code, source, recorded_at, ab_type, stage, evidence_json, price,
                    data_cutoff_at, computed_at, persisted_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (trade_date, code, source, str(updated_at), ab_str, str(cur_s), ev_str, price,
                 str(data_cutoff_at or ""), str(updated_at), pers_ts),
            )


def list_persisted_states(trade_date: str | None = None, *, limit: int = 200) -> list[dict[str, Any]]:
    """Read persisted V1 research A/B states for Dashboard / Dynamic AB Watchlist UI."""
    ensure_state_schema()
    with db.get_conn() as c:
        if trade_date:
            rows = c.execute(
                """SELECT * FROM v1_research_signal_states
                   WHERE trade_date=? ORDER BY updated_at DESC LIMIT ?""",
                (trade_date, int(limit)),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT * FROM v1_research_signal_states
                   ORDER BY trade_date DESC, updated_at DESC LIMIT ?""",
                (int(limit),),
            ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["evidence"] = json.loads(d.get("evidence_json") or "[]")
        except Exception:
            d["evidence"] = []
        try:
            d["unmet"] = json.loads(d.get("unmet_json") or "[]")
        except Exception:
            d["unmet"] = []
        ab = str(d.get("ab_type") or "insufficient_evidence")
        d["ab_meta"] = AB_TYPE_META.get(ab, AB_TYPE_META["insufficient_evidence"])
        d["breakout_label"] = BREAKOUT_RETEST_META.get(str(d.get("breakout_status") or "insufficient_evidence"), "证据不足")
        out.append(d)
    return out


def _finite_pos(val: Any) -> float | None:
    try:
        x = float(val)
        return x if math.isfinite(x) and x > 0 else None
    except (TypeError, ValueError):
        return None


def parse_quote_point_in_time(
    today_quote: dict | None,
    *,
    now_bj: dt.datetime | None = None,
    max_age_sec: float = 180.0,
) -> dict[str, Any]:
    """P0-2: Normalize Tencent (YYYYMMDDHHMMSS), ISO (YYYY-MM-DD HH:MM:SS), and date+HH:MM:SS quote timestamps.

    Explicitly rejects demo data (`is_demo=True`), malformed timestamps, cross-day quotes, and stale quotes.
    """
    if not today_quote or not isinstance(today_quote, dict):
        return {"present": False, "valid": False, "is_demo": False, "fresh": False, "reason": "未提供实时报价"}
    if today_quote.get("is_demo"):
        return {"present": True, "valid": False, "is_demo": True, "fresh": False, "reason": "拒绝演示数据参与实时研判"}

    raw_time = str(today_quote.get("time") or "").strip()
    raw_date = str(today_quote.get("date") or "").strip()[:10]
    parsed_dt: dt.datetime | None = None
    norm_date = ""
    norm_time = ""

    # Format 1: Tencent compact 14-digit YYYYMMDDHHMMSS (e.g. "20261230101500")
    m14 = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", raw_time)
    if m14:
        y, mo, d, hh, mm, ss = (int(x) for x in m14.groups())
        try:
            parsed_dt = dt.datetime(y, mo, d, hh, mm, ss, tzinfo=BJ_TZ)
            norm_date = f"{y:04d}-{mo:02d}-{d:02d}"
            norm_time = f"{hh:02d}:{mm:02d}:{ss:02d}"
        except ValueError:
            parsed_dt = None

    # Format 2: ISO datetime "YYYY-MM-DD HH:MM:SS" or "YYYY-MM-DDTHH:MM:SS"
    if parsed_dt is None:
        m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?)", raw_time)
        if m_iso:
            norm_date = m_iso.group(1)
            t_part = m_iso.group(2)
            if len(t_part) == 5:
                t_part += ":00"
            norm_time = t_part
            try:
                parsed_dt = dt.datetime.fromisoformat(f"{norm_date}T{norm_time}+08:00")
            except ValueError:
                parsed_dt = None

    # Format 3: separate date="YYYY-MM-DD" + time="HH:MM:SS" (or "HH:MM")
    if parsed_dt is None and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
        norm_date = raw_date
        if re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", raw_time):
            norm_time = raw_time if len(raw_time) == 8 else raw_time + ":00"
            try:
                parsed_dt = dt.datetime.fromisoformat(f"{norm_date}T{norm_time}+08:00")
            except ValueError:
                parsed_dt = None

    if parsed_dt is None:
        return {
            "present": True, "valid": False, "is_demo": False, "fresh": False,
            "quote_date": norm_date, "quote_time": norm_time, "quote_dt": None, "age_sec": None,
            "reason": f"实时报价时间格式无效({raw_date} {raw_time})".strip(),
        }

    age_sec: float | None = None
    fresh = True
    reason = ""
    if now_bj is not None:
        ref_now = now_bj if now_bj.tzinfo is not None else now_bj.replace(tzinfo=BJ_TZ)
        if norm_date != ref_now.date().isoformat():
            fresh = False
            reason = f"报价日期({norm_date})与当前交易日({ref_now.date().isoformat()})不一致"
        else:
            age_sec = round((ref_now - parsed_dt).total_seconds(), 2)
            if age_sec < -30.0:
                fresh = False
                reason = f"报价时间超前系统时间({age_sec}s)，拒判"
            elif age_sec > max_age_sec:
                fresh = False
                reason = f"报价已过期({age_sec:.0f}s > {max_age_sec:.0f}s)"

    return {
        "present": True,
        "valid": True,
        "is_demo": False,
        "fresh": fresh,
        "quote_date": norm_date,
        "quote_time": norm_time,
        "quote_dt": parsed_dt,
        "age_sec": age_sec,
        "reason": reason,
    }


def _compute_atr14(bars: list[dict]) -> float | None:
    if len(bars) < 15:
        return None
    trs = []
    for i in range(len(bars) - 14, len(bars)):
        h = _finite_pos(bars[i].get("high"))
        l = _finite_pos(bars[i].get("low"))
        pc = _finite_pos(bars[i - 1].get("close"))
        if h is None or l is None or pc is None:
            return None
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return round(sum(trs) / len(trs), 4) if trs else None


def _compute_rsi14(closes: list[float]) -> float | None:
    if len(closes) < 15:
        return None
    gains, losses = [], []
    for i in range(len(closes) - 14, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(0.0, d))
        losses.append(max(0.0, -d))
    ag = sum(gains) / 14.0
    al = sum(losses) / 14.0
    if al <= 1e-12:
        return 100.0 if ag > 0 else 50.0
    rs = ag / al
    return round(100.0 - 100.0 / (1.0 + rs), 2)


def compute_v1_5d_low_features(
    daily_bars: list[dict],
    *,
    today_quote: dict | None = None,
    m1_bars: list[dict] | None = None,
    historical_same_window_vol: float | None = None,
    orderbook: dict | None = None,
    sector_rs5: float | None = None,
    market_ret5: float | None = None,
    as_of_date: str | None = None,
    now_bj: dt.datetime | None = None,
    require_fresh_quote: bool = False,
    is_demo_daily: bool = False,
    trend_bars: list[dict] | None = None,
) -> dict[str, Any]:
    """Compute strictly point-in-time V1 5-day-low features with explicit units & missingness.

    P0-2 guarantees:
    - Normalizes Tencent 14-digit & ISO quote timestamps; rejects demo & stale quotes when required.
    - Explicitly excludes uncompleted same-day daily bars (bar_date >= quote_date or unconfirmed close).
    - L5(t) = min(L[t-5]..L[t-1]) strictly over prior 5 COMPLETED trading days; today_low shown separately.
    """
    if is_demo_daily:
        return {"ok": False, "reason": "拒绝演示日线数据参与实盘研判", "missing_fields": ["real_daily_history"]}

    q_meta = parse_quote_point_in_time(today_quote, now_bj=now_bj)
    if today_quote is not None:
        if q_meta["is_demo"]:
            return {"ok": False, "reason": q_meta["reason"], "quote_meta": q_meta, "missing_fields": ["real_quote"]}
        if require_fresh_quote and (not q_meta["valid"] or not q_meta["fresh"]):
            return {"ok": False, "reason": q_meta["reason"] or "实时报价无效或过期", "quote_meta": q_meta, "missing_fields": ["fresh_quote"]}

    missing: list[str] = []
    q_date = q_meta.get("quote_date") or ""
    # If intraday (now_bj before 15:05) and no q_date, still exclude today's uncompleted daily bar!
    exclude_from_date = q_date
    if not exclude_from_date and now_bj is not None:
        ref_now = now_bj if now_bj.tzinfo is not None else now_bj.replace(tzinfo=BJ_TZ)
        if (ref_now.hour, ref_now.minute) < (15, 5):
            exclude_from_date = ref_now.date().isoformat()

    clean: list[dict] = []
    for b in daily_bars or []:
        if b.get("is_demo") or b.get("confirmed_close") is False:
            continue
        d = str(b.get("date") or "")[:10]
        if not d:
            continue
        if as_of_date and d > as_of_date:
            continue
        if exclude_from_date and d >= exclude_from_date:
            continue
        c = _finite_pos(b.get("close"))
        h = _finite_pos(b.get("high"))
        l = _finite_pos(b.get("low"))
        o = _finite_pos(b.get("open"))
        if None in (c, h, l, o) or not (l <= min(o, c) <= max(o, c) <= h):
            continue
        clean.append({**b, "date": d, "open": o, "high": h, "low": l, "close": c})

    clean.sort(key=lambda x: x["date"])
    dedup: list[dict] = []
    for b in clean:
        if not dedup or dedup[-1]["date"] != b["date"]:
            dedup.append(b)
    clean = dedup

    if len(clean) < 23:
        return {
            "ok": False,
            "reason": f"已完成历史日线不足({len(clean)}/23根)",
            "completed_bar_count": len(clean),
            "quote_meta": q_meta,
            "missing_fields": ["daily_history"],
        }

    closes = [b["close"] for b in clean]
    lows = [b["low"] for b in clean]
    highs = [b["high"] for b in clean]
    vols = [float(b.get("volume") or 0.0) for b in clean]
    last_bar = clean[-1]
    last_date = last_bar["date"]

    use_live = q_meta["valid"] and (q_meta["fresh"] or not require_fresh_quote)
    live_px = _finite_pos((today_quote or {}).get("price")) if use_live else None
    ref_price = live_px if live_px is not None else last_bar["close"]
    price_basis = "intraday_quote" if live_px is not None else "completed_daily_close"
    data_as_of = (
        f"{q_meta['quote_date']} {q_meta['quote_time']}".strip()
        if live_px is not None
        else last_date
    )

    # P0-02 / v1.10.4.8 #2: Real CN trading calendar 5-completed-day L5 verification anchored to REAL signal trading date!
    # NEVER derive expected_5_days from last_date of local bars when live_px is active — if recent trading days are missing,
    # expected_5_days MUST step back from the actual signal trading date so missing recent bars are caught!
    def _prev_cn_trading_days(before_date: str, count: int = 5) -> list[str]:
        res_days: list[str] = []
        if not before_date:
            return res_days
        try:
            d_obj = dt.date.fromisoformat(before_date[:10])
        except ValueError:
            return res_days
        steps = 0
        while len(res_days) < count and steps < 45:
            d_obj -= dt.timedelta(days=1)
            steps += 1
            ds = d_obj.isoformat()
            if ledger.trading(ds):
                res_days.append(ds)
        res_days.reverse()
        return res_days

    if live_px is not None:
        sig_day = str(q_meta.get("quote_date") or ref_now.date().isoformat())[:10]
        # If quote arrived on a non-trading day, step back to latest trading day <= sig_day
        if sig_day and not ledger.trading(sig_day):
            prev_t = _prev_cn_trading_days(sig_day, 1)
            sig_day = prev_t[0] if prev_t else sig_day
        expected_5_days = _prev_cn_trading_days(sig_day, 5)
        bar_by_date = {b["date"]: b for b in clean}
        matched_l5_bars = [bar_by_date[d] for d in expected_5_days if d in bar_by_date]
        l5_bars = matched_l5_bars if len(matched_l5_bars) == 5 else clean[-5:]
    else:
        sig_day = last_date
        expected_5_days = _prev_cn_trading_days(sig_day, 5)
        bar_by_date = {b["date"]: b for b in clean[:-1]}
        matched_l5_bars = [bar_by_date[d] for d in expected_5_days if d in bar_by_date]
        l5_bars = matched_l5_bars if len(matched_l5_bars) == 5 else clean[-6:-1]

    l5_window = [b["low"] for b in l5_bars]
    l5_dates = [b["date"] for b in l5_bars]
    l5 = round(min(l5_window), 4)
    l5_date = next((b["date"] for b in l5_bars if abs(b["low"] - l5) < 1e-9), l5_dates[-1] if l5_dates else "")
    d5_pct = round((ref_price / l5 - 1.0) * 100.0, 4)
    broken_l5 = ref_price < l5 - 1e-9

    l5_dates_set = set(l5_dates)
    l5_missing_dates = [d for d in expected_5_days if d not in l5_dates_set]
    l5_calendar_complete = (len(expected_5_days) == 5 and not l5_missing_dates)
    if not l5_calendar_complete:
        missing.append("l5_calendar_gap_or_suspension")

    # v1.10.4.9 Item 1: Strictly verify raw price provenance via canonical VERIFIED_RAW_SOURCES whitelist!
    # NEVER rely on a source blacklist — ONLY market_data.assess_bars_raw_provenance() (VERIFIED_RAW_SOURCES) is accepted!
    recent_window = clean[-60:]
    raw_prov = market_data.assess_bars_raw_provenance(recent_window)
    raw_price_verified = bool(raw_prov.get("verified"))
    price_basis_status = str(raw_prov.get("status") or "unknown_basis")
    price_basis_consistent = raw_price_verified
    sole_basis = str(raw_prov.get("price_basis") or market_data.PRICE_BASIS_UNKNOWN)
    verified_raw_source = str(raw_prov.get("primary_source") or "") if raw_price_verified else ""
    verified_raw_evidence = str(raw_prov.get("evidence") or "") if raw_price_verified else ""
    # Strictly distinguish execution price basis (verified raw only) vs trend research price basis
    execution_price_basis = market_data.PRICE_BASIS_RAW if raw_price_verified else "unverified"
    trend_price_basis = (
        market_data.infer_bars_price_basis(trend_bars[-60:], default=market_data.PRICE_BASIS_UNKNOWN)
        if trend_bars
        else sole_basis
    )

    corporate_action_warning = any(bool(b.get("corporate_action") or b.get("ex_dividend")) for b in clean[-10:])
    # Heuristic sharp overnight drop (> 11.5% without explicit flag) flagged as potential ex-div/corporate action
    if not corporate_action_warning and len(clean) >= 6:
        for i in range(len(clean) - 5, len(clean)):
            pc = clean[i - 1]["close"]
            op = clean[i]["open"]
            if pc > 0 and (op / pc - 1.0) <= -0.115:
                corporate_action_warning = True
                break
    if not price_basis_consistent:
        missing.append(f"price_basis_{price_basis_status}")
    if corporate_action_warning:
        missing.append("possible_corporate_action_or_ex_div")

    today_low = _finite_pos((today_quote or {}).get("low")) if use_live else None
    if today_low is None and m1_bars:
        m_lows = [
            _finite_pos(b.get("low"))
            for b in m1_bars
            if b.get("complete") in (1, True) and not b.get("is_demo")
            and (not q_date or not b.get("trade_date") or str(b.get("trade_date"))[:10] == q_date)
        ]
        m_lows = [x for x in m_lows if x is not None]
        if m_lows:
            today_low = min(m_lows)

    ma_vals: dict[str, float | None] = {}
    ma_slopes_3d: dict[str, float | None] = {}
    ma_bias_pct: dict[str, float | None] = {}
    ma_direction: dict[str, str] = {}
    for n in (5, 10, 20, 60):
        key = str(n)
        if len(closes) >= n:
            cur_ma = sum(closes[-n:]) / n
            ma_vals[key] = round(cur_ma, 4)
            ma_bias_pct[key] = round((ref_price / cur_ma - 1.0) * 100.0, 4)
            if len(closes) >= n + 3:
                prev_ma = sum(closes[-n - 3 : -3]) / n
                sl = round((cur_ma / prev_ma - 1.0) * 100.0, 5) if prev_ma > 0 else None
                ma_slopes_3d[key] = sl
                if sl is None:
                    ma_direction[key] = "unknown"
                elif sl > 0.02:
                    ma_direction[key] = "up"
                elif sl < -0.02:
                    ma_direction[key] = "down"
                else:
                    ma_direction[key] = "flat"
            else:
                ma_slopes_3d[key] = None
                ma_direction[key] = "unknown"
                missing.append(f"ma{n}_slope_3d")
        else:
            ma_vals[key] = None
            ma_slopes_3d[key] = None
            ma_bias_pct[key] = None
            ma_direction[key] = "unknown"
            missing.append(f"ma{n}")

    # MA20 sustained rising count over recent 5 completed days (point-in-time)
    ma20_rising_days_5 = 0
    if len(closes) >= 25:
        for k_back in range(5):
            end_i = len(closes) - k_back
            m_cur = sum(closes[end_i - 20 : end_i]) / 20.0
            m_prev = sum(closes[end_i - 21 : end_i - 1]) / 20.0
            if m_cur > m_prev + 1e-9:
                ma20_rising_days_5 += 1
    ma20_sustained_up = bool((ma_slopes_3d.get("20") or -99.0) > 0.02 and ma20_rising_days_5 >= 3)

    if all(ma_vals[k] is not None for k in ("5", "10", "20")):
        if ma_vals["5"] >= ma_vals["10"] >= ma_vals["20"]:
            ma_alignment = "bullish"
        elif ma_vals["5"] <= ma_vals["10"] <= ma_vals["20"]:
            ma_alignment = "bearish"
        else:
            ma_alignment = "mixed"
    else:
        ma_alignment = "unknown"

    # Swing high / low structure over prior 20 completed bars (strictly confirmed bars, zero future lookahead)
    sw_bars = clean[-20:]
    half = len(sw_bars) // 2
    prior_10_low = min(b["low"] for b in sw_bars[:half]) if half >= 3 else None
    recent_10_low = min(b["low"] for b in sw_bars[half:]) if half >= 3 else None
    prior_10_high = max(b["high"] for b in sw_bars[:half]) if half >= 3 else None
    recent_10_high = max(b["high"] for b in sw_bars[half:]) if half >= 3 else None
    higher_lows = bool(prior_10_low is not None and recent_10_low is not None and recent_10_low >= prior_10_low * 0.995)
    higher_highs = bool(prior_10_high is not None and recent_10_high is not None and recent_10_high >= prior_10_high * 0.995)
    if prior_10_low is None or recent_10_low is None:
        swing_structure_status = "unknown"
    elif higher_highs and higher_lows:
        swing_structure_status = "higher_high_higher_low"
    elif higher_lows and not higher_highs:
        swing_structure_status = "higher_low_intact"
    elif not higher_lows and not higher_highs:
        swing_structure_status = "lower_high_lower_low"
    else:
        swing_structure_status = "broadening_mixed"

    high20_window = highs[-20:] if live_px is not None else highs[-21:-1]
    high20 = round(max(high20_window), 4) if high20_window else None
    high60_window = highs[-60:] if live_px is not None else highs[-61:-1]
    high60 = round(max(high60_window), 4) if high60_window else None
    space_to_high60_pct = (
        round((high60 / ref_price - 1.0) * 100.0, 4) if high60 and ref_price > 0 else None
    )
    drawdown_20d_pct = round((ref_price / high20 - 1.0) * 100.0, 4) if high20 and high20 > 0 else None
    drawdown_60d_pct = round((ref_price / high60 - 1.0) * 100.0, 4) if high60 and high60 > 0 else None

    atr14 = _compute_atr14(clean)
    atrp14_pct = round(atr14 / ref_price * 100.0, 4) if atr14 and ref_price > 0 else None
    rsi14 = _compute_rsi14(closes)

    daily_vol_ratio: float | None = None
    if len(vols) >= 21 and vols[-1] > 0:
        avg20_v = sum(vols[-21:-1]) / 20.0
        if avg20_v > 0:
            daily_vol_ratio = round(vols[-1] / avg20_v, 4)
    if daily_vol_ratio is None:
        missing.append("daily_vol_ratio")

    # Distinguish shrink pullback vs normal pullback vs high-volume breakdown (point-in-time)
    last_ret_pct = round((clean[-1]["close"] / clean[-2]["close"] - 1.0) * 100.0, 3) if len(clean) >= 2 and clean[-2]["close"] > 0 else None
    if daily_vol_ratio is None or last_ret_pct is None:
        pullback_volume_type = "unknown"
    elif (last_ret_pct <= -2.5 or broken_l5) and daily_vol_ratio >= 1.35:
        pullback_volume_type = "high_vol_breakdown"
    elif last_ret_pct <= 0.3 and daily_vol_ratio <= 0.85:
        pullback_volume_type = "shrink_pullback"
    elif last_ret_pct > 0.3 and daily_vol_ratio >= 1.05:
        pullback_volume_type = "volume_rebound"
    else:
        pullback_volume_type = "normal_pullback"

    # Verified intraday VWAP strictly on same-day completed real 1m bars
    vwap_info = {"vwap": None, "status": "unknown", "reason": "缺少真实已完成分钟线"}
    completed_m1 = [
        b for b in (m1_bars or [])
        if b.get("complete") in (1, True) and not b.get("is_demo")
        and (not q_date or not b.get("trade_date") or str(b.get("trade_date"))[:10] == q_date)
    ]
    if completed_m1:
        vwap_info = rolling_forecast.compute_vwap_verified(completed_m1, volume_in_lots=False)
        if vwap_info.get("status") != "verified":
            v_try = rolling_forecast.compute_vwap_verified(completed_m1, volume_in_lots=True)
            if v_try.get("status") == "verified":
                vwap_info = v_try
    if vwap_info.get("status") != "verified":
        missing.append("intraday_vwap")

    same_window_vol_ratio: float | None = None
    if completed_m1 and historical_same_window_vol and historical_same_window_vol > 0:
        cur_m1_vol = sum(float(b.get("volume") or 0.0) for b in completed_m1)
        if cur_m1_vol > 0:
            same_window_vol_ratio = round(cur_m1_vol / float(historical_same_window_vol), 4)
    else:
        missing.append("same_window_vol_ratio")

    obi: float | None = None
    if orderbook:
        obi = rolling_forecast.compute_orderbook_imbalance(orderbook)
    if obi is None:
        missing.append("orderbook_obi")

    if sector_rs5 is None:
        missing.append("sector_rs5")
    if market_ret5 is None:
        missing.append("market_ret5")

    # Effective support & explicit invalidation rule
    recent_support = round(min(x for x in (l5, ma_vals.get("20") if ma20_sustained_up and ma_vals.get("20") and ma_vals["20"] <= ref_price * 1.01 else l5) if x is not None), 4)
    invalidation_rule = f"跌破前5完整交易日低点 {l5:.2f} 元（发生日 {l5_date}）或放量跌穿有效支撑 {recent_support:.2f} 元即结构失效"

    feat_out: dict[str, Any] = {
        "ok": True,
        "completed_bar_count": len(clean),
        "completed_last_date": last_date,
        "signal_date": sig_day,
        "data_as_of": data_as_of,
        "quote_date": q_date,
        "quote_meta": q_meta,
        "price_basis": price_basis,
        "price_basis_status": price_basis_status,
        "price_basis_source": verified_raw_source,
        "price_basis_evidence": verified_raw_evidence,
        "raw_price_verified": raw_price_verified,
        "execution_price_basis": execution_price_basis,
        "trend_price_basis": trend_price_basis,
        "price_basis_consistent": price_basis_consistent,
        "corporate_action_warning": corporate_action_warning,
        "ref_price": round(ref_price, 4),
        "prior_l5": l5,
        "prior_l5_date": l5_date,
        "prior_l5_dates": l5_dates,
        "l5_calendar_expected_dates": expected_5_days,
        "l5_calendar_missing_dates": l5_missing_dates,
        "l5_calendar_complete": l5_calendar_complete,
        "today_low": today_low,
        "d5_pct": d5_pct,
        "broken_l5": broken_l5,
        "recent_support": recent_support,
        "structure_invalidation_rule": invalidation_rule,
        "ma": ma_vals,
        "ma_slope_3d_pct": ma_slopes_3d,
        "ma_bias_pct": ma_bias_pct,
        "ma_direction": ma_direction,
        "ma_alignment": ma_alignment,
        "ma20_rising_days_5": ma20_rising_days_5,
        "ma20_sustained_up": ma20_sustained_up,
        "swing_structure_status": swing_structure_status,
        "higher_highs": higher_highs,
        "higher_lows": higher_lows,
        "prior_10_low": round(prior_10_low, 4) if prior_10_low is not None else None,
        "recent_10_low": round(recent_10_low, 4) if recent_10_low is not None else None,
        "pullback_volume_type": pullback_volume_type,
        "drawdown_20d_pct": drawdown_20d_pct,
        "drawdown_60d_pct": drawdown_60d_pct,
        "yellow_line_disambiguation": {
            "daily_ma20": ma_vals.get("20"),
            "intraday_vwap": vwap_info.get("vwap"),
            "intraday_vwap_status": vwap_info.get("status"),
            "note": "日K黄线为 MA20，分时图黄线为当日累计均价 VWAP，两者口径完全不同，已分别计算与验证",
        },
        "high20": high20,
        "high60": high60,
        "space_to_high60_pct": space_to_high60_pct,
        "atr14": atr14,
        "atrp14_pct": atrp14_pct,
        "rsi14": rsi14,
        "daily_vol_ratio": daily_vol_ratio,
        "same_window_vol_ratio": same_window_vol_ratio,
        "intraday_vwap": vwap_info.get("vwap"),
        "intraday_vwap_status": vwap_info.get("status"),
        "obi": obi,
        "obi_caveat": "盘口挂单可随时撤单，仅作客观状态特征，不解释为确定买方意图",
        "sector_rs5": sector_rs5,
        "market_ret5": market_ret5,
        "missing_fields": sorted(set(missing)),
    }
    feat_out["ab_classification"] = classify_v1_5d_ab_type(feat_out)
    return feat_out


def classify_v1_5d_ab_type(features: dict[str, Any]) -> dict[str, Any]:
    """P0-01: Pre-registered, strictly point-in-time A/B dual-type classifier.

    Strictly separated from official V1 formal strategy qualification.
    Never forces all stocks into A or B; preserves mixed_pattern / trend_broken / insufficient_evidence.
    """
    if not features or not features.get("ok"):
        meta = AB_TYPE_META["insufficient_evidence"]
        return {
            "spec_version": AB_CLASSIFICATION_SPEC_VERSION,
            "ab_type": meta["code"],
            "ab_short": meta["short"],
            "ab_label": meta["label"],
            "ab_desc": meta["desc"],
            "loose_ma_any_passed": False,
            "strict_type_a_passed": False,
            "strict_type_b_passed": False,
            "evidence": [],
            "risk_notes": [features.get("reason", "历史数据不足") if isinstance(features, dict) else "缺少特征"],
            "overhead_ma_resistance": [],
            "isolated_from_official_v1": True,
        }

    slopes = features.get("ma_slope_3d_pct") or {}
    ma = features.get("ma") or {}
    _raw_d5 = features.get("d5_pct")
    d5 = float(_raw_d5) if _raw_d5 is not None else 99.0
    broken_l5 = bool(features.get("broken_l5"))
    cal_ok = bool(features.get("l5_calendar_complete", False))
    pb_ok = bool(features.get("price_basis_consistent", False))
    raw_ok = bool(features.get("raw_price_verified", False))
    pb_status = str(features.get("price_basis_status") or "unknown")
    ca_warn = bool(features.get("corporate_action_warning", False))
    vol_type = str(features.get("pullback_volume_type") or "unknown")
    sw_status = str(features.get("swing_structure_status") or "unknown")
    ma20_up = bool(features.get("ma20_sustained_up"))
    ref_p = float(features.get("ref_price") or 0.0)
    sp60 = features.get("space_to_high60_pct")
    dd60 = features.get("drawdown_60d_pct")
    dd20 = features.get("drawdown_20d_pct")
    s5 = slopes.get("5")
    s10 = slopes.get("10")
    s20 = slopes.get("20")
    s60 = slopes.get("60")
    loose_ma_any = any((slopes.get(k) is not None and float(slopes[k]) > 0) for k in ("5", "10", "20"))

    evidence: list[str] = []
    risk_notes: list[str] = []
    overhead: list[str] = []
    for k in ("20", "60"):
        mv = ma.get(k)
        if mv is not None and ref_p > 0 and mv > ref_p * 1.005:
            overhead.append(f"MA{k}({mv:.2f}, 上方+{(mv / ref_p - 1.0) * 100.0:.2f}%)")

    # 1) Data integrity / observation zone guard -> insufficient_evidence
    if (not cal_ok) or (not pb_ok) or (not raw_ok) or ca_warn:
        if not cal_ok:
            risk_notes.append(f"前5交易日历存在缺失/停牌({','.join(features.get('l5_calendar_missing_dates') or [])})")
        if not pb_ok or not raw_ok:
            risk_notes.append(f"日线价格口径未证实为真实原始价({pb_status})，归类为证据不足")
        if ca_warn:
            risk_notes.append("近期存在除权除息或疑似跳空缺口，归类为证据不足")
        meta = AB_TYPE_META["insufficient_evidence"]
        return {
            "spec_version": AB_CLASSIFICATION_SPEC_VERSION,
            "ab_type": meta["code"],
            "ab_short": meta["short"],
            "ab_label": meta["label"],
            "ab_desc": meta["desc"],
            "loose_ma_any_passed": loose_ma_any,
            "strict_type_a_passed": False,
            "strict_type_b_passed": False,
            "evidence": evidence,
            "risk_notes": risk_notes,
            "overhead_ma_resistance": overhead,
            "isolated_from_official_v1": True,
        }

    # 2) Trend broken check
    all_ma_falling = (
        features.get("ma_alignment") == "bearish"
        and all((slopes.get(k) is not None and float(slopes[k]) < -0.10) for k in ("5", "10", "20"))
    )
    if broken_l5 or vol_type == "high_vol_breakdown" or (all_ma_falling and sw_status == "lower_high_lower_low"):
        if broken_l5:
            risk_notes.append(f"现价 {ref_p:.2f} 已跌破前5完整交易日低点 {features.get('prior_l5'):.2f}")
        if vol_type == "high_vol_breakdown":
            risk_notes.append("出现放量破位特征，排除正常低吸回踩")
        if all_ma_falling:
            risk_notes.append("MA5/MA10/MA20 空头排列且同步下行，高低点同步下移")
        meta = AB_TYPE_META["trend_broken"]
        return {
            "spec_version": AB_CLASSIFICATION_SPEC_VERSION,
            "ab_type": meta["code"],
            "ab_short": meta["short"],
            "ab_label": meta["label"],
            "ab_desc": meta["desc"],
            "loose_ma_any_passed": loose_ma_any,
            "strict_type_a_passed": False,
            "strict_type_b_passed": False,
            "evidence": evidence,
            "risk_notes": risk_notes,
            "overhead_ma_resistance": overhead,
            "isolated_from_official_v1": True,
        }

    # Outside near-L5 observation band (> 6.0%) -> insufficient_evidence (not forced into A/B)
    if d5 > 6.0:
        risk_notes.append(f"距前5日低点 +{d5:.2f}%，远离低点回踩观察区")
        meta = AB_TYPE_META["insufficient_evidence"]
        return {
            "spec_version": AB_CLASSIFICATION_SPEC_VERSION,
            "ab_type": meta["code"],
            "ab_short": meta["short"],
            "ab_label": meta["label"],
            "ab_desc": meta["desc"],
            "loose_ma_any_passed": loose_ma_any,
            "strict_type_a_passed": False,
            "strict_type_b_passed": False,
            "evidence": evidence,
            "risk_notes": risk_notes,
            "overhead_ma_resistance": overhead,
            "isolated_from_official_v1": True,
        }

    # 3) Evaluate Type A: intact uptrend pullback near L5
    ma10_ge_ma20 = (ma.get("10") is not None and ma.get("20") is not None and float(ma["10"]) >= float(ma["20"]) * 0.995)
    above_ma20_zone = (ma.get("20") is not None and ref_p >= float(ma["20"]) * 0.985)
    ma60_ok = (s60 is None) or (float(s60) >= -0.05)
    sw_uptrend_ok = sw_status in ("higher_high_higher_low", "higher_low_intact")
    space_ok = (sp60 is None) or (float(sp60) >= 4.0)
    near_l5_a = 0.0 <= d5 <= 4.0

    type_a_ok = bool(near_l5_a and ma20_up and (ma10_ge_ma20 or above_ma20_zone) and ma60_ok and sw_uptrend_ok and space_ok)

    # 4) Evaluate Type B: post-correction stabilization & repair near L5
    prior_corrected = bool(
        (dd60 is not None and float(dd60) <= -8.0)
        or (dd20 is not None and float(dd20) <= -6.0)
        or (ma.get("20") is not None and ref_p < float(ma["20"]) * 0.995)
        or (s20 is not None and float(s20) <= 0.02)
    )
    lows_stopped_falling = bool((not broken_l5) and (bool(features.get("higher_lows")) or d5 <= 3.5))
    short_ma_turning = bool(
        (s5 is not None and float(s5) >= -0.05)
        or (s10 is not None and float(s10) >= -0.05)
    )
    reclaim_short_ma = bool(ma.get("5") is not None and ref_p >= float(ma["5"]) * 0.99)
    near_l5_b = 0.0 <= d5 <= 4.5
    type_b_ok = bool((not type_a_ok) and near_l5_b and prior_corrected and lows_stopped_falling and short_ma_turning and reclaim_short_ma)

    if type_a_ok:
        evidence.append(f"MA20近5日持续向上({features.get('ma20_rising_days_5')}/5日, 3日斜率{s20:+.3f}%)")
        evidence.append(f"波段高低点结构完整({sw_status})，距L5 +{d5:.2f}%")
        if vol_type == "shrink_pullback":
            evidence.append("量能呈缩量回调特征（研究观察项）")
        if features.get("sector_rs5") is not None:
            evidence.append(f"行业5日相对强弱 {features['sector_rs5']:+.2f}%")
        if features.get("corporate_action_warning"):
            risk_notes.append("近期存在疑似除权除息或大幅跳空缺口，请核对复权口径")
        meta = AB_TYPE_META["type_a_uptrend_pullback"]
    elif type_b_ok:
        evidence.append(f"前期经历明确调整（距60日高点 {dd60 if dd60 is not None else '--'}%），近5日低点未继续下移")
        evidence.append(f"短期均线趋平/转升(MA5斜率{s5 if s5 is not None else '--'}%)，股价位于MA5附近/上方")
        if vol_type in ("shrink_pullback", "volume_rebound"):
            evidence.append(f"量能配合({vol_type})")
        if overhead:
            risk_notes.append(f"上方仍存在中长期均线压制：{'、'.join(overhead)}，存在反弹遇阻回落风险")
        else:
            risk_notes.append("调整修复型仍存在二次探底与反弹回落风险，须结合盘中真实企稳与硬止损纪律")
        meta = AB_TYPE_META["type_b_post_correction_repair"]
    elif d5 <= 4.5 and (loose_ma_any or lows_stopped_falling):
        evidence.append(f"距前5日低点 +{d5:.2f}%，满足部分宽松均线或低点未破条件")
        risk_notes.append("未完整满足A型上涨趋势结构或B型调整修复条件，仅归类为混合形态研究观察")
        meta = AB_TYPE_META["mixed_pattern"]
    else:
        risk_notes.append("趋势与修复证据均不充分，不强行归入A/B类")
        meta = AB_TYPE_META["insufficient_evidence"]

    return {
        "spec_version": AB_CLASSIFICATION_SPEC_VERSION,
        "ab_type": meta["code"],
        "ab_short": meta["short"],
        "ab_label": meta["label"],
        "ab_desc": meta["desc"],
        "loose_ma_any_passed": loose_ma_any,
        "strict_type_a_passed": type_a_ok,
        "strict_type_b_passed": type_b_ok,
        "evidence": evidence,
        "risk_notes": risk_notes,
        "overhead_ma_resistance": overhead,
        "isolated_from_official_v1": True,
    }


def _classify_fundamentals_status(
    fundamentals: dict[str, Any] | None,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """P0-02: Explicit 5-state fundamentals classification (NEVER display disabled/missing as '基本面无问题')."""
    fund = fundamentals or {}
    req_ocf = bool(cfg.get("require_ocf_positive"))
    req_ded = bool(cfg.get("require_deduct_positive"))
    f_date = str(fund.get("report_date") or fund.get("data_date") or fund.get("updated_at") or "")
    has_any_data = any(fund.get(k) is not None for k in ("ocf", "deduct_yoy", "roe", "pe_ttm", "profit_yoy"))

    if not req_ocf and not req_ded:
        if not has_any_data:
            st = "filter_disabled"
        elif fund.get("deduct_verified") or fund.get("verified"):
            st = "filter_disabled"
        else:
            st = "filter_disabled"
        return {
            "status": st,
            "label": FUNDAMENTALS_STATUS_META[st],
            "passed_for_gate": True,  # filter explicitly disabled; UI MUST show filter_disabled, NEVER "基本面无问题"
            "data_date": f_date,
            "reasons": ["基本面筛选条件当前未启用（未执行基本面核验，不代表基本面无风险）"],
        }

    reasons: list[str] = []
    missing_req = False
    failed_req = False
    if req_ocf:
        if fund.get("ocf") is None:
            missing_req = True
            reasons.append("经营现金流数据缺失")
        elif float(fund.get("ocf") or 0) <= 0:
            failed_req = True
            reasons.append("经营现金流为负")
    if req_ded:
        if fund.get("deduct_yoy") is None:
            missing_req = True
            reasons.append("扣非同比数据缺失")
        elif not fund.get("deduct_verified"):
            st = "unverified"
            reasons.append("扣非同比未经核验")
            return {
                "status": st,
                "label": FUNDAMENTALS_STATUS_META[st],
                "passed_for_gate": False,
                "data_date": f_date,
                "reasons": reasons,
            }
        elif float(fund.get("deduct_yoy") or 0) <= 0:
            failed_req = True
            reasons.append("已核验扣非同比未达正值")

    if failed_req:
        st = "verified_fail"
        return {"status": st, "label": FUNDAMENTALS_STATUS_META[st], "passed_for_gate": False, "data_date": f_date, "reasons": reasons}
    if missing_req:
        st = "data_insufficient"
        return {"status": st, "label": FUNDAMENTALS_STATUS_META[st], "passed_for_gate": False, "data_date": f_date, "reasons": reasons}
    st = "verified_pass"
    return {"status": st, "label": FUNDAMENTALS_STATUS_META[st], "passed_for_gate": True, "data_date": f_date, "reasons": []}


def evaluate_v1_5d_low_funnel(
    code: str,
    name: str,
    features: dict[str, Any],
    *,
    params: dict[str, Any] | None = None,
    plan: dict[str, Any] | None = None,
    ann_clean: bool | None = None,
    fundamentals: dict[str, Any] | None = None,
    market_level: str = "unknown",
    is_st: bool = False,
    amt20_yi: float | None = None,
) -> dict[str, Any]:
    """P0-3: Layered judgment: Hard Exclusions -> Configurable Filters -> Research Score -> Independent Final Audit."""
    cfg = {**DEFAULT_V1_5D_PARAMS, **(params or {})}
    as_of = features.get("data_as_of") or features.get("completed_last_date") or "--"

    hard_exclusions: list[dict[str, Any]] = []
    if is_st or "ST" in str(name or "").upper() or "退" in str(name or ""):
        hard_exclusions.append({"key": "st_or_delist", "label": "ST/退市风险股", "reason": "硬排除：不可交易或高退市风险"})
    if not features.get("ok"):
        hard_exclusions.append({"key": "missing_history", "label": "历史日线不足或数据异常", "reason": features.get("reason", "数据缺失")})
    else:
        if features["ref_price"] > float(cfg["max_price"]):
            hard_exclusions.append({
                "key": "max_price",
                "label": "股价超上限",
                "reason": f"现价 {features['ref_price']:.2f} > {cfg['max_price']} 元",
            })
        if amt20_yi is None or amt20_yi < float(cfg["min_amt20_yi"]):
            hard_exclusions.append({
                "key": "liquidity",
                "label": "日均成交额不足或缺失",
                "reason": "20日均额缺失" if amt20_yi is None else f"20日均额 {amt20_yi:.2f}亿 < {cfg['min_amt20_yi']}亿",
            })
        if cfg.get("exclude_broken_l5", True) and features.get("broken_l5"):
            hard_exclusions.append({
                "key": "broken_l5",
                "label": "已跌破前5日低点",
                "reason": f"参考价 {features['ref_price']:.2f} < 前5完整交易日低点 {features['prior_l5']:.2f}（跌穿支撑不视作优质低吸）",
            })

    if hard_exclusions:
        return {
            "code": code,
            "name": name,
            "stage_passed": "excluded_hard",
            "hard_exclusions": hard_exclusions,
            "configurable_filters": [],
            "research_score": 0.0,
            "score_breakdown": {},
            "risk_final_audit": {
                "formal_executable": False,
                "formal_allowed": False,
                "observation_allowed": False,
                "layers": {"hard_ok": False},
                "reasons": [x["reason"] for x in hard_exclusions],
            },
        }

    filters: list[dict[str, Any]] = []
    d5 = features["d5_pct"]
    d5_ok = float(cfg["d5_min_pct"]) <= d5 <= float(cfg["d5_max_pct"])
    filters.append({
        "key": "d5_near_low",
        "label": "距前5完整交易日低点距离",
        "enabled": True,
        "value": d5,
        "unit": "%",
        "threshold": f"{cfg['d5_min_pct']}~{cfg['d5_max_pct']}%",
        "data_as_of": as_of,
        "passed": d5_ok,
        "reason": "" if d5_ok else f"距前5日低点 {d5:.2f}% 超出 [{cfg['d5_min_pct']}%, {cfg['d5_max_pct']}%]",
    })

    slopes = features.get("ma_slope_3d_pct") or {}
    ma_mode = str(cfg.get("ma_up_mode") or "any")
    if ma_mode != "off":
        if ma_mode == "any":
            s_vals = [slopes.get(k) for k in ("5", "10", "20") if slopes.get(k) is not None]
            ma_ok = any(x > 0 for x in s_vals)
            ma_val = max(s_vals) if s_vals else None
        else:
            k = ma_mode.replace("ma", "")
            ma_val = slopes.get(k)
            ma_ok = ma_val is not None and ma_val > 0
        filters.append({
            "key": "ma_slope_up",
            "label": f"均线3日斜率向上({ma_mode})",
            "enabled": True,
            "value": ma_val,
            "unit": "%",
            "threshold": "> 0%",
            "data_as_of": features["completed_last_date"],
            "passed": ma_ok,
            "reason": "" if ma_ok else f"均线3日斜率未向上（MA5={slopes.get('5')}, MA10={slopes.get('10')}, MA20={slopes.get('20')}）",
        })

    atrp = features.get("atrp14_pct")
    atrp_ok = atrp is not None and atrp <= float(cfg["atrp_max_pct"])
    filters.append({
        "key": "atrp_cap",
        "label": "ATR相对波幅(ATRP14)",
        "enabled": True,
        "value": atrp,
        "unit": "%",
        "threshold": f"<= {cfg['atrp_max_pct']}%",
        "data_as_of": features["completed_last_date"],
        "passed": atrp_ok,
        "reason": "" if atrp_ok else ("ATRP14缺失" if atrp is None else f"ATRP14 {atrp:.2f}% > {cfg['atrp_max_pct']}%"),
    })

    if cfg.get("enable_vol_shrink_filter"):
        vr = features.get("daily_vol_ratio")
        vr_ok = vr is not None and vr <= float(cfg["vol_ratio_max"])
        filters.append({
            "key": "vol_shrink",
            "label": "缩量条件（可选研究项，非已证实规律）",
            "enabled": True,
            "value": vr,
            "unit": "倍",
            "threshold": f"<= {cfg['vol_ratio_max']}",
            "data_as_of": features["completed_last_date"],
            "passed": vr_ok,
            "reason": "" if vr_ok else ("量比缺失" if vr is None else f"量比 {vr:.2f} > {cfg['vol_ratio_max']}"),
        })

    filters_passed = all(f["passed"] for f in filters if f["enabled"])

    score_bd: dict[str, float] = {}
    score_bd["near_l5"] = round(max(0.0, 30.0 - max(0.0, d5) * 6.0), 1) if not features["broken_l5"] else 0.0
    pos_slopes = sum(1 for k in ("5", "10", "20") if (slopes.get(k) or -1) > 0)
    score_bd["ma_trend"] = round(pos_slopes * 8.0 + (6.0 if features["ma_alignment"] == "bullish" else 0.0), 1)
    sp = features.get("space_to_high60_pct")
    score_bd["overhead_space"] = round(min(20.0, max(0.0, (sp or 0.0) * 1.5)), 1)
    rsi = features.get("rsi14")
    score_bd["rsi_balance"] = 12.0 if (rsi is not None and 35 <= rsi <= 60) else (6.0 if rsi is not None and 25 <= rsi <= 70 else 0.0)
    srs = features.get("sector_rs5")
    score_bd["sector_rs"] = round(min(8.0, max(0.0, 4.0 + (srs or 0.0))), 1) if srs is not None else 0.0
    total_score = round(min(100.0, sum(score_bd.values())), 1)

    # Layer 4: Independent layered final audit (fundamentals 5-state, announcements, liquidity, freshness, market, plan/cash risk)
    fund_info = _classify_fundamentals_status(fundamentals, cfg)
    layers = {
        "pattern_ok": filters_passed,
        "quote_fresh_ok": (not features.get("quote_meta", {}).get("present")) or bool(features.get("quote_meta", {}).get("fresh")),
        "market_formal_ok": market_level in ("green", "yellow"),
        "fundamentals_ok": bool(fund_info["passed_for_gate"]),
        "announcements_ok": ann_clean is True,
        "liquidity_ok": amt20_yi is not None and amt20_yi >= float(cfg["min_amt20_yi"]),
        "plan_risk_ok": False,
    }
    risk_reasons: list[str] = []
    if not layers["quote_fresh_ok"]:
        risk_reasons.append(features.get("quote_meta", {}).get("reason") or "实时行情过期或无效")
    if market_level == "red":
        risk_reasons.append("大盘红灯：正式入场受限，仅允许逆势观察（不占正式额度与资金）")
    elif market_level not in ("green", "yellow"):
        risk_reasons.append("大盘指数状态未确认：暂停正式入场")
    if not fund_info["passed_for_gate"]:
        risk_reasons.extend(fund_info["reasons"])
    if ann_clean is False:
        risk_reasons.append("30天公告存在高危风险或拉取失败")
    elif ann_clean is None:
        risk_reasons.append("30天公告待核查（未核查不得正式放行）")
    if sp is not None and sp < float(cfg["min_space_to_high60_pct"]):
        risk_reasons.append(f"距前60日高点空间仅 {sp:.2f}% (< {cfg['min_space_to_high60_pct']}%)")
    if plan:
        plan_ok = bool(plan.get("executable")) and int(plan.get("rec_shares") or 0) >= 100 and bool(plan.get("risk_ok")) and bool(plan.get("rr_ok")) and bool(plan.get("pos_ok"))
        layers["plan_risk_ok"] = plan_ok
        if not plan.get("risk_ok"):
            risk_reasons.append("硬止损扣费净亏超账户预算或无可买整手")
        if not plan.get("rr_ok"):
            risk_reasons.append(f"硬止损扣费盈亏比 {plan.get('exact_rr', 0):.2f} 低于门槛")
        if not plan.get("pos_ok"):
            risk_reasons.append("现金或仓位上限不足")
        if not plan.get("executable") and not any("预算" in r or "盈亏比" in r or "现金" in r for r in risk_reasons):
            risk_reasons.append("仓位风控终审未放行")
    else:
        risk_reasons.append("尚未执行仓位与费用终审")

    formal_ok = all(layers.values()) and not risk_reasons
    ab_cls = features.get("ab_classification") or classify_v1_5d_ab_type(features)
    ann_status = "verified_clean" if ann_clean is True else ("risk_or_failed" if ann_clean is False else "unverified_pending")
    return {
        "code": code,
        "name": name,
        "stage_passed": "formal_ready" if formal_ok else ("research_candidate" if filters_passed else "filtered_out"),
        "ab_classification": ab_cls,
        "fundamentals_status": fund_info["status"],
        "fundamentals_label": fund_info["label"],
        "fundamentals_data_date": fund_info["data_date"],
        "announcements_status": ann_status,
        "hard_exclusions": [],
        "configurable_filters": filters,
        "research_score": total_score,
        "score_breakdown": score_bd,
        "score_note": "研究排序分（0-100），仅用于样本对比与优先排序，绝不代表胜率或盈利概率",
        "risk_final_audit": {
            "formal_executable": formal_ok,
            "formal_allowed": formal_ok,
            "observation_allowed": filters_passed,
            "fundamentals_status": fund_info["status"],
            "fundamentals_label": fund_info["label"],
            "fundamentals_data_date": fund_info["data_date"],
            "announcements_status": ann_status,
            "layers": layers,
            "reasons": risk_reasons,
            "space_to_high60_pct": sp,
            "t_plus_1_note": "新买份额当日 T+1 锁定，跳空或跌停可能超出计划预算",
        },
    }


def _hhmm_to_min(hhmm: str) -> int | None:
    if not hhmm or not re.fullmatch(r"\d{2}:\d{2}", str(hhmm).strip()):
        return None
    h, m = int(hhmm[:2]), int(hhmm[3:5])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def _aggregate_session_bars(sess_bars: list[tuple[int, dict]], period_min: int) -> list[dict]:
    """Aggregate strictly complete continuous 1m bars into completed 5m or 15m buckets (no partial buckets)."""
    buckets: dict[int, list[dict]] = {}
    for m_idx, b in sess_bars:
        # 09:31..09:35 -> bucket ending 09:35, 13:01..13:05 -> bucket ending 13:05
        base = 9 * 60 + 30 if m_idx <= 11 * 60 + 30 else 13 * 60
        offset = m_idx - base
        if offset <= 0:
            continue
        b_id = (offset - 1) // period_min
        buckets.setdefault(base * 100 + b_id, []).append(b)
    out = []
    for k in sorted(buckets.keys()):
        grp = buckets[k]
        if len(grp) < period_min:
            continue  # Never treat an incomplete 5m/15m bucket as completed!
        out.append({
            "time": grp[-1]["time"],
            "open": grp[0]["open"],
            "high": max(x["high"] for x in grp),
            "low": min(x["low"] for x in grp),
            "close": grp[-1]["close"],
            "volume": sum(float(x.get("volume") or 0.0) for x in grp),
        })
    return out


def _validate_three_consecutive_m1(
    m1_bars: list[dict] | None,
    *,
    expected_day: str,
    now_bj: dt.datetime | None = None,
    max_stale_sec: float = 180.0,
) -> dict[str, Any]:
    """P0-02/P0-03/P0-04: Strictly validate completed 1m bars for source, date, duplicates,
    1-minute continuity, single trading session (never crossing lunch), price/volume consistency,
    freshness, plus 5m/15m repair support and VWAP slope diagnostics.
    """
    valid: list[tuple[int, dict]] = []
    dup_count = 0
    incomplete_count = 0
    invalid_count = 0
    seen_mins: set[int] = set()
    sources: set[str] = set()

    for b in m1_bars or []:
        if b.get("is_demo"):
            invalid_count += 1
            continue
        if b.get("complete") not in (1, True):
            incomplete_count += 1
            continue
        t_day = str(b.get("trade_date") or "")[:10]
        if expected_day and t_day and t_day != expected_day:
            invalid_count += 1
            continue
        t_str = str(b.get("time") or b.get("minute_time") or "")[:5]
        mins = _hhmm_to_min(t_str)
        if mins is None:
            invalid_count += 1
            continue
        in_am = (9 * 60 + 31) <= mins <= (11 * 60 + 30)
        in_pm = (13 * 60 + 1) <= mins <= (15 * 60)
        if not (in_am or in_pm):
            invalid_count += 1
            continue
        o, h, l, c = (_finite_pos(b.get(k)) for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c) or not (l <= min(o, c) <= max(o, c) <= h):
            invalid_count += 1
            continue
        # Volume / amount consistency check
        vol_raw = b.get("volume")
        amt_raw = b.get("amount")
        if vol_raw is not None:
            try:
                if float(vol_raw) < 0:
                    invalid_count += 1
                    continue
            except (TypeError, ValueError):
                invalid_count += 1
                continue
        if amt_raw is not None:
            try:
                if float(amt_raw) < 0:
                    invalid_count += 1
                    continue
            except (TypeError, ValueError):
                invalid_count += 1
                continue
        if mins in seen_mins:
            dup_count += 1
        seen_mins.add(mins)
        if b.get("source"):
            sources.add(str(b.get("source")))
        valid.append((mins, {**b, "time": t_str, "open": o, "high": h, "low": l, "close": c}))

    by_min = {m: b for m, b in valid}
    ordered = sorted(by_min.items(), key=lambda x: x[0])
    diag_base = {
        "valid_count": len(ordered),
        "duplicate_count": dup_count,
        "incomplete_count": incomplete_count,
        "invalid_count": invalid_count,
        "sources": sorted(sources),
        "session_bars": [],
    }
    if len(ordered) < 3:
        return {**diag_base, "ok": False, "reason": f"本半场有效已完成1m线不足3根（当前 {len(ordered)} 根），分钟数据不足", "bars": []}

    last_min = ordered[-1][0]
    if last_min >= 13 * 60 + 1:
        sess = [(m, b) for m, b in ordered if m >= 13 * 60 + 1]
    else:
        sess = [(m, b) for m, b in ordered if m <= 11 * 60 + 30]
    diag_base["session_bars"] = [x[1] for x in sess]
    if len(sess) < 3:
        return {**diag_base, "ok": False, "reason": f"本半场已完成1m线不足3根（当前 {len(sess)} 根），分钟数据不足", "bars": []}

    tail3 = sess[-3:]
    m0, m1, m2 = tail3[0][0], tail3[1][0], tail3[2][0]
    if (m1 - m0) != 1 or (m2 - m1) != 1:
        times_txt = ",".join(x[1]["time"] for x in tail3)
        return {**diag_base, "ok": False, "reason": f"近3根分钟线时间不连续(缺分钟：{times_txt})，不得视为连续企稳", "bars": []}

    # Check total missing minutes inside the observed session span
    span_expected = (sess[-1][0] - sess[0][0]) + 1
    missing_in_span = max(0, span_expected - len(sess))
    diag_base["missing_in_span"] = missing_in_span

    if now_bj is not None and expected_day:
        ref_now = now_bj if now_bj.tzinfo is not None else now_bj.replace(tzinfo=BJ_TZ)
        last_hh, last_mm = divmod(m2, 60)
        try:
            last_dt = dt.datetime.fromisoformat(f"{expected_day}T{last_hh:02d}:{last_mm:02d}:00+08:00")
            age = (ref_now - last_dt).total_seconds()
            if age < -60.0:
                return {**diag_base, "ok": False, "reason": f"分钟时间戳({tail3[-1][1]['time']})超前当前时间，拒判", "bars": []}
            if age > max_stale_sec:
                return {**diag_base, "ok": False, "reason": f"最新分钟线({tail3[-1][1]['time']})已过期 {age:.0f}s (>{max_stale_sec:.0f}s)，分钟数据过期", "bars": []}
        except ValueError:
            return {**diag_base, "ok": False, "reason": "分钟交易日期无效", "bars": []}

    # Compute incremental VWAP slope over last 3 bars (strictly verified cumulative amount / volume)
    vwap_slope_improving: bool | None = None
    sess_only = [x[1] for x in sess]
    if len(sess_only) >= 4:
        v_prev = rolling_forecast.compute_vwap_verified(sess_only[:-2], volume_in_lots=False)
        v_now = rolling_forecast.compute_vwap_verified(sess_only, volume_in_lots=False)
        if v_prev.get("status") != "verified":
            v_prev = rolling_forecast.compute_vwap_verified(sess_only[:-2], volume_in_lots=True)
            v_now = rolling_forecast.compute_vwap_verified(sess_only, volume_in_lots=True)
        if v_prev.get("status") == "verified" and v_now.get("status") == "verified":
            vwap_slope_improving = float(v_now["vwap"]) >= float(v_prev["vwap"]) - 1e-6

    # Rebound volume improvement check (last 2 bars vs prior bars in session)
    rebound_vol_ok: bool | None = None
    if len(sess_only) >= 5:
        prior_v = [float(b.get("volume") or 0.0) for b in sess_only[-5:-2]]
        rec_v = [float(b.get("volume") or 0.0) for b in sess_only[-2:]]
        if sum(prior_v) > 0 and sum(rec_v) > 0:
            rebound_vol_ok = (sum(rec_v) / len(rec_v)) >= (sum(prior_v) / len(prior_v)) * 0.85

    # 5m & 15m completed bar repair check
    b5 = _aggregate_session_bars(sess, 5)
    b15 = _aggregate_session_bars(sess, 15)
    m5_support = "insufficient_m5"
    if len(b5) >= 2:
        if b5[-1]["low"] >= b5[-2]["low"] - 1e-9 and b5[-1]["close"] >= b5[-1]["open"] - 1e-9:
            m5_support = "m5_repair_support"
        else:
            m5_support = "m5_weak_or_pending"
    m15_support = "insufficient_m15"
    if len(b15) >= 2:
        if b15[-1]["low"] >= b15[-2]["low"] - 1e-9 and b15[-1]["close"] >= b15[-2]["low"]:
            m15_support = "m15_repair_support"
        else:
            m15_support = "m15_weak_or_pending"

    # Check if intraday continuous new lows have stopped over recent 5 bars
    recent_lows = [float(b["low"]) for b in sess_only[-min(len(sess_only), 6):]]
    session_min_low = min(float(b["low"]) for b in sess_only)
    stopped_new_lows = bool(recent_lows[-1] > session_min_low - 1e-9 and tail3[0][1]["low"] <= tail3[1][1]["low"] + 1e-9 and tail3[1][1]["low"] <= tail3[2][1]["low"] + 1e-9)

    return {
        **diag_base,
        "ok": True,
        "reason": "",
        "bars": [x[1] for x in tail3],
        "session_bar_count": len(sess_only),
        "stopped_new_lows": stopped_new_lows,
        "vwap_slope_improving": vwap_slope_improving,
        "rebound_vol_ok": rebound_vol_ok,
        "m5_support": m5_support,
        "m15_support": m15_support,
    }


def evaluate_breakout_retest_chronological(
    session_bars: list[dict],
    resistance: float | None,
) -> dict[str, Any]:
    """P0-03: Strict chronological breakout-retest detector (NEVER equates 'px >= resistance + 3 bars' to a confirmed retest!).

    Distinguishes 7 explicit states:
      not_broken / first_breakout / waiting_retest / retest_confirmed / retest_failed / false_breakout / insufficient_evidence
    """
    if resistance is None or resistance <= 0 or not session_bars or len(session_bars) < 3:
        return {
            "status": "insufficient_evidence",
            "label": BREAKOUT_RETEST_META["insufficient_evidence"],
            "resistance": resistance,
            "path": [],
            "detail": "缺少有效压力位或连续完整分钟路径不足3根，无法判定突破/回踩",
        }
    res = float(resistance)
    # Find earliest completed bar closing cleanly above resistance (t1)
    break_idx: int | None = None
    spike_only_idx: int | None = None
    for i, b in enumerate(session_bars):
        if float(b["close"]) > res * 1.0005:
            break_idx = i
            break
        if spike_only_idx is None and float(b["high"]) > res * 1.001 and float(b["close"]) < res:
            spike_only_idx = i

    if break_idx is None:
        if spike_only_idx is not None and float(session_bars[-1]["close"]) < res * 0.996:
            return {
                "status": "false_breakout",
                "label": BREAKOUT_RETEST_META["false_breakout"],
                "resistance": round(res, 4),
                "path": [f"冲高未站稳({session_bars[spike_only_idx]['time']})", f"回落收盘({session_bars[-1]['time']}:{session_bars[-1]['close']:.2f})"],
                "detail": f"盘中于 {session_bars[spike_only_idx]['time']} 冲过压力位 {res:.2f} 但未站稳收盘，随后回落（假突破）",
            }
        return {
            "status": "not_broken",
            "label": BREAKOUT_RETEST_META["not_broken"],
            "resistance": round(res, 4),
            "path": [],
            "detail": f"尚未出现收盘突破压力位 {res:.2f} 的完成分钟K线",
        }

    # Broke out at break_idx! Inspect strictly chronological bars AFTER break_idx
    after = session_bars[break_idx + 1 :]
    if len(after) == 0:
        return {
            "status": "first_breakout",
            "label": BREAKOUT_RETEST_META["first_breakout"],
            "resistance": round(res, 4),
            "path": [f"首次收盘突破({session_bars[break_idx]['time']}:{session_bars[break_idx]['close']:.2f})"],
            "detail": f"刚于 {session_bars[break_idx]['time']} 首次收盘突破 {res:.2f}，尚未经过回踩检验",
        }

    # Look for a pullback bar t2 > t1 touching [res * 0.994, res * 1.006]
    retest_idx: int | None = None
    failed_idx: int | None = None
    for j, b in enumerate(after):
        lo = float(b["low"])
        cl = float(b["close"])
        if cl < res * 0.992:
            failed_idx = j
            break
        if lo <= res * 1.006:
            retest_idx = j
            break

    if failed_idx is not None:
        fb = after[failed_idx]
        last_c = float(session_bars[-1]["close"])
        st = "retest_failed" if last_c < res else "false_breakout"
        return {
            "status": st,
            "label": BREAKOUT_RETEST_META[st],
            "resistance": round(res, 4),
            "path": [f"突破({session_bars[break_idx]['time']})", f"跌回压力下方({fb['time']}:{fb['close']:.2f})"],
            "detail": f"突破 {res:.2f} 后于 {fb['time']} 收盘跌回压力下方({fb['close']:.2f})，回踩失败/假突破",
        }

    if retest_idx is None:
        st = "first_breakout" if len(after) <= 1 else "waiting_retest"
        return {
            "status": st,
            "label": BREAKOUT_RETEST_META[st],
            "resistance": round(res, 4),
            "path": [f"突破({session_bars[break_idx]['time']})", f"维持上方({after[-1]['time']}:{after[-1]['close']:.2f})"],
            "detail": f"于 {session_bars[break_idx]['time']} 突破 {res:.2f} 后尚未回踩压力带，禁止冒充已回踩确认",
        }

    # Retest happened at after[retest_idx]! Require chronological stabilization AFTER retest (t3 > t2)
    post_retest = after[retest_idx + 1 :]
    rt_bar = after[retest_idx]
    if not post_retest:
        return {
            "status": "waiting_retest",
            "label": BREAKOUT_RETEST_META["waiting_retest"],
            "resistance": round(res, 4),
            "path": [f"突破({session_bars[break_idx]['time']})", f"正在回踩({rt_bar['time']}:{rt_bar['low']:.2f})"],
            "detail": f"正在 {rt_bar['time']} 回踩压力位 {res:.2f}，仍需后续完成分钟线确认不跌破且收回",
        }

    # Check if any post-retest bar failed below resistance
    for pb in post_retest:
        if float(pb["close"]) < res * 0.992:
            return {
                "status": "retest_failed",
                "label": BREAKOUT_RETEST_META["retest_failed"],
                "resistance": round(res, 4),
                "path": [f"突破({session_bars[break_idx]['time']})", f"回踩({rt_bar['time']})", f"跌破({pb['time']}:{pb['close']:.2f})"],
                "detail": f"回踩后于 {pb['time']} 收盘跌破压力位 {res:.2f}，回踩失败",
            }

    last_b = post_retest[-1]
    if float(last_b["close"]) >= res and float(last_b["low"]) >= float(rt_bar["low"]) - 1e-9:
        return {
            "status": "retest_confirmed",
            "label": BREAKOUT_RETEST_META["retest_confirmed"],
            "resistance": round(res, 4),
            "path": [
                f"突破({session_bars[break_idx]['time']}:{session_bars[break_idx]['close']:.2f})",
                f"回踩不破({rt_bar['time']}:低{rt_bar['low']:.2f})",
                f"企稳确认({last_b['time']}:收{last_b['close']:.2f})",
            ],
            "detail": f"满足先后路径：突破({session_bars[break_idx]['time']}) -> 回踩压力带不破({rt_bar['time']}) -> 后续收稳({last_b['time']})",
        }
    return {
        "status": "waiting_retest",
        "label": BREAKOUT_RETEST_META["waiting_retest"],
        "resistance": round(res, 4),
        "path": [f"突破({session_bars[break_idx]['time']})", f"回踩观察({rt_bar['time']})"],
        "detail": "已回踩压力带，等待后续完成分钟线低点抬高并站稳压力位上方",
    }


def evaluate_signal_state_machine(
    features: dict[str, Any],
    m1_bars: list[dict] | None,
    *,
    hard_stop: float | None = None,
    target_price: float | None = None,
    resistance: float | None = None,
    open_price: float | None = None,
    prev_close: float | None = None,
    market_level: str = "unknown",
    prior_stage: str | None = None,
    now_bj: dt.datetime | None = None,
    final_audit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Unified 6-stage signal state machine with strict minute integrity, chronological breakout-retest,
    A/B research tags, and layered final audit.

    P0-3 invariant: `formal_allowed` NEVER becomes True from market green/yellow + technical pattern alone!
    """
    ts = now_bj.isoformat(timespec="seconds") if now_bj else str(features.get("data_as_of") or "")
    expected_day = (
        features.get("quote_date")
        or (now_bj.date().isoformat() if now_bj else "")
    )
    ab_cls = (features.get("ab_classification") if isinstance(features, dict) else None) or classify_v1_5d_ab_type(features)
    br_empty = {"status": "insufficient_evidence", "label": BREAKOUT_RETEST_META["insufficient_evidence"], "resistance": resistance, "path": [], "detail": ""}
    if not features.get("ok"):
        return _stage_res("voided", ts, None, market_level, prior_stage, [], [features.get("reason", "日线或行情数据无效")], final_audit, ab_cls=ab_cls, breakout_info=br_empty)

    px = float(features["ref_price"])
    l5 = float(features["prior_l5"])
    d5 = float(features["d5_pct"])
    res_lvl = resistance or features.get("high60")
    evidence: list[str] = []
    unmet: list[str] = []

    if hard_stop and px <= float(hard_stop):
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"现价 {px:.2f} 跌破硬止损 {hard_stop:.2f}"], final_audit, ab_cls=ab_cls, breakout_info=br_empty, rearm_cond="需重新站回有效支撑并形成新独立企稳结构")
    if features.get("broken_l5"):
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"现价 {px:.2f} 跌破前5完整交易日低点 {l5:.2f}"], final_audit, ab_cls=ab_cls, breakout_info=br_empty, rearm_cond=f"需重新站回前5日低点 {l5:.2f} 上方并出现连续3根完成1m企稳")
    if open_price and prev_close and prev_close > 0 and (open_price / prev_close - 1.0) * 100.0 > 3.0:
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"高开超 3%（开 {open_price:.2f} vs 昨收 {prev_close:.2f}），低吸剧本自动作废"], final_audit, ab_cls=ab_cls, breakout_info=br_empty, rearm_cond="当日低吸剧本因高开作废，等待后续交易日重新验证")

    # P0-02/03/04: Strict completed 1m check + VWAP slope + volume + 5m/15m support
    m1_chk = _validate_three_consecutive_m1(m1_bars, expected_day=expected_day, now_bj=now_bj)
    vwap = features.get("intraday_vwap")
    vwap_ok = features.get("intraday_vwap_status") == "verified" and vwap is not None
    stabilized_3bar = False
    stab_evidence: dict[str, Any] = {
        "m1_valid": bool(m1_chk.get("ok")),
        "m1_reason": m1_chk.get("reason", ""),
        "stopped_new_lows": bool(m1_chk.get("stopped_new_lows")),
        "vwap_reclaimed": False,
        "vwap_slope_improving": m1_chk.get("vwap_slope_improving"),
        "rebound_vol_ok": m1_chk.get("rebound_vol_ok"),
        "m5_support": m1_chk.get("m5_support", "insufficient_m5"),
        "m15_support": m1_chk.get("m15_support", "insufficient_m15"),
    }

    if m1_chk["ok"]:
        tail3 = m1_chk["bars"]
        lows3 = [float(b["low"]) for b in tail3]
        closes3 = [float(b["close"]) for b in tail3]
        non_lower_lows = lows3[0] <= lows3[1] + 1e-9 and lows3[1] <= lows3[2] + 1e-9
        reclaimed_vwap = (closes3[-1] >= float(vwap)) if vwap_ok else False
        stab_evidence["vwap_reclaimed"] = reclaimed_vwap
        if non_lower_lows and closes3[-1] >= closes3[0] and reclaimed_vwap:
            stabilized_3bar = True
            evidence.append(f"本半场连续3根无缺口完成1m线({tail3[0]['time']}~{tail3[-1]['time']})低点未下移且收回VWAP({vwap:.2f})")
            if m1_chk.get("vwap_slope_improving"):
                evidence.append("VWAP斜率趋平/改善")
            if m1_chk.get("rebound_vol_ok"):
                evidence.append("反弹成交量配合合理")
            if m1_chk.get("m5_support") == "m5_repair_support":
                evidence.append("5分钟完成K线结构支持短线修复")
            if m1_chk.get("m15_support") == "m15_repair_support":
                evidence.append("15分钟完成K线结构支持短线修复")
        else:
            if not non_lower_lows:
                unmet.append("近3根连续完成分钟线仍有新低")
            if not vwap_ok:
                unmet.append("缺少真实累计成交额，短窗VWAP待核")
            elif not reclaimed_vwap:
                unmet.append(f"最新完成1m收盘 {closes3[-1]:.2f} 未收回VWAP {vwap:.2f}")
    else:
        unmet.append(m1_chk["reason"])

    # P0-03: Strict chronological breakout-retest check (NEVER promote on mere px >= res_lvl!)
    br_info = evaluate_breakout_retest_chronological(m1_chk.get("session_bars") or [], res_lvl)
    if br_info["status"] in ("first_breakout", "waiting_retest"):
        unmet.append(br_info["detail"])
    elif br_info["status"] in ("retest_failed", "false_breakout"):
        unmet.append(br_info["detail"])

    slopes = features.get("ma_slope_3d_pct") or {}
    ma_up = any((slopes.get(k) or -1) > 0 for k in ("5", "10", "20"))
    if ma_up:
        evidence.append("至少一条日线均线(MA5/10/20)3日斜率向上")
    else:
        unmet.append("MA5/10/20 三日斜率均未向上")

    if br_info["status"] == "retest_confirmed" and stabilized_3bar:
        evidence.append(br_info["detail"])
        return _stage_res("breakout_retest", ts, px, market_level, prior_stage, evidence, unmet, final_audit, ab_cls=ab_cls, breakout_info=br_info, stab_evidence=stab_evidence)

    if d5 <= 3.5:
        evidence.append(f"距前5日低点 {l5:.2f} 仅 +{d5:.2f}%")
        if stabilized_3bar and ma_up:
            return _stage_res("condition_met_obs", ts, px, market_level, prior_stage, evidence, unmet, final_audit, ab_cls=ab_cls, breakout_info=br_info, stab_evidence=stab_evidence)
        if stabilized_3bar:
            return _stage_res("stabilizing", ts, px, market_level, prior_stage, evidence, unmet, final_audit, ab_cls=ab_cls, breakout_info=br_info, stab_evidence=stab_evidence)
        return _stage_res("pullback", ts, px, market_level, prior_stage, evidence, unmet, final_audit, ab_cls=ab_cls, breakout_info=br_info, stab_evidence=stab_evidence)

    if d5 <= 6.0:
        evidence.append(f"接近前5日低点支撑区（距L5 +{d5:.2f}%）")
        return _stage_res("approaching", ts, px, market_level, prior_stage, evidence, unmet, final_audit, ab_cls=ab_cls, breakout_info=br_info, stab_evidence=stab_evidence)

    unmet.append(f"距前5日低点 +{d5:.2f}%，尚未进入观察区")
    return _stage_res("approaching", ts, px, market_level, prior_stage, evidence, unmet, final_audit, ab_cls=ab_cls, breakout_info=br_info, stab_evidence=stab_evidence)


def _stage_res(
    stage: str,
    ts: str,
    px: float | None,
    market_level: str,
    prior_stage: str | None,
    evidence: list[str],
    unmet: list[str],
    final_audit: dict[str, Any] | None,
    *,
    ab_cls: dict[str, Any] | None = None,
    breakout_info: dict[str, Any] | None = None,
    stab_evidence: dict[str, Any] | None = None,
    rearm_cond: str = "",
) -> dict[str, Any]:
    info = STAGE_MAP[stage]
    prior_rank = STAGE_MAP.get(str(prior_stage or ""), {}).get("rank", 0)
    can_escalate = (prior_stage == "voided" and stage != "voided") or (info["rank"] > prior_rank)
    red_ct = market_level == "red"
    tech_met = stage in ("condition_met_obs", "breakout_retest")
    unmet_list = list(unmet)

    audit_layers = (final_audit or {}).get("layers") if isinstance(final_audit, dict) else None
    if not final_audit:
        formal_allowed = False
        if tech_met:
            unmet_list.append("尚未完成独立公告/基本面/资金风控终审（状态机不单独放行正式入场）")
    else:
        formal_allowed = bool(
            tech_met
            and market_level in ("green", "yellow")
            and final_audit.get("formal_allowed") is True
            and final_audit.get("formal_executable") is True
        )
        for r in final_audit.get("reasons") or []:
            if r not in unmet_list:
                unmet_list.append(r)

    if red_ct and tech_met and not any("红灯" in u for u in unmet_list):
        unmet_list.append("大盘红灯：仅作逆势观察提醒，正式入场受限且不占资金与额度")
    elif market_level not in ("green", "yellow", "red") and not any("未确认" in u for u in unmet_list):
        unmet_list.append("大盘状态未确认，不得冒充正式有效入场")

    ab_obj = ab_cls or AB_TYPE_META["insufficient_evidence"]
    br_obj = breakout_info or {"status": "insufficient_evidence", "label": BREAKOUT_RETEST_META["insufficient_evidence"], "path": [], "detail": ""}
    return {
        "stage": stage,
        "stage_label": info["label"],
        "rank": info["rank"],
        "timestamp": ts,
        "price": round(px, 2) if px is not None else None,
        "technical_setup_met": tech_met,
        "formal_allowed": formal_allowed,
        "red_countertrend": red_ct,
        "observation_active": stage != "voided",
        "ab_classification": ab_obj,
        "ab_type": ab_obj.get("ab_type") or ab_obj.get("code") or "insufficient_evidence",
        "ab_label": ab_obj.get("ab_label") or ab_obj.get("label") or "",
        "breakout_retest_status": br_obj.get("status", "insufficient_evidence"),
        "breakout_retest_label": br_obj.get("label", BREAKOUT_RETEST_META["insufficient_evidence"]),
        "breakout_retest_detail": br_obj,
        "stabilization_evidence": stab_evidence or {},
        "rearm_condition": rearm_cond,
        "evidence": evidence,
        "unmet_conditions": unmet_list,
        "layered_audit": audit_layers or {},
        "can_escalate": can_escalate,
    }


def _research_cycle_cfg(override: dict[str, Any] | None = None) -> dict[str, Any]:
    """v1.10.5 §5.2: configurable, debounced independent re-pullback cycle boundaries (settings.discovery.research_cycle)."""
    base = {"enabled": True, "zone_max_pct": 3.5, "leave_margin_pct": 1.5, "min_gap_min": 10}
    try:
        saved = ((db.get_settings().get("discovery") or {}).get("research_cycle") or {})
    except Exception:
        saved = {}
    for src in (saved, override or {}):
        for k in base:
            if k in src and src[k] is not None:
                base[k] = type(base[k])(src[k]) if not isinstance(base[k], bool) else bool(src[k])
    base["zone_max_pct"] = max(0.5, min(10.0, float(base["zone_max_pct"])))
    base["leave_margin_pct"] = max(0.3, min(10.0, float(base["leave_margin_pct"])))
    base["min_gap_min"] = max(1, min(240, int(base["min_gap_min"])))
    return base


RESEARCH_STAGE_EVENT_KEY = {
    "approaching": "research_early",
    "pullback": "research_early",
    "stabilizing": "research_stabilized",
    "condition_met_obs": "research_stabilized",
    "breakout_retest": "research_breakout_retest",
    "voided": "research_revoked",
}


def _minutes_between(a: str, b: str) -> float | None:
    try:
        return (dt.datetime.fromisoformat(b) - dt.datetime.fromisoformat(a)).total_seconds() / 60.0
    except (TypeError, ValueError):
        return None


def process_and_dispatch_v1_research_signal(
    code: str,
    name: str,
    daily_bars: list[dict],
    m1_bars: list[dict] | None,
    quote: dict | None,
    *,
    source: str = "dynamic",
    market_level: str = "unknown",
    market_light: str = "",
    hard_stop: float | None = None,
    target_price: float | None = None,
    resistance: float | None = None,
    final_audit: dict[str, Any] | None = None,
    now_bj: dt.datetime | None = None,
    dispatch_fn=None,
    alert_gate_fn=None,
    round_started_mono: float | None = None,
    cycle_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """P0-01/P0-03: End-to-end stateful 6-stage signal evaluation -> decoupled state persistence
    (current_stage ALWAYS updates even on degradation or alert dedup!) -> cross-pool alert dedup
    -> observation reservation (zero formal cash/quota!) -> local alert -> optional external dispatch.

    v1.10.5:
    - ``alert_gate_fn(features) -> gate`` is evaluated BEFORE any alert/reservation is created (§3.1). A
      ``pattern_only`` gate never produces a user-facing alert unless the user chose full-research mode, and
      never an external push unless the per-event policy explicitly allows it.
    - Every user-facing event goes through ``alert_policy.decide_and_log`` (deterministic event_uid => retries,
      restarts and polling can never re-send the same event; research limits never touch formal quotas).
    - Debounced independent cycles (§5.2): leave the watch zone by a margin, come back after ``min_gap_min``.
    - §8.4: persisted_at = effective write clock (ref_now + elapsed monotonic), not the round start.
    """
    ref_now = now_bj or dt.datetime.now(BJ_TZ)
    trade_date = ref_now.date().isoformat()
    now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")

    def _eff_now() -> dt.datetime:
        if round_started_mono is not None:
            return ref_now + dt.timedelta(seconds=max(0.0, time.monotonic() - float(round_started_mono)))
        return ref_now if now_bj is not None else dt.datetime.now(BJ_TZ)

    def _eff_str() -> str:
        return _eff_now().strftime("%Y-%m-%d %H:%M:%S")

    mins = ref_now.hour * 60 + ref_now.minute
    if (11 * 60 + 30) < mins < (13 * 60):
        return {"ok": False, "dispatched": False, "reason": "lunch_break"}

    feat = compute_v1_5d_low_features(
        daily_bars, today_quote=quote, m1_bars=m1_bars,
        now_bj=ref_now, require_fresh_quote=True,
    )
    if not feat.get("ok"):
        return {"ok": False, "dispatched": False, "reason": feat.get("reason", "data_invalid"), "features": feat}
    data_cutoff = str(feat.get("data_as_of") or "")

    prev = get_persisted_state(trade_date, code, source)
    prior_cur_stage = (prev.get("current_stage") or prev.get("last_stage")) if prev else None
    prior_hi_stage = (prev.get("highest_stage") or prev.get("last_stage")) if prev else ""
    prior_hi_rank = int(prev.get("highest_rank") or prev.get("last_rank") or 0) if prev else 0
    prior_not_stage = (prev.get("notified_stage") or "") if prev else ""
    prior_not_rank = int(prev.get("notified_rank") or 0) if prev else 0
    prior_event_id = str(prev.get("event_id") or "") if prev else ""
    prior_changed_at = str(prev.get("state_changed_at") or prev.get("updated_at") or "") if prev else ""
    cycle_id = int(prev["cycle_id"]) if prev else 1
    prior_zone = str(prev.get("zone_state") or "") if prev else ""
    prior_left_at = str(prev.get("left_zone_at") or "") if prev else ""

    # ---- §5.2 debounced independent cycle boundary (computed BEFORE the state machine consumes prior_stage) ----
    ccfg = _research_cycle_cfg(cycle_cfg)
    _d5_raw = feat.get("d5_pct")
    d5_val = float(_d5_raw) if _d5_raw is not None else None
    zone_state = prior_zone or ("in" if prev else "")
    left_at = prior_left_at
    cycle_boundary = False
    eff_str_now = _eff_str()
    if ccfg["enabled"] and prev and d5_val is not None and prior_cur_stage != "voided":
        if d5_val >= ccfg["zone_max_pct"] + ccfg["leave_margin_pct"]:
            if prior_zone != "left":
                zone_state, left_at = "left", eff_str_now
        elif prior_zone == "left" and 0.0 <= d5_val <= ccfg["zone_max_pct"]:
            gap = _minutes_between(prior_left_at, eff_str_now)
            if gap is not None and gap >= ccfg["min_gap_min"]:
                cycle_boundary = True
            zone_state, left_at = "in", ""  # too-fast bounce = noise within the same cycle
    elif prev is None and d5_val is not None:
        zone_state = "in" if 0.0 <= d5_val <= ccfg["zone_max_pct"] else "left"
        left_at = eff_str_now if zone_state == "left" else ""
    if cycle_boundary:
        # A fresh cycle: the prior cycle's stage no longer conditions the state machine or notification dedup.
        prior_cur_stage = None
        prior_hi_stage, prior_hi_rank = "", 0
        prior_not_stage, prior_not_rank = "", 0
        prior_event_id = ""

    sig = evaluate_signal_state_machine(
        feat, m1_bars,
        hard_stop=hard_stop,
        target_price=target_price,
        resistance=resistance,
        open_price=_finite_pos((quote or {}).get("open")),
        prev_close=_finite_pos((quote or {}).get("prev_close")),
        market_level=market_level,
        prior_stage=prior_cur_stage,
        now_bj=ref_now,
        final_audit=final_audit,
    )
    stage = sig["stage"]
    rank = sig["rank"]
    ab_type = sig["ab_type"]
    br_status = sig["breakout_retest_status"]

    _feat_d5 = feat.get("d5_pct")
    if stage == "approaching" and (float(_feat_d5) if _feat_d5 is not None else 99.0) > 6.0:
        # v1.10.5: still remember that price LEFT the watch zone (needed for the next independent cycle).
        if prev and (zone_state != prior_zone or left_at != prior_left_at):
            try:
                with db.get_conn() as c:
                    c.execute(
                        "UPDATE v1_research_signal_states SET zone_state=?, left_zone_at=? WHERE trade_date=? AND code=? AND source=?",
                        (zone_state, left_at, trade_date, code, source),
                    )
            except Exception:
                pass
        return {"ok": True, "dispatched": False, "reason": "outside_watch_zone", "signal_state": sig, "features": feat,
                "zone_state": zone_state}

    rearmed = (prior_cur_stage == "voided" and stage != "voided")
    new_cycle = cycle_id + 1 if (rearmed or cycle_boundary) else cycle_id
    fresh_cycle = rearmed or cycle_boundary
    state_changed = (prior_cur_stage != stage) or fresh_cycle
    changed_at = now_str if state_changed else (prior_changed_at or now_str)

    # Track historical peak within the active cycle separately from current live stage!
    if fresh_cycle or not prior_hi_stage:
        new_hi_stage, new_hi_rank = stage, rank
    elif stage == "voided":
        new_hi_stage, new_hi_rank = prior_hi_stage, prior_hi_rank
    elif rank > prior_hi_rank:
        new_hi_stage, new_hi_rank = stage, rank
    else:
        new_hi_stage, new_hi_rank = prior_hi_stage, prior_hi_rank

    event_id = prior_event_id if (prior_event_id and not fresh_cycle) else f"{trade_date}:{code}:c{new_cycle}:{uuid.uuid4().hex[:8]}"

    def _persist(notified_stage: str, notified_rank: int) -> None:
        save_persisted_state(
            trade_date, code, source,
            stage=stage, rank=rank, cycle_id=new_cycle,
            price=sig["price"], formal_allowed=sig["formal_allowed"],
            evidence=sig["evidence"], updated_at=now_str,
            current_stage=stage, current_rank=rank,
            highest_stage=new_hi_stage, highest_rank=new_hi_rank,
            notified_stage=notified_stage, notified_rank=notified_rank,
            event_id=event_id, ab_type=ab_type, breakout_status=br_status,
            state_changed_at=changed_at, rearm_condition=sig.get("rearm_condition", ""),
            unmet=sig.get("unmet_conditions") or [],
            zone_state=zone_state, left_zone_at=left_at,
            persisted_at=_eff_str(), data_cutoff_at=data_cutoff,
        )

    # Determine whether an outbound notification is allowed (dedup NEVER blocks persisting current_stage!)
    should_notify = False
    skip_reason = ""
    if stage == "voided":
        if prior_not_stage == "voided" and not rearmed:
            skip_reason = "same_stage_dedup"
        elif has_cross_pool_notified(trade_date, code, new_cycle, stage, rank):
            skip_reason = "cross_pool_dedup"
        elif alert_gate_fn is not None and not prior_not_stage:
            # v1.10.5: a revoke/risk-review alert only makes sense when something was announced in this cycle.
            skip_reason = "void_without_prior_alert"
        else:
            should_notify = True
    else:
        if fresh_cycle or not prior_not_stage:
            if has_cross_pool_notified(trade_date, code, new_cycle, stage, rank):
                skip_reason = "cross_pool_dedup"
            else:
                should_notify = True
        elif prior_not_stage == stage:
            skip_reason = "same_stage_dedup"
        elif rank <= prior_not_rank and prior_not_stage != "voided":
            skip_reason = "lower_or_equal_stage_dedup"
        elif has_cross_pool_notified(trade_date, code, new_cycle, stage, rank):
            skip_reason = "cross_pool_dedup"
        else:
            should_notify = True

    # ---- v1.10.5 §3.1: eligibility gate BEFORE any reservation / alert / push ----
    gate: dict[str, Any] | None = None
    if should_notify and alert_gate_fn is not None:
        try:
            gate = alert_gate_fn(feat)
        except Exception as exc:  # a broken gate must fail CLOSED (no opportunity alert), never open
            gate = {"event_class": "pattern_only", "alert_mode": "strict", "failed": [f"门控异常:{str(exc)[:80]}"],
                    "pending": [], "basic_pass": False}
        ev_cls = str((gate or {}).get("event_class") or "pattern_only")
        mode = str((gate or {}).get("alert_mode") or "strict")
        if ev_cls == "pattern_only" and mode != "full_research" and stage != "voided":
            should_notify = False
            skip_reason = "gate_not_qualified"
    if should_notify and stage != "voided":
        try:
            from . import alert_policy as _ap
            if code in _ap.ignored_codes_today(trade_date):
                should_notify = False
                skip_reason = "user_marked_ignore"
        except Exception:
            pass

    base_ret = {"signal_state": sig, "features": feat, "cycle_id": new_cycle, "event_id": event_id,
                "zone_state": zone_state, "cycle_boundary": cycle_boundary, "gate": gate}

    if not should_notify:
        # P0-03 INVARIANT: Always update current_stage / highest_stage / evidence in SQLite even when alert is deduplicated!
        _persist(prior_not_stage, prior_not_rank)
        return {**base_ret, "ok": True, "dispatched": False, "state_updated": state_changed,
                "reason": skip_reason or "same_stage_dedup"}

    # ---- v1.10.5 §4: per-event policy decision (idempotent event_uid) ----
    if gate is not None:
        ev_cls = str(gate.get("event_class") or "pattern_only")
        if stage == "voided":
            event_key = "research_revoked"
        elif ev_cls == "pattern_only":
            event_key = "research_pattern_only"
        else:
            event_key = RESEARCH_STAGE_EVENT_KEY.get(stage, "research_early")
    else:
        ev_cls = "legacy_ungated"
        event_key = "research_revoked" if stage == "voided" else "research_approaching" if stage in ("approaching", "pullback") else RESEARCH_STAGE_EVENT_KEY.get(stage, "research_early")
    event_uid = f"v1r:{source}:{trade_date}:{code}:c{new_cycle}:{stage}"
    policy: dict[str, Any] = {"decision": "deliver", "external_channels": None, "in_app": True}
    try:
        from . import alert_policy as _ap
        # Rule-level channel allowance only; enqueue_external_alert() further intersects with the globally
        # enabled/configured channels, so a policy can never widen delivery.
        policy = _ap.decide_and_log(
            event_key, code=code, event_uid=event_uid, now=_eff_now(), event_key=event_key,
            enabled_external=list(_ap.EXTERNAL), cycle_id=new_cycle, gate=gate,
        )
    except Exception as exc:
        from .operations import event as _op_event
        _op_event("notification", "POLICY_ERROR", code, correlation=str(exc)[:120])
    decision = str(policy.get("decision") or "deliver")
    if decision in ("duplicate", "suppressed"):
        _persist(stage, rank)
        return {**base_ret, "ok": True, "dispatched": False, "state_updated": state_changed,
                "reason": f"policy_{decision}", "policy": policy}

    # Map to observation reservation stage (strictly non-formal: zero formal cash, zero formal quota!)
    stage_map_ev = {
        "approaching": "approaching",
        "pullback": "pullback_shrink",
        "stabilizing": "stabilized",
        "condition_met_obs": "red_countertrend" if sig["red_countertrend"] else "entry_ready",
        "breakout_retest": "breakout_retest",
        "voided": "voided",
    }
    ev_stage = stage_map_ev.get(stage, "approaching")
    sig_id = f"{trade_date}:{code}:v1_5d:{source}:c{new_cycle}:{ev_stage}:{uuid.uuid4().hex[:6]}"
    is_red = sig["red_countertrend"]
    gate_summary = {k: (gate or {}).get(k) for k in ("event_class", "alert_mode", "match", "templates", "config_fingerprint",
                                                     "config_version", "basic_pass", "template_pass")} if gate else {"event_class": ev_cls}

    resv = db.reserve_opportunity_event(
        {
            "signal_id": sig_id,
            "trade_date": trade_date,
            "code": code,
            "name": name,
            "strategy_id": V1_5D_RESEARCH_ID,
            "source": source,
            "session_bucket": "afternoon" if mins >= 13 * 60 else "morning",
            "status": "countertrend_local" if is_red else "pattern_obs_local",
            "delivery_status": "local_only",
            "buy_price": float(sig["price"] or 0.0),
            "hard_stop": float(hard_stop or 0.0),
            "target_price": float(target_price or 0.0),
            "reserved_cash": 0.0,
            "cash_released": 1,
            "market_today_light": market_light or market_level,
            "stk_quote_time": str(feat.get("data_as_of") or ""),
            "reason_text": f"V1五日低点研究·{sig['ab_label']}·{sig['stage_label']}（不替代官方V1，正式放行={'是' if sig['formal_allowed'] else '否'}）",
            "event_stage": ev_stage,
            "payload": {
                "event_stage": ev_stage,
                "event_id": event_id,
                "ab_type": ab_type,
                "ab_label": sig["ab_label"],
                "breakout_retest_status": br_status,
                "v1_research_stage": stage,
                "cycle_id": new_cycle,
                "research_cycle": new_cycle,
                "formal_allowed": sig["formal_allowed"],
                "red_countertrend": is_red,
                "observation_only": True,
                "evidence": sig["evidence"],
                "unmet_conditions": sig["unmet_conditions"],
                "gate": gate_summary,
                "config_fingerprint": (gate or {}).get("config_fingerprint", ""),
                "policy_event_key": event_key,
                "policy_decision": decision,
            },
            "created_at": now_str,
        },
        consume_quota=False,
        check_cash_mutex=False,
        observation_mode=True,
    )
    if not resv.get("ok"):
        # Still persist latest live state even when reservation dedup blocked dispatch!
        _persist(prior_not_stage, prior_not_rank)
        return {**base_ret, "ok": True, "dispatched": False, "state_updated": state_changed,
                "reason": resv.get("reason", "obs_dedup"), "reservation": resv, "policy": policy}

    # Persist state transition + notified_stage in SQLite
    _persist(stage, rank)

    # Local alert (drives desktop popup & TTS voice in browser!)
    if gate is not None and ev_cls == "qualified":
        head = "【合格候选·提前观察】" if stage in ("approaching", "pullback") else "【合格候选·研究确认】"
    elif gate is not None and ev_cls == "basic_only":
        head = "【基础筛选通过·形态观察】"
    elif gate is not None and ev_cls == "pattern_only":
        head = "【纯形态研究·未通过筛选】"
    else:
        head = "【V1五日低点研究·观察】"
    if stage == "voided":
        head = "【机会撤销/风险复核】"
    red_tag = "【红灯逆势·V1五日低点研究】" if is_red else head
    title = f"{red_tag}{sig['stage_label']} · {name}({code})"
    ev_txt = "；".join(sig["evidence"]) if sig["evidence"] else "状态变更"
    unmet_txt = "；".join(sig["unmet_conditions"][:2]) if sig["unmet_conditions"] else "无"
    sup = _finite_pos(feat.get("effective_support")) or _finite_pos(feat.get("prior_l5"))
    px = float(sig["price"] or 0.0)
    sup_txt = f"；距结构支撑 {((px / sup - 1.0) * 100.0):+.2f}%（{sup:.2f}）" if sup and px > 0 else ""
    gate_txt = ""
    if gate is not None:
        passed_items = [k for k, v in (gate.get("template_verdicts") or {}).items() if v.get("status") == "passed"]
        pend = [str(x) for x in (gate.get("pending") or [])][:3]
        gate_txt = (
            f"筛选模式：{gate.get('alert_mode')}；已通过：{('、'.join(passed_items) or ('基础资格' if gate.get('basic_pass') else '无'))}；"
            f"待确认：{('；'.join(pend) or '无')}。"
        )
    msg = (
        f"{name}({code}) 现价 {px:.2f} 元（前5日低 {feat['prior_l5']:.2f}，距L5 +{feat['d5_pct']:.2f}%{sup_txt}）。"
        f"标签：{sig['ab_label']}。阶段：{sig['stage_label']}（周期#{new_cycle}）。依据：{ev_txt}。{gate_txt}"
        f"正式复核：{'允许' if sig['formal_allowed'] else '不允许'}；待核/限制：{unmet_txt}。"
        "仅供观察，尚非买入信号；不占正式额度与资金，不替代官方V1。"
    )
    alert_type = "obs_void" if stage == "voided" else ("obs_red" if is_red else "obs_research")
    alert_row = db.add_alert(code, name, alert_type, title, msg, float(sig["price"] or 0.0))
    alert_id = int(alert_row["id"]) if isinstance(alert_row, dict) and alert_row.get("id") else None
    try:
        from . import alert_policy as _ap
        _ap.attach_alert(event_uid, alert_id)
    except Exception:
        pass

    # §6.1-§6.2: Respect independent V1-research external push switch AND global dynamic `push_live_enabled` switch!
    # Never push externally when dynamic mobile push is turned OFF!
    ext_res: dict[str, Any] = {"ok": False, "outcome": "local_only", "skipped": True, "reason": ""}
    pol_ch = policy.get("external_channels")
    try:
        if dispatch_fn is None:
            settings_now = db.get_settings()
            disc_cfg = settings_now.get("discovery") or {}
            v1r_ext_on = bool(disc_cfg.get("v1_research_external_push", False))
            dyn_live_on = bool(disc_cfg.get("push_live_enabled", False))
            if source == "dynamic" and not dyn_live_on:
                ext_res = {
                    "ok": False,
                    "outcome": "local_only",
                    "skipped": True,
                    "reason": "动态手机推送总开关(push_live_enabled)已关闭，新研究链路严禁越权外发",
                }
            elif not v1r_ext_on:
                ext_res = {
                    "ok": False,
                    "outcome": "local_only",
                    "skipped": True,
                    "reason": "五日低点研究独立外部推送开关(v1_research_external_push)未开启，仅本地提醒",
                }
            elif decision != "deliver" or (pol_ch is not None and not pol_ch):
                ext_res = {
                    "ok": False,
                    "outcome": "local_only",
                    "skipped": True,
                    "reason": "提醒管理表未对该事件开启外部渠道（或受冷却/次数限制）",
                }
            else:
                from . import monitor as _mon
                enq = _mon.enqueue_external_alert(
                    alert_id, title, msg, sig_id=sig_id, is_red=is_red, priority="research",
                    channels=list(pol_ch) if pol_ch is not None else None,
                )
                ext_res = {k: v for k, v in enq.items() if k != "futures"}
        else:
            raw_res = dispatch_fn(title, msg, return_detail=True)
            if isinstance(raw_res, dict):
                has_unk = bool(raw_res.get("has_unknown"))
                chs = list(raw_res.get("channels") or [])
                ok_push = bool(raw_res.get("ok") or chs)
                if has_unk:
                    outcome = "unknown"
                elif ok_push:
                    outcome = "platform_accepted"
                elif raw_res.get("details"):
                    outcome = "failed"
                else:
                    outcome = "local_only"
                ext_res = {"ok": ok_push, "outcome": outcome, "channels": chs, "raw": raw_res}
            elif isinstance(raw_res, list):
                outcome = "platform_accepted" if raw_res else "local_only"
                ext_res = {"ok": bool(raw_res), "outcome": outcome, "channels": raw_res}
            else:
                ext_res = {"ok": False, "outcome": "local_only"}
            if ext_res["outcome"] == "platform_accepted":
                db.update_opportunity_delivery(
                    sig_id,
                    status="countertrend_sent" if is_red else "pattern_obs_sent",
                    delivery_status="platform_accepted",
                )
            elif ext_res["outcome"] == "unknown":
                db.update_opportunity_delivery(
                    sig_id,
                    status="countertrend_unknown" if is_red else "unknown",
                    delivery_status="unknown",
                    reject_reason="外部通知超时或结果未知（保留防重占位，不视为手机已送达）",
                )
            elif ext_res["outcome"] == "failed":
                db.update_opportunity_delivery(
                    sig_id,
                    status="failed",
                    delivery_status="failed",
                    reject_reason="外部通知发送失败",
                )
    except Exception as exc:
        from .operations import event as _op_event
        _op_event("notification", "DELIVERY_FAILED", code, correlation=str(exc)[:120])
        ext_res = {"ok": False, "outcome": "failed", "error": str(exc)}

    return {
        **base_ret,
        "ok": True,
        "dispatched": True,
        "signal_id": sig_id,
        "alert_id": alert_id,
        "title": title,
        "message": msg,
        "external_dispatch": ext_res,
        "policy": policy,
        "event_uid": event_uid,
    }
