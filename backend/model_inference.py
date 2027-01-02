"""v1.10.4.2 Verified Daily Model Inference, Strict Forward Time-Admissibility,
Real Breadth Scope, Online Causal Rolling Conformal, and Paired Feature-Isolated Leaderboard.

Addresses GPT v1.10.4.2 audit items P0-1, P0-6, P1-7, P1-8, P1-9, P1-10:
- Strict Beijing-time + CN trading-calendar admissibility gate at GENERATION, VERIFICATION, and LEADERBOARD:
  - Pre-declared official daily-close freeze window: [signal_date 15:05:00, next_trading_day(signal_date) 09:25:00).
  - Expired targets (generated_at >= target_date target_time): REJECTED at generation, never written as forward.
  - Missed freeze window (09:25 <= generated_at < target_dt): tagged `late_forecast` (`forward_eligible=0`),
    never admitted into the official forward leaderboard.
  - Historical backfill: tagged `research_backfill` (`forward_eligible=0`), never admitted into forward scoring.
  - Suspicious/late pre-existing rows are NEVER deleted or overwritten; they are audited into `daily_forecast_audit`
    and excluded from formal scoring.
- Transparent market breadth: tracks exact scope, valid/total stock counts, coverage %, and NEVER caches missing/insufficient results.
- Dynamic exchange-aware price limits (10% mainboard / 20% ChiNext & STAR / 30% BSE / 5% ST).
- Online causal rolling conformal calibration: uses ONLY strictly matured (`target_date < signal_date`) official verified
  residuals when >= 40 distinct matured trading days exist; otherwise uses fixed `vol_normalized_conformal` baseline,
  recording exact calibration method, cutoff, sample count, day count, and version on every frozen row.
- Feature-mode-isolated (`full_18f` vs `degraded_17f_nobreadth`) paired leaderboard with 20-day preliminary watch &
  30-day candidate evaluation gate, full 2027 forward protocol metrics (1c/3c/5c/10c, 0.25%/0.5%/1%/2% rel hits,
  MAE/RMSE/P90/P95/Dir/Cov80/Width80/IS80/Skill+95%CI/prediction coverage), and 100% JSON-serializable status.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import pickle
import platform
import random
import uuid
from typing import Any

from . import db, ledger

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_DIR_V11041 = BASE_DIR / "docs" / "reports" / "v11041" / "models"
DEFAULT_MODEL_DIR_V1104 = BASE_DIR / "docs" / "reports" / "v1104" / "models"
DEFAULT_MODEL_DIR = DEFAULT_MODEL_DIR_V11041

FORWARD_PROTOCOL_VERSION = "2027-forward-protocol-v1"
ROLLING_CONFORMAL_MIN_DAYS = 40
ROLLING_CONFORMAL_WINDOW_DAYS = 40
BJ_TZ = dt.timezone(dt.timedelta(hours=8))

_BUNDLE_CACHE: dict[str, dict[str, Any]] = {}
_BREADTH_CACHE: dict[str, dict[str, Any]] = {}


def _default_model_dir() -> Path:
    if (DEFAULT_MODEL_DIR_V11041 / "manifest.json").is_file():
        return DEFAULT_MODEL_DIR_V11041
    return DEFAULT_MODEL_DIR_V1104


def _bj_now(now_bj: dt.datetime | None = None) -> dt.datetime:
    if now_bj is None:
        return dt.datetime.now(BJ_TZ)
    return now_bj if now_bj.tzinfo is not None else now_bj.replace(tzinfo=BJ_TZ)


def _parse_bj_ts(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    s = str(raw).strip().replace("T", " ")[:19]
    if len(s) == 16:
        s += ":00"
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
    except ValueError:
        return None


def _log_forecast_error(code: str, msg: str, now_bj: dt.datetime | None = None) -> None:
    try:
        from .operations import event as op_event
        op_event("forecast", "FAILED", code or "", at=now_bj, correlation=str(msg)[:160])
    except Exception:
        pass


def _price_limit_pct(code: str, name: str = "") -> float:
    """Exchange-aware A-share daily price limit (not blindly hardcoded to 10% for all stocks)."""
    c6 = "".join(ch for ch in str(code or "") if ch.isdigit())[-6:]
    nm = str(name or "").upper()
    if "ST" in nm or "*ST" in nm:
        return 0.05
    if c6.startswith(("300", "301", "688", "689")):
        return 0.20
    if c6.startswith(("8", "43", "92")):
        return 0.30
    return 0.10


def _expected_horizon_target(signal_date: str, horizon: str | None) -> tuple[str | None, str | None]:
    """Return expected (target_date, target_time) for a daily horizon using the real CN trading calendar."""
    spec = {
        "T+1_open": (1, "09:30"),
        "T+1_close": (1, "15:00"),
        "T+2_close": (2, "15:00"),
        "T+3_close": (3, "15:00"),
    }.get(str(horizon or ""))
    if spec is None or not signal_date or not ledger.trading(signal_date):
        return None, None
    steps, exp_time = spec
    cur = signal_date
    for _ in range(steps):
        cur = ledger.next_day(cur)
        if not cur:
            return None, None
    return cur, exp_time


def classify_forecast_timeliness(
    signal_date: str,
    generated_at: str | dt.datetime,
    target_date: str,
    target_time: str,
    *,
    run_mode: str = "live",
    horizon: str | None = None,
    info_cutoff: str | None = None,
    model_available_at: str | dt.datetime | None = None,
    enforce_model_available: bool = False,
) -> tuple[str, bool, str]:
    """Authoritative v1.10.4.3 Item 1 time-admissibility gate shared by generation, verification, and leaderboard.

    Pre-declared official daily-close freeze window for `signal_date`:
      [signal_date 15:05:00, next_trading_day(signal_date) 09:25:00) Beijing time.

    Returns: `(record_class, forward_eligible, audit_reason)`.
    `record_class` is one of:
      - `official_forward`: generated & frozen inside [15:05:00, next_day 09:25:00), valid horizon/cutoff/model_available_at.
      - `pre_freeze_unconfirmed`: generated during [15:00:00, 15:05:00) before confirmed close freeze window opens.
      - `late_forecast`: missed 09:25 pre-open freeze window, still strictly before target -> observation ONLY, excluded from leaderboard.
      - `expired_target`: generated/frozen at or after target_date target_time -> REJECTED at generation, excluded from scoring.
      - `pre_model_available`: generated before model bundle actual availability time -> excluded from 2027 forward protocol.
      - `research_backfill`: explicit historical backfill -> excluded from formal forward leaderboard.
      - `invalid_clock`: missing/malformed timestamps, non-trading signal/target date, horizon/cutoff mismatch, or < 15:00 close.
    """
    if run_mode == "research_backfill":
        return ("research_backfill", False, "历史研究回填(research_backfill)，不得计入正式前向排行榜")

    gen_dt = _bj_now(generated_at) if isinstance(generated_at, dt.datetime) else _parse_bj_ts(generated_at)
    if gen_dt is None:
        return ("invalid_clock", False, "生成时间戳格式无效")
    if not signal_date or not target_date or not ledger.trading(signal_date) or not ledger.trading(target_date):
        return ("invalid_clock", False, f"信号日({signal_date})或目标日({target_date})非有效A股交易日")
    if target_date <= signal_date:
        return ("invalid_clock", False, f"目标交易日({target_date})必须严格晚于信号日({signal_date})")

    if info_cutoff:
        cutoff_dt = _parse_bj_ts(info_cutoff)
        if cutoff_dt is None or cutoff_dt.date().isoformat() != signal_date:
            return ("invalid_clock", False, f"信息截止时间({info_cutoff})与信号日({signal_date})不一致")
        if gen_dt < cutoff_dt:
            return ("invalid_clock", False, f"生成时间({gen_dt.strftime('%Y-%m-%d %H:%M:%S')})早于信息截止({info_cutoff})")

    if horizon:
        exp_td, exp_tt = _expected_horizon_target(signal_date, horizon)
        if exp_td is None:
            return ("invalid_clock", False, f"未知预测周期({horizon})或交易日历无法推算目标日")
        if target_date != exp_td:
            return ("invalid_clock", False, f"周期({horizon})对应目标交易日应为 {exp_td}，实际为 {target_date}")
        tt_norm = str(target_time or "").strip()[:5]
        if tt_norm and exp_tt and tt_norm != exp_tt:
            return ("invalid_clock", False, f"周期({horizon})对应目标时刻应为 {exp_tt}，实际为 {tt_norm}")

    t_hhmm = str(target_time or "15:00").strip()
    if len(t_hhmm) == 5:
        t_hhmm += ":00"
    target_dt = _parse_bj_ts(f"{target_date} {t_hhmm}")
    close_dt = _parse_bj_ts(f"{signal_date} 15:00:00")
    freeze_start_dt = _parse_bj_ts(f"{signal_date} 15:05:00")
    if target_dt is None or close_dt is None or freeze_start_dt is None:
        return ("invalid_clock", False, "目标时刻或收盘截止时刻无效")

    if gen_dt < close_dt:
        return ("invalid_clock", False, f"生成时间({gen_dt.strftime('%Y-%m-%d %H:%M:%S')})早于信号日收盘({signal_date} 15:00:00)")
    if gen_dt < freeze_start_dt:
        return (
            "pre_freeze_unconfirmed",
            False,
            f"生成时间({gen_dt.strftime('%Y-%m-%d %H:%M:%S')})早于收盘确认冻结起点({signal_date} 15:05:00)，日线未确认，禁止计入正式前向",
        )
    if gen_dt >= target_dt:
        return ("expired_target", False, f"目标时刻({target_date} {t_hhmm})已过，禁止事后补造前向预测")

    if model_available_at and (enforce_model_available or signal_date >= "2027-01-01"):
        avail_dt = _bj_now(model_available_at) if isinstance(model_available_at, dt.datetime) else _parse_bj_ts(str(model_available_at))
        if avail_dt is not None and gen_dt < avail_dt:
            return (
                "pre_model_available",
                False,
                f"生成时间({gen_dt.strftime('%Y-%m-%d %H:%M:%S')})早于模型实际可用时间({avail_dt.strftime('%Y-%m-%d %H:%M:%S')})，排除前向评分",
            )

    nxt_td = ledger.next_day(signal_date)
    freeze_deadline = _parse_bj_ts(f"{nxt_td} 09:25:00") if nxt_td else target_dt
    if freeze_deadline is not None and gen_dt >= freeze_deadline:
        return (
            "late_forecast",
            False,
            f"错过预声明冻结窗口({signal_date} 15:05 ~ {nxt_td} 09:25前)，标注为迟到记录(late_forecast)且排除正式前向评分",
        )
    return ("official_forward", True, "")


def ensure_schema(conn=None) -> None:
    stmts = (
        """
        CREATE TABLE IF NOT EXISTS daily_model_predictions (
            code TEXT NOT NULL,
            signal_date TEXT NOT NULL,
            horizon TEXT NOT NULL,
            target_date TEXT NOT NULL,
            model_name TEXT NOT NULL,
            bundle_version TEXT NOT NULL,
            feature_version TEXT NOT NULL,
            data_sha256 TEXT NOT NULL DEFAULT '',
            ref_price REAL NOT NULL,
            pred_price REAL NOT NULL,
            pred_low80 REAL NOT NULL,
            pred_high80 REAL NOT NULL,
            pred_low90 REAL NOT NULL,
            pred_high90 REAL NOT NULL,
            model_status TEXT NOT NULL DEFAULT 'experimental',
            frozen_at TEXT NOT NULL,
            actual_price REAL,
            abs_error REAL,
            in_80 INTEGER,
            in_90 INTEGER,
            verified_at TEXT,
            PRIMARY KEY (code, signal_date, horizon, model_name, bundle_version)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS daily_model_forecasts (
            prediction_id TEXT PRIMARY KEY,
            code TEXT NOT NULL,
            generated_at TEXT NOT NULL,
            frozen_at TEXT NOT NULL DEFAULT '',
            info_cutoff TEXT NOT NULL,
            data_source_date TEXT NOT NULL,
            anchor_time TEXT NOT NULL,
            target_date TEXT NOT NULL,
            target_time TEXT NOT NULL,
            horizon TEXT NOT NULL,
            model_name TEXT NOT NULL,
            model_version TEXT NOT NULL,
            feature_version TEXT NOT NULL,
            feature_mode TEXT NOT NULL DEFAULT 'full_18f',
            protocol_version TEXT NOT NULL DEFAULT '2027-forward-protocol-v1',
            model_available_at TEXT NOT NULL DEFAULT '',
            price_basis TEXT NOT NULL DEFAULT 'unknown',
            price_basis_source TEXT NOT NULL DEFAULT '',
            price_basis_evidence TEXT NOT NULL DEFAULT '',
            verify_price_basis TEXT NOT NULL DEFAULT '',
            verify_price_basis_source TEXT NOT NULL DEFAULT '',
            corporate_action_flag INTEGER NOT NULL DEFAULT 0,
            input_fingerprint TEXT NOT NULL DEFAULT '',
            data_sha256 TEXT NOT NULL DEFAULT '',
            ref_price REAL NOT NULL,
            pred_price REAL NOT NULL,
            pred_low80 REAL NOT NULL,
            pred_high80 REAL NOT NULL,
            pred_low90 REAL NOT NULL,
            pred_high90 REAL NOT NULL,
            fixed_low80 REAL,
            fixed_high80 REAL,
            fixed_low90 REAL,
            fixed_high90 REAL,
            band_method TEXT NOT NULL DEFAULT 'vol_normalized_conformal',
            model_status TEXT NOT NULL DEFAULT 'experimental_research',
            price_tier TEXT NOT NULL DEFAULT '',
            vol_bucket TEXT NOT NULL DEFAULT '',
            market_regime TEXT NOT NULL DEFAULT '',
            sector TEXT NOT NULL DEFAULT '',
            verify_status TEXT NOT NULL DEFAULT 'pending',
            actual_price REAL,
            abs_error REAL,
            sq_error REAL,
            in_80 INTEGER,
            in_90 INTEGER,
            interval_score_80 REAL,
            fixed_in_80 INTEGER,
            fixed_in_90 INTEGER,
            fixed_interval_score_80 REAL,
            direction_hit INTEGER,
            verified_at TEXT,
            verify_note TEXT NOT NULL DEFAULT '',
            record_class TEXT NOT NULL DEFAULT 'official_forward',
            forward_eligible INTEGER NOT NULL DEFAULT 1,
            audit_status TEXT NOT NULL DEFAULT 'clean',
            audit_reason TEXT NOT NULL DEFAULT '',
            atr14_pct REAL,
            calibration_cutoff TEXT NOT NULL DEFAULT '',
            calibration_sample_n INTEGER NOT NULL DEFAULT 0,
            calibration_days INTEGER NOT NULL DEFAULT 0,
            calibration_version TEXT NOT NULL DEFAULT '',
            UNIQUE (code, info_cutoff, horizon, target_date, model_name, model_version)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS daily_forecast_audit (
            prediction_id TEXT PRIMARY KEY,
            audit_status TEXT NOT NULL,
            reason TEXT NOT NULL,
            audited_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS daily_forecast_events (
            event_id TEXT PRIMARY KEY,
            event_date TEXT NOT NULL,
            signal_date TEXT NOT NULL DEFAULT '',
            horizon TEXT NOT NULL DEFAULT '',
            target_date TEXT NOT NULL DEFAULT '',
            code TEXT NOT NULL,
            model_name TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL,
            first_outcome TEXT NOT NULL DEFAULT '',
            recovered_from_failure INTEGER NOT NULL DEFAULT 0,
            attempt_count INTEGER NOT NULL DEFAULT 1,
            reason_code TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            new_frozen_count INTEGER NOT NULL DEFAULT 0,
            reused_frozen_count INTEGER NOT NULL DEFAULT 0,
            expired_rejected_count INTEGER NOT NULL DEFAULT 0,
            late_forecast_count INTEGER NOT NULL DEFAULT 0,
            write_failed_count INTEGER NOT NULL DEFAULT 0,
            protocol_version TEXT NOT NULL DEFAULT '2027-forward-protocol-v1',
            first_recorded_at TEXT NOT NULL DEFAULT '',
            recorded_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS daily_forecast_scheduler_runs (
            run_id TEXT PRIMARY KEY,
            run_date TEXT NOT NULL,
            signal_date TEXT NOT NULL DEFAULT '',
            target_date TEXT NOT NULL DEFAULT '',
            protocol_version TEXT NOT NULL DEFAULT '2027-forward-protocol-v1',
            codes_attempted INTEGER NOT NULL DEFAULT 0,
            started_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_dmf_code_status ON daily_model_forecasts(code, verify_status)",
        "CREATE INDEX IF NOT EXISTS idx_dmf_target_status ON daily_model_forecasts(target_date, verify_status)",
        "CREATE INDEX IF NOT EXISTS idx_dmf_horizon_model ON daily_model_forecasts(horizon, model_name, verify_status)",
        "CREATE INDEX IF NOT EXISTS idx_dfe_date_code ON daily_forecast_events(event_date, code, outcome)",
        "CREATE INDEX IF NOT EXISTS idx_dfsr_date ON daily_forecast_scheduler_runs(run_date, target_date)",
    )
    extra_cols = (
        ("price_tier", "TEXT NOT NULL DEFAULT ''"),
        ("vol_bucket", "TEXT NOT NULL DEFAULT ''"),
        ("market_regime", "TEXT NOT NULL DEFAULT ''"),
        ("sector", "TEXT NOT NULL DEFAULT ''"),
        ("record_class", "TEXT NOT NULL DEFAULT 'official_forward'"),
        ("forward_eligible", "INTEGER NOT NULL DEFAULT 1"),
        ("audit_status", "TEXT NOT NULL DEFAULT 'clean'"),
        ("audit_reason", "TEXT NOT NULL DEFAULT ''"),
        ("atr14_pct", "REAL"),
        ("calibration_cutoff", "TEXT NOT NULL DEFAULT ''"),
        ("calibration_sample_n", "INTEGER NOT NULL DEFAULT 0"),
        ("calibration_days", "INTEGER NOT NULL DEFAULT 0"),
        ("calibration_version", "TEXT NOT NULL DEFAULT ''"),
        ("frozen_at", "TEXT NOT NULL DEFAULT ''"),
        ("protocol_version", "TEXT NOT NULL DEFAULT '2027-forward-protocol-v1'"),
        ("model_available_at", "TEXT NOT NULL DEFAULT ''"),
        # v1.10.4.4/v1.10.4.5 Item 1: Pre-existing legacy tables upgraded via ALTER TABLE MUST mark old rows 'unknown', NEVER 'raw_unadjusted'!
        # Additive provenance columns default to '' so v1.10.4.3 rows previously defaulted to 'raw_unadjusted' are audited without mutation!
        ("price_basis", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("price_basis_source", "TEXT NOT NULL DEFAULT ''"),
        ("price_basis_evidence", "TEXT NOT NULL DEFAULT ''"),
        ("verify_price_basis", "TEXT NOT NULL DEFAULT ''"),
        ("verify_price_basis_source", "TEXT NOT NULL DEFAULT ''"),
        ("corporate_action_flag", "INTEGER NOT NULL DEFAULT 0"),
        ("fixed_low80", "REAL"),
        ("fixed_high80", "REAL"),
        ("fixed_low90", "REAL"),
        ("fixed_high90", "REAL"),
        ("fixed_in_80", "INTEGER"),
        ("fixed_in_90", "INTEGER"),
        ("fixed_interval_score_80", "REAL"),
    )
    event_extra_cols = (
        ("horizon", "TEXT NOT NULL DEFAULT ''"),
        ("model_name", "TEXT NOT NULL DEFAULT ''"),
        ("first_outcome", "TEXT NOT NULL DEFAULT ''"),
        ("recovered_from_failure", "INTEGER NOT NULL DEFAULT 0"),
        ("attempt_count", "INTEGER NOT NULL DEFAULT 1"),
        ("first_recorded_at", "TEXT NOT NULL DEFAULT ''"),
    )

    def _apply(c):
        for s in stmts:
            c.execute(s)
        existing_cols = {r[1] for r in c.execute("PRAGMA table_info(daily_model_forecasts)")}
        for col_name, col_def in extra_cols:
            if col_name not in existing_cols:
                c.execute(f"ALTER TABLE daily_model_forecasts ADD COLUMN {col_name} {col_def}")
        ev_cols = {r[1] for r in c.execute("PRAGMA table_info(daily_forecast_events)")}
        for col_name, col_def in event_extra_cols:
            if col_name not in ev_cols:
                c.execute(f"ALTER TABLE daily_forecast_events ADD COLUMN {col_name} {col_def}")

    if conn is not None:
        _apply(conn)
        return
    with db.get_conn() as c:
        _apply(c)


_FAILURE_EVENT_OUTCOMES = frozenset({
    "failed_missing_data", "failed_missing_model", "failed_write_error",
    "stale_data", "basis_mismatch", "unknown_basis", "demo_rejected",
    "source_error", "insufficient_data", "model_inactive",
})


def _canonical_event_outcome(outcome: str) -> str:
    o = str(outcome or "").strip()
    if o in ("stale_data", "basis_mismatch", "unknown_basis", "demo_rejected", "source_error", "insufficient_data", "failed_missing_data"):
        return "failed_missing_data"
    if o in ("model_inactive", "failed_missing_model"):
        return "failed_missing_model"
    if o == "failed_write_error":
        return "failed_write_error"
    if o in ("frozen", "late_only", "expired_rejected", "reused"):
        return o
    return "failed_missing_data"


def build_forecast_event_id(
    code: str,
    signal_date: str,
    horizon: str,
    target_date: str,
    model_name: str,
    protocol_version: str = FORWARD_PROTOCOL_VERSION,
) -> str:
    """v1.10.4.4 Item 2: Deterministic stable event identity keyed by (protocol, code, signal_date, horizon, target_date, model)."""
    c6 = db.valid_code(code) if code else ""
    return f"{protocol_version}|{c6}|{str(signal_date or '')}|{str(horizon or '')}|{str(target_date or '')}|{str(model_name or '')}"


def record_scheduler_run(
    run_date: str,
    *,
    signal_date: str = "",
    target_date: str = "",
    codes_attempted: int = 0,
    now_bj: dt.datetime | None = None,
) -> str:
    """v1.10.4.4 Item 2: Record each scheduler cycle separately from unique expected forecast events."""
    ref_now = _bj_now(now_bj)
    rid = f"run:{run_date}:{ref_now.strftime('%H%M%S')}:{uuid.uuid4().hex[:8]}"
    tgt = target_date or (ledger.next_day(signal_date) if (signal_date and ledger.trading(signal_date)) else "") or run_date
    try:
        with db.get_conn() as c:
            ensure_schema(c)
            c.execute(
                """INSERT OR IGNORE INTO daily_forecast_scheduler_runs (
                    run_id, run_date, signal_date, target_date, protocol_version, codes_attempted, started_at
                ) VALUES (?,?,?,?,?,?,?)""",
                (
                    rid, str(run_date or ref_now.date().isoformat()), str(signal_date or ""),
                    str(tgt), FORWARD_PROTOCOL_VERSION, int(codes_attempted),
                    ref_now.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
    except Exception as exc:
        _log_forecast_error("", f"记录调度运行次数失败: {exc}", ref_now)
    return rid


def record_forecast_event(
    code: str,
    outcome: str,
    *,
    signal_date: str = "",
    horizon: str = "",
    target_date: str = "",
    model_name: str = "",
    protocol_version: str = FORWARD_PROTOCOL_VERSION,
    reason_code: str = "",
    reason: str = "",
    new_frozen_count: int = 0,
    reused_frozen_count: int = 0,
    expired_rejected_count: int = 0,
    late_forecast_count: int = 0,
    write_failed_count: int = 0,
    now_bj: dt.datetime | None = None,
) -> None:
    """v1.10.4.4 Item 2: Upsert unique expected forecast event by deterministic identity.

    - Repeated scheduler patrols / read-backs increment `attempt_count` WITHOUT inflating `expected_events`!
    - A `late_only` or `expired_rejected` event can NEVER be promoted to `frozen` by subsequent read-backs!
    - A `failed_*` event MAY recover to `frozen` (`recovered_from_failure=1`, preserving `first_outcome`),
      still counted ONCE in `expected_events` (zero double-counting)!
    """
    ref_now = _bj_now(now_bj)
    now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")
    c6 = db.valid_code(code) if code else ""
    sig_d = str(signal_date or "")
    tgt_d = str(target_date or "") or (ledger.next_day(sig_d) if (sig_d and ledger.trading(sig_d)) else "") or ref_now.date().isoformat()
    h_str = str(horizon or "")
    m_str = str(model_name or "")
    proto = str(protocol_version or FORWARD_PROTOCOL_VERSION)
    ev_id = build_forecast_event_id(c6, sig_d, h_str, tgt_d, m_str, proto)
    canon_new = _canonical_event_outcome(outcome)
    rc_str = str(reason_code or (outcome if outcome != canon_new else ""))
    rsn_str = str(reason or "")[:240]

    try:
        with db.get_conn() as c:
            ensure_schema(c)
            ex = c.execute(
                """SELECT outcome, first_outcome, recovered_from_failure, attempt_count,
                          new_frozen_count, reused_frozen_count, expired_rejected_count,
                          late_forecast_count, write_failed_count, first_recorded_at
                   FROM daily_forecast_events WHERE event_id=?""",
                (ev_id,),
            ).fetchone()
            if ex is None:
                # Never insert a brand-new event purely as ambiguous 'reused': default only official if not late
                init_out = "frozen" if canon_new == "reused" else canon_new
                c.execute(
                    """INSERT INTO daily_forecast_events (
                        event_id, event_date, signal_date, horizon, target_date, code, model_name,
                        outcome, first_outcome, recovered_from_failure, attempt_count,
                        reason_code, reason,
                        new_frozen_count, reused_frozen_count, expired_rejected_count, late_forecast_count,
                        write_failed_count, protocol_version, first_recorded_at, recorded_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ev_id, tgt_d, sig_d, h_str, tgt_d, c6, m_str,
                        init_out, init_out, 0, 1,
                        rc_str, rsn_str,
                        int(new_frozen_count), int(reused_frozen_count), int(expired_rejected_count),
                        int(late_forecast_count), int(write_failed_count),
                        proto, now_str, now_str,
                    ),
                )
                return

            prev_out = _canonical_event_outcome(str(ex["outcome"] or ""))
            first_out = str(ex["first_outcome"] or prev_out)
            recov = int(ex["recovered_from_failure"] or 0)
            att = int(ex["attempt_count"] or 1) + 1

            # Strict monotonic state transitions:
            if prev_out == "frozen":
                next_out = "frozen"
            elif prev_out == "late_only":
                # HARD RULE: A late forecast MUST NEVER become officially 'frozen' on subsequent read-back!
                next_out = "late_only"
            elif prev_out == "expired_rejected":
                next_out = "expired_rejected"
            elif prev_out in _FAILURE_EVENT_OUTCOMES:
                if canon_new == "frozen":
                    next_out = "frozen"
                    recov = 1
                elif canon_new == "reused":
                    # Ambiguous read-back never blindly overrides failure unless explicitly 'frozen'
                    next_out = prev_out
                elif canon_new in ("late_only", "expired_rejected"):
                    next_out = canon_new
                else:
                    next_out = canon_new
            else:
                next_out = prev_out if canon_new == "reused" else canon_new

            c.execute(
                """UPDATE daily_forecast_events
                   SET outcome=?, first_outcome=?, recovered_from_failure=?, attempt_count=?,
                       reason_code=CASE WHEN ?!='' THEN ? ELSE reason_code END,
                       reason=CASE WHEN ?!='' THEN ? ELSE reason END,
                       new_frozen_count=MAX(new_frozen_count, ?),
                       reused_frozen_count=reused_frozen_count + ?,
                       expired_rejected_count=MAX(expired_rejected_count, ?),
                       late_forecast_count=MAX(late_forecast_count, ?),
                       write_failed_count=MAX(write_failed_count, ?),
                       recorded_at=?
                   WHERE event_id=?""",
                (
                    next_out, first_out, recov, att,
                    rc_str, rc_str, rsn_str, rsn_str,
                    int(new_frozen_count), int(reused_frozen_count),
                    int(expired_rejected_count), int(late_forecast_count),
                    int(write_failed_count), now_str, ev_id,
                ),
            )
    except Exception as exc:
        _log_forecast_error(c6, f"记录预测事件统计失败: {exc}", ref_now)


def record_stock_forecast_events(
    code: str,
    *,
    signal_date: str = "",
    dm_res: dict[str, Any] | None = None,
    failure_outcome: str | None = None,
    reason_code: str = "",
    reason: str = "",
    expected_models: list[str] | None = None,
    now_bj: dt.datetime | None = None,
) -> int:
    """v1.10.4.4 Item 2: Record deduplicated per-(code, signal_date, horizon, target_date, model, protocol) events."""
    ref_now = _bj_now(now_bj)
    sig_d = str((dm_res or {}).get("signal_date") or signal_date or expected_latest_completed_trading_day(ref_now))
    if not expected_models:
        if dm_res and dm_res.get("per_model_status"):
            expected_models = [k for k, v in dm_res["per_model_status"].items() if isinstance(v, dict) and v.get("active")]
        if not expected_models:
            bs = get_bundle_status()
            expected_models = list(bs.get("active_models") or ["naive_persistence", "ridge"])
    horizons_spec = ("T+1_open", "T+1_close", "T+2_close", "T+3_close")
    recorded = 0

    if failure_outcome is not None or (dm_res is not None and not dm_res.get("ok")):
        rc_val = reason_code or str((dm_res or {}).get("reason_code") or failure_outcome or "")
        rsn_val = reason or str((dm_res or {}).get("reason") or "; ".join((dm_res or {}).get("runtime_errors") or []))
        if failure_outcome is not None:
            out_val = failure_outcome
        elif int((dm_res or {}).get("write_failed_count", 0)) > 0:
            out_val = "failed_write_error"
        elif rc_val == "model_inactive":
            out_val = "failed_missing_model"
        else:
            out_val = "failed_missing_data"
        for h_key in horizons_spec:
            tgt_d, _ = _expected_horizon_target(sig_d, h_key)
            if not tgt_d:
                continue
            for m_name in expected_models:
                record_forecast_event(
                    code, out_val,
                    signal_date=sig_d, horizon=h_key, target_date=tgt_d, model_name=m_name,
                    reason_code=rc_val, reason=rsn_val,
                    write_failed_count=1 if out_val == "failed_write_error" else 0,
                    now_bj=ref_now,
                )
                recorded += 1
        return recorded

    if not dm_res:
        return 0

    hz_map = dm_res.get("horizons") or {}
    for h_key in horizons_spec:
        h_obj = hz_map.get(h_key) or {}
        tgt_d = str(h_obj.get("target_date") or "")
        if not tgt_d:
            tgt_d, _ = _expected_horizon_target(sig_d, h_key)
            tgt_d = tgt_d or ""
        if not tgt_d:
            continue
        models_map = h_obj.get("models") or {}
        all_models = list(dict.fromkeys([*expected_models, *models_map.keys()]))
        for m_name in all_models:
            m_info = models_map.get(m_name)
            if isinstance(m_info, dict):
                rc_m = str(m_info.get("record_class") or "official_forward")
                fwd_m = bool(m_info.get("forward_eligible", True))
                from_db = bool(m_info.get("frozen_from_db", False))
                # Determine TRUE event outcome from the frozen/generated record's actual class (NEVER promote late on read-back!)
                if rc_m == "official_forward" and fwd_m:
                    ev_out = "frozen"
                elif rc_m == "late_forecast":
                    ev_out = "late_only"
                else:
                    ev_out = "expired_rejected"
                record_forecast_event(
                    code, ev_out,
                    signal_date=sig_d, horizon=h_key, target_date=tgt_d, model_name=m_name,
                    reason_code=rc_m, reason=str(m_info.get("audit_reason") or ""),
                    new_frozen_count=0 if from_db else (1 if ev_out == "frozen" else 0),
                    reused_frozen_count=1 if from_db else 0,
                    late_forecast_count=1 if ev_out == "late_only" else 0,
                    now_bj=ref_now,
                )
            else:
                h_rc = str(h_obj.get("record_class") or "expired_target")
                ev_out = "expired_rejected" if h_rc in ("expired_target", "invalid_clock", "pre_freeze_unconfirmed", "pre_model_available") else "failed_missing_model"
                record_forecast_event(
                    code, ev_out,
                    signal_date=sig_d, horizon=h_key, target_date=tgt_d, model_name=m_name,
                    reason_code=h_rc, reason="; ".join(h_obj.get("rejected_models") or [])[:200],
                    expired_rejected_count=1 if ev_out == "expired_rejected" else 0,
                    now_bj=ref_now,
                )
            recorded += 1
    return recorded


def _row_effective_freeze_ts(r: dict | Any) -> str:
    """Return authoritative timestamp for timeliness audit: max(generated_at, frozen_at) when both exist."""
    g = str(r["generated_at"] or "")
    f = str(r["frozen_at"] or "") if "frozen_at" in r.keys() else ""
    if f and g:
        return max(g, f)
    return f or g


def _is_basis_unverified(r: dict | Any, *, check_verify_source: bool = True) -> tuple[bool, str]:
    """v1.10.4.4/v1.10.4.5 Item 1: Check whether a historical prediction's input/verification price basis has traceable evidence.

    - Cannot trust a bare `price_basis='raw_unadjusted'` label alone (e.g. v1.10.4.3 default backfill or untraceable local CSV)!
    - Requires `price_basis == 'raw_unadjusted'` AND `price_basis_source in VERIFIED_RAW_SOURCES` AND non-empty `price_basis_evidence`.
    - When `verify_status == 'verified'` (and `check_verify_source=True`), also requires `verify_price_basis == 'raw_unadjusted'`
      AND `verify_price_basis_source in VERIFIED_RAW_SOURCES`.
    """
    from . import market_data as _md

    keys = r.keys() if hasattr(r, "keys") else ()
    pb = str(r["price_basis"] or "").strip().lower() if "price_basis" in keys else ""
    pb_src = str(r["price_basis_source"] or "").strip() if "price_basis_source" in keys else ""
    pb_ev = str(r["price_basis_evidence"] or "").strip() if "price_basis_evidence" in keys else ""
    vpb = str(r["verify_price_basis"] or "").strip().lower() if "verify_price_basis" in keys else ""
    vpb_src = str(r["verify_price_basis_source"] or "").strip() if "verify_price_basis_source" in keys else ""
    vst = str(r["verify_status"] or "").strip().lower() if "verify_status" in keys else ""

    if pb != "raw_unadjusted":
        return True, f"历史预测输入价格口径无法证实(price_basis={pb or 'empty'})，标注待审计并排除严格前向成绩"
    if pb_src not in _md.VERIFIED_RAW_SOURCES or not pb_ev:
        return True, (
            f"历史预测虽标记 raw_unadjusted（可能源自 v1.10.4.3 默认回填或未验证缓存），"
            f"但缺少可追溯原始行情来源/证据(source={pb_src or 'empty'})，标注待审计并排除严格前向成绩"
        )
    if vpb and vpb != "raw_unadjusted":
        return True, f"历史预测核验价格口径非原始未复权(verify_price_basis={vpb})，标注待审计并排除严格前向成绩"
    if check_verify_source and vst == "verified":
        if vpb != "raw_unadjusted" or vpb_src not in _md.VERIFIED_RAW_SOURCES:
            return True, (
                f"历史已核验记录缺少可追溯原始未复权核验来源证据"
                f"(verify_price_basis={vpb or 'empty'}, verify_source={vpb_src or 'empty'})，标注待审计并排除严格前向成绩"
            )
    return False, ""


def audit_existing_forecasts(conn=None, *, now_bj: dt.datetime | None = None) -> dict[str, int]:
    """P0-1.7 / v1.10.4.3 / v1.10.4.4 / v1.10.4.5 Item 1: Non-destructively audit pre-existing rows in `daily_model_forecasts`
    into `daily_forecast_audit`. NEVER deletes, overwrites, or recomputes original prediction/verification records!
    Marks both time-inadmissible rows AND rows whose price_basis/verify_price_basis lacks traceable raw source evidence
    (including v1.10.4.3 rows previously defaulted to `raw_unadjusted`).
    """
    ts = _bj_now(now_bj).strftime("%Y-%m-%d %H:%M:%S")
    flagged = 0
    basis_flagged = 0

    def _run(c):
        nonlocal flagged, basis_flagged
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
            return
        ensure_schema(c)
        rows = c.execute(
            """SELECT f.prediction_id, f.data_source_date, f.generated_at, f.frozen_at,
                      f.info_cutoff, f.horizon, f.target_date, f.target_time,
                      f.record_class, f.model_available_at, f.verify_status,
                      f.price_basis, f.price_basis_source, f.price_basis_evidence,
                      f.verify_price_basis, f.verify_price_basis_source
               FROM daily_model_forecasts f
               LEFT JOIN daily_forecast_audit a ON a.prediction_id = f.prediction_id
               WHERE a.prediction_id IS NULL"""
        ).fetchall()
        to_audit = []
        for r in rows:
            rc_saved = str(r["record_class"] or "official_forward")
            run_m = "research_backfill" if rc_saved == "research_backfill" else "live"
            eff_ts = _row_effective_freeze_ts(r)
            rc, elig, reason = classify_forecast_timeliness(
                str(r["data_source_date"]), eff_ts,
                str(r["target_date"]), str(r["target_time"]),
                run_mode=run_m,
                horizon=str(r["horizon"] or "") or None,
                info_cutoff=str(r["info_cutoff"] or "") or None,
                model_available_at=str(r["model_available_at"] or "") or None,
            )
            if not elig:
                to_audit.append((r["prediction_id"], f"excluded_{rc}", reason, ts))
                continue
            unver_b, b_reason = _is_basis_unverified(r)
            if unver_b:
                to_audit.append((r["prediction_id"], "pending_audit_unverified_basis", b_reason, ts))
                basis_flagged += 1
        if to_audit:
            c.executemany(
                "INSERT OR IGNORE INTO daily_forecast_audit(prediction_id, audit_status, reason, audited_at) VALUES (?,?,?,?)",
                to_audit,
            )
            flagged = len(to_audit)

    if conn is not None:
        _run(conn)
    else:
        with db.get_conn() as c:
            _run(c)
    return {"newly_audited": flagged, "basis_pending_audit": basis_flagged}


def _pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def clear_caches() -> None:
    _BUNDLE_CACHE.clear()
    _BREADTH_CACHE.clear()


def load_model_bundle(model_dir: Path | None = None, *, force_reload: bool = False) -> dict[str, Any]:
    """Load verified model manifest + SHA-checked JSON weights + optional SHA-checked LightGBM/GBR pickle.
    NEVER loads an unverified PKL whose SHA-256 is missing or mismatched!
    """
    mdir = Path(model_dir) if model_dir is not None else _default_model_dir()
    cache_key = str(mdir.resolve())
    if not force_reload and cache_key in _BUNDLE_CACHE:
        return dict(_BUNDLE_CACHE[cache_key])

    manifest_path = mdir / "manifest.json"
    if not manifest_path.is_file():
        return {
            "available": False,
            "reason": f"未找到模型清单文件 {manifest_path}",
            "dir": str(mdir),
            "active_models": [],
            "per_model_status": {},
        }

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "available": False,
            "reason": f"模型清单 JSON 解析失败: {exc}",
            "dir": str(mdir),
            "active_models": [],
            "per_model_status": {},
        }

    artifacts = manifest.get("artifacts") or {}
    jw_name = artifacts.get("json_weights") or manifest.get("json_weights_file") or "v11041_ridge_and_bands.json"
    jw_expected_sha = str(artifacts.get("json_sha256") or manifest.get("json_sha256") or "")
    jw_path = mdir / jw_name
    json_weights = None
    json_error = ""
    json_sha_ok = False
    if not jw_path.is_file():
        json_error = f"缺少 JSON 权重文件 {jw_name}"
    else:
        actual_jsha = _sha256_file(jw_path)
        if jw_expected_sha and actual_jsha != jw_expected_sha:
            json_error = f"JSON 权重文件 SHA-256 校验失败（期望 {jw_expected_sha[:12]}，实际 {actual_jsha[:12]}），拒绝加载"
        else:
            try:
                json_weights = json.loads(jw_path.read_text(encoding="utf-8"))
                json_sha_ok = True
            except Exception as exc:
                json_error = f"JSON 权重文件解析失败: {exc}"

    if json_weights is None:
        return {
            "available": False,
            "reason": json_error or "JSON 权重不可用",
            "dir": str(mdir),
            "manifest": manifest,
            "json_sha_ok": False,
            "pkl_sha_ok": False,
            "active_models": [],
            "per_model_status": {},
        }

    pkl_name = artifacts.get("pkl_models") or manifest.get("pkl_file") or "v11041_daily_models.pkl"
    pkl_expected_sha = str(artifacts.get("pkl_sha256") or manifest.get("pkl_sha256") or "")
    pkl_path = mdir / pkl_name
    pkl_bundle = None
    pkl_error = ""
    pkl_sha_ok = False

    if not pkl_path.is_file():
        pkl_error = f"未找到树模型文件 {pkl_name}（仅启用纯 Python Ridge 与现价基准）"
    elif not pkl_expected_sha:
        pkl_error = "manifest 缺少 PKL SHA-256 摘要，拒绝加载来源不明的 PKL 文件"
    else:
        actual_psha = _sha256_file(pkl_path)
        if actual_psha != pkl_expected_sha:
            pkl_error = f"树模型文件 SHA-256 校验失败（期望 {pkl_expected_sha[:12]}，实际 {actual_psha[:12]}），已拒绝加载"
        else:
            pkl_sha_ok = True
            try:
                with pkl_path.open("rb") as f:
                    pkl_bundle = pickle.load(f)
            except Exception as exc:
                pkl_error = (
                    f"高级树模型（GBR_L1 / LightGBM_L1）未能加载（{type(exc).__name__}: {exc}）；"
                    "当前仅运行纯 Python Ridge 与现价基准，请运行「安装量化依赖.bat」后重启工作台"
                )

    is_v11041 = "models_18f" in json_weights
    tree_models_present = False
    if pkl_bundle is not None:
        if is_v11041:
            tree_models_present = bool((pkl_bundle.get("models_18f") or {}) and (pkl_bundle.get("models_17f") or {}))
        else:
            tree_models_present = bool(pkl_bundle.get("models"))

    per_model = {
        "naive_persistence": {"active": True, "status": "baseline", "reason": "现价不变朴素基准（始终可用）"},
        "ridge": {"active": True, "status": "active_research", "reason": "纯 Python 线性岭回归权重已验签加载"},
        "gbr_l1": {
            "active": tree_models_present,
            "status": "active_research" if tree_models_present else "unavailable",
            "reason": "已验签加载（sklearn HistGradientBoosting L1）" if tree_models_present else (pkl_error or "树模型不可用"),
        },
        "lightgbm_l1": {
            "active": tree_models_present,
            "status": "active_research" if tree_models_present else "unavailable",
            "reason": "已验签加载（LightGBM L1）" if tree_models_present else (pkl_error or "树模型不可用"),
        },
    }
    active_models = [k for k, v in per_model.items() if v["active"]]

    loaded = {
        "available": True,
        "format": "v11041" if is_v11041 else "v1104_legacy",
        "dir": str(mdir),
        "manifest": manifest,
        "json_weights": json_weights,
        "json_sha_ok": json_sha_ok,
        "pkl_bundle": pkl_bundle,
        "pkl_sha_ok": pkl_sha_ok,
        "pkl_error": pkl_error,
        "tree_models_active": tree_models_present,
        "active_models": active_models,
        "per_model_status": per_model,
    }
    _BUNDLE_CACHE[cache_key] = loaded
    return dict(loaded)


def get_bundle_status(model_dir: Path | None = None) -> dict[str, Any]:
    """Return a 100% JSON-serializable summary of model bundle & per-model activation status."""
    b = load_model_bundle(model_dir)
    return {
        "available": bool(b.get("available")),
        "format": b.get("format", ""),
        "dir": b.get("dir", ""),
        "reason": b.get("reason", ""),
        "manifest": b.get("manifest") or {},
        "json_sha_ok": bool(b.get("json_sha_ok")),
        "pkl_sha_ok": bool(b.get("pkl_sha_ok")),
        "tree_models_active": bool(b.get("tree_models_active")),
        "pkl_error": b.get("pkl_error", ""),
        "active_models": list(b.get("active_models") or []),
        "per_model_status": dict(b.get("per_model_status") or {}),
    }


def dependency_self_check(model_dir: Path | None = None, *, run_smoke_predict: bool = False) -> dict[str, Any]:
    """Startup & CLI self-check: Python/arch, manifest-locked dependency compatibility, SHA integrity, and optional live 4-model smoke test."""
    import sys
    b = get_bundle_status(model_dir)
    trained_deps = (b.get("manifest") or {}).get("dependencies") or {}
    installed = {
        "python": platform.python_version(),
        "python_executable": sys.executable,
        "arch": platform.machine(),
        "bits": platform.architecture()[0],
        "numpy": _pkg_version("numpy"),
        "pandas": _pkg_version("pandas"),
        "scikit_learn": _pkg_version("scikit-learn"),
        "lightgbm": _pkg_version("lightgbm"),
    }
    missing = [k for k in ("numpy", "scikit_learn", "lightgbm") if not installed.get(k)]
    warnings_list: list[str] = []
    if trained_deps.get("scikit_learn") and installed.get("scikit_learn"):
        tr_maj = ".".join(str(trained_deps["scikit_learn"]).split(".")[:2])
        in_maj = ".".join(str(installed["scikit_learn"]).split(".")[:2])
        if tr_maj != in_maj:
            warnings_list.append(
                f"scikit-learn 次版本不一致（训练 {trained_deps['scikit_learn']} vs 当前 {installed['scikit_learn']}），PKL 反序列化可能失败"
            )
    if missing:
        warnings_list.append(f"缺少可选树模型依赖: {', '.join(missing)}；可双击「安装量化依赖.bat」一键安装隔离环境")
    if b.get("pkl_error"):
        warnings_list.append(b["pkl_error"])

    smoke_result = None
    if run_smoke_predict and b.get("available"):
        # Build minimal deterministic synthetic bars ONLY for in-memory smoke verification (persist_frozen=False!)
        days = []
        d_cur = dt.date(2026, 12, 29)
        while len(days) < 80:
            ds = d_cur.isoformat()
            if ledger.trading(ds):
                days.append(ds)
            d_cur -= dt.timedelta(days=1)
        days.reverse()
        s_bars = [
            {
                "date": ds, "open": 10.0, "high": 10.2, "low": 9.8,
                "close": round(10.0 + 0.01 * (i % 5), 2), "volume": 50000.0,
                "confirmed_close": True, "price_basis": "raw_unadjusted", "source": "tencent_day_raw",
            }
            for i, ds in enumerate(days)
        ]
        i_bars = [
            {
                "date": ds, "open": 3200.0, "high": 3220.0, "low": 3180.0,
                "close": round(3200.0 + 2.0 * (i % 5), 2), "volume": 1e8,
                "confirmed_close": True, "price_basis": "raw_unadjusted", "source": "tencent_day_raw",
            }
            for i, ds in enumerate(days)
        ]
        try:
            sm = predict_parallel_t1_t3(
                "600000", s_bars, index_bars=i_bars, mkt_up_ratio=0.52, auto_compute_breadth=False,
                now_bj=dt.datetime(2026, 12, 29, 15, 30, 0, tzinfo=BJ_TZ),
                model_dir=model_dir, persist_frozen=False, read_existing_frozen=False,
            )
            t3_models = list(((sm.get("horizons") or {}).get("T+3_close") or {}).get("models", {}).keys())
            smoke_result = {
                "ok": bool(sm.get("ok")) and not sm.get("runtime_errors"),
                "models_executed": t3_models,
                "all_four_executed": set(t3_models) == {"naive_persistence", "ridge", "gbr_l1", "lightgbm_l1"},
                "runtime_errors": sm.get("runtime_errors") or [],
            }
        except Exception as exc:
            smoke_result = {"ok": False, "models_executed": [], "all_four_executed": False, "error": f"{type(exc).__name__}: {exc}"}

    return {
        "ok": bool(b.get("available")),
        "advanced_models_ready": bool(b.get("tree_models_active")),
        "installed": installed,
        "trained_with": trained_deps,
        "missing_optional_packages": missing,
        "json_sha_ok": b.get("json_sha_ok", False),
        "pkl_sha_ok": b.get("pkl_sha_ok", False),
        "active_models": b.get("active_models", []),
        "per_model_status": b.get("per_model_status", {}),
        "smoke_predict": smoke_result,
        "warnings": warnings_list,
        "install_hint": "如需激活 GBR_L1 / LightGBM_L1，请在工作台目录双击运行「安装量化依赖.bat」并在独立隔离环境中安装锁定版本，然后重启工作台。",
    }


def compute_real_market_breadth(
    signal_date: str,
    *,
    min_stocks: int = 120,
    min_coverage_pct: float = 50.0,
    now_bj: dt.datetime | None = None,
) -> dict[str, Any]:
    """P1-8: Compute transparent real cross-sectional breadth (`mkt_up_ratio`) from local non-demo daily CSVs.

    - Scans ALL local stock CSVs (no hidden 800-stock silent truncation) and explicitly reports
      `total_local_stocks`, `valid_stocks`, `coverage_pct`, `scope_label`, `sampling_method`, `data_date`.
    - NEVER labels a partial local subset as full-market breadth.
    - NEVER permanently caches missing, stale, or insufficient results so newly synced CSVs take effect immediately!
    """
    if not signal_date:
        return {
            "ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "total_local_stocks": 0,
            "coverage_pct": 0.0, "scope_label": "missing", "sampling_method": "none",
            "data_date": "", "reason": "缺少信号日期",
        }
    ref_now = _bj_now(now_bj)
    today_str = ref_now.date().isoformat()
    can_cache_positive = (signal_date < today_str) or (signal_date == today_str and (ref_now.hour, ref_now.minute) >= (15, 30))

    cached = _BREADTH_CACHE.get(signal_date)
    if cached and cached.get("ok") and can_cache_positive:
        return dict(cached)

    try:
        from . import market_data as md
        codes = md.list_local_stock_codes()
    except Exception as exc:
        return {
            "ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "total_local_stocks": 0,
            "coverage_pct": 0.0, "scope_label": "error", "sampling_method": "none",
            "data_date": signal_date, "reason": f"读取本地日线目录失败: {exc}",
        }

    total_local = len(codes)
    if total_local == 0:
        return {
            "ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "total_local_stocks": 0,
            "coverage_pct": 0.0, "scope_label": "empty_local_dir", "sampling_method": "full_local_scan",
            "data_date": signal_date, "reason": "本地无日线库，无法计算真实横截面广度（已切换17特征降级模型）",
        }

    up = 0
    valid_n = 0
    for c in codes:
        try:
            bars, is_demo = md.load_stock_bars(c, limit=15)
            if is_demo or not bars or len(bars) < 2:
                continue
            for i in range(len(bars) - 1, 0, -1):
                if str(bars[i].get("date") or "")[:10] == signal_date:
                    if bars[i].get("confirmed_close") is False:
                        break
                    c_now = float(bars[i].get("close") or 0)
                    c_prev = float(bars[i - 1].get("close") or 0)
                    if c_now > 0 and c_prev > 0:
                        valid_n += 1
                        if c_now > c_prev:
                            up += 1
                    break
        except Exception:
            continue

    cov_pct = round(100.0 * valid_n / total_local, 2) if total_local > 0 else 0.0
    scope_label = "local_mainboard_cohort" if total_local >= 400 else "local_partial_universe"
    if valid_n >= min_stocks and cov_pct >= min_coverage_pct:
        res = {
            "ok": True,
            "mkt_up_ratio": round(up / valid_n, 6),
            "sample_stocks": valid_n,
            "total_local_stocks": total_local,
            "coverage_pct": cov_pct,
            "scope_label": scope_label,
            "sampling_method": "full_local_scan",
            "data_date": signal_date,
            "reason": f"本地股票池({scope_label}) {signal_date} 真实收盘统计：{valid_n}/{total_local} 只（覆盖 {cov_pct}%，非交易所全A宣称）",
        }
        if can_cache_positive:
            _BREADTH_CACHE[signal_date] = dict(res)
        return res

    # NEVER cache negative/insufficient results!
    return {
        "ok": False,
        "mkt_up_ratio": None,
        "sample_stocks": valid_n,
        "total_local_stocks": total_local,
        "coverage_pct": cov_pct,
        "scope_label": scope_label,
        "sampling_method": "full_local_scan",
        "data_date": signal_date,
        "reason": f"本地 {signal_date} 有效收盘样本 {valid_n}/{total_local} 只（覆盖 {cov_pct}%，未达门槛 {min_stocks} 只且 ≥{min_coverage_pct}%），已切换17特征降级模型且不缓存失败状态",
    }


def _price_tier_label(p: float) -> str:
    if p < 10.0:
        return "<10元"
    if p < 20.0:
        return "10~20元"
    if p < 50.0:
        return "20~50元"
    return ">=50元"


def _vol_bucket_label(atr_pct: float, vol_cuts: list[float] | None) -> str:
    c1, c2 = (vol_cuts[0], vol_cuts[1]) if (vol_cuts and len(vol_cuts) == 2) else (0.025, 0.042)
    if atr_pct <= c1:
        return "low_vol"
    if atr_pct <= c2:
        return "mid_vol"
    return "high_vol"


def _quantile_sorted(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    pos = max(0.0, min(len(s) - 1.0, q * (len(s) - 1)))
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _compute_causal_rolling_conformal_k(
    horizon: str,
    model_name: str,
    signal_date: str,
    h_num: int,
    *,
    model_version: str | None = None,
    feature_mode: str | None = None,
    protocol_version: str | None = None,
    current_freeze_at: str | dt.datetime | None = None,
    min_days: int = ROLLING_CONFORMAL_MIN_DAYS,
    window_days: int = ROLLING_CONFORMAL_WINDOW_DAYS,
) -> dict[str, Any] | None:
    """P1-9 / v1.10.4.3 Item 4: Strictly isolated online causal rolling conformal calibration.

    - Isolates by `(horizon, model_name, model_version, feature_mode, protocol_version)`:
      NEVER mixes 17f vs 18f, different model versions, or historical backfill residuals!
    - Requires BOTH `target_date < signal_date` AND `verified_at < current_freeze_at` (actual verification
      completed strictly BEFORE current forecast freeze time!).
    - Independently validates each residual row's timeliness (`official_forward`, `forward_eligible=1`,
      not in `daily_forecast_audit`).
    - Returns None until >= `min_days` (40) valid distinct trading days exist for THIS isolated model.
    """
    scale_h = math.sqrt(float(h_num))
    if current_freeze_at is None:
        freeze_cutoff_str = f"{signal_date} 15:05:00"
    elif isinstance(current_freeze_at, dt.datetime):
        freeze_cutoff_str = _bj_now(current_freeze_at).strftime("%Y-%m-%d %H:%M:%S")
    else:
        parsed_f = _parse_bj_ts(str(current_freeze_at))
        freeze_cutoff_str = parsed_f.strftime("%Y-%m-%d %H:%M:%S") if parsed_f else f"{signal_date} 15:05:00"

    where_clauses = [
        "f.horizon = ?",
        "f.model_name = ?",
        "f.verify_status = 'verified'",
        "f.record_class = 'official_forward'",
        "f.forward_eligible = 1",
        "a.prediction_id IS NULL",
        "f.target_date < ?",
        "f.verified_at IS NOT NULL",
        "f.verified_at != ''",
        "f.verified_at < ?",
        "f.actual_price IS NOT NULL",
        "f.actual_price > 0",
        "f.pred_price > 0",
    ]
    params: list[Any] = [horizon, model_name, signal_date, freeze_cutoff_str]
    if model_version:
        where_clauses.append("f.model_version = ?")
        params.append(str(model_version))
    if feature_mode:
        where_clauses.append("f.feature_mode = ?")
        params.append(str(feature_mode))
    if protocol_version:
        where_clauses.append("f.protocol_version = ?")
        params.append(str(protocol_version))

    try:
        with db.get_conn() as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                return None
            ensure_schema(c)
            rows = c.execute(
                f"""SELECT f.target_date, f.target_time, f.data_source_date, f.generated_at, f.frozen_at,
                           f.info_cutoff, f.horizon, f.model_available_at, f.verified_at, f.verify_status,
                           f.price_basis, f.price_basis_source, f.price_basis_evidence,
                           f.verify_price_basis, f.verify_price_basis_source,
                           f.pred_price, f.actual_price, f.atr14_pct
                    FROM daily_model_forecasts f
                    LEFT JOIN daily_forecast_audit a ON a.prediction_id = f.prediction_id
                    WHERE {' AND '.join(where_clauses)}
                    ORDER BY f.target_date DESC, f.verified_at DESC""",
                params,
            ).fetchall()
    except Exception:
        return None

    if not rows:
        return None
    by_day: dict[str, list[float]] = {}
    max_verified_at = ""
    for r in rows:
        td = str(r["target_date"])
        if len(by_day) >= window_days and td not in by_day:
            break
        # Strict causal double-check on each residual row's timeliness, provenance & verification timestamp
        ver_ts = str(r["verified_at"] or "")
        if not ver_ts or ver_ts >= freeze_cutoff_str:
            continue
        if _is_basis_unverified(r)[0]:
            continue
        eff_ts = _row_effective_freeze_ts(r)
        _, elig_ok, _ = classify_forecast_timeliness(
            str(r["data_source_date"] or ""), eff_ts, td, str(r["target_time"] or "15:00"),
            run_mode="live",
            horizon=str(r["horizon"] or "") or None,
            info_cutoff=str(r["info_cutoff"] or "") or None,
            model_available_at=str(r["model_available_at"] or "") or None,
        )
        if not elig_ok:
            continue
        act = float(r["actual_price"])
        pred = float(r["pred_price"])
        atr_val = float(r["atr14_pct"]) if (r["atr14_pct"] is not None and float(r["atr14_pct"]) > 0) else 0.025
        atr_eff = max(atr_val, 0.005)
        norm_err = abs(math.log(act / pred)) / (atr_eff * scale_h)
        if math.isfinite(norm_err):
            by_day.setdefault(td, []).append(norm_err)
            if ver_ts > max_verified_at:
                max_verified_at = ver_ts

    distinct_days = len(by_day)
    if distinct_days < min_days:
        return None
    scores = [s for vs in by_day.values() for s in vs]
    if len(scores) < min_days:
        return None
    k80 = _quantile_sorted(scores, 0.80)
    k90 = _quantile_sorted(scores, 0.90)
    if k80 is None or k90 is None:
        return None
    fm_tag = str(feature_mode or "any")
    mv_tag = str(model_version or "any")
    return {
        "k80": round(float(k80), 6),
        "k90": round(float(k90), 6),
        "band_method": "online_causal_rolling_conformal",
        "calibration_cutoff": max(by_day.keys()),
        "calibration_max_verified_at": max_verified_at,
        "calibration_sample_n": len(scores),
        "calibration_days": distinct_days,
        "calibration_version": f"causal-rolling-{window_days}d-{mv_tag}-{fm_tag}-v2",
    }


def extract_causal_daily_features(
    stock_bars: list[dict],
    *,
    index_bars: list[dict] | None = None,
    as_of_date: str | None = None,
    mkt_up_ratio: float | None = None,
    auto_compute_breadth: bool = True,
    now_bj: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compute exact causal daily features matching `v11041_study.py` strictly on completed bars <= as_of_date.
    NEVER substitutes 0.50 for missing breadth!
    """
    clean = []
    for b in stock_bars or []:
        if b.get("is_demo") or b.get("confirmed_close") is False:
            continue
        d = str(b.get("date") or "")[:10]
        if not d or (as_of_date and d > as_of_date):
            continue
        try:
            o, h, l, c = (float(b[k]) for k in ("open", "high", "low", "close"))
            v = max(1.0, float(b.get("volume") or 0.0))
        except (TypeError, ValueError, KeyError):
            continue
        if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
            continue
        clean.append({"date": d, "open": o, "high": h, "low": l, "close": c, "volume": v})
    dedup = {b["date"]: b for b in clean}
    clean = [dedup[k] for k in sorted(dedup.keys())]
    if len(clean) < 62:
        return {"ok": False, "reason_code": "insufficient_data", "reason": f"已完成历史日线不足({len(clean)}/62)"}

    c = [b["close"] for b in clean]
    o = [b["open"] for b in clean]
    h = [b["high"] for b in clean]
    l = [b["low"] for b in clean]
    v = [b["volume"] for b in clean]
    p = c[-1]
    sig_date = clean[-1]["date"]

    ma5 = sum(c[-5:]) / 5.0
    ma10 = sum(c[-10:]) / 10.0
    ma20 = sum(c[-20:]) / 20.0
    ma60 = sum(c[-60:]) / 60.0
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(len(clean) - 14, len(clean))]
    atr14 = sum(trs) / 14.0
    atr14_pct = atr14 / p
    v5 = sum(v[-5:]) / 5.0
    v20 = sum(v[-20:]) / 20.0
    hh20 = max(h[-20:])
    ll20 = min(l[-20:])

    missing_features: list[str] = []
    idx_ret_1d = idx_ret_5d = idx_ma20_gap = None
    idx_used = False
    if index_bars:
        ic_map = {
            str(b.get("date") or "")[:10]: float(b["close"])
            for b in index_bars
            if not b.get("is_demo")
            and b.get("confirmed_close") is not False
            and str(b.get("date") or "")[:10] <= sig_date
            and float(b.get("close") or 0) > 0
        }
        ic = [ic_map[k] for k in sorted(ic_map.keys())]
        if len(ic) >= 21:
            idx_used = True
            idx_ret_1d = math.log(ic[-1] / ic[-2])
            idx_ret_5d = math.log(ic[-1] / ic[-6])
            idx_ma20_gap = math.log(ic[-1] / (sum(ic[-20:]) / 20.0))
    if not idx_used:
        missing_features.extend(["idx_ret_1d", "idx_ret_5d", "idx_ma20_gap"])

    breadth_val: float | None = None
    breadth_meta: dict[str, Any] = {"ok": False, "sample_stocks": 0, "total_local_stocks": 0, "coverage_pct": 0.0, "scope_label": "missing", "reason": "未提供广度"}
    if mkt_up_ratio is not None and 0.0 <= float(mkt_up_ratio) <= 1.0:
        breadth_val = float(mkt_up_ratio)
        breadth_meta = {"ok": True, "mkt_up_ratio": breadth_val, "sample_stocks": -1, "scope_label": "caller_supplied", "data_date": sig_date, "reason": "外部传入真实市场广度"}
    elif auto_compute_breadth:
        breadth_meta = compute_real_market_breadth(sig_date, now_bj=now_bj)
        if breadth_meta.get("ok"):
            breadth_val = float(breadth_meta["mkt_up_ratio"])
    if breadth_val is None:
        missing_features.append("mkt_up_ratio")

    vec_stock14 = [
        math.log(p / c[-2]),
        math.log(p / c[-4]),
        math.log(p / c[-6]),
        math.log(p / c[-11]),
        math.log(p / c[-21]),
        math.log(p / ma5),
        math.log(p / ma10),
        math.log(p / ma20),
        math.log(p / ma60),
        atr14_pct,
        math.log(v5 / max(v20, 1.0)),
        (p - o[-1]) / p,
        (h[-1] - l[-1]) / p,
        (p - ll20) / max(hh20 - ll20, 1e-6),
    ]

    if not idx_used:
        feature_mode = "baseline_only_no_index"
        vec17 = None
        vec18 = None
    elif breadth_val is None:
        feature_mode = "degraded_17f_nobreadth"
        vec17 = vec_stock14 + [idx_ret_1d, idx_ret_5d, idx_ma20_gap]
        vec18 = None
    else:
        feature_mode = "full_18f"
        vec17 = vec_stock14 + [idx_ret_1d, idx_ret_5d, idx_ma20_gap]
        vec18 = vec17 + [breadth_val]

    return {
        "ok": True,
        "signal_date": sig_date,
        "ref_close": round(p, 2),
        "ref_close_raw": p,
        "atr14_pct": atr14_pct,
        "idx_ma20_gap": idx_ma20_gap,
        "market_regime": ("idx_above_ma20" if (idx_ma20_gap is not None and idx_ma20_gap >= 0.0) else ("idx_below_ma20" if idx_ma20_gap is not None else "unknown")),
        "feature_mode": feature_mode,
        "missing_features": missing_features,
        "vector_17": vec17,
        "vector_18": vec18,
        "vector": vec18 if vec18 is not None else vec17,
        "index_features_used": idx_used,
        "breadth_known": breadth_val is not None,
        "breadth_meta": breadth_meta,
    }


def _select_completed_as_of_date(bars: list[dict], now_bj: dt.datetime) -> str | None:
    """Strictly exclude today's unclosed daily bar before 15:05 Beijing time."""
    today = now_bj.date().isoformat()
    allow_today = (now_bj.hour, now_bj.minute) >= (15, 5)
    dates = [
        str(b.get("date") or "")[:10]
        for b in (bars or [])
        if not b.get("is_demo") and b.get("confirmed_close") is not False and float(b.get("close") or 0) > 0
    ]
    valid = [d for d in dates if d and (d <= today if allow_today else d < today)]
    return max(valid) if valid else None


def expected_latest_completed_trading_day(now_bj: dt.datetime | None = None) -> str:
    """Authoritative latest CN trading day whose 15:00 close is already completed as of `now_bj`."""
    ref_now = _bj_now(now_bj)
    today = ref_now.date().isoformat()
    if ledger.trading(today) and (ref_now.hour, ref_now.minute) >= (15, 5):
        return today
    d = ref_now.date() - dt.timedelta(days=1)
    for _ in range(30):
        ds = d.isoformat()
        if ledger.trading(ds):
            return ds
        d -= dt.timedelta(days=1)
    return today


def predict_parallel_t1_t3(
    code: str,
    stock_bars: list[dict],
    *,
    index_bars: list[dict] | None = None,
    as_of_date: str | None = None,
    mkt_up_ratio: float | None = None,
    auto_compute_breadth: bool = True,
    sector: str = "",
    stock_name: str = "",
    now_bj: dt.datetime | None = None,
    clock_fn: Any = None,
    model_dir: Path | None = None,
    persist_frozen: bool = True,
    read_existing_frozen: bool | None = None,
    run_mode: str = "live",
    use_online_rolling_conformal: bool = True,
    enforce_fresh_daily: bool = False,
    price_basis: str | None = None,
    price_basis_source: str | None = None,
    price_basis_evidence: str | None = None,
    corporate_action_flag: bool = False,
    # Legacy kwargs retained for signature compatibility ONLY — never used to fake intraday re-anchoring!
    ref_price_override: float | None = None,
    anchor_trading_day: str | None = None,
) -> dict[str, Any]:
    """Run baseline + verified daily close models with strict v1.10.4.3/v1.10.4.5 time admissibility,
    per-forecast actual generation/freeze timestamps, traceable raw price-basis provenance guard, and paired fixed+rolling bands.

    - Official freeze window: [signal_date 15:05:00, next_trading_day(signal_date) 09:25:00) Beijing time.
    - Actual `generated_at` and `frozen_at` are sampled via live `clock_fn` per forecast (never substituting batch start time),
      and time admissibility is RE-CHECKED immediately before SQLite INSERT (handling 09:24->09:26 and 14:59->15:01 crossings!).
    - Rejects qfq/hfq/mixed/unknown AND unverified bare `raw_unadjusted` input bars (`reason_code='unverified_basis_source'`).
    - When `persist_frozen=False` and `read_existing_frozen=True` (e.g. holding observation panel), returns already-frozen
      DB predictions first and NEVER writes extra official forecasts to SQLite on refresh!
    """
    from . import market_data as _md

    def _sample_clock() -> dt.datetime:
        if callable(clock_fn):
            return _bj_now(clock_fn())
        if now_bj is None:
            return _bj_now(None)
        return _bj_now(now_bj)

    ref_now = _sample_clock()
    c6 = db.valid_code(code)
    bundle = load_model_bundle(model_dir)
    if not bundle.get("available"):
        return {
            "ok": False,
            "code": c6,
            "reason_code": "model_inactive",
            "reason": bundle.get("reason", "模型包未就绪"),
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
            "new_frozen_count": 0,
            "reused_frozen_count": 0,
            "expired_rejected_count": 0,
            "late_forecast_count": 0,
            "write_failed_count": 0,
        }

    # Item 2 / v1.10.4.4 / v1.10.4.5 Item 1: Strict traceable raw provenance guard on prediction inputs!
    # NEVER trusts bare `raw_unadjusted` without a verified raw source (`tencent_day_raw`/`sina_day_raw`/`exchange_raw_official`)!
    prov = _md.assess_bars_raw_provenance(stock_bars)
    if not prov["verified"]:
        # Allow explicit caller-supplied verified raw source ONLY if bars themselves didn't declare a conflicting/unverified basis/source
        explicit_pb = _md.normalize_price_basis(price_basis, default=_md.PRICE_BASIS_UNKNOWN)
        explicit_src = str(price_basis_source or "").strip()
        if (
            explicit_pb == _md.PRICE_BASIS_RAW
            and explicit_src in _md.VERIFIED_RAW_SOURCES
            and prov["status"] == "unknown_basis"
            and all(("price_basis" not in b and "adjust" not in b and "source" not in b) for b in (stock_bars or []) if isinstance(b, dict))
        ):
            prov = {
                "verified": True,
                "status": "verified_raw",
                "price_basis": _md.PRICE_BASIS_RAW,
                "primary_source": explicit_src,
                "verified_sources": [explicit_src],
                "unverified_sources": [],
                "confirmed_close_present": True,
                "evidence": str(price_basis_evidence or f"verified_raw_source:{explicit_src}|bars={len(stock_bars or [])}"),
                "reason": "",
            }
    if not prov["verified"]:
        st_p = prov["status"]
        rc_b = (
            "unknown_price_basis" if st_p == "unknown_basis"
            else ("unverified_basis_source" if st_p == "unverified_basis_source" else "basis_mismatch")
        )
        return {
            "ok": False,
            "code": c6,
            "reason_code": rc_b,
            "reason": prov["reason"] or f"输入日线价格口径未证实({prov['price_basis']})，日线预测仅允许有可追溯来源的原始未复权口径",
            "price_basis": prov["price_basis"],
            "price_basis_source": "",
            "price_basis_evidence": "",
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
            "new_frozen_count": 0,
            "reused_frozen_count": 0,
            "expired_rejected_count": 0,
            "late_forecast_count": 0,
            "write_failed_count": 0,
        }
    input_basis = prov["price_basis"]
    input_basis_source = str(price_basis_source or prov["primary_source"]).strip() or prov["primary_source"]
    input_basis_evidence = str(price_basis_evidence or prov["evidence"]).strip() or prov["evidence"]

    eff_as_of = as_of_date or _select_completed_as_of_date(stock_bars, ref_now)
    feat = extract_causal_daily_features(
        stock_bars,
        index_bars=index_bars,
        as_of_date=eff_as_of,
        mkt_up_ratio=mkt_up_ratio,
        auto_compute_breadth=auto_compute_breadth,
        now_bj=ref_now,
    )
    if not feat.get("ok"):
        return {
            "ok": False,
            "code": c6,
            "reason_code": feat.get("reason_code", "insufficient_data"),
            "reason": feat.get("reason", "特征提取失败"),
            "price_basis": input_basis,
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
            "new_frozen_count": 0,
            "reused_frozen_count": 0,
            "expired_rejected_count": 0,
            "late_forecast_count": 0,
            "write_failed_count": 0,
        }

    sig_date = feat["signal_date"]
    exp_latest = expected_latest_completed_trading_day(ref_now)
    if enforce_fresh_daily and run_mode == "live" and sig_date < exp_latest:
        return {
            "ok": False,
            "code": c6,
            "reason_code": "stale_data",
            "reason": f"本地日线已过期（最新 {sig_date} < 应完成交易日 {exp_latest}），拒绝冒充今日最新预测",
            "signal_date": sig_date,
            "expected_latest_date": exp_latest,
            "price_basis": input_basis,
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
            "new_frozen_count": 0,
            "reused_frozen_count": 0,
            "expired_rejected_count": 0,
            "late_forecast_count": 0,
            "write_failed_count": 0,
        }

    manifest = bundle["manifest"]
    jw = bundle["json_weights"]
    pkl = bundle.get("pkl_bundle")
    is_v11041 = bundle.get("format") == "v11041"
    p0 = float(feat["ref_close_raw"])
    p0_2 = round(p0, 2)
    info_cutoff = f"{sig_date} 15:00:00"
    anchor_time = info_cutoff
    model_avail_at = str(manifest.get("model_available_at") or manifest.get("trained_at") or "")
    f_mode = feat["feature_mode"]
    atr_eff = max(float(feat["atr14_pct"]), 0.005)
    vol_cuts = jw.get("vol_cuts")
    vol_bucket = _vol_bucket_label(atr_eff, vol_cuts)
    price_tier = _price_tier_label(p0)
    regime = feat["market_regime"]
    lim_pct = _price_limit_pct(c6, stock_name)

    if is_v11041:
        if f_mode == "full_18f":
            mode_key = "18f"
            x_raw = feat["vector_18"]
            feat_ver = manifest.get("feature_version", "v11041-causal-daily-18f")
        elif f_mode == "degraded_17f_nobreadth":
            mode_key = "17f"
            x_raw = feat["vector_17"]
            feat_ver = manifest.get("feature_version_degraded", "v11041-causal-daily-17f-nobreadth")
        else:
            mode_key = "baseline_only"
            x_raw = None
            feat_ver = "baseline_only_no_index"
    else:
        mode_key = "legacy_18f" if f_mode == "full_18f" else "baseline_only"
        x_raw = feat["vector_18"] if f_mode == "full_18f" else None
        feat_ver = manifest.get("feature_version", "v1104-causal-daily-18f")

    fp_raw = f"{c6}|{sig_date}|{feat_ver}|" + (",".join(f"{x:.6f}" for x in x_raw) if x_raw else "baseline")
    input_fp = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:16]

    future_dates: dict[int, str | None] = {}
    cursor = sig_date
    for h_num in (1, 2, 3):
        cursor = ledger.next_day(cursor) if cursor and ledger.trading(cursor) else None
        future_dates[h_num] = cursor

    today_str = ref_now.date().isoformat()
    runtime_errors: list[str] = []
    horizons_out: dict[str, dict[str, Any]] = {}
    to_insert: list[dict[str, Any]] = []
    bundle_ver = str(manifest.get("model_bundle_version") or "unknown")
    data_sha = str(manifest.get("data_sha256") or "")

    expired_rejected_count = 0
    late_forecast_count = 0
    last_gen_at = ref_now.strftime("%Y-%m-%d %H:%M:%S")
    last_frozen_at = ""

    # Pre-load any already-frozen records for this (code, info_cutoff, model_version) so we NEVER re-create expired rows,
    # while still honestly returning legitimately pre-frozen rows (e.g. frozen at 09:15, viewed at 14:30)!
    existing_frozen: dict[tuple[str, str, str], dict] = {}
    should_read_frozen = bool(persist_frozen) if read_existing_frozen is None else bool(read_existing_frozen)
    if should_read_frozen:
        try:
            with db.get_conn() as c:
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                    ensure_schema(c)
                    for fr in c.execute(
                        """SELECT * FROM daily_model_forecasts
                           WHERE code=? AND info_cutoff=? AND model_version=?""",
                        (c6, info_cutoff, bundle_ver),
                    ).fetchall():
                        d_fr = dict(fr)
                        existing_frozen[(d_fr["horizon"], d_fr["target_date"], d_fr["model_name"])] = d_fr
        except Exception as exc:
            err_msg = f"读取已有冻结预测失败: {type(exc).__name__}: {exc}"
            runtime_errors.append(err_msg)
            _log_forecast_error(c6, err_msg, ref_now)

    reused_frozen_count = 0
    _REJECT_CLASSES = ("expired_target", "invalid_clock", "pre_freeze_unconfirmed", "pre_model_available")

    for h_key, h_num, tgt_time in (
        ("T+1_open", 1, "09:30"),
        ("T+1_close", 1, "15:00"),
        ("T+2_close", 2, "15:00"),
        ("T+3_close", 3, "15:00"),
    ):
        tgt_date = future_dates.get(h_num) or ""
        if not tgt_date:
            continue

        if is_v11041:
            h_jw = (jw.get(f"models_{'18f' if mode_key == '18f' else '17f'}") or {}).get(h_key)
        else:
            h_jw = (jw.get("horizons") or {}).get(h_key)
        if not h_jw:
            continue

        preds_logr: dict[str, float] = {"naive_persistence": 0.0}
        if x_raw is not None and mode_key != "baseline_only":
            means = h_jw["scaler_mean"]
            scales = h_jw["scaler_scale"]
            x_std = [(xi - mi) / max(si, 1e-8) for xi, mi, si in zip(x_raw, means, scales)]
            ridge_est = float(h_jw["ridge_intercept"]) + sum(w * z for w, z in zip(h_jw["ridge_coef"], x_std))
            preds_logr["ridge"] = max(-0.30, min(0.30, ridge_est))

            if pkl is not None:
                m_map = (pkl.get(f"models_{mode_key}") or {}).get(h_key) if is_v11041 else (pkl.get("models") or {}).get(h_key)
                if m_map:
                    try:
                        import numpy as np
                        x_arr = np.array([x_raw if is_v11041 else x_std], dtype=np.float64)
                        for src_name, out_name in (
                            ("GBR_L1", "gbr_l1"),
                            ("LightGBM_L1", "lightgbm_l1"),
                            ("quantile_gbr", "gbr_l1"),
                            ("lightgbm", "lightgbm_l1"),
                        ):
                            if src_name in m_map:
                                est = float(m_map[src_name].predict(x_arr)[0])
                                if not math.isfinite(est):
                                    raise ValueError(f"{src_name} 输出非有限值")
                                preds_logr[out_name] = max(-0.30, min(0.30, est))
                    except Exception as exc:
                        err_msg = f"{h_key} 树模型推断异常: {type(exc).__name__}: {exc}"
                        runtime_errors.append(err_msg)
                        _log_forecast_error(c6, err_msg, ref_now)

        # Sample actual generation completion timestamp for this horizon (never stale batch start time!)
        gen_now = _sample_clock()
        gen_at = gen_now.strftime("%Y-%m-%d %H:%M:%S")
        last_gen_at = gen_at
        rec_class, fwd_elig, time_reason = classify_forecast_timeliness(
            sig_date, gen_now, tgt_date, tgt_time,
            run_mode=run_mode, horizon=h_key, info_cutoff=info_cutoff,
            model_available_at=model_avail_at,
        )

        bands_dict = h_jw.get("bands") or h_jw.get("cal_bands") or {}
        lim_up = round(p0 * ((1.0 + lim_pct) ** h_num), 2)
        lim_dn = max(0.01, round(p0 * ((1.0 - lim_pct) ** h_num), 2))
        scale_h = math.sqrt(float(h_num))

        m_out: dict[str, dict[str, Any]] = {}
        horizon_rejected: list[str] = []

        for m_name, logr in preds_logr.items():
            # 1. If ALREADY validly frozen in DB, ALWAYS return the exact frozen DB record (never overwrite or re-create)!
            ex = existing_frozen.get((h_key, tgt_date, m_name))
            if ex is not None:
                reused_frozen_count += 1
                rf_p = float(ex["ref_price"])
                pr_p = float(ex["pred_price"])
                m_out[m_name] = {
                    "prediction_id": ex["prediction_id"],
                    "model_name": m_name,
                    "model_version": ex["model_version"],
                    "feature_version": ex["feature_version"],
                    "feature_mode": ex["feature_mode"],
                    "protocol_version": ex.get("protocol_version") or FORWARD_PROTOCOL_VERSION,
                    "price_basis": ex.get("price_basis") or _md.PRICE_BASIS_UNKNOWN,
                    "price_basis_source": ex.get("price_basis_source") or "",
                    "price_basis_evidence": ex.get("price_basis_evidence") or "",
                    "model_status": ex["model_status"],
                    "generated_at": ex["generated_at"],
                    "frozen_at": ex.get("frozen_at") or ex["generated_at"],
                    "info_cutoff": ex["info_cutoff"],
                    "data_source_date": ex["data_source_date"],
                    "anchor_time": ex["anchor_time"],
                    "target_date": ex["target_date"],
                    "target_time": ex["target_time"],
                    "ref_price": rf_p,
                    "pred_price": pr_p,
                    "pred_chg_pct": round((pr_p / rf_p - 1.0) * 100.0, 2) if rf_p > 0 else 0.0,
                    "low80": float(ex["pred_low80"]),
                    "high80": float(ex["pred_high80"]),
                    "low90": float(ex["pred_low90"]),
                    "high90": float(ex["pred_high90"]),
                    "fixed_low80": float(ex["fixed_low80"]) if ex.get("fixed_low80") is not None else float(ex["pred_low80"]),
                    "fixed_high80": float(ex["fixed_high80"]) if ex.get("fixed_high80") is not None else float(ex["pred_high80"]),
                    "band_method": ex["band_method"],
                    "calibration_cutoff": ex.get("calibration_cutoff") or "",
                    "calibration_sample_n": int(ex.get("calibration_sample_n") or 0),
                    "calibration_days": int(ex.get("calibration_days") or 0),
                    "calibration_version": ex.get("calibration_version") or "",
                    "record_class": ex.get("record_class") or "official_forward",
                    "forward_eligible": bool(ex.get("forward_eligible", 1)),
                    "verify_status": ex["verify_status"],
                    "actual_price": ex.get("actual_price"),
                    "abs_error": ex.get("abs_error"),
                    "verified_at": ex.get("verified_at"),
                    "frozen_from_db": True,
                }
                continue

            # 2. Item 1 HARD GATE: Expired target / pre-15:05 / invalid clock / pre-model-available -> REJECT!
            if rec_class in _REJECT_CLASSES:
                expired_rejected_count += 1
                horizon_rejected.append(f"{m_name}: {time_reason}")
                continue

            if rec_class == "late_forecast":
                late_forecast_count += 1

            px = max(lim_dn, min(lim_up, round(p0 * math.exp(logr), 2)))
            b_key_candidates = {
                "naive_persistence": ("Persistence", "naive_persistence"),
                "ridge": ("Ridge", "ridge"),
                "gbr_l1": ("GBR_L1", "quantile_gbr"),
                "lightgbm_l1": ("LightGBM_L1", "lightgbm"),
            }.get(m_name, (m_name,))
            b_cfg = next((bands_dict[k] for k in b_key_candidates if k in bands_dict), {})

            # Always compute FIXED conformal baseline FIRST (retained side-by-side even when rolling is active!)
            if "vol_norm_k80" in b_cfg and "vol_norm_k90" in b_cfg:
                fq80_log = float(b_cfg["vol_norm_k80"]) * atr_eff * float(b_cfg.get("scale_h", scale_h))
                fq90_log = float(b_cfg["vol_norm_k90"]) * atr_eff * float(b_cfg.get("scale_h", scale_h))
                fixed_method = "vol_normalized_conformal"
                fixed_cal_cutoff = "2025-12-26"
                fixed_cal_n = 24000
                fixed_cal_days = 55
                fixed_cal_ver = "v11041-fixed-volnorm"
            elif "q80_log" in b_cfg:
                fq80_log = float(b_cfg["q80_log"])
                fq90_log = float(b_cfg.get("q90_log", fq80_log * 1.3))
                fixed_method = "global_split_conformal"
                fixed_cal_cutoff = "2025-12-26"
                fixed_cal_n = 24000
                fixed_cal_days = 55
                fixed_cal_ver = "v11041-fixed-global"
            else:
                fq80_log = float(b_cfg.get("band80", 0.03 * scale_h))
                fq90_log = float(b_cfg.get("band90", 0.05 * scale_h))
                fixed_method = "legacy_split_conformal"
                fixed_cal_cutoff = "2025-12-26"
                fixed_cal_n = 0
                fixed_cal_days = 0
                fixed_cal_ver = "v1104-legacy"

            fixed_lo80 = max(lim_dn, math.floor(p0 * math.exp(logr - fq80_log) * 100.0 + 1e-9) / 100.0)
            fixed_hi80 = min(lim_up, math.ceil(p0 * math.exp(logr + fq80_log) * 100.0 - 1e-9) / 100.0)
            fixed_lo90 = max(lim_dn, math.floor(p0 * math.exp(logr - fq90_log) * 100.0 + 1e-9) / 100.0)
            fixed_hi90 = min(lim_up, math.ceil(p0 * math.exp(logr + fq90_log) * 100.0 - 1e-9) / 100.0)

            # Item 4: Strictly isolated online causal rolling conformal (>= 40 valid days for THIS exact model)
            rc_cal = (
                _compute_causal_rolling_conformal_k(
                    h_key, m_name, sig_date, h_num,
                    model_version=bundle_ver,
                    feature_mode=f_mode,
                    protocol_version=FORWARD_PROTOCOL_VERSION,
                    current_freeze_at=gen_now,
                )
                if (use_online_rolling_conformal and run_mode == "live")
                else None
            )
            if rc_cal is not None:
                q80_log = float(rc_cal["k80"]) * atr_eff * scale_h
                q90_log = float(rc_cal["k90"]) * atr_eff * scale_h
                band_method = rc_cal["band_method"]
                cal_cutoff = rc_cal["calibration_cutoff"]
                cal_n = int(rc_cal["calibration_sample_n"])
                cal_days = int(rc_cal["calibration_days"])
                cal_ver = rc_cal["calibration_version"]
                lo80 = max(lim_dn, math.floor(p0 * math.exp(logr - q80_log) * 100.0 + 1e-9) / 100.0)
                hi80 = min(lim_up, math.ceil(p0 * math.exp(logr + q80_log) * 100.0 - 1e-9) / 100.0)
                lo90 = max(lim_dn, math.floor(p0 * math.exp(logr - q90_log) * 100.0 + 1e-9) / 100.0)
                hi90 = min(lim_up, math.ceil(p0 * math.exp(logr + q90_log) * 100.0 - 1e-9) / 100.0)
            else:
                band_method = fixed_method
                cal_cutoff = fixed_cal_cutoff
                cal_n = fixed_cal_n
                cal_days = fixed_cal_days
                cal_ver = fixed_cal_ver
                lo80, hi80, lo90, hi90 = fixed_lo80, fixed_hi80, fixed_lo90, fixed_hi90

            st = "baseline" if m_name == "naive_persistence" else (
                "degraded_17f_research" if f_mode == "degraded_17f_nobreadth" else "experimental_research"
            )
            audit_st = "clean" if fwd_elig else f"excluded_{rec_class}"
            pred_id = f"{c6}:{sig_date}:{h_key}:{tgt_date}:{m_name}:{uuid.uuid4().hex[:8]}"
            m_out[m_name] = {
                "prediction_id": pred_id,
                "model_name": m_name,
                "model_version": bundle_ver,
                "feature_version": feat_ver,
                "feature_mode": f_mode,
                "protocol_version": FORWARD_PROTOCOL_VERSION,
                "price_basis": input_basis,
                "model_status": st,
                "generated_at": gen_at,
                "frozen_at": gen_at,
                "info_cutoff": info_cutoff,
                "data_source_date": sig_date,
                "anchor_time": anchor_time,
                "target_date": tgt_date,
                "target_time": tgt_time,
                "ref_price": p0_2,
                "pred_price": px,
                "pred_chg_pct": round((px / p0 - 1.0) * 100.0, 2),
                "low80": lo80,
                "high80": hi80,
                "low90": lo90,
                "high90": hi90,
                "fixed_low80": fixed_lo80,
                "fixed_high80": fixed_hi80,
                "fixed_low90": fixed_lo90,
                "fixed_high90": fixed_hi90,
                "band_method": band_method,
                "calibration_cutoff": cal_cutoff,
                "calibration_sample_n": cal_n,
                "calibration_days": cal_days,
                "calibration_version": cal_ver,
                "price_basis_source": input_basis_source,
                "price_basis_evidence": input_basis_evidence,
                "record_class": rec_class,
                "forward_eligible": fwd_elig,
                "audit_status": audit_st,
                "audit_reason": time_reason,
                "verify_status": "pending",
                "frozen_from_db": False,
            }
            if persist_frozen:
                to_insert.append({
                    "pred_id": pred_id, "c6": c6, "gen_at": gen_at, "info_cutoff": info_cutoff,
                    "sig_date": sig_date, "anchor_time": anchor_time, "tgt_date": tgt_date, "tgt_time": tgt_time,
                    "h_key": h_key, "m_name": m_name, "bundle_ver": bundle_ver, "feat_ver": feat_ver,
                    "f_mode": f_mode, "protocol_version": FORWARD_PROTOCOL_VERSION,
                    "model_available_at": model_avail_at, "price_basis": input_basis,
                    "price_basis_source": input_basis_source, "price_basis_evidence": input_basis_evidence,
                    "corporate_action_flag": 1 if corporate_action_flag else 0,
                    "input_fp": input_fp, "data_sha": data_sha, "p0_2": p0_2, "px": px,
                    "lo80": lo80, "hi80": hi80, "lo90": lo90, "hi90": hi90,
                    "fixed_lo80": fixed_lo80, "fixed_hi80": fixed_hi80,
                    "fixed_lo90": fixed_lo90, "fixed_hi90": fixed_hi90,
                    "band_method": band_method, "st": st,
                    "price_tier": price_tier, "vol_bucket": vol_bucket, "regime": regime, "sector": str(sector or ""),
                    "rec_class": rec_class, "fwd_elig": fwd_elig, "audit_st": audit_st, "time_reason": time_reason,
                    "atr14_pct": round(float(feat["atr14_pct"]), 6),
                    "cal_cutoff": cal_cutoff, "cal_n": cal_n, "cal_days": cal_days, "cal_ver": cal_ver,
                })

        date_relation = "今日(尚未收盘)" if tgt_date == today_str else ("未来交易日" if tgt_date > today_str else "历史交易日")
        h_rec_class = rec_class
        h_fwd_elig = fwd_elig
        if m_out and all(bool(mv.get("frozen_from_db")) for mv in m_out.values()):
            first_mv = next(iter(m_out.values()))
            h_rec_class = str(first_mv.get("record_class") or rec_class)
            h_fwd_elig = bool(first_mv.get("forward_eligible", fwd_elig))
        horizons_out[h_key] = {
            "target_date": tgt_date,
            "target_time": tgt_time,
            "date_relation": date_relation,
            "record_class": h_rec_class,
            "forward_eligible": h_fwd_elig,
            "rejected_models": horizon_rejected,
            "models": m_out,
        }

    new_frozen_count = 0
    write_failed_count = 0
    if persist_frozen and to_insert:
        try:
            with db.get_conn() as c:
                ensure_schema(c)
                for item in to_insert:
                    # Item 1 / v1.10.4.5 Item 2 PRE-WRITE RE-CHECK: Sample actual freeze time immediately before SQLite INSERT!
                    write_now = _sample_clock()
                    frozen_at_str = write_now.strftime("%Y-%m-%d %H:%M:%S")
                    rc_w, elig_w, reason_w = classify_forecast_timeliness(
                        item["sig_date"], write_now, item["tgt_date"], item["tgt_time"],
                        run_mode=run_mode, horizon=item["h_key"], info_cutoff=item["info_cutoff"],
                        model_available_at=item["model_available_at"],
                    )
                    hk = item["h_key"]
                    mn = item["m_name"]
                    if rc_w in _REJECT_CLASSES:
                        # Crossed target deadline (e.g. 14:59 -> 15:01) right before write: DROP without inserting!
                        expired_rejected_count += 1
                        if hk in horizons_out:
                            horizons_out[hk]["models"].pop(mn, None)
                            horizons_out[hk]["rejected_models"].append(f"{mn}: 落库前复检拦截({reason_w})")
                            if not horizons_out[hk]["models"]:
                                horizons_out[hk]["record_class"] = rc_w
                                horizons_out[hk]["forward_eligible"] = False
                        continue

                    if rc_w == "late_forecast" and item["rec_class"] != "late_forecast":
                        # Crossed 09:25 freeze deadline (e.g. 09:24 -> 09:26) right before write: reclassify late!
                        late_forecast_count += 1
                        item["rec_class"] = "late_forecast"
                        item["fwd_elig"] = False
                        item["audit_st"] = "excluded_late_forecast"
                        item["time_reason"] = f"落库前复检越过冻结窗口({frozen_at_str}): {reason_w}"
                        if hk in horizons_out:
                            horizons_out[hk]["record_class"] = "late_forecast"
                            horizons_out[hk]["forward_eligible"] = False
                            if mn in horizons_out[hk]["models"]:
                                horizons_out[hk]["models"][mn].update({
                                    "record_class": "late_forecast",
                                    "forward_eligible": False,
                                    "audit_status": "excluded_late_forecast",
                                    "audit_reason": item["time_reason"],
                                    "frozen_at": frozen_at_str,
                                })

                    last_frozen_at = frozen_at_str
                    rc_ins = c.execute(
                        """INSERT OR IGNORE INTO daily_model_forecasts
                           (prediction_id, code, generated_at, frozen_at, info_cutoff, data_source_date, anchor_time,
                            target_date, target_time, horizon, model_name, model_version, feature_version,
                            feature_mode, protocol_version, model_available_at,
                            price_basis, price_basis_source, price_basis_evidence, corporate_action_flag,
                            input_fingerprint, data_sha256, ref_price, pred_price,
                            pred_low80, pred_high80, pred_low90, pred_high90,
                            fixed_low80, fixed_high80, fixed_low90, fixed_high90,
                            band_method, model_status,
                            price_tier, vol_bucket, market_regime, sector,
                            record_class, forward_eligible, audit_status, audit_reason,
                            atr14_pct, calibration_cutoff, calibration_sample_n, calibration_days, calibration_version)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            item["pred_id"], item["c6"], item["gen_at"], frozen_at_str,
                            item["info_cutoff"], item["sig_date"], item["anchor_time"],
                            item["tgt_date"], item["tgt_time"], item["h_key"], item["m_name"],
                            item["bundle_ver"], item["feat_ver"], item["f_mode"],
                            item["protocol_version"], item["model_available_at"],
                            item["price_basis"], item["price_basis_source"], item["price_basis_evidence"],
                            item["corporate_action_flag"],
                            item["input_fp"], item["data_sha"], item["p0_2"], item["px"],
                            item["lo80"], item["hi80"], item["lo90"], item["hi90"],
                            item["fixed_lo80"], item["fixed_hi80"], item["fixed_lo90"], item["fixed_hi90"],
                            item["band_method"], item["st"],
                            item["price_tier"], item["vol_bucket"], item["regime"], item["sector"],
                            item["rec_class"], 1 if item["fwd_elig"] else 0, item["audit_st"], item["time_reason"],
                            item["atr14_pct"], item["cal_cutoff"], item["cal_n"], item["cal_days"], item["cal_ver"],
                        ),
                    ).rowcount
                    if rc_ins == 1:
                        new_frozen_count += 1
                        if item["rec_class"] == "late_forecast":
                            c.execute(
                                "INSERT OR IGNORE INTO daily_forecast_audit(prediction_id, audit_status, reason, audited_at) VALUES (?,?,?,?)",
                                (item["pred_id"], "excluded_late_forecast", item["time_reason"], frozen_at_str),
                            )
                    else:
                        reused_frozen_count += 1
                # Read back exact frozen rows so UI ALWAYS matches DB!
                frozen_rows = c.execute(
                    """SELECT * FROM daily_model_forecasts
                       WHERE code=? AND info_cutoff=? AND model_version=?""",
                    (c6, info_cutoff, bundle_ver),
                ).fetchall()
            for fr in frozen_rows:
                hk = fr["horizon"]
                mn = fr["model_name"]
                if hk in horizons_out and mn in horizons_out[hk]["models"]:
                    rf_p = float(fr["ref_price"])
                    pr_p = float(fr["pred_price"])
                    horizons_out[hk]["models"][mn].update({
                        "prediction_id": fr["prediction_id"],
                        "generated_at": fr["generated_at"],
                        "frozen_at": fr["frozen_at"] or fr["generated_at"],
                        "feature_version": fr["feature_version"],
                        "feature_mode": fr["feature_mode"],
                        "protocol_version": fr["protocol_version"] or FORWARD_PROTOCOL_VERSION,
                        "price_basis": fr["price_basis"] or _md.PRICE_BASIS_UNKNOWN,
                        "price_basis_source": fr["price_basis_source"] if "price_basis_source" in fr.keys() else "",
                        "price_basis_evidence": fr["price_basis_evidence"] if "price_basis_evidence" in fr.keys() else "",
                        "ref_price": rf_p,
                        "pred_price": pr_p,
                        "pred_chg_pct": round((pr_p / rf_p - 1.0) * 100.0, 2) if rf_p > 0 else 0.0,
                        "low80": float(fr["pred_low80"]),
                        "high80": float(fr["pred_high80"]),
                        "low90": float(fr["pred_low90"]),
                        "high90": float(fr["pred_high90"]),
                        "fixed_low80": float(fr["fixed_low80"]) if fr["fixed_low80"] is not None else float(fr["pred_low80"]),
                        "fixed_high80": float(fr["fixed_high80"]) if fr["fixed_high80"] is not None else float(fr["pred_high80"]),
                        "band_method": fr["band_method"],
                        "model_status": fr["model_status"],
                        "record_class": fr["record_class"],
                        "forward_eligible": bool(fr["forward_eligible"]),
                        "audit_status": fr["audit_status"],
                        "audit_reason": fr["audit_reason"],
                        "verify_status": fr["verify_status"],
                        "actual_price": fr["actual_price"],
                        "abs_error": fr["abs_error"],
                        "verified_at": fr["verified_at"],
                        "frozen_from_db": True,
                    })
        except Exception as exc:
            write_failed_count = len(to_insert)
            err_msg = f"日线模型预测冻结入库失败: {type(exc).__name__}: {exc}"
            runtime_errors.append(err_msg)
            _log_forecast_error(c6, err_msg, ref_now)

    active_now = list(dict.fromkeys(m for h in horizons_out.values() for m in h["models"].keys()))
    degradation_note = ""
    if f_mode == "baseline_only_no_index":
        degradation_note = "缺少上证指数已完成日线，已降级为现价基准（未向机器学习模型输入伪造零特征）"
    elif f_mode == "degraded_17f_nobreadth":
        degradation_note = f"缺少当日有效本地横截面广度（{feat['breadth_meta'].get('reason', '')}），已自动切换经样本外验证的17特征无广度降级模型（绝不填充默认0.50）"

    ok_flag = write_failed_count == 0
    return {
        "ok": ok_flag,
        "code": c6,
        "model_type_scope": "daily_close_only",
        "protocol_version": FORWARD_PROTOCOL_VERSION,
        "price_basis": input_basis,
        "price_basis_source": input_basis_source,
        "price_basis_evidence": input_basis_evidence,
        "persist_frozen": bool(persist_frozen),
        "read_only_mode": not bool(persist_frozen),
        "signal_date": sig_date,
        "data_source_date": sig_date,
        "info_cutoff": info_cutoff,
        "anchor_time": anchor_time,
        "generated_at": last_gen_at,
        "frozen_at": last_frozen_at or last_gen_at,
        "ref_price": p0_2,
        "price_limit_pct": lim_pct,
        "bundle_version": bundle_ver,
        "trained_at": manifest.get("trained_at"),
        "model_available_at": model_avail_at,
        "feature_version": feat_ver,
        "feature_mode": f_mode,
        "missing_features": feat["missing_features"],
        "input_fingerprint": input_fp,
        "data_sha256": data_sha,
        "breadth_meta": feat["breadth_meta"],
        "degradation_note": degradation_note,
        "active_models": active_now,
        "per_model_status": bundle.get("per_model_status") or {},
        "pkl_note": bundle.get("pkl_error", ""),
        "runtime_errors": runtime_errors,
        "new_frozen_count": new_frozen_count,
        "reused_frozen_count": reused_frozen_count,
        "expired_rejected_count": expired_rejected_count,
        "late_forecast_count": late_forecast_count,
        "write_failed_count": write_failed_count,
        "horizons": horizons_out,
        "formal_trade_allowed": False,
        "intraday_model_scope_note": "本组为日线收盘模型（预声明冻结窗口严格为收盘15:05至次一交易日09:25前；落库前复检越界并排除迟到与过期目标）。",
        "note": "基准与候选模型并行冻结留档并从数据库回读展示；保留固定共形基线与滚动共形对照；绝不自动放宽硬止损或T+1风控。",
    }


def list_pending_codes() -> list[str]:
    """Return ALL codes with pending or temporarily-missing-data daily predictions (including sold or un-starred stocks!)."""
    codes: set[str] = set()
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                for r in c.execute(
                    "SELECT DISTINCT code FROM daily_model_forecasts WHERE verify_status IN ('pending', 'missing_data_retry')"
                ):
                    codes.add(str(r[0]))
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'").fetchone():
                for r in c.execute("SELECT DISTINCT code FROM daily_model_predictions WHERE verified_at IS NULL"):
                    codes.add(str(r[0]))
    except Exception as exc:
        _log_forecast_error("", f"查询待核验预测代码失败: {exc}")
    return sorted(codes)


def get_verification_counts() -> dict[str, int]:
    """Return summary counts of pending / verified / unobservable / missing_retry / late / audited forecasts (read-only)."""
    out = {
        "pending": 0, "verified": 0, "verified_official": 0, "verified_late_excluded": 0,
        "unobservable": 0, "missing_data_retry": 0, "total": 0,
        "legacy_pending": 0, "legacy_verified": 0,
    }
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                cols = {r[1] for r in c.execute("PRAGMA table_info(daily_model_forecasts)")}
                has_rc = "record_class" in cols and "forward_eligible" in cols
                rc_expr = "record_class, forward_eligible" if has_rc else "'official_forward', 1"
                for row in c.execute(
                    f"SELECT verify_status, {rc_expr}, COUNT(*) FROM daily_model_forecasts GROUP BY 1, 2, 3"
                ):
                    st, rc, elig, cnt = row[0], row[1], int(row[2] or 0), int(row[3] or 0)
                    out["total"] += cnt
                    if st == "pending":
                        out["pending"] += cnt
                    elif st == "missing_data_retry":
                        out["missing_data_retry"] += cnt
                        out["pending"] += cnt
                    elif st == "verified":
                        out["verified"] += cnt
                        if rc == "official_forward" and elig == 1:
                            out["verified_official"] += cnt
                        else:
                            out["verified_late_excluded"] += cnt
                    else:
                        out["unobservable"] += cnt
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'").fetchone():
                row = c.execute(
                    "SELECT SUM(CASE WHEN verified_at IS NULL THEN 1 ELSE 0 END), SUM(CASE WHEN verified_at IS NOT NULL THEN 1 ELSE 0 END) FROM daily_model_predictions"
                ).fetchone()
                out["legacy_pending"] = int(row[0] or 0)
                out["legacy_verified"] = int(row[1] or 0)
    except Exception:
        pass
    return out


def verify_matured_predictions(
    code: str,
    stock_bars: list[dict],
    *,
    now_bj: dt.datetime | None = None,
    data_source_error: bool = False,
    explicit_suspended_dates: set[str] | list[str] | None = None,
    price_basis: str | None = None,
    price_basis_source: str | None = None,
) -> dict[str, int]:
    """v1.10.4.3/v1.10.4.5: Strictly verify pending predictions ONLY against confirmed raw unadjusted daily bars with traceable source.

    - Item 1: Independently audits time-admissibility AND input basis provenance on every row; non-compliant rows are
      tagged in `daily_forecast_audit` and NEVER promoted to `audit_status='clean', forward_eligible=1`.
    - Item 2: Rejects verifying against qfq/hfq/mixed/unknown OR unverified bare `raw_unadjusted` bars, flags ex-dividend /
      corporate-action days as `unobservable_corporate_action`, and persists `verify_price_basis` + `verify_price_basis_source`.
    - Item 3: Marks `unobservable_suspended` ONLY from explicit suspension evidence. Unconfirmed missing dates stay `missing_data_retry`.
    - Item 4: Scores BOTH active conformal band and paired fixed conformal baseline (`fixed_in_80/90`, `fixed_interval_score_80`).
    """
    from . import market_data as _md

    ref_now = _bj_now(now_bj)
    today = ref_now.date().isoformat()
    after_close = (ref_now.hour, ref_now.minute) >= (15, 5)
    after_open = (ref_now.hour, ref_now.minute) >= (9, 31)
    c6 = db.valid_code(code)
    now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")

    # Item 2 / v1.10.4.4 / v1.10.4.5 Item 1: Verify traceable raw provenance on non-suspension verification bars BEFORE verifying!
    non_susp_bars = [
        b for b in (stock_bars or [])
        if isinstance(b, dict) and not b.get("suspended") and not b.get("suspension_placeholder")
    ]
    prov_v = _md.assess_bars_raw_provenance(non_susp_bars or (stock_bars or []))
    if not prov_v["verified"]:
        explicit_vb = _md.normalize_price_basis(price_basis, default=_md.PRICE_BASIS_UNKNOWN)
        explicit_vsrc = str(price_basis_source or "").strip()
        if (
            explicit_vb == _md.PRICE_BASIS_RAW
            and explicit_vsrc in _md.VERIFIED_RAW_SOURCES
            and prov_v["status"] == "unknown_basis"
            and all(("price_basis" not in b and "adjust" not in b and "source" not in b) for b in (non_susp_bars or []) if isinstance(b, dict))
        ):
            prov_v = {
                "verified": True,
                "status": "verified_raw",
                "price_basis": _md.PRICE_BASIS_RAW,
                "primary_source": explicit_vsrc,
                "reason": "",
            }

    verify_basis = prov_v["price_basis"]
    verify_source = str(price_basis_source or prov_v.get("primary_source") or "").strip() or str(prov_v.get("primary_source") or "")
    if not prov_v["verified"] and prov_v["status"] != "empty_bars":
        rejected_n = 0
        with db.get_conn() as c:
            ensure_schema(c)
            rows = c.execute(
                """SELECT prediction_id, horizon, target_date, verify_status
                   FROM daily_model_forecasts
                   WHERE code=? AND verify_status IN ('pending', 'missing_data_retry')""",
                (c6,),
            ).fetchall()
            for r in rows:
                td = str(r["target_date"])
                is_open_h = r["horizon"] == "T+1_open"
                if td > today or (td == today and ((is_open_h and not after_open) or (not is_open_h and not after_close))):
                    continue
                c.execute(
                    """UPDATE daily_model_forecasts
                       SET verify_status='missing_data_retry',
                           verify_price_basis=?,
                           verify_note=?
                       WHERE prediction_id=?""",
                    (
                        verify_basis if prov_v["status"] != "unverified_basis_source" else "unverified_raw_source",
                        prov_v.get("reason") or f"核验行情口径未证实({verify_basis})，核验实际开盘与收盘价必须使用可追溯的原始未复权价格，已拒绝核验等待原始日线",
                        r["prediction_id"],
                    ),
                )
                rejected_n += 1
        return {
            "verified": 0, "verified_official": 0, "unobservable": 0, "corporate_action": 0,
            "missing_data_retry": rejected_n, "basis_mismatch_rejected": rejected_n,
            "audited_excluded": 0, "legacy_verified": 0,
        }

    by_date: dict[str, dict] = {}
    suspended_dates: set[str] = {str(d)[:10] for d in (explicit_suspended_dates or []) if str(d).strip()}
    corporate_action_dates: set[str] = set()
    _RELIABLE_SUSP_SOURCES = {"tencent_day_raw", "exchange_status", "official_placeholder"}

    for b in stock_bars or []:
        if b.get("is_demo") or b.get("confirmed_close") is False:
            continue
        d = str(b.get("date") or "")[:10]
        if not d:
            continue
        if b.get("ex_dividend") or b.get("corporate_action"):
            corporate_action_dates.add(d)
        # Item 3: Reliable suspension evidence ONLY (explicit flag or verified suspension placeholder)
        is_explicit_susp = bool(b.get("suspended") is True or b.get("suspension_placeholder") is True)
        is_reliable_zero_vol = (
            b.get("volume") is not None
            and float(b.get("volume") or 0) <= 0
            and str(b.get("source") or "") in _RELIABLE_SUSP_SOURCES
        )
        if is_explicit_susp or is_reliable_zero_vol:
            suspended_dates.add(d)
            continue
        if b.get("volume") is not None and float(b.get("volume") or 0) <= 0:
            # Unconfirmed zero-volume bar from unverified source: do NOT treat as confirmed suspension or valid trade
            continue
        if float(b.get("close") or 0) <= 0:
            continue
        by_date[d] = b

    if not by_date and not suspended_dates and not corporate_action_dates:
        return {
            "verified": 0, "verified_official": 0, "unobservable": 0, "corporate_action": 0,
            "missing_data_retry": 0, "basis_mismatch_rejected": 0,
            "audited_excluded": 0, "legacy_verified": 0,
        }

    verified = 0
    verified_official = 0
    unobs = 0
    corp_act_n = 0
    missing_retry = 0
    audited_excluded = 0
    legacy_verified = 0

    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            """SELECT prediction_id, horizon, data_source_date, generated_at, frozen_at, info_cutoff,
                      target_date, target_time, model_available_at,
                      price_basis, price_basis_source, price_basis_evidence,
                      verify_price_basis, verify_price_basis_source,
                      ref_price, pred_price, pred_low80, pred_high80, pred_low90, pred_high90,
                      fixed_low80, fixed_high80, fixed_low90, fixed_high90,
                      record_class, forward_eligible, verify_status
               FROM daily_model_forecasts
               WHERE code=? AND verify_status IN ('pending', 'missing_data_retry')""",
            (c6,),
        ).fetchall()
        for r in rows:
            td = str(r["target_date"])
            is_open_h = r["horizon"] == "T+1_open"

            # Independent Item 1 time-admissibility AND basis-provenance check at verification entry!
            rc_saved = str(r["record_class"] or "official_forward")
            run_m = "research_backfill" if rc_saved == "research_backfill" else "live"
            eff_ts = _row_effective_freeze_ts(r)
            rc_chk, elig_chk, time_reason = classify_forecast_timeliness(
                str(r["data_source_date"]), eff_ts,
                td, str(r["target_time"]),
                run_mode=run_m,
                horizon=str(r["horizon"] or "") or None,
                info_cutoff=str(r["info_cutoff"] or "") or None,
                model_available_at=str(r["model_available_at"] or "") or None,
            )
            unver_in, unver_in_reason = _is_basis_unverified(r, check_verify_source=False)
            if not elig_chk:
                c.execute(
                    "INSERT OR IGNORE INTO daily_forecast_audit(prediction_id, audit_status, reason, audited_at) VALUES (?,?,?,?)",
                    (r["prediction_id"], f"excluded_{rc_chk}", time_reason, now_str),
                )
                audited_excluded += 1
            elif unver_in:
                c.execute(
                    "INSERT OR IGNORE INTO daily_forecast_audit(prediction_id, audit_status, reason, audited_at) VALUES (?,?,?,?)",
                    (r["prediction_id"], "pending_audit_unverified_basis", unver_in_reason, now_str),
                )
                audited_excluded += 1

            # Never verify against an unclosed trading day!
            if td > today:
                continue
            if td == today:
                if is_open_h and not after_open:
                    continue
                if (not is_open_h) and not after_close:
                    continue

            # Item 2: Explicit ex-dividend / split / corporate-action day -> mark auditable, never silently distort error
            if td in corporate_action_dates:
                c.execute(
                    """UPDATE daily_model_forecasts
                       SET verify_status='unobservable_corporate_action', verified_at=?,
                           verify_price_basis=?, verify_price_basis_source=?, corporate_action_flag=1,
                           verify_note='目标交易日发生除权除息/拆股事件，原始价格不连续，已标记不可直接核验并保留审计'
                       WHERE prediction_id=?""",
                    (now_str, verify_basis, verify_source, r["prediction_id"]),
                )
                corp_act_n += 1
                unobs += 1
                continue

            b = by_date.get(td)
            if (td in suspended_dates) or not b:
                # Item 3: Mark unobservable_suspended ONLY on explicit confirmed suspension evidence!
                # Missing target_date (even if later bars exist!) MUST stay missing_data_retry!
                if td in suspended_dates:
                    c.execute(
                        """UPDATE daily_model_forecasts
                           SET verify_status='unobservable_suspended', verified_at=?,
                               verify_price_basis=?, verify_price_basis_source=?,
                               verify_note='目标交易日存在明确停牌证据或可靠停牌占位，标记不可核验，绝不顺延冒充'
                           WHERE prediction_id=?""",
                        (now_str, verify_basis, verify_source, r["prediction_id"]),
                    )
                    unobs += 1
                elif r["verify_status"] != "missing_data_retry":
                    c.execute(
                        """UPDATE daily_model_forecasts
                           SET verify_status='missing_data_retry',
                               verify_note='目标交易日真实日线缺失且无明确停牌证据，保留 missing_data_retry 待补齐后自动核验'
                           WHERE prediction_id=?""",
                        (r["prediction_id"],),
                    )
                    missing_retry += 1
                continue

            act = float(b["open"] if is_open_h else b["close"])
            if not (math.isfinite(act) and act > 0):
                continue
            pred_p = float(r["pred_price"])
            ref_p = float(r["ref_price"])
            lo80, hi80 = float(r["pred_low80"]), float(r["pred_high80"])
            lo90, hi90 = float(r["pred_low90"]), float(r["pred_high90"])
            flo80 = float(r["fixed_low80"]) if r["fixed_low80"] is not None else lo80
            fhi80 = float(r["fixed_high80"]) if r["fixed_high80"] is not None else hi80
            flo90 = float(r["fixed_low90"]) if r["fixed_low90"] is not None else lo90
            fhi90 = float(r["fixed_high90"]) if r["fixed_high90"] is not None else hi90

            err = round(abs(pred_p - act), 6)
            sq = round((pred_p - act) ** 2, 8)
            in80 = 1 if lo80 <= act <= hi80 else 0
            in90 = 1 if lo90 <= act <= hi90 else 0
            is80 = round((hi80 - lo80) + (2.0 / 0.20) * max(lo80 - act, 0.0) + (2.0 / 0.20) * max(act - hi80, 0.0), 6)
            fin80 = 1 if flo80 <= act <= fhi80 else 0
            fin90 = 1 if flo90 <= act <= fhi90 else 0
            fis80 = round((fhi80 - flo80) + (2.0 / 0.20) * max(flo80 - act, 0.0) + (2.0 / 0.20) * max(act - fhi80, 0.0), 6)

            def _dir_cls(px_v: float) -> int:
                ch = (px_v / ref_p - 1.0) if ref_p > 0 else 0.0
                return 1 if ch > 0.002 else (-1 if ch < -0.002 else 0)

            dhit = 1 if _dir_cls(pred_p) == _dir_cls(act) else 0
            eff_elig = bool(elig_chk and not unver_in)
            if not elig_chk:
                out_audit_st = f"excluded_{rc_chk}"
                out_audit_reason = time_reason
                note = f"已核验但已排除正式排行榜（{time_reason}）"
            elif unver_in:
                out_audit_st = "pending_audit_unverified_basis"
                out_audit_reason = unver_in_reason
                note = f"已记录核验价({verify_source})，但原预测输入口径未证实，保留待审计并排除严格前向成绩"
            else:
                out_audit_st = "clean"
                out_audit_reason = ""
                note = f"已用可追溯原始未复权确认日线({verify_basis}/{verify_source})核验（正式前向有效）"

            c.execute(
                """UPDATE daily_model_forecasts
                   SET verify_status='verified', actual_price=?, abs_error=?, sq_error=?,
                       in_80=?, in_90=?, interval_score_80=?,
                       fixed_in_80=?, fixed_in_90=?, fixed_interval_score_80=?,
                       direction_hit=?, verified_at=?, verify_price_basis=?, verify_price_basis_source=?,
                       verify_note=?, audit_status=?, audit_reason=?, forward_eligible=?
                   WHERE prediction_id=?""",
                (
                    act, err, sq, in80, in90, is80, fin80, fin90, fis80,
                    dhit, now_str, verify_basis, verify_source, note,
                    out_audit_st, out_audit_reason, 1 if eff_elig else 0,
                    r["prediction_id"],
                ),
            )
            verified += 1
            if eff_elig:
                verified_official += 1

        # Continue verifying any legacy v1.10.4 pending rows too!
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'").fetchone():
            leg_rows = c.execute(
                """SELECT code, signal_date, horizon, target_date, model_name, bundle_version,
                          pred_price, pred_low80, pred_high80, pred_low90, pred_high90
                   FROM daily_model_predictions WHERE code=? AND verified_at IS NULL""",
                (c6,),
            ).fetchall()
            for lr in leg_rows:
                td = str(lr["target_date"])
                is_open_h = lr["horizon"] == "T+1_open"
                if td > today or (td == today and ((is_open_h and not after_open) or (not is_open_h and not after_close))):
                    continue
                if td in corporate_action_dates:
                    continue
                b = by_date.get(td)
                if not b:
                    continue
                act = float(b["open"] if is_open_h else b["close"])
                if not (math.isfinite(act) and act > 0):
                    continue
                err = round(abs(float(lr["pred_price"]) - act), 5)
                in80 = 1 if float(lr["pred_low80"]) <= act <= float(lr["pred_high80"]) else 0
                in90 = 1 if float(lr["pred_low90"]) <= act <= float(lr["pred_high90"]) else 0
                c.execute(
                    """UPDATE daily_model_predictions
                       SET actual_price=?, abs_error=?, in_80=?, in_90=?, verified_at=?
                       WHERE code=? AND signal_date=? AND horizon=? AND model_name=? AND bundle_version=?""",
                    (act, err, in80, in90, now_str, lr["code"], lr["signal_date"], lr["horizon"], lr["model_name"], lr["bundle_version"]),
                )
                legacy_verified += 1

    return {
        "verified": verified,
        "verified_official": verified_official,
        "unobservable": unobs,
        "corporate_action": corp_act_n,
        "missing_data_retry": missing_retry,
        "basis_mismatch_rejected": 0,
        "audited_excluded": audited_excluded,
        "legacy_verified": legacy_verified,
    }


def _day_block_ci_paired(day_pairs: list[tuple[float, float]], n_boot: int = 400, seed: int = 42) -> list[float] | None:
    n = len(day_pairs)
    if n < 5:
        return None
    rng = random.Random(seed)
    skills: list[float] = []
    for _ in range(n_boot):
        sm = sb = 0.0
        for _ in range(n):
            m_v, b_v = day_pairs[rng.randrange(n)]
            sm += m_v
            sb += b_v
        if sb > 1e-12:
            skills.append(1.0 - sm / sb)
    if len(skills) < 20:
        return None
    lo = _quantile_sorted(skills, 0.025)
    hi = _quantile_sorted(skills, 0.975)
    return [round(lo, 5), round(hi, 5)] if (lo is not None and hi is not None) else None


def _row_cohort(target_date: str) -> str:
    return "forward_2027" if str(target_date or "") >= "2027-01-01" else "historical_2026"


def get_daily_model_leaderboard(
    horizon: str | None = None,
    *,
    window_days: int | None = None,
    breakdown_by: str | None = None,
    feature_mode: str | None = None,
    cohort: str = "all",
    model_dir: Path | None = None,
) -> dict[str, Any]:
    """v1.10.4.3 Items 1/4/5: Strictly read-only, time-audited, feature-mode-isolated, cohort-separated leaderboard.

    - Separates `forward_2027` (`target_date >= '2027-01-01'`) and `historical_2026` (`target_date < '2027-01-01'`).
    - Applies the EXACT same `allowed_dates` window to BOTH numerator AND denominator (`total_frozen`,
      `matured_verifiable`, `verified_n`, `unobservable_n`, `missing_retry_n`, and `coverage_summary`).
    - Reports paired fixed conformal vs online rolling conformal metrics (`fixed_cov80`, `fixed_mean_width80`,
      `fixed_interval_score_80` alongside `rolling_cov80`, `rolling_mean_width80`, `rolling_interval_score_80`).
    """
    bundle_stat = get_bundle_status(model_dir)
    dep_check = dependency_self_check(model_dir)
    counts = get_verification_counts()
    norm_cohort = cohort if cohort in ("forward_2027", "historical_2026", "all") else "all"

    empty_cov = {
        "cohort": norm_cohort,
        "window_days": window_days,
        "window_date_range": [],
        "scheduler_run_count": 0,
        "total_attempt_count": 0,
        "expected_events": 0,
        "frozen_events": 0,
        "late_events": 0,
        "expired_rejected_events": 0,
        "failed_missing_data": 0,
        "failed_missing_model": 0,
        "failed_write_error": 0,
        "recovered_from_failure_events": 0,
        "matured_verifiable": 0,
        "verified_success": 0,
        "suspended_count": 0,
        "corporate_action_count": 0,
        "missing_data_retry_count": 0,
        "excluded_late_or_backfill": 0,
        "pending_audit_unverified_basis_count": 0,
        "actual_forecast_coverage_pct": None,
        "freeze_rate_pct": None,
        "verification_coverage_pct": None,
    }
    empty_cohorts = {
        "forward_2027": {"label": "2027正式前向研究", "frozen_n": 0, "verified_n": 0, "pending_n": 0, "missing_retry_n": 0, "suspended_n": 0, "excluded_n": 0, "distinct_days": 0},
        "historical_2026": {"label": "2026历史复核", "frozen_n": 0, "verified_n": 0, "pending_n": 0, "missing_retry_n": 0, "suspended_n": 0, "excluded_n": 0, "distinct_days": 0},
    }
    empty_excl = {
        "late_forecast": 0, "research_backfill": 0, "expired_target": 0,
        "pre_freeze_unconfirmed": 0, "pre_model_available": 0,
        "pending_audit_unverified_basis": 0, "invalid_clock": 0, "audited_table": 0,
    }

    with db.get_conn() as c:
        has_new = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone())
        if not has_new:
            return {
                "protocol_version": FORWARD_PROTOCOL_VERSION,
                "cohort": norm_cohort,
                "cohorts_summary": empty_cohorts,
                "coverage_summary": empty_cov,
                "rows": [],
                "excluded_counts": dict(empty_excl),
                "window_days": window_days,
                "supported_windows": [5, 10, 20, 30, 60, None],
                "counts": counts,
                "breakdowns": {},
                "bundle": bundle_stat,
                "dependency_check": dep_check,
            }
        has_audit_tbl = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_forecast_audit'").fetchone())
        audited_map = (
            {r[0]: str(r[1] or "audited_table") for r in c.execute("SELECT prediction_id, audit_status FROM daily_forecast_audit").fetchall()}
            if has_audit_tbl
            else {}
        )
        has_events_tbl = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_forecast_events'").fetchone())
        event_rows = [dict(r) for r in c.execute("SELECT * FROM daily_forecast_events").fetchall()] if has_events_tbl else []
        has_runs_tbl = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_forecast_scheduler_runs'").fetchone())
        run_rows = [dict(r) for r in c.execute("SELECT * FROM daily_forecast_scheduler_runs").fetchall()] if has_runs_tbl else []
        where = []
        params: list[Any] = []
        if horizon:
            where.append("horizon=?")
            params.append(horizon)
        if feature_mode:
            where.append("feature_mode=?")
            params.append(feature_mode)
        sql = "SELECT * FROM daily_model_forecasts" + (" WHERE " + " AND ".join(where) if where else "")
        raw_rows = [dict(r) for r in c.execute(sql, params).fetchall()]

    # Build cohort-level summary across ALL rows (always separating 2027 formal forward vs 2026 historical review!)
    cohorts_summary = {
        k: dict(v) for k, v in empty_cohorts.items()
    }
    cohort_ver_days: dict[str, set[str]] = {"forward_2027": set(), "historical_2026": set()}
    classified_rows: list[tuple[dict, bool, str]] = []
    for r in raw_rows:
        rc_saved = str(r.get("record_class") or "official_forward")
        c_key = _row_cohort(str(r.get("target_date") or ""))
        excl_reason = ""
        if int(r.get("forward_eligible", 1) or 0) != 1 or rc_saved != "official_forward":
            excl_reason = rc_saved
        elif r["prediction_id"] in audited_map:
            ast = audited_map[r["prediction_id"]]
            excl_reason = "pending_audit_unverified_basis" if ast == "pending_audit_unverified_basis" else "audited_table"
        else:
            unver_b, _ = _is_basis_unverified(r)
            if unver_b:
                excl_reason = "pending_audit_unverified_basis"
            else:
                eff_ts = _row_effective_freeze_ts(r)
                rc_chk, elig_chk, _ = classify_forecast_timeliness(
                    str(r.get("data_source_date") or ""), eff_ts,
                    str(r.get("target_date") or ""), str(r.get("target_time") or "15:00"),
                    run_mode="live",
                    horizon=str(r.get("horizon") or "") or None,
                    info_cutoff=str(r.get("info_cutoff") or "") or None,
                    model_available_at=str(r.get("model_available_at") or "") or None,
                )
                if not elig_chk:
                    excl_reason = rc_chk
        is_elig = not bool(excl_reason)
        classified_rows.append((r, is_elig, excl_reason))

        cs = cohorts_summary[c_key]
        if not is_elig:
            cs["excluded_n"] += 1
        else:
            cs["frozen_n"] += 1
            vst = str(r.get("verify_status") or "pending")
            if vst == "verified":
                cs["verified_n"] += 1
                cohort_ver_days[c_key].add(str(r.get("target_date") or ""))
            elif vst == "pending":
                cs["pending_n"] += 1
            elif vst == "missing_data_retry":
                cs["missing_retry_n"] += 1
            elif vst in ("unobservable_suspended", "unobservable_corporate_action"):
                cs["suspended_n"] += 1
    for ck in ("forward_2027", "historical_2026"):
        cohorts_summary[ck]["distinct_days"] = len(cohort_ver_days[ck])

    # Apply requested cohort filter
    cohort_items = [
        (r, is_elig, excl_reason)
        for (r, is_elig, excl_reason) in classified_rows
        if norm_cohort == "all" or _row_cohort(str(r.get("target_date") or "")) == norm_cohort
    ]
    cohort_events = [
        ev for ev in event_rows
        if (norm_cohort == "all" or _row_cohort(str(ev.get("target_date") or ev.get("event_date") or "")) == norm_cohort)
        and (not horizon or not ev.get("horizon") or ev.get("horizon") == horizon)
    ]
    cohort_runs = [
        rr for rr in run_rows
        if norm_cohort == "all" or _row_cohort(str(rr.get("target_date") or rr.get("run_date") or "")) == norm_cohort
    ]

    eligible_rows = [r for (r, is_elig, _) in cohort_items if is_elig]
    excluded_rows = [(r, reason) for (r, is_elig, reason) in cohort_items if not is_elig]

    # Exact shared date window applied to BOTH numerator AND denominator (Item 5!)
    matured_dates = sorted({r["target_date"] for r in eligible_rows if r["verify_status"] != "pending"})
    all_cohort_dates = matured_dates if matured_dates else sorted({r["target_date"] for r in eligible_rows})
    if not all_cohort_dates and cohort_events:
        all_cohort_dates = sorted({str(ev.get("target_date") or ev.get("event_date") or "") for ev in cohort_events if (ev.get("target_date") or ev.get("event_date"))})
    allowed_dates = set(all_cohort_dates[-int(window_days):]) if (window_days and int(window_days) > 0 and all_cohort_dates) else None

    excluded_counts = dict(empty_excl)
    for r, reason in excluded_rows:
        if allowed_dates is not None and r["target_date"] not in allowed_dates:
            continue
        k_ex = reason if reason in excluded_counts else "invalid_clock"
        excluded_counts[k_ex] += 1

    win_eligible = [r for r in eligible_rows if (allowed_dates is None or r["target_date"] in allowed_dates)]
    win_events_raw = [
        ev for ev in cohort_events
        if allowed_dates is None or str(ev.get("target_date") or ev.get("event_date") or "") in allowed_dates
    ]
    win_runs = [
        rr for rr in cohort_runs
        if allowed_dates is None or str(rr.get("target_date") or rr.get("run_date") or "") in allowed_dates
    ]

    # v1.10.4.4 Item 2: Deduplicate events strictly by stable (protocol, code, signal_date, horizon, target_date, model_name)!
    dedup_events: dict[tuple[str, str, str, str, str, str], dict] = {}
    total_attempts = 0
    for ev in win_events_raw:
        k_ev = (
            str(ev.get("protocol_version") or FORWARD_PROTOCOL_VERSION),
            str(ev.get("code") or ""),
            str(ev.get("signal_date") or ""),
            str(ev.get("horizon") or ""),
            str(ev.get("target_date") or ev.get("event_date") or ""),
            str(ev.get("model_name") or ""),
        )
        att_i = max(1, int(ev.get("attempt_count") or 1))
        total_attempts += att_i
        out_i = _canonical_event_outcome(str(ev.get("outcome") or ""))
        if k_ev not in dedup_events:
            dedup_events[k_ev] = {
                "outcome": "frozen" if out_i == "reused" else out_i,
                "recovered": int(ev.get("recovered_from_failure") or 0),
                "write_failed_count": int(ev.get("write_failed_count") or 0),
            }
        else:
            prev = dedup_events[k_ev]
            p_out = prev["outcome"]
            if p_out in ("frozen", "late_only", "expired_rejected"):
                # Never promote late_only or expired_rejected on read-back!
                pass
            elif p_out in _FAILURE_EVENT_OUTCOMES:
                if out_i == "frozen":
                    prev["outcome"] = "frozen"
                    prev["recovered"] = 1
                elif out_i in ("late_only", "expired_rejected"):
                    prev["outcome"] = out_i

    # Compute exact window-matched coverage_summary (all metrics deduplicated!)
    win_verified_n = sum(1 for r in win_eligible if r["verify_status"] == "verified")
    win_susp_n = sum(1 for r in win_eligible if r["verify_status"] == "unobservable_suspended")
    win_corp_n = sum(1 for r in win_eligible if r["verify_status"] == "unobservable_corporate_action")
    win_retry_n = sum(1 for r in win_eligible if r["verify_status"] == "missing_data_retry")
    win_matured_verifiable = win_verified_n + win_retry_n
    win_excl_total = sum(excluded_counts.values())

    uniq_ev_vals = list(dedup_events.values())
    ev_failed_data = sum(1 for ev in uniq_ev_vals if ev["outcome"] == "failed_missing_data")
    ev_failed_model = sum(1 for ev in uniq_ev_vals if ev["outcome"] == "failed_missing_model")
    ev_failed_write = sum(1 for ev in uniq_ev_vals if ev["outcome"] == "failed_write_error")
    ev_frozen_events = sum(1 for ev in uniq_ev_vals if ev["outcome"] == "frozen")
    ev_late_events = sum(1 for ev in uniq_ev_vals if ev["outcome"] == "late_only")
    ev_expired_events = sum(1 for ev in uniq_ev_vals if ev["outcome"] == "expired_rejected")
    ev_recovered = sum(1 for ev in uniq_ev_vals if ev["recovered"] == 1)

    if uniq_ev_vals:
        expected_ev = len(uniq_ev_vals)
        frozen_ev = ev_frozen_events
    else:
        distinct_ev_keys = {(r["code"], r["info_cutoff"], r["horizon"], r["target_date"], r["model_name"]) for r in win_eligible}
        frozen_ev = len(distinct_ev_keys)
        expected_ev = frozen_ev + ev_failed_data + ev_failed_model + ev_failed_write

    actual_cov_pct = round(100.0 * frozen_ev / expected_ev, 2) if expected_ev > 0 else None
    coverage_summary = {
        "cohort": norm_cohort,
        "window_days": window_days,
        "window_date_range": ([min(allowed_dates), max(allowed_dates)] if allowed_dates else ([all_cohort_dates[0], all_cohort_dates[-1]] if all_cohort_dates else [])),
        "scheduler_run_count": len(win_runs),
        "total_attempt_count": total_attempts,
        "expected_events": expected_ev,
        "frozen_events": frozen_ev,
        "late_events": ev_late_events,
        "expired_rejected_events": ev_expired_events,
        "failed_missing_data": ev_failed_data,
        "failed_missing_model": ev_failed_model,
        "failed_write_error": ev_failed_write,
        "recovered_from_failure_events": ev_recovered,
        "matured_verifiable": win_matured_verifiable,
        "verified_success": win_verified_n,
        "suspended_count": win_susp_n,
        "corporate_action_count": win_corp_n,
        "missing_data_retry_count": win_retry_n,
        "excluded_late_or_backfill": win_excl_total,
        "pending_audit_unverified_basis_count": excluded_counts["pending_audit_unverified_basis"],
        "actual_forecast_coverage_pct": actual_cov_pct,
        "freeze_rate_pct": actual_cov_pct,
        "verification_coverage_pct": round(100.0 * win_verified_n / win_matured_verifiable, 2) if win_matured_verifiable > 0 else None,
    }

    if not win_eligible:
        return {
            "protocol_version": FORWARD_PROTOCOL_VERSION,
            "cohort": norm_cohort,
            "cohorts_summary": cohorts_summary,
            "coverage_summary": coverage_summary,
            "rows": [],
            "excluded_counts": excluded_counts,
            "window_days": window_days,
            "supported_windows": [5, 10, 20, 30, 60, None],
            "counts": counts,
            "breakdowns": {},
            "bundle": bundle_stat,
            "dependency_check": dep_check,
        }

    # Pair strictly on identical (code, info_cutoff, horizon, target_date, model_version, feature_mode)!
    base_map: dict[tuple, dict] = {}
    for r in win_eligible:
        if r["model_name"] == "naive_persistence" and r["verify_status"] == "verified":
            k = (r["code"], r["info_cutoff"], r["horizon"], r["target_date"], r["model_version"], r.get("feature_mode") or "full_18f")
            base_map[k] = r

    # Separate groups strictly by (horizon, model_name, model_version, feature_mode) within the EXACT SAME window!
    grouped: dict[tuple[str, str, str, str], list[dict]] = {}
    for r in win_eligible:
        fm = str(r.get("feature_mode") or "full_18f")
        grouped.setdefault((r["horizon"], r["model_name"], r["model_version"], fm), []).append(r)

    out_rows: list[dict[str, Any]] = []
    for (h_key, m_name, m_ver, f_mode), items in sorted(grouped.items()):
        # Both numerator AND denominator come strictly from `items` (already filtered to `allowed_dates`!)
        tot_frozen = len(items)
        susp_n = sum(1 for x in items if x["verify_status"] == "unobservable_suspended")
        corp_n = sum(1 for x in items if x["verify_status"] == "unobservable_corporate_action")
        unobs_n = susp_n + corp_n
        retry_n = sum(1 for x in items if x["verify_status"] == "missing_data_retry")
        ver_items = [x for x in items if x["verify_status"] == "verified"]
        ver_n = len(ver_items)
        distinct_days = len({x["target_date"] for x in ver_items})
        matured_verifiable = ver_n + retry_n
        matured_total = ver_n + unobs_n + retry_n
        pred_cov_pct = round(100.0 * ver_n / matured_total, 2) if matured_total > 0 else None
        verifiable_cov_pct = round(100.0 * ver_n / matured_verifiable, 2) if matured_verifiable > 0 else None

        paired = []
        for x in ver_items:
            k = (x["code"], x["info_cutoff"], x["horizon"], x["target_date"], x["model_version"], str(x.get("feature_mode") or "full_18f"))
            if k in base_map:
                paired.append((x, base_map[k]))
        paired_n = len(paired)
        paired_days_map: dict[str, list[tuple[float, float]]] = {}
        for xm, xb in paired:
            paired_days_map.setdefault(xm["target_date"], []).append((float(xm["abs_error"]), float(xb["abs_error"])))
        paired_days = len(paired_days_map)

        if ver_n > 0:
            aes = [float(x["abs_error"]) for x in ver_items]
            rels = [float(x["abs_error"]) / max(float(x["actual_price"]), 1e-6) for x in ver_items if x.get("actual_price")]
            sqs = [float(x["sq_error"] if x.get("sq_error") is not None else float(x["abs_error"]) ** 2) for x in ver_items]
            widths = [float(x["pred_high80"]) - float(x["pred_low80"]) for x in ver_items]
            iss = [float(x["interval_score_80"]) for x in ver_items if x.get("interval_score_80") is not None]
            dhits = [int(x["direction_hit"]) for x in ver_items if x.get("direction_hit") is not None]
            mae = round(sum(aes) / ver_n, 5)
            rmse = round(math.sqrt(sum(sqs) / ver_n), 5)
            p90_e = round(_quantile_sorted(aes, 0.90) or 0.0, 5)
            p95_e = round(_quantile_sorted(aes, 0.95) or 0.0, 5)
            cov80 = round(sum(int(x["in_80"] or 0) for x in ver_items) / ver_n, 4)
            cov90 = round(sum(int(x["in_90"] or 0) for x in ver_items) / ver_n, 4)
            mean_w80 = round(sum(widths) / ver_n, 4)
            is80 = round(sum(iss) / len(iss), 4) if iss else None
            dir_acc = round(sum(dhits) / len(dhits), 4) if dhits else None
            hit_1c = round(sum(1 for e in aes if e <= 0.01 + 1e-9) / ver_n, 4)
            hit_3c = round(sum(1 for e in aes if e <= 0.03 + 1e-9) / ver_n, 4)
            hit_5c = round(sum(1 for e in aes if e <= 0.05 + 1e-9) / ver_n, 4)
            hit_10c = round(sum(1 for e in aes if e <= 0.10 + 1e-9) / ver_n, 4)
            rel_025 = round(sum(1 for r in rels if r <= 0.0025) / len(rels), 4) if rels else None
            rel_050 = round(sum(1 for r in rels if r <= 0.0050) / len(rels), 4) if rels else None
            rel_100 = round(sum(1 for r in rels if r <= 0.0100) / len(rels), 4) if rels else None
            rel_200 = round(sum(1 for r in rels if r <= 0.0200) / len(rels), 4) if rels else None

            # Item 4: Paired fixed conformal baseline vs online rolling conformal comparison!
            f_widths = [
                (float(x["fixed_high80"]) - float(x["fixed_low80"]))
                if (x.get("fixed_high80") is not None and x.get("fixed_low80") is not None)
                else (float(x["pred_high80"]) - float(x["pred_low80"]))
                for x in ver_items
            ]
            f_in80s = [int(x["fixed_in_80"] if x.get("fixed_in_80") is not None else (x["in_80"] or 0)) for x in ver_items]
            f_iss = [
                float(x["fixed_interval_score_80"] if x.get("fixed_interval_score_80") is not None else x["interval_score_80"])
                for x in ver_items
                if (x.get("fixed_interval_score_80") is not None or x.get("interval_score_80") is not None)
            ]
            fixed_cov80 = round(sum(f_in80s) / ver_n, 4)
            fixed_mean_w80 = round(sum(f_widths) / ver_n, 4)
            fixed_is80 = round(sum(f_iss) / len(f_iss), 4) if f_iss else None

            roll_items = [x for x in ver_items if x.get("band_method") == "online_causal_rolling_conformal"]
            rolling_n = len(roll_items)
            if rolling_n > 0:
                rolling_cov80 = round(sum(int(x["in_80"] or 0) for x in roll_items) / rolling_n, 4)
                rolling_mean_w80 = round(sum(float(x["pred_high80"]) - float(x["pred_low80"]) for x in roll_items) / rolling_n, 4)
                r_iss = [float(x["interval_score_80"]) for x in roll_items if x.get("interval_score_80") is not None]
                rolling_is80 = round(sum(r_iss) / len(r_iss), 4) if r_iss else None
            else:
                rolling_cov80 = rolling_mean_w80 = rolling_is80 = None
        else:
            mae = rmse = p90_e = p95_e = cov80 = cov90 = mean_w80 = is80 = dir_acc = None
            hit_1c = hit_3c = hit_5c = hit_10c = rel_025 = rel_050 = rel_100 = rel_200 = None
            fixed_cov80 = fixed_mean_w80 = fixed_is80 = None
            rolling_n = 0
            rolling_cov80 = rolling_mean_w80 = rolling_is80 = None

        skill = None
        skill_ci95 = None
        if m_name == "naive_persistence":
            skill = 0.0 if ver_n > 0 else None
            lifecycle = "baseline"
        else:
            if paired_n > 0:
                sum_m = sum(float(xm["abs_error"]) for xm, _ in paired)
                sum_b = sum(float(xb["abs_error"]) for _, xb in paired)
                if sum_b > 1e-12:
                    skill = round(1.0 - sum_m / sum_b, 5)
                day_totals = [(sum(a for a, _ in vs), sum(b for _, b in vs)) for vs in paired_days_map.values()]
                skill_ci95 = _day_block_ci_paired(day_totals)
            if paired_days < 20:
                lifecycle = "insufficient_days"
            elif paired_days < 30:
                lifecycle = "preliminary_watch"
            elif skill_ci95 and skill_ci95[0] > 0.0 and (cov80 or 0.0) >= 0.74:
                lifecycle = "candidate_verified"
            elif skill is not None and skill < -0.02:
                lifecycle = "demoted"
            else:
                lifecycle = "candidate_watch"

        band_methods = sorted({str(x.get("band_method") or "") for x in ver_items if x.get("band_method")})
        out_rows.append({
            "horizon": h_key,
            "model_name": m_name,
            "bundle_version": m_ver,
            "feature_mode": f_mode,
            "band_methods": band_methods,
            "total_frozen": tot_frozen,
            "matured_verifiable": matured_verifiable,
            "verified_n": ver_n,
            "unobservable_n": unobs_n,
            "suspended_n": susp_n,
            "corporate_action_n": corp_n,
            "missing_retry_n": retry_n,
            "prediction_coverage_pct": pred_cov_pct,
            "verifiable_coverage_pct": verifiable_cov_pct,
            "distinct_days": distinct_days,
            "paired_n": paired_n,
            "paired_days": paired_days,
            "mae": mae,
            "rmse": rmse,
            "p90_err": p90_e,
            "p95_err": p95_e,
            "hit_1c": hit_1c,
            "hit_3c": hit_3c,
            "hit_5c": hit_5c,
            "hit_10c": hit_10c,
            "rel_hit_025": rel_025,
            "rel_hit_050": rel_050,
            "rel_hit_100": rel_100,
            "rel_hit_200": rel_200,
            "direction_acc": dir_acc,
            "cov80": cov80,
            "cov90": cov90,
            "mean_width80": mean_w80,
            "interval_score_80": is80,
            "fixed_cov80": fixed_cov80,
            "fixed_mean_width80": fixed_mean_w80,
            "fixed_interval_score_80": fixed_is80,
            "rolling_n": rolling_n,
            "rolling_cov80": rolling_cov80,
            "rolling_mean_width80": rolling_mean_w80,
            "rolling_interval_score_80": rolling_is80,
            "skill": skill,
            "skill_95ci_day_block": skill_ci95,
            "lifecycle": lifecycle,
        })

    breakdowns: dict[str, dict[str, dict]] = {}
    dims = [breakdown_by] if breakdown_by in ("price_tier", "vol_bucket", "market_regime", "sector") else ["price_tier", "vol_bucket", "market_regime", "sector"]
    ver_all = [x for x in win_eligible if x["verify_status"] == "verified"]
    for dim in dims:
        buckets: dict[str, list[dict]] = {}
        for x in ver_all:
            lbl = str(x.get(dim) or "unknown") or "unknown"
            buckets.setdefault(lbl, []).append(x)
        dim_out = {}
        for lbl, b_items in sorted(buckets.items()):
            aes = [float(x["abs_error"]) for x in b_items]
            dim_out[lbl] = {
                "n": len(b_items),
                "days": len({x["target_date"] for x in b_items}),
                "mae": round(sum(aes) / len(aes), 5),
                "cov80": round(sum(int(x["in_80"] or 0) for x in b_items) / len(b_items), 4),
            }
        breakdowns[dim] = dim_out

    return {
        "protocol_version": FORWARD_PROTOCOL_VERSION,
        "cohort": norm_cohort,
        "cohorts_summary": cohorts_summary,
        "coverage_summary": coverage_summary,
        "rows": out_rows,
        "excluded_counts": excluded_counts,
        "window_days": window_days,
        "supported_windows": [5, 10, 20, 30, 60, None],
        "counts": counts,
        "breakdowns": breakdowns,
        "bundle": bundle_stat,
        "dependency_check": dep_check,
        "evaluation_note": (
            "严格执行2027前向协议：独立区分2027正式前向研究与2026历史复核；窗口内分子分母同时间范围；"
            "固定共形基线与在线滚动共形并列对比；迟到、15:05前未确认与历史回填自动排除；≥30独立配对交易日才允许候选评价。"
        ),
    }


# =====================================================================
# v1.10.4.6 Strictly Read-Only Forecast Query, History Review & Progress
# =====================================================================

DAILY_MODEL_META: dict[str, dict[str, str]] = {
    "naive_persistence": {
        "display_name": "Naive Persistence（沿用收盘价基准）",
        "short_name": "沿用收盘价基准",
        "desc": "以最近原始收盘价作为中心点基准，用于衡量其它模型是否真正降低误差。",
        "color": "#64748b",
    },
    "ridge": {
        "display_name": "Ridge（岭回归）",
        "short_name": "岭回归",
        "desc": "线性 L2 正则化多因子模型，侧重稳健线性关系与低方差。",
        "color": "#2563eb",
    },
    "gbr_l1": {
        "display_name": "GBR L1（梯度提升树）",
        "short_name": "梯度提升树",
        "desc": "基于绝对误差损失的非线性梯度提升回归树。",
        "color": "#059669",
    },
    "lightgbm_l1": {
        "display_name": "LightGBM L1（机器学习提升树）",
        "short_name": "LightGBM",
        "desc": "基于 L1 损失的直方图梯度提升树，处理非线性交互特征。",
        "color": "#d97706",
    },
}

DAILY_HORIZON_META: dict[str, dict[str, str]] = {
    "T+1_open": {"label": "T+1 开盘价", "short": "T+1开", "order": "1"},
    "T+1_close": {"label": "T+1 收盘价", "short": "T+1收", "order": "2"},
    "T+2_close": {"label": "T+2 收盘价", "short": "T+2收", "order": "3"},
    "T+3_close": {"label": "T+3 收盘价", "short": "T+3收", "order": "4"},
}

DAILY_MODEL_ORDER = ("naive_persistence", "ridge", "gbr_l1", "lightgbm_l1")
DAILY_HORIZON_ORDER = ("T+1_open", "T+1_close", "T+2_close", "T+3_close")


def _open_readonly_conn():
    """Open SQLite strictly in read-only mode (?mode=ro) so read endpoints NEVER create tables or write disk."""
    import sqlite3
    p = Path(str(db.DB_PATH))
    if not p.is_file():
        return None
    conn = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists_ro(conn, table_name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)).fetchone())


def _band_method_label(method: str) -> str:
    m = str(method or "").strip()
    if m == "online_causal_rolling_conformal":
        return "在线因果滚动共形校准"
    if m == "volatility_normalized_conformal":
        return "固定共形校准（波动率标准化）"
    return m or "固定共形校准"


def _verify_status_cn(verify_status: str, *, is_preview: bool = False, forward_eligible: bool = True, record_class: str = "official_forward") -> tuple[str, str]:
    if is_preview:
        return "research_preview", "研究预览（未冻结）"
    vst = str(verify_status or "pending")
    if vst == "verified":
        if not forward_eligible or record_class != "official_forward":
            return "verified_excluded", "已核验（非正式前向）"
        return "verified", "已核验"
    if vst == "unobservable_suspended":
        return "suspended", "确认停牌（不可核验）"
    if vst == "unobservable_corporate_action":
        return "corporate_action", "除权除息（不可核验）"
    if vst == "missing_data_retry":
        return "missing_retry", "数据暂缺待重试"
    if not forward_eligible or record_class in ("late_forecast", "research_backfill", "expired_target"):
        return "expired_or_late", "已记录（迟到/非正式）"
    return "frozen_pending", "已冻结 · 待核验"


def get_runtime_environment_summary(model_dir: Path | None = None) -> dict[str, Any]:
    """Return runtime Python version, executable path, .quant_venv readiness, and 4-model activation status."""
    import sys
    exe = sys.executable or ""
    in_quant_venv = ".quant_venv" in exe.replace("\\", "/").lower()
    repo_root = Path(__file__).resolve().parent.parent
    ready_file = repo_root / ".quant_venv" / ".quant_ready.json"
    ready_info: dict[str, Any] = {}
    if ready_file.is_file():
        try:
            ready_info = json.loads(ready_file.read_text(encoding="utf-8"))
        except Exception:
            ready_info = {}
    bstat = get_bundle_status(model_dir)
    dep = dependency_self_check(model_dir, run_smoke_predict=False)
    pms = bstat.get("per_model_status") or bstat.get("models") or {}
    models_map: dict[str, dict[str, Any]] = {}
    active_cnt = 0
    for m in DAILY_MODEL_ORDER:
        meta = DAILY_MODEL_META[m]
        if m == "naive_persistence":
            act = True
            reason = "内置零依赖基准模型"
        else:
            st = pms.get(m) or {}
            act = bool(st.get("active"))
            reason = str(st.get("reason") or ("已验签激活" if act else "依赖或模型文件未就绪"))
        if act:
            active_cnt += 1
        models_map[m] = {
            "model_name": m,
            "display_name": meta["display_name"],
            "short_name": meta["short_name"],
            "active": act,
            "status_label": "已激活" if act else "未激活",
            "reason": reason,
        }
    return {
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "python_executable": exe,
        "in_quant_venv": in_quant_venv,
        "quant_venv_exists": (repo_root / ".quant_venv").is_dir(),
        "quant_ready_verified": bool(ready_info.get("verified") or ready_info.get("ready")),
        "quant_ready_at": str(ready_info.get("verified_at") or ""),
        "quant_ready_python": str(ready_info.get("python_version") or ""),
        "quant_env_status": (
            "独立量化环境已激活"
            if (in_quant_venv and active_cnt == len(DAILY_MODEL_ORDER))
            else ("运行于当前环境（4模型全激活）" if active_cnt == len(DAILY_MODEL_ORDER) else "降级运行（部分模型未激活）")
        ),
        "models_active_count": active_cnt,
        "models_total_count": len(DAILY_MODEL_ORDER),
        "all_4_models_active": active_cnt == len(DAILY_MODEL_ORDER),
        "bundle_version": (bstat.get("manifest") or {}).get("model_bundle_version") or bstat.get("bundle_version") or "",
        "manifest_verified": bool(dep.get("json_sha_ok")),
        "models": models_map,
    }


def query_daily_forecasts_readonly(
    code: str,
    *,
    include_preview: bool = False,
    signal_date: str = "",
    now_bj: dt.datetime | None = None,
    model_dir: Path | None = None,
) -> dict[str, Any]:
    """v1.10.4.6 P0: Strictly READ-ONLY query for a stock's 4-model × 4-target daily forecast.

    GUARANTEES:
    - ZERO SQLite writes (uses ?mode=ro URI; never creates tables, never verifies/updates rows, never writes events).
    - Works for ANY stock (searched/starred/dynamic/holding) and even offline when frozen rows exist.
    - Never overwrites frozen predictions; optional `include_preview=True` runs non-persistent in-memory research preview only.
    - Never averages models into a fake ensemble and never emits buy/sell commands.
    """
    from . import market_data as _md

    c6 = "".join(ch for ch in str(code or "") if ch.isdigit())[-6:]
    if len(c6) != 6:
        return {"ok": False, "read_only": True, "code": str(code or ""), "reason": "无效股票代码"}

    ref_now = now_bj or _md.now_beijing()
    exp_date = expected_latest_completed_trading_day(ref_now)
    bstat = get_bundle_status(model_dir)
    umap = _md.load_universe_map() or {}
    stock_name = str((umap.get(c6) or {}).get("name") or c6)

    db_rows: list[dict[str, Any]] = []
    available_dates: list[str] = []
    audited_map: dict[str, tuple[str, str]] = {}

    conn = _open_readonly_conn()
    if conn is not None:
        try:
            if _table_exists_ro(conn, "daily_model_forecasts"):
                available_dates = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT data_source_date FROM daily_model_forecasts WHERE code=? ORDER BY data_source_date DESC LIMIT 30",
                        (c6,),
                    ).fetchall()
                    if r[0]
                ]
                chosen_sig = str(signal_date or "").strip()[:10]
                if not chosen_sig and available_dates:
                    # Prefer latest date with official_forward rows if present, otherwise latest available
                    off_row = conn.execute(
                        "SELECT MAX(data_source_date) FROM daily_model_forecasts WHERE code=? AND record_class='official_forward' AND forward_eligible=1",
                        (c6,),
                    ).fetchone()
                    chosen_sig = str(off_row[0]) if (off_row and off_row[0]) else available_dates[0]
                if chosen_sig:
                    db_rows = [
                        dict(r)
                        for r in conn.execute(
                            """SELECT * FROM daily_model_forecasts
                               WHERE code=? AND data_source_date=?
                               ORDER BY (record_class != 'official_forward'), (forward_eligible != 1), frozen_at DESC, generated_at DESC""",
                            (c6, chosen_sig),
                        ).fetchall()
                    ]
            if _table_exists_ro(conn, "daily_forecast_audit") and db_rows:
                pids = [str(r["prediction_id"]) for r in db_rows]
                ph = ",".join("?" for _ in pids)
                for ar in conn.execute(
                    f"SELECT prediction_id, audit_status, reason FROM daily_forecast_audit WHERE prediction_id IN ({ph})",
                    pids,
                ).fetchall():
                    audited_map[str(ar[0])] = (str(ar[1] or ""), str(ar[2] or ""))
        finally:
            conn.close()

    # P0-05: Strict horizontal comparison alignment — NEVER mix different info_cutoff, model_version,
    # feature_mode, price_basis, or record_class across models in the same comparison table!
    cohort_buckets: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = {}
    for r in db_rows:
        ck = (
            str(r.get("info_cutoff") or ""),
            str(r.get("model_version") or ""),
            str(r.get("feature_mode") or "full_18f"),
            str(r.get("price_basis") or "unknown"),
            str(r.get("record_class") or "official_forward"),
        )
        cohort_buckets.setdefault(ck, []).append(r)

    def _cohort_rank(item: tuple[tuple[str, str, str, str, str], list[dict[str, Any]]]) -> tuple:
        (ic, mv, fm, pb, rc), rows_c = item
        is_off = 1 if rc == "official_forward" else 0
        is_raw = 1 if pb == "raw_unadjusted" else 0
        is_18f = 1 if fm == "full_18f" else 0
        n_models = len({str(x.get("model_name") or "") for x in rows_c if x.get("model_name") in DAILY_MODEL_ORDER})
        n_fe = sum(1 for x in rows_c if int(x.get("forward_eligible") or 0) == 1)
        latest_fr = max((str(x.get("frozen_at") or x.get("generated_at") or "") for x in rows_c), default="")
        return (is_off, is_raw, n_fe > 0, n_models, is_18f, latest_fr)

    selected_cohort_key: tuple[str, str, str, str, str] | None = None
    aligned_rows: list[dict[str, Any]] = []
    available_cohorts: list[dict[str, Any]] = []
    if cohort_buckets:
        ranked_cohorts = sorted(cohort_buckets.items(), key=_cohort_rank, reverse=True)
        for ck, rows_c in ranked_cohorts:
            available_cohorts.append({
                "info_cutoff": ck[0],
                "model_version": ck[1],
                "feature_mode": ck[2],
                "price_basis": ck[3],
                "record_class": ck[4],
                "models": sorted({str(x.get("model_name") or "") for x in rows_c}),
                "row_count": len(rows_c),
            })
        selected_cohort_key, aligned_rows = ranked_cohorts[0]

    mismatch_excluded_count = max(0, len(db_rows) - len(aligned_rows))

    # Build strictly aligned model × horizon grid from the single selected cohort
    grid: dict[str, dict[str, dict[str, Any]]] = {m: {} for m in DAILY_MODEL_ORDER}
    meta_anchor: dict[str, Any] = {}
    canonical_targets: dict[str, tuple[str, str]] = {}

    for r in aligned_rows:
        m = str(r.get("model_name") or "")
        h = str(r.get("horizon") or "")
        if m not in grid or h not in DAILY_HORIZON_META or h in grid[m]:
            continue
        t_date = str(r.get("target_date") or "")
        t_time = str(r.get("target_time") or ("09:30" if h == "T+1_open" else "15:00"))
        if h not in canonical_targets:
            canonical_targets[h] = (t_date, t_time)
        elif canonical_targets[h] != (t_date, t_time):
            mismatch_excluded_count += 1
            continue

        pid = str(r.get("prediction_id") or "")
        aud_st, aud_rsn = audited_map.get(pid, (str(r.get("audit_status") or "clean"), str(r.get("audit_reason") or "")))
        rc = str(r.get("record_class") or "official_forward")
        fe = bool(int(r.get("forward_eligible") or 0) == 1) and aud_st in ("", "clean")
        ref_p = float(r.get("ref_price") or 0.0)
        pred_p = float(r.get("pred_price") or 0.0)
        chg_pct = round((pred_p / ref_p - 1.0) * 100.0, 3) if ref_p > 0 and pred_p > 0 else None
        st_code, st_label = _verify_status_cn(str(r.get("verify_status") or "pending"), is_preview=False, forward_eligible=fe, record_class=rc)
        entry = {
            "prediction_id": pid,
            "model_name": m,
            "display_name": DAILY_MODEL_META[m]["display_name"],
            "short_name": DAILY_MODEL_META[m]["short_name"],
            "horizon": h,
            "horizon_label": DAILY_HORIZON_META[h]["label"],
            "target_date": t_date,
            "target_time": t_time,
            "anchor_price": round(ref_p, 4) if ref_p > 0 else None,
            "pred_price": round(pred_p, 4) if pred_p > 0 else None,
            "pred_chg_pct": chg_pct,
            "pred_low80": round(float(r["pred_low80"]), 4) if r.get("pred_low80") is not None else None,
            "pred_high80": round(float(r["pred_high80"]), 4) if r.get("pred_high80") is not None else None,
            "pred_low90": round(float(r["pred_low90"]), 4) if r.get("pred_low90") is not None else None,
            "pred_high90": round(float(r["pred_high90"]), 4) if r.get("pred_high90") is not None else None,
            "model_version": str(r.get("model_version") or ""),
            "feature_mode": str(r.get("feature_mode") or ""),
            "info_cutoff": str(r.get("info_cutoff") or ""),
            "generated_at": str(r.get("generated_at") or ""),
            "frozen_at": str(r.get("frozen_at") or r.get("generated_at") or ""),
            "price_basis": str(r.get("price_basis") or "unknown"),
            "price_basis_source": str(r.get("price_basis_source") or ""),
            "band_method": str(r.get("band_method") or "volatility_normalized_conformal"),
            "band_method_label": _band_method_label(str(r.get("band_method") or "")),
            "verify_status": str(r.get("verify_status") or "pending"),
            "status_code": st_code,
            "status_label": st_label,
            "actual_price": round(float(r["actual_price"]), 4) if r.get("actual_price") is not None else None,
            "abs_error": round(float(r["abs_error"]), 4) if r.get("abs_error") is not None else None,
            "rel_error_pct": round(100.0 * float(r["abs_error"]) / float(r["actual_price"]), 3)
            if (r.get("abs_error") is not None and r.get("actual_price") and float(r["actual_price"]) > 0)
            else None,
            "in_80": int(r["in_80"]) if r.get("in_80") is not None else None,
            "in_90": int(r["in_90"]) if r.get("in_90") is not None else None,
            "verified_at": str(r.get("verified_at") or ""),
            "verify_note": str(r.get("verify_note") or ""),
            "record_class": rc,
            "forward_eligible": fe,
            "audit_status": aud_st,
            "audit_reason": aud_rsn,
            "is_preview": False,
            "frozen": True,
        }
        grid[m][h] = entry
        if not meta_anchor:
            meta_anchor = {
                "signal_date": str(r.get("data_source_date") or ""),
                "anchor_price": entry["anchor_price"],
                "info_cutoff": entry["info_cutoff"],
                "generated_at": entry["generated_at"],
                "frozen_at": entry["frozen_at"],
                "price_basis": entry["price_basis"],
                "price_basis_source": entry["price_basis_source"],
                "feature_mode": entry["feature_mode"],
                "model_version": entry["model_version"],
                "record_class": entry["record_class"],
                "band_method": entry["band_method"],
                "band_method_label": entry["band_method_label"],
            }

    frozen_available = any(bool(grid[m]) for m in DAILY_MODEL_ORDER)
    preview_used = False
    preview_reason = ""
    local_freshness: dict[str, Any] = {}

    if (not frozen_available) and include_preview:
        # Strictly non-persistent research preview using LOCAL verified raw bars only (ZERO DB writes, ZERO remote refresh!)
        fresh_res = _md.load_stock_bars_for_forecast(c6, now_bj=ref_now, allow_remote_refresh=False)
        local_freshness = {
            "fresh": bool(fresh_res.get("fresh")),
            "status": str(fresh_res.get("status") or ""),
            "source": str(fresh_res.get("source") or ""),
            "price_basis": str(fresh_res.get("price_basis") or "unknown"),
            "price_basis_source": str(fresh_res.get("price_basis_source") or ""),
            "last_date": str(fresh_res.get("last_date") or ""),
            "expected_date": str(fresh_res.get("expected_date") or exp_date),
            "reason": str(fresh_res.get("reason") or ""),
        }
        if fresh_res.get("ok") and fresh_res.get("bars") and not fresh_res.get("is_demo"):
            idx_b, idx_demo = _md.load_index_bars()
            fmap = _md.load_fundamentals_map() or {}
            sec = str((fmap.get(c6) or {}).get("sector") or (umap.get(c6) or {}).get("sector") or "")
            pv = predict_parallel_t1_t3(
                c6,
                fresh_res["bars"],
                index_bars=None if idx_demo else idx_b,
                sector=sec,
                stock_name=stock_name,
                now_bj=ref_now,
                clock_fn=lambda: ref_now,
                persist_frozen=False,
                run_mode="research_backfill",
                price_basis=fresh_res.get("price_basis"),
                price_basis_source=fresh_res.get("price_basis_source"),
                price_basis_evidence=fresh_res.get("price_basis_evidence"),
                model_dir=model_dir,
            )
            if pv.get("ok"):
                preview_used = True
                ref_p = float(pv.get("anchor_price") or pv.get("last_close") or 0.0)
                meta_anchor = {
                    "signal_date": str(pv.get("signal_date") or fresh_res.get("last_date") or ""),
                    "anchor_price": round(ref_p, 4) if ref_p > 0 else None,
                    "info_cutoff": str(pv.get("info_cutoff") or ""),
                    "generated_at": str(pv.get("generated_at") or ref_now.strftime("%Y-%m-%d %H:%M:%S")),
                    "frozen_at": "",
                    "price_basis": str(fresh_res.get("price_basis") or "unknown"),
                    "price_basis_source": str(fresh_res.get("price_basis_source") or ""),
                    "feature_mode": str(pv.get("feature_mode") or ""),
                    "model_version": str(pv.get("bundle_version") or ""),
                    "record_class": "research_preview",
                    "band_method": "volatility_normalized_conformal",
                    "band_method_label": "固定共形校准（研究预览）",
                }
                for h_key in DAILY_HORIZON_ORDER:
                    h_obj = (pv.get("horizons") or {}).get(h_key) or {}
                    t_date = str(h_obj.get("target_date") or "")
                    t_time = str(h_obj.get("target_time") or ("09:30" if h_key == "T+1_open" else "15:00"))
                    for m_name, m_obj in (h_obj.get("models") or {}).items():
                        if m_name not in grid:
                            continue
                        pp = m_obj.get("pred_price")
                        chg = round((float(pp) / ref_p - 1.0) * 100.0, 3) if (pp and ref_p > 0) else None
                        bm = str(m_obj.get("band_method") or "volatility_normalized_conformal")
                        grid[m_name][h_key] = {
                            "prediction_id": "",
                            "model_name": m_name,
                            "display_name": DAILY_MODEL_META[m_name]["display_name"],
                            "short_name": DAILY_MODEL_META[m_name]["short_name"],
                            "horizon": h_key,
                            "horizon_label": DAILY_HORIZON_META[h_key]["label"],
                            "target_date": t_date,
                            "target_time": t_time,
                            "anchor_price": round(ref_p, 4) if ref_p > 0 else None,
                            "pred_price": round(float(pp), 4) if pp is not None else None,
                            "pred_chg_pct": chg,
                            "pred_low80": round(float(m_obj["low80"]), 4) if m_obj.get("low80") is not None else None,
                            "pred_high80": round(float(m_obj["high80"]), 4) if m_obj.get("high80") is not None else None,
                            "pred_low90": round(float(m_obj["low90"]), 4) if m_obj.get("low90") is not None else None,
                            "pred_high90": round(float(m_obj["high90"]), 4) if m_obj.get("high90") is not None else None,
                            "model_version": str(pv.get("bundle_version") or ""),
                            "feature_mode": str(pv.get("feature_mode") or ""),
                            "info_cutoff": str(pv.get("info_cutoff") or ""),
                            "generated_at": str(pv.get("generated_at") or ""),
                            "frozen_at": "",
                            "price_basis": str(fresh_res.get("price_basis") or "unknown"),
                            "price_basis_source": str(fresh_res.get("price_basis_source") or ""),
                            "band_method": bm,
                            "band_method_label": _band_method_label(bm),
                            "verify_status": "preview",
                            "status_code": "research_preview",
                            "status_label": "研究预览（未冻结，不计入前向成绩）",
                            "actual_price": None,
                            "abs_error": None,
                            "rel_error_pct": None,
                            "in_80": None,
                            "in_90": None,
                            "verified_at": "",
                            "verify_note": "即时非持久化研究预览，未写入正式前向库",
                            "record_class": "research_preview",
                            "forward_eligible": False,
                            "audit_status": "preview_only",
                            "audit_reason": "",
                            "is_preview": True,
                            "frozen": False,
                        }
            else:
                preview_reason = str(pv.get("reason") or "研究预览生成失败")
        else:
            preview_reason = str(fresh_res.get("reason") or "本地缺少可追溯的原始未复权确认日线，无法生成研究预览")

    # Fill out per-model status objects for all 4 models so UI always shows all 4 models honestly
    models_out: list[dict[str, Any]] = []
    horizons_summary: dict[str, dict[str, Any]] = {
        h: {"horizon": h, "label": DAILY_HORIZON_META[h]["label"], "short": DAILY_HORIZON_META[h]["short"], "target_date": "", "target_time": "09:30" if h == "T+1_open" else "15:00", "models": {}}
        for h in DAILY_HORIZON_ORDER
    }

    pms_ro = bstat.get("per_model_status") or bstat.get("models") or {}
    for m in DAILY_MODEL_ORDER:
        m_meta = DAILY_MODEL_META[m]
        st_b = pms_ro.get(m) or {}
        is_active = True if m == "naive_persistence" else bool(st_b.get("active"))
        inact_reason = "" if is_active else str(st_b.get("reason") or "模型依赖未就绪或未激活")
        h_entries = {}
        for h in DAILY_HORIZON_ORDER:
            cell = grid[m].get(h)
            if cell:
                h_entries[h] = cell
                if cell.get("target_date") and not horizons_summary[h]["target_date"]:
                    horizons_summary[h]["target_date"] = cell["target_date"]
                horizons_summary[h]["models"][m] = cell
            else:
                if not is_active:
                    sc, sl = "inactive", "未激活"
                    note = inact_reason
                elif frozen_available:
                    sc, sl = "missing_in_cohort", "同口径缺失"
                    note = "当前同口径冻结批次缺少该模型预测，严禁混用其他日期、特征模式或研究预览填充"
                elif not preview_used:
                    sc, sl = "not_frozen", "尚未冻结"
                    note = preview_reason or "后台尚未在正式冻结窗口生成该股预测（可点击查看研究预览，不入正式库）"
                else:
                    sc, sl = "data_insufficient", "数据不足"
                    note = "该周期暂无可用预测记录"
                placeholder = {
                    "model_name": m,
                    "display_name": m_meta["display_name"],
                    "short_name": m_meta["short_name"],
                    "horizon": h,
                    "horizon_label": DAILY_HORIZON_META[h]["label"],
                    "target_date": horizons_summary[h]["target_date"],
                    "target_time": "09:30" if h == "T+1_open" else "15:00",
                    "anchor_price": meta_anchor.get("anchor_price"),
                    "pred_price": None,
                    "pred_chg_pct": None,
                    "pred_low80": None,
                    "pred_high80": None,
                    "pred_low90": None,
                    "pred_high90": None,
                    "status_code": sc,
                    "status_label": sl,
                    "verify_note": note,
                    "is_preview": False,
                    "frozen": False,
                    "forward_eligible": False,
                }
                h_entries[h] = placeholder
                horizons_summary[h]["models"][m] = placeholder

        models_out.append({
            "model_name": m,
            "display_name": m_meta["display_name"],
            "short_name": m_meta["short_name"],
            "description": m_meta["desc"],
            "color": m_meta["color"],
            "active": is_active,
            "inactive_reason": inact_reason,
            "horizons": h_entries,
        })

    # Part II §7: Strictly descriptive model consensus & divergence stats per horizon (NEVER converts agreement to win probability!)
    consensus_by_horizon: dict[str, dict[str, Any]] = {}
    anchor_px_val = float(meta_anchor.get("anchor_price") or 0.0)
    flat_thresh_pct = 0.30
    for h in DAILY_HORIZON_ORDER:
        pts = []
        lo80s, hi80s = [], []
        up_n = dn_n = fl_n = 0
        for m in DAILY_MODEL_ORDER:
            cell = grid[m].get(h)
            if not cell or cell.get("pred_price") is None:
                continue
            pp = float(cell["pred_price"])
            pts.append(pp)
            chg = float(cell["pred_chg_pct"]) if cell.get("pred_chg_pct") is not None else (
                ((pp / anchor_px_val) - 1.0) * 100.0 if anchor_px_val > 0 else 0.0
            )
            if chg > flat_thresh_pct:
                up_n += 1
            elif chg < -flat_thresh_pct:
                dn_n += 1
            else:
                fl_n += 1
            if cell.get("pred_low80") is not None and cell.get("pred_high80") is not None:
                lo80s.append(float(cell["pred_low80"]))
                hi80s.append(float(cell["pred_high80"]))
        n_m = len(pts)
        spread_y = round(max(pts) - min(pts), 4) if n_m >= 2 else (0.0 if n_m == 1 else None)
        spread_pct = round(100.0 * spread_y / anchor_px_val, 3) if (spread_y is not None and anchor_px_val > 0) else None
        std_y = round(math.sqrt(sum((x - sum(pts) / n_m) ** 2 for x in pts) / n_m), 4) if n_m >= 2 else (0.0 if n_m == 1 else None)
        overlap_pct = None
        if len(lo80s) >= 2:
            union_w = max(hi80s) - min(lo80s)
            inter_w = max(0.0, min(hi80s) - max(lo80s))
            overlap_pct = round(100.0 * inter_w / union_w, 1) if union_w > 1e-9 else 100.0
        same_max = max(up_n, dn_n, fl_n) if n_m > 0 else 0
        opp_n = min(up_n, dn_n) if (up_n > 0 and dn_n > 0) else 0
        consensus_by_horizon[h] = {
            "horizon": h,
            "label": DAILY_HORIZON_META[h]["label"],
            "aligned_model_count": n_m,
            "bullish_count": up_n,
            "bearish_count": dn_n,
            "flat_count": fl_n,
            "flat_threshold_pct": flat_thresh_pct,
            "same_direction_count": same_max,
            "opposite_direction_count": opp_n,
            "max_price_diff_yuan": spread_y,
            "max_price_diff_pct": spread_pct,
            "price_std_yuan": std_y,
            "interval80_overlap_pct": overlap_pct,
            "note": "仅描述已对齐模型的方向与价差离散度；模型一致绝不等于真实上涨概率，不虚构综合置信分数。",
        }

    # Freshness summary for UI badge
    sig_d = str(meta_anchor.get("signal_date") or "")
    if frozen_available:
        if sig_d == exp_date:
            fresh_lbl = f"已冻结（锚定最新已完成交易日 {sig_d}）"
            fresh_state = "fresh_frozen"
        else:
            fresh_lbl = f"历史已冻结（锚定 {sig_d}，最新交易日 {exp_date}；离线可读）"
            fresh_state = "historical_frozen"
    elif preview_used:
        fresh_lbl = f"即时研究预览（基于本地 {sig_d} 原始日线，未冻结、不计入前向成绩）"
        fresh_state = "research_preview"
    else:
        fresh_lbl = "尚未冻结正式预测（当前为严格只读查询，不会触发写入）"
        fresh_state = "not_frozen"

    return {
        "ok": True,
        "read_only": True,
        "code": c6,
        "name": stock_name,
        "protocol_version": FORWARD_PROTOCOL_VERSION,
        "expected_latest_trading_day": exp_date,
        "queried_at": ref_now.strftime("%Y-%m-%d %H:%M:%S"),
        "frozen_available": frozen_available,
        "preview_used": preview_used,
        "preview_reason": preview_reason,
        "available_signal_dates": available_dates,
        "alignment_cohort": {
            "strict_aligned": True,
            "info_cutoff": meta_anchor.get("info_cutoff", ""),
            "model_version": meta_anchor.get("model_version", ""),
            "feature_mode": meta_anchor.get("feature_mode", ""),
            "price_basis": meta_anchor.get("price_basis", ""),
            "record_class": meta_anchor.get("record_class", ""),
            "aligned_models_count": sum(1 for m in DAILY_MODEL_ORDER if bool(grid[m])),
            "mismatch_excluded_count": mismatch_excluded_count,
            "available_cohorts": available_cohorts,
        },
        "consensus_divergence": {
            "by_horizon": consensus_by_horizon,
            "disclaimer": "模型一致性、统计置信度与真实上涨概率完全不同；四个模型同向绝不代表100%上涨概率，不虚构综合置信分数。",
        },
        "freshness_state": fresh_state,
        "freshness_label": fresh_lbl,
        "local_freshness": local_freshness,
        "meta": meta_anchor,
        "models": models_out,
        "horizons": horizons_summary,
        "horizon_order": list(DAILY_HORIZON_ORDER),
        "model_order": list(DAILY_MODEL_ORDER),
        "disclaimer": (
            "研究参考说明：图中各模型连接线仅用于辅助对比 T+1开盘、T+1收盘、T+2收盘、T+3收盘四个离散目标点，"
            "不代表盘中分钟级走势路径；绝不将四模型简单平均冒充已验证融合模型，模型方向一致也不构成买卖指令或胜率保证。"
        ),
    }


def query_stock_forecast_history_readonly(
    code: str = "",
    *,
    trade_date: str = "",
    model_name: str = "",
    limit: int = 150,
) -> dict[str, Any]:
    """v1.10.4.6 P1 (§8): Strictly READ-ONLY historical forecast review across V0/V1/V2 + 1~60m rolling + T+1..T+3 4-model.

    NEVER recomputes historical forecasts; reads only originally frozen records from SQLite (?mode=ro).
    """
    c6 = "".join(ch for ch in str(code or "") if ch.isdigit())[-6:] if str(code or "").strip() else ""
    td_filter = str(trade_date or "").strip()[:10]
    m_filter = str(model_name or "").strip()

    trajectory_items: list[dict[str, Any]] = []
    rolling_items: list[dict[str, Any]] = []
    daily_items: list[dict[str, Any]] = []
    available_dates: set[str] = set()
    available_stocks: set[str] = set()

    conn = _open_readonly_conn()
    if conn is not None:
        try:
            # 1) Available stocks & dates across all 3 layers
            for tbl, dcol in (
                ("forecast_versions", "trade_date"),
                ("rolling_predictions", "trade_date"),
                ("daily_model_forecasts", "data_source_date"),
            ):
                if not _table_exists_ro(conn, tbl):
                    continue
                for r in conn.execute(f"SELECT DISTINCT code FROM {tbl} ORDER BY code ASC LIMIT 200").fetchall():
                    if r[0]:
                        available_stocks.add(str(r[0]))
                if c6:
                    for r in conn.execute(f"SELECT DISTINCT {dcol} FROM {tbl} WHERE code=? ORDER BY {dcol} DESC LIMIT 60", (c6,)).fetchall():
                        if r[0]:
                            available_dates.add(str(r[0]))
                else:
                    for r in conn.execute(f"SELECT DISTINCT {dcol} FROM {tbl} ORDER BY {dcol} DESC LIMIT 60").fetchall():
                        if r[0]:
                            available_dates.add(str(r[0]))

            # 2) Layer 1: V0/V1/V2 frozen trajectory + daily outcome
            if _table_exists_ro(conn, "forecast_versions") and (not m_filter or m_filter.upper() in ("V0", "V1", "V2", "TRAJECTORY")):
                w, args = [], []
                if c6:
                    w.append("v.code=?"); args.append(c6)
                if td_filter:
                    w.append("v.trade_date=?"); args.append(td_filter)
                if m_filter.upper() in ("V0", "V1", "V2"):
                    w.append("v.version=?"); args.append(m_filter.upper())
                has_out = _table_exists_ro(conn, "forecast_daily_outcomes")
                if has_out:
                    sql = (
                        "SELECT v.code, v.trade_date, v.version, v.created_at, v.data_cutoff, v.naive_baseline, "
                        "v.trajectory_kind, v.run_mode, v.body_json, "
                        "o.actual_open, o.actual_high, o.actual_low, o.actual_close, o.close_ae, o.in_close_interval, o.evaluated_at "
                        "FROM forecast_versions v LEFT JOIN forecast_daily_outcomes o "
                        "ON v.code=o.code AND v.trade_date=o.trade_date AND v.version=o.version"
                        + (" WHERE " + " AND ".join(w) if w else "")
                        + " ORDER BY v.trade_date DESC, v.version ASC LIMIT ?"
                    )
                else:
                    sql = (
                        "SELECT v.code, v.trade_date, v.version, v.created_at, v.data_cutoff, v.naive_baseline, "
                        "v.trajectory_kind, v.run_mode, v.body_json "
                        "FROM forecast_versions v"
                        + (" WHERE " + " AND ".join(w) if w else "")
                        + " ORDER BY v.trade_date DESC, v.version ASC LIMIT ?"
                    )
                for r in conn.execute(sql, [*args, limit]).fetchall():
                    d = dict(r)
                    body = {}
                    try:
                        body = json.loads(d.pop("body_json", "{}") or "{}")
                    except Exception:
                        body = {}
                    pred_close = body.get("pred_close") or body.get("expected_close")
                    pred_open = body.get("pred_open") or body.get("expected_open")
                    close_band = body.get("close_band") or body.get("close_range") or [None, None]
                    act_close = d.get("actual_close")
                    abs_err = round(float(d["close_ae"]), 4) if d.get("close_ae") is not None else (
                        round(abs(float(pred_close) - float(act_close)), 4) if (pred_close and act_close) else None
                    )
                    rel_pct = round(100.0 * abs_err / float(act_close), 3) if (abs_err is not None and act_close and float(act_close) > 0) else None
                    is_off = str(d.get("run_mode") or "live_official") == "live_official"
                    trajectory_items.append({
                        "layer": "trajectory_v0_v2",
                        "code": d["code"],
                        "trade_date": d["trade_date"],
                        "version": d["version"],
                        "model_name": f"盘前推演 {d['version']}",
                        "info_cutoff": d["data_cutoff"],
                        "frozen_at": d["created_at"],
                        "verified_at": str(d.get("evaluated_at") or ""),
                        "pred_open": pred_open,
                        "pred_price": pred_close,
                        "pred_low": close_band[0] if isinstance(close_band, (list, tuple)) and len(close_band) >= 2 else None,
                        "pred_high": close_band[1] if isinstance(close_band, (list, tuple)) and len(close_band) >= 2 else None,
                        "actual_open": d.get("actual_open"),
                        "actual_price": act_close,
                        "abs_error": abs_err,
                        "rel_error_pct": rel_pct,
                        "in_band": d.get("in_close_interval"),
                        "status_label": "已核验" if act_close is not None else "待核验",
                        "forward_eligible": is_off,
                        "run_mode": d.get("run_mode") or "live_official",
                    })

            # 3) Layer 2: 1/3/5/15/30/60m frozen rolling predictions
            if _table_exists_ro(conn, "rolling_predictions"):
                w, args = [], []
                if c6:
                    w.append("r.code=?"); args.append(c6)
                if td_filter:
                    w.append("r.trade_date=?"); args.append(td_filter)
                if m_filter and m_filter not in ("V0", "V1", "V2", "TRAJECTORY") and m_filter not in DAILY_MODEL_META:
                    w.append("r.model_name=?"); args.append(m_filter)
                has_ra = _table_exists_ro(conn, "rolling_prediction_audit")
                if not (m_filter in ("V0", "V1", "V2", "TRAJECTORY") or m_filter in DAILY_MODEL_META):
                    from . import rolling_models as _rm
                    sql = (
                        "SELECT r.*, " + ("a.reason AS audit_reason " if has_ra else "'' AS audit_reason ")
                        + "FROM rolling_predictions r "
                        + ("LEFT JOIN rolling_prediction_audit a ON a.pred_id=r.pred_id " if has_ra else "")
                        + ("WHERE " + " AND ".join(w) + " " if w else "")
                        + "ORDER BY r.trade_date DESC, r.data_cutoff_time DESC, r.horizon_min ASC LIMIT ?"
                    )
                    for row in conn.execute(sql, [*args, limit]).fetchall():
                        r = dict(row)
                        fam = str(r.get("model_family") or r.get("model_name") or "").split("_")[0]
                        mf = str(r.get("model_family") or r.get("model_name") or "")
                        lbl = _rm.LABELS.get(mf, mf)
                        aud = str(r.get("audit_reason") or "")
                        is_live = str(r.get("run_mode") or "live") == "live" and not aud and int(r.get("is_cross_session") or 0) == 0
                        st = str(r.get("status") or "pending")
                        st_cn = {
                            "verified": "已核验",
                            "pending": "待核验",
                            "unobservable": "停牌/数据缺失（不可核验）",
                            "expired_unverified": "过期未核验",
                        }.get(st, st)
                        rolling_items.append({
                            "layer": "intraday_rolling",
                            "code": r["code"],
                            "trade_date": r["trade_date"],
                            "horizon_min": int(r["horizon_min"]),
                            "model_name": mf,
                            "model_label": f"{r['horizon_min']}分钟 · {lbl}",
                            "info_cutoff": f"{r['trade_date']} {r['data_cutoff_time']}",
                            "target_time": f"{r['trade_date']} {r['target_time']}",
                            "frozen_at": str(r.get("issued_at") or ""),
                            "verified_at": str(r.get("verified_at") or ""),
                            "pred_price": r.get("pred_price"),
                            "pred_low": r.get("pred_low"),
                            "pred_high": r.get("pred_high"),
                            "actual_price": r.get("actual_price"),
                            "abs_error": round(float(r["abs_error"]), 4) if r.get("abs_error") is not None else None,
                            "rel_error_pct": round(100.0 * float(r["rel_error"]), 3) if r.get("rel_error") is not None else None,
                            "in_band": r.get("in_band"),
                            "status": st,
                            "status_label": st_cn + (f"（已排除:{aud}）" if aud else ""),
                            "forward_eligible": is_live,
                            "verify_note": str(r.get("verify_note") or aud or ""),
                        })

            # 4) Layer 3: T+1..T+3 4-model daily forecasts
            if _table_exists_ro(conn, "daily_model_forecasts") and m_filter not in ("V0", "V1", "V2", "TRAJECTORY", "ewma_log_return", "momentum_reversion", "kalman_local_trend"):
                w, args = [], []
                if c6:
                    w.append("d.code=?"); args.append(c6)
                if td_filter:
                    w.append("(d.data_source_date=? OR d.target_date=?)"); args.extend([td_filter, td_filter])
                if m_filter and m_filter in DAILY_MODEL_META:
                    w.append("d.model_name=?"); args.append(m_filter)
                has_da = _table_exists_ro(conn, "daily_forecast_audit")
                sql = (
                    "SELECT d.*, " + ("a.audit_status AS tbl_audit_status, a.reason AS tbl_audit_reason " if has_da else "'' AS tbl_audit_status, '' AS tbl_audit_reason ")
                    + "FROM daily_model_forecasts d "
                    + ("LEFT JOIN daily_forecast_audit a ON a.prediction_id=d.prediction_id " if has_da else "")
                    + ("WHERE " + " AND ".join(w) + " " if w else "")
                    + "ORDER BY d.data_source_date DESC, d.target_date ASC, d.horizon ASC, d.model_name ASC LIMIT ?"
                )
                for row in conn.execute(sql, [*args, limit]).fetchall():
                    r = dict(row)
                    m = str(r.get("model_name") or "")
                    h = str(r.get("horizon") or "")
                    rc = str(r.get("record_class") or "official_forward")
                    aud_st = str(r.get("tbl_audit_status") or r.get("audit_status") or "clean")
                    fe = bool(int(r.get("forward_eligible") or 0) == 1) and aud_st in ("", "clean") and rc == "official_forward"
                    sc, sl = _verify_status_cn(str(r.get("verify_status") or "pending"), forward_eligible=fe, record_class=rc)
                    act_p = r.get("actual_price")
                    ae = r.get("abs_error")
                    rel_pct = round(100.0 * float(ae) / float(act_p), 3) if (ae is not None and act_p and float(act_p) > 0) else None
                    daily_items.append({
                        "layer": "daily_4model",
                        "prediction_id": r["prediction_id"],
                        "code": r["code"],
                        "signal_date": r["data_source_date"],
                        "target_date": r["target_date"],
                        "target_time": r["target_time"],
                        "horizon": h,
                        "horizon_label": DAILY_HORIZON_META.get(h, {}).get("label", h),
                        "model_name": m,
                        "model_label": DAILY_MODEL_META.get(m, {}).get("short_name", m),
                        "model_version": r["model_version"],
                        "feature_mode": r["feature_mode"],
                        "band_method": r["band_method"],
                        "band_method_label": _band_method_label(r["band_method"]),
                        "info_cutoff": r["info_cutoff"],
                        "generated_at": r["generated_at"],
                        "frozen_at": r.get("frozen_at") or r["generated_at"],
                        "verified_at": str(r.get("verified_at") or ""),
                        "anchor_price": r["ref_price"],
                        "pred_price": r["pred_price"],
                        "pred_low80": r["pred_low80"],
                        "pred_high80": r["pred_high80"],
                        "pred_low90": r["pred_low90"],
                        "pred_high90": r["pred_high90"],
                        "actual_price": act_p,
                        "abs_error": round(float(ae), 4) if ae is not None else None,
                        "rel_error_pct": rel_pct,
                        "in_80": r.get("in_80"),
                        "in_90": r.get("in_90"),
                        "verify_status": r["verify_status"],
                        "status_code": sc,
                        "status_label": sl,
                        "forward_eligible": fe,
                        "record_class": rc,
                        "audit_status": aud_st,
                        "verify_note": str(r.get("verify_note") or r.get("tbl_audit_reason") or ""),
                    })
        finally:
            conn.close()

    return {
        "ok": True,
        "read_only": True,
        "code": c6,
        "trade_date": td_filter,
        "model_name": m_filter,
        "available_dates": sorted(available_dates, reverse=True),
        "available_stocks": sorted(available_stocks),
        "counts": {
            "trajectory": len(trajectory_items),
            "rolling": len(rolling_items),
            "daily": len(daily_items),
            "total": len(trajectory_items) + len(rolling_items) + len(daily_items),
        },
        "trajectory": trajectory_items,
        "rolling": rolling_items,
        "daily": daily_items,
        "note": "仅读取 SQLite 中原始冻结记录，绝不事后重算冒充当时预测；缺失记录如实标注缺失，停牌/除权/暂缺分别标注。",
    }


def export_stock_forecast_history_readonly(
    code: str = "",
    *,
    trade_date: str = "",
    model_name: str = "",
    fmt: str = "md",
) -> tuple[str, str, str]:
    """Export strictly sanitized (ZERO secrets/paths/ledger) historical frozen forecasts as Markdown or CSV."""
    import csv
    import io
    from . import market_data as _md

    data = query_stock_forecast_history_readonly(code, trade_date=trade_date, model_name=model_name, limit=500)
    c_tag = data["code"] or "all"
    d_tag = data["trade_date"] or "all_dates"
    now_s = _md.now_beijing().strftime("%Y-%m-%d %H:%M:%S")

    if str(fmt).lower() == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            "layer", "code", "signal_or_trade_date", "target_date_or_time", "horizon", "model_name",
            "pred_price", "pred_low", "pred_high", "actual_price", "abs_error", "rel_error_pct",
            "in_band", "info_cutoff", "frozen_at", "verified_at", "forward_eligible", "status", "note",
        ])
        for r in data["daily"]:
            w.writerow([
                "daily_4model", r["code"], r["signal_date"], f"{r['target_date']} {r['target_time']}",
                r["horizon"], r["model_name"], r["pred_price"], r["pred_low80"], r["pred_high80"],
                r["actual_price"], r["abs_error"], r["rel_error_pct"], r["in_80"],
                r["info_cutoff"], r["frozen_at"], r["verified_at"], int(bool(r["forward_eligible"])),
                r["status_label"], r["verify_note"],
            ])
        for r in data["rolling"]:
            w.writerow([
                "intraday_rolling", r["code"], r["trade_date"], r["target_time"],
                f"{r['horizon_min']}m", r["model_name"], r["pred_price"], r["pred_low"], r["pred_high"],
                r["actual_price"], r["abs_error"], r["rel_error_pct"], r["in_band"],
                r["info_cutoff"], r["frozen_at"], r["verified_at"], int(bool(r["forward_eligible"])),
                r["status_label"], r["verify_note"],
            ])
        for r in data["trajectory"]:
            w.writerow([
                "trajectory_v0_v2", r["code"], r["trade_date"], r["trade_date"],
                r["version"], r["model_name"], r["pred_price"], r["pred_low"], r["pred_high"],
                r["actual_price"], r["abs_error"], r["rel_error_pct"], r["in_band"],
                r["info_cutoff"], r["frozen_at"], r["verified_at"], int(bool(r["forward_eligible"])),
                r["status_label"], r["run_mode"],
            ])
        return buf.getvalue(), "text/csv; charset=utf-8", f"forecast_review_{c_tag}_{d_tag}.csv"

    # Markdown report (sanitized, ready for GPT/Gemini cross-audit)
    lines = [
        f"# 历史冻结预测复盘导出（脱敏）",
        "",
        f"- 导出时间（北京时间）：{now_s}",
        f"- 筛选条件：股票 `{c_tag}` ｜ 日期 `{d_tag}` ｜ 模型 `{data['model_name'] or '全部'}`",
        f"- 协议版本：`{FORWARD_PROTOCOL_VERSION}`（仅读取原始冻结记录，未重算、不含任何密钥或个人账本明细）",
        f"- 记录汇总：日线四模型 {data['counts']['daily']} 条 ｜ 盘中1~60m滚动 {data['counts']['rolling']} 条 ｜ V0/V1/V2推演 {data['counts']['trajectory']} 条",
        "",
    ]
    lines.append("## 一、未来1～3日四模型冻结预测与核验")
    if not data["daily"]:
        lines.append("- （无匹配记录）")
    else:
        lines.append("| 股票 | 信号日 | 目标 | 模型 | 预测价 | 80%区间 | 实际价 | 绝对误差 | 相对误差% | 命中80% | 信息截止 | 冻结时间 | 前向资格 | 状态 |")
        lines.append("|---|---|---|---|---:|---|---:|---:|---:|---|---|---|---|---|")
        for r in data["daily"]:
            band = f"{r['pred_low80']}~{r['pred_high80']}" if r["pred_low80"] is not None else "--"
            in80_s = "是" if r["in_80"] == 1 else ("否" if r["in_80"] == 0 else "--")
            lines.append(
                f"| {r['code']} | {r['signal_date']} | {r['horizon']}({r['target_date']}) | {r['model_name']} | "
                f"{r['pred_price']} | {band} | {r['actual_price'] if r['actual_price'] is not None else '--'} | "
                f"{r['abs_error'] if r['abs_error'] is not None else '--'} | {r['rel_error_pct'] if r['rel_error_pct'] is not None else '--'} | "
                f"{in80_s} | {r['info_cutoff']} | {r['frozen_at']} | {'正式' if r['forward_eligible'] else '排除'} | {r['status_label']} |"
            )
    lines.append("")
    lines.append("## 二、盘中 1/3/5/15/30/60 分钟滚动预测")
    if not data["rolling"]:
        lines.append("- （无匹配记录）")
    else:
        lines.append("| 股票 | 日期 | 周期 | 模型 | 预测价 | 参考区间 | 实际价 | 绝对误差 | 相对误差% | 命中 | 信息截止 | 目标时间 | 资格 | 状态 |")
        lines.append("|---|---|---:|---|---:|---|---:|---:|---:|---|---|---|---|---|")
        for r in data["rolling"]:
            band = f"{r['pred_low']}~{r['pred_high']}" if r["pred_low"] is not None else "--"
            inb = "是" if r["in_band"] == 1 else ("否" if r["in_band"] == 0 else "--")
            lines.append(
                f"| {r['code']} | {r['trade_date']} | {r['horizon_min']}m | {r['model_name']} | {r['pred_price']} | {band} | "
                f"{r['actual_price'] if r['actual_price'] is not None else '--'} | {r['abs_error'] if r['abs_error'] is not None else '--'} | "
                f"{r['rel_error_pct'] if r['rel_error_pct'] is not None else '--'} | {inb} | {r['info_cutoff']} | {r['target_time']} | "
                f"{'正式' if r['forward_eligible'] else '排除'} | {r['status_label']} |"
            )
    lines.append("")
    lines.append("## 三、盘前 V0 / 竞价 V1 / 午盘 V2 推演")
    if not data["trajectory"]:
        lines.append("- （无匹配记录）")
    else:
        lines.append("| 股票 | 日期 | 版本 | 预计收盘 | 收盘区间 | 实际收盘 | 绝对误差 | 相对误差% | 冻结时间 | 资格 | 状态 |")
        lines.append("|---|---|---|---|---|---:|---:|---:|---|---|---|")
        for r in data["trajectory"]:
            band = f"{r['pred_low']}~{r['pred_high']}" if r["pred_low"] is not None else "--"
            lines.append(
                f"| {r['code']} | {r['trade_date']} | {r['version']} | {r['pred_price'] if r['pred_price'] is not None else '--'} | {band} | "
                f"{r['actual_price'] if r['actual_price'] is not None else '--'} | {r['abs_error'] if r['abs_error'] is not None else '--'} | "
                f"{r['rel_error_pct'] if r['rel_error_pct'] is not None else '--'} | {r['frozen_at']} | "
                f"{'正式' if r['forward_eligible'] else '排除'} | {r['status_label']} |"
            )
    return "\n".join(lines) + "\n", "text/markdown; charset=utf-8", f"forecast_review_{c_tag}_{d_tag}.md"


def get_forward_progress_summary(model_dir: Path | None = None) -> dict[str, Any]:
    """v1.10.4.7 P0-04 / P1-11 / Part II §8: Strictly READ-ONLY summary of 2027 forward milestones,
    exact today-vs-cumulative matured/verified counts, per-group 20/30/40-day progress,
    strict multi-stock minute-archive completeness, interval quality monitoring, and runtime environment."""
    from . import market_data as _md

    now_bj = _md.now_beijing()
    today_str = now_bj.date().isoformat()
    now_hhmm = now_bj.strftime("%H:%M")
    lb_2027 = get_daily_model_leaderboard(cohort="forward_2027", model_dir=model_dir)
    rows_2027 = lb_2027.get("rows") or []
    non_base_rows = [r for r in rows_2027 if r.get("model_name") != "naive_persistence"]

    # P1-11: Per-(horizon, model_name, feature_mode, model_version, protocol_version) 20/30/40d progress!
    group_progress: list[dict[str, Any]] = []
    for r in rows_2027:
        dd = int(r.get("distinct_days") or 0)
        pd_cnt = int(r.get("paired_days") or 0)
        group_progress.append({
            "horizon": r["horizon"],
            "model_name": r["model_name"],
            "feature_mode": r["feature_mode"],
            "model_version": r.get("model_version") or "",
            "protocol_version": FORWARD_PROTOCOL_VERSION,
            "paired_days": pd_cnt,
            "verified_days": dd,
            "reached_20d": pd_cnt >= 20,
            "reached_30d": pd_cnt >= 30,
            "reached_40d_rolling_conformal": dd >= 40,
            "target_days_conformal": 40,
        })

    fastest_paired_group = max(non_base_rows, key=lambda x: int(x.get("paired_days") or 0), default=None)
    paired_days_2027 = int(fastest_paired_group.get("paired_days") or 0) if fastest_paired_group else 0
    fastest_paired_label = (
        f"{fastest_paired_group['horizon']}·{fastest_paired_group['model_name']}·{fastest_paired_group['feature_mode']}"
        if fastest_paired_group else "暂无分组"
    )
    fastest_conformal_group = max(group_progress, key=lambda x: x["verified_days"], default=None)
    max_single_model_days = int(fastest_conformal_group["verified_days"]) if fastest_conformal_group else 0
    fastest_conformal_label = (
        f"{fastest_conformal_group['horizon']}·{fastest_conformal_group['model_name']}·{fastest_conformal_group['feature_mode']}"
        if fastest_conformal_group else "暂无分组"
    )
    verified_days_2027 = int((lb_2027.get("cohorts_summary") or {}).get("forward_2027", {}).get("distinct_days") or 0)

    # Part II §8: Interval quality monitor (fixed vs online rolling conformal, degradation flags — NEVER auto-retrains!)
    interval_alerts: list[dict[str, Any]] = []
    interval_comparison: list[dict[str, Any]] = []
    for r in rows_2027:
        dd = int(r.get("distinct_days") or 0)
        cov80 = r.get("cov80_pct")
        f_cov80 = r.get("fixed_cov80_pct")
        is80 = r.get("interval_score_80")
        f_is80 = r.get("fixed_interval_score_80")
        w80 = r.get("mean_width80")
        sk = r.get("skill_pct")
        flags: list[str] = []
        if dd >= 10:
            if cov80 is not None and float(cov80) < 68.0:
                flags.append(f"80%区间真实覆盖率偏低({cov80:.1f}% < 68%)")
            if cov80 is not None and float(cov80) > 94.0:
                flags.append(f"80%区间可能异常偏宽(覆盖率 {cov80:.1f}%，须核查均宽与Interval Score)")
            if r.get("model_name") != "naive_persistence" and sk is not None and float(sk) < -3.0:
                flags.append(f"研究表现退化：较现价基准 Skill={sk:+.2f}%（仅提示，不自动重训或修改模型）")
        item = {
            "horizon": r["horizon"],
            "model_name": r["model_name"],
            "feature_mode": r["feature_mode"],
            "distinct_days": dd,
            "verified_n": int(r.get("verified_n") or 0),
            "cov80_pct": cov80,
            "cov90_pct": r.get("cov90_pct"),
            "mean_width80": w80,
            "interval_score_80": is80,
            "fixed_cov80_pct": f_cov80,
            "fixed_interval_score_80": f_is80,
            "rolling_conformal_eligible": dd >= 40,
            "degradation_flags": flags,
        }
        interval_comparison.append(item)
        if flags:
            interval_alerts.append({
                "group": f"{r['horizon']}·{r['model_name']}·{r['feature_mode']}",
                "distinct_days": dd,
                "flags": flags,
            })

    today_cum = {
        "date": today_str,
        "new_frozen_today": 0,
        "reused_frozen_today": 0,
        "expected_events_today": 0,
        "due_today": 0,
        "matured_as_of_now_today": 0,
        "matured_today": 0,  # Strictly today's matured count (NOT historical cumulative!)
        "verified_today": 0,
        "cumulative_matured_2027": 0,
        "cumulative_verified_2027": 0,
        "missing_retry_total": 0,
        "excluded_today": 0,
        "last_forecast_frozen_at": "",
        "last_verified_at": "",
    }

    minute_days_complete = 0
    minute_days_any = 0
    minute_stock_coverage = 0
    minute_latest_date = ""
    per_stock_complete_days: dict[str, int] = {}
    daily_minute_breakdown: list[dict[str, Any]] = []
    sample_completeness_rate_pct: float | None = None
    protocol_valid_trading_days = 0
    single_stock_complete_days = 0
    missing_target_pool_days = 0
    excluded_invalid_minute_rows = 0
    single_stock_warning = False
    minute_criteria = (
        "正式多股研究有效日要求：真实交易日、存在事前登记目标采集池(minute_monitor_windows且目标≥3只)、"
        "单股精确覆盖全部240根合法交易时段已完成真实1m OHLCV（排除时段外/演示/未来分钟）、"
        "且目标池内完整股票数≥3且覆盖率≥80%。单股完整日仅计入该股个人归档；探索30日与正式留出50日严格不重叠。"
    )

    conn = _open_readonly_conn()
    if conn is not None:
        try:
            if _table_exists_ro(conn, "daily_model_forecasts"):
                # Strictly exclude historical_2026 / non-official / unverified price_basis from 2027 official forward counters
                off_where = (
                    "record_class='official_forward' AND forward_eligible=1 "
                    "AND target_date>='2027-01-01' "
                    "AND price_basis='raw_unadjusted' "
                    "AND price_basis_source IN ('tencent_day_raw','sina_day_raw','exchange_raw_official') "
                    "AND COALESCE(price_basis_evidence,'')!=''"
                )
                r1 = conn.execute(
                    f"SELECT COUNT(*) FROM daily_model_forecasts WHERE substr(COALESCE(NULLIF(frozen_at,''), generated_at),1,10)=? AND {off_where}",
                    (today_str,),
                ).fetchone()
                today_cum["new_frozen_today"] = int(r1[0] or 0) if r1 else 0

                r_due = conn.execute(
                    f"SELECT target_time, verify_status FROM daily_model_forecasts WHERE target_date=? AND {off_where}",
                    (today_str,),
                ).fetchall()
                today_cum["due_today"] = len(r_due)
                mat_now = 0
                for row_d in r_due:
                    tt = str(row_d[0] or "15:00")[:5]
                    if now_hhmm >= tt or str(row_d[1] or "") in ("verified", "missing_data_retry", "unobservable_suspended", "unobservable_corporate_action"):
                        mat_now += 1
                today_cum["matured_as_of_now_today"] = mat_now
                today_cum["matured_today"] = mat_now

                r2 = conn.execute(
                    f"SELECT COUNT(*) FROM daily_model_forecasts WHERE substr(COALESCE(verified_at,''),1,10)=? AND verify_status='verified' AND {off_where}",
                    (today_str,),
                ).fetchone()
                today_cum["verified_today"] = int(r2[0] or 0) if r2 else 0

                r_cum_mat = conn.execute(
                    f"SELECT COUNT(*) FROM daily_model_forecasts WHERE target_date<=? AND {off_where} AND (target_date<? OR target_time<=? OR verify_status!='pending')",
                    (today_str, today_str, now_hhmm),
                ).fetchone()
                today_cum["cumulative_matured_2027"] = int(r_cum_mat[0] or 0) if r_cum_mat else 0

                r_cum_ver = conn.execute(
                    f"SELECT COUNT(*) FROM daily_model_forecasts WHERE verify_status='verified' AND {off_where}"
                ).fetchone()
                today_cum["cumulative_verified_2027"] = int(r_cum_ver[0] or 0) if r_cum_ver else 0

                r4 = conn.execute(
                    f"SELECT COUNT(*) FROM daily_model_forecasts WHERE verify_status='missing_data_retry' AND {off_where}"
                ).fetchone()
                today_cum["missing_retry_total"] = int(r4[0] or 0) if r4 else 0

                r5 = conn.execute(
                    "SELECT COUNT(*) FROM daily_model_forecasts WHERE substr(COALESCE(NULLIF(frozen_at,''), generated_at),1,10)=? AND (forward_eligible=0 OR record_class!='official_forward' OR price_basis!='raw_unadjusted')",
                    (today_str,),
                ).fetchone()
                today_cum["excluded_today"] = int(r5[0] or 0) if r5 else 0

                r6 = conn.execute(
                    "SELECT MAX(COALESCE(NULLIF(frozen_at,''), generated_at)), MAX(NULLIF(verified_at,'')) FROM daily_model_forecasts"
                ).fetchone()
                if r6:
                    today_cum["last_forecast_frozen_at"] = str(r6[0] or "")
                    today_cum["last_verified_at"] = str(r6[1] or "")

            if _table_exists_ro(conn, "daily_forecast_events"):
                re1 = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(reused_frozen_count),0) FROM daily_forecast_events WHERE event_date=?",
                    (today_str,),
                ).fetchone()
                if re1:
                    today_cum["expected_events_today"] = int(re1[0] or 0)
                    today_cum["reused_frozen_today"] = int(re1[1] or 0)

            if _table_exists_ro(conn, "minute_bars"):
                # v1.10.4.8 #4: Exact 240 canonical CN regular trading-session minutes (NEVER raw COUNT>=240!),
                # exclude off-session / demo / future / non-trading-day bars, require pre-recorded target pool,
                # never count single-stock complete days as multi-stock protocol_valid_trading_days,
                # and strictly separate exploration (first 30 valid days) vs holdout (subsequent 50 valid days)!
                from . import minute_archive as _ma_mod

                valid_mins_240 = set(_ma_mod._TRADING_MINUTES_240)
                expected_min_cnt = len(valid_mins_240)
                mb_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(minute_bars)").fetchall()}
                has_src_col = "source" in mb_cols
                sel_sql = (
                    "SELECT trade_date, code, minute_time, source FROM minute_bars "
                    "WHERE bar_kind='minute_ohlc' AND complete=1 AND open > 0 AND high >= low AND close > 0"
                    if has_src_col
                    else "SELECT trade_date, code, minute_time, '' AS source FROM minute_bars "
                         "WHERE bar_kind='minute_ohlc' AND complete=1 AND open > 0 AND high >= low AND close > 0"
                )
                _BAD_MIN_SRCS = {"demo", "mock", "synthetic"}
                valid_min_by_day_code: dict[tuple[str, str], set[str]] = {}
                observed_by_day: dict[str, set[str]] = {}
                all_d: set[str] = set()

                for mr in conn.execute(sel_sql).fetchall():
                    td = str(mr[0] or "")[:10]
                    cd = str(mr[1] or "")
                    mt = str(mr[2] or "")[:5]
                    src = str(mr[3] or "").strip().lower()
                    if (
                        not td
                        or not cd
                        or not ledger.trading(td)
                        or td > today_str
                        or (td == today_str and mt >= now_hhmm)
                        or mt not in valid_mins_240
                        or src in _BAD_MIN_SRCS
                    ):
                        excluded_invalid_minute_rows += 1
                        continue
                    all_d.add(td)
                    observed_by_day.setdefault(td, set()).add(cd)
                    valid_min_by_day_code.setdefault((td, cd), set()).add(mt)

                target_by_day: dict[str, set[str]] = {}
                if _table_exists_ro(conn, "minute_monitor_windows"):
                    for wr in conn.execute("SELECT trade_date, code FROM minute_monitor_windows").fetchall():
                        tdw, cdw = str(wr[0] or "")[:10], str(wr[1] or "")
                        if tdw and cdw and ledger.trading(tdw) and tdw <= today_str:
                            target_by_day.setdefault(tdw, set()).add(cdw)

                complete_by_day: dict[str, set[str]] = {}
                stocks_complete: set[str] = set()
                for (td, cd), mset in valid_min_by_day_code.items():
                    if len(mset) == expected_min_cnt:
                        complete_by_day.setdefault(td, set()).add(cd)
                        stocks_complete.add(cd)
                        per_stock_complete_days[cd] = per_stock_complete_days.get(cd, 0) + 1

                total_pairs = 0
                complete_pairs = 0
                for td in sorted(all_d | set(target_by_day.keys()), reverse=True):
                    prerec_targets = target_by_day.get(td) or set()
                    has_prerec = len(prerec_targets) > 0
                    comp_set = complete_by_day.get(td) or set()
                    if has_prerec:
                        tgt_n = len(prerec_targets)
                        comp_in_tgt = len(comp_set & prerec_targets)
                        cov_pct: float | None = round(100.0 * comp_in_tgt / tgt_n, 1)
                        total_pairs += tgt_n
                        complete_pairs += comp_in_tgt
                        denom_status = "prerecorded_target_pool"
                    else:
                        tgt_n = 0
                        comp_in_tgt = 0
                        cov_pct = None
                        denom_status = "missing_prerecorded_targets"
                        if comp_set:
                            missing_target_pool_days += 1

                    # Strict multi-stock protocol day: requires pre-recorded target pool (>=3 stocks),
                    # >=3 complete stocks inside target pool, and >=80% target coverage!
                    is_proto_day = bool(
                        has_prerec
                        and tgt_n >= 3
                        and comp_in_tgt >= 3
                        and cov_pct is not None
                        and cov_pct >= 80.0
                    )
                    if is_proto_day:
                        protocol_valid_trading_days += 1
                    elif len(comp_set) >= 1 and (not has_prerec or tgt_n < 3 or comp_in_tgt < 3):
                        single_stock_complete_days += 1

                    daily_minute_breakdown.append({
                        "trade_date": td,
                        "complete_stock_count": len(comp_set),
                        "complete_in_target_count": comp_in_tgt,
                        "target_stock_count": tgt_n,
                        "stock_coverage_pct": cov_pct,
                        "denominator_status": denom_status,
                        "protocol_valid": is_proto_day,
                        "single_stock_only": bool(len(comp_set) >= 1 and not is_proto_day),
                    })

                minute_days_any = len(all_d)
                minute_days_complete = len(complete_by_day)
                minute_stock_coverage = len(stocks_complete)
                minute_latest_date = max(all_d) if all_d else ""
                sample_completeness_rate_pct = round(100.0 * complete_pairs / total_pairs, 1) if total_pairs > 0 else None
                if minute_days_complete > 0 and (protocol_valid_trading_days == 0 or minute_stock_coverage < 3):
                    single_stock_warning = True
        finally:
            conn.close()

    def _ms(title: str, cur: int, target: int, unit: str, desc: str) -> dict[str, Any]:
        pct = round(min(100.0, 100.0 * cur / max(target, 1)), 1)
        return {
            "title": title,
            "current": cur,
            "target": target,
            "unit": unit,
            "pct": pct,
            "reached": cur >= target,
            "description": desc,
        }

    # Strictly disjoint exploration (first 30 protocol-valid days) vs independent holdout (next 50 protocol-valid days)
    exploration_valid_days = min(protocol_valid_trading_days, 30)
    holdout_valid_days = max(0, protocol_valid_trading_days - 30)

    return {
        "protocol_version": FORWARD_PROTOCOL_VERSION,
        "generated_at": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "today_cumulative": today_cum,
        "forward_2027": {
            "paired_trading_days": paired_days_2027,
            "fastest_paired_group": fastest_paired_label,
            "verified_trading_days": verified_days_2027,
            "max_single_model_verified_days": max_single_model_days,
            "fastest_conformal_group": fastest_conformal_label,
            "group_progress": group_progress,
            "cohorts_summary": lb_2027.get("cohorts_summary"),
            "coverage_summary": lb_2027.get("coverage_summary"),
            "interval_quality_monitor": {
                "groups": interval_comparison,
                "degradation_alerts": interval_alerts,
                "note": "同步监控80%/90%覆盖率、区间均宽、Interval Score及固定共形vs在线滚动共形对照；退化仅作研究提示，绝不自动重训或修改模型。",
            },
            "milestones": [
                _ms(f"初步观察门槛（进度最快的单组：{fastest_paired_label}）", paired_days_2027, 20, "个独立配对交易日", "仅显示进度最快的单组，不代表全部模型均已达标"),
                _ms(f"候选评价门槛（进度最快的单组：{fastest_paired_label}）", paired_days_2027, 30, "个独立配对交易日", "每个模型/周期/特征模式须独立达到30个配对交易日"),
                _ms(f"在线滚动共形启用（进度最快的单组：{fastest_conformal_label}）", max_single_model_days, 40, "个单组核验交易日", "按模型×周期×特征×版本独立满足40个有效核验日后启用"),
            ],
            "note": "所有进度均严格按独立交易日与模型×周期×特征×版本分组统计；顶部进度条仅代表进度最快的单组，绝不暗示全部模型已达标。",
        },
        "minute_archive_progress": {
            "complete_trading_days": minute_days_complete,
            "protocol_valid_trading_days": protocol_valid_trading_days,
            "exploration_valid_days": exploration_valid_days,
            "holdout_valid_days": holdout_valid_days,
            "single_stock_complete_days": single_stock_complete_days,
            "missing_target_pool_days": missing_target_pool_days,
            "excluded_invalid_minute_rows": excluded_invalid_minute_rows,
            "any_trading_days": minute_days_any,
            "complete_stock_coverage": minute_stock_coverage,
            "per_stock_complete_days": per_stock_complete_days,
            "daily_breakdown": daily_minute_breakdown[:30],
            "sample_completeness_rate_pct": sample_completeness_rate_pct,
            "single_stock_warning": single_stock_warning,
            "latest_minute_date": minute_latest_date,
            "criteria": minute_criteria,
            "milestones": [
                _ms("分钟探索研究（前30个协议有效日）", exploration_valid_days, 30, "个协议有效交易日", "须事前登记目标池≥3只、精准240根合法交易时段1m且覆盖率≥80%；单股完整日仅计入个人归档"),
                _ms("分钟正式留出研究（独立后续50日）", holdout_valid_days, 50, "个独立留出有效日", "严格与前30日探索样本不重叠，仅在第31个协议有效日起累计"),
            ],
        },
        "runtime_env": get_runtime_environment_summary(model_dir),
    }


def load_v11047_precision_study() -> dict[str, Any] | None:
    """Load the archived v1.10.4.7 A/B + deep precision study JSON (preserved untouched)."""
    p = BASE_DIR / "docs" / "reports" / "v11047" / "v11047_ab_and_precision_study.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_v11048_precision_study() -> dict[str, Any] | None:
    """Load the v1.10.4.8 calendar-strict A/B + deep precision breakdown study JSON if present."""
    p = BASE_DIR / "docs" / "reports" / "v11048" / "v11048_ab_and_precision_study.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def get_model_growth_archives(model_dir: Path | None = None) -> dict[str, Any]:
    """Part II §9: Long-term Model Growth Archives for all 4 daily models and 3 minute models.

    Tracks model version, training range, feature set & price basis, artifact SHA-256 hashes,
    initial historical review evaluation, 2027 live forward performance & coverage, environment summary,
    version history, and strict manual-approval promotion governance (never overwrites old predictions).
    """
    from . import market_data as _md, rolling_forecast as _rf, rolling_models as _rm

    now_bj = _md.now_beijing()
    mdir = Path(model_dir or _default_model_dir())
    man_path = mdir / "manifest.json"
    man: dict[str, Any] = {}
    if man_path.is_file():
        try:
            man = json.loads(man_path.read_text(encoding="utf-8"))
        except Exception:
            man = {}
    arts = man.get("artifacts") or {}
    bstat = get_bundle_status(mdir)
    pms = bstat.get("per_model_status") or {}
    lb_2027 = get_daily_model_leaderboard(cohort="forward_2027", model_dir=mdir)
    rows_2027 = lb_2027.get("rows") or []
    study_cur = load_v11048_precision_study() or load_v11047_precision_study() or {}
    dp_cur = study_cur.get("daily_precision_breakdown") or {}
    dm_cur = study_cur.get("dataset_meta") or {}

    daily_archives: list[dict[str, Any]] = []
    for m_name in DAILY_MODEL_ORDER:
        meta = DAILY_MODEL_META[m_name]
        st = pms.get(m_name) or {}
        is_active = True if m_name == "naive_persistence" else bool(st.get("active"))
        # Initial 2026 historical review snapshot (5~45 yuan focus + overall)
        hist_eval = {}
        env_perf = {}
        for h_k in DAILY_HORIZON_ORDER:
            h_node = dp_cur.get(h_k) or {}
            ov = (h_node.get("overall") or {}).get(m_name)
            f5 = (h_node.get("focus_5_45") or {}).get(m_name)
            if ov or f5:
                hist_eval[h_k] = {
                    "overall_mae": (ov or {}).get("mae_yuan"),
                    "overall_skill_pct": (ov or {}).get("skill_pct"),
                    "focus_5_45_mae": (f5 or {}).get("mae_yuan"),
                    "focus_5_45_rel_pct": (f5 or {}).get("mean_rel_err_pct"),
                    "focus_5_45_skill_pct": (f5 or {}).get("skill_pct"),
                    "focus_5_45_cov80_pct": (f5 or {}).get("cov80_pct"),
                    "evidence_status": (f5 or ov or {}).get("evidence_status"),
                }
            if h_k == "T+1_close" and h_node:
                for env_k in ("by_market_light", "by_volatility"):
                    env_sub = {}
                    for bucket_k, bucket_m in (h_node.get(env_k) or {}).items():
                        bm = bucket_m.get(m_name) or {}
                        if bm.get("n"):
                            env_sub[bucket_k] = {
                                "n": bm.get("n"),
                                "mae_yuan": bm.get("mae_yuan"),
                                "skill_pct": bm.get("skill_pct"),
                                "cov80_pct": bm.get("cov80_pct"),
                            }
                    env_perf[env_k] = env_sub

        # 2027 live forward performance per horizon
        fw_rows = [r for r in rows_2027 if r.get("model_name") == m_name]
        fw_2027 = {
            f"{r['horizon']}|{r['feature_mode']}": {
                "horizon": r["horizon"],
                "feature_mode": r["feature_mode"],
                "paired_days": r.get("paired_days", 0),
                "verified_n": r.get("verified_n", 0),
                "pred_coverage_pct": r.get("pred_coverage_pct"),
                "mae": r.get("mae"),
                "skill_pct": r.get("skill_pct"),
                "cov80_pct": r.get("cov80_pct"),
                "interval_score_80": r.get("interval_score_80"),
                "lifecycle": r.get("lifecycle"),
            }
            for r in fw_rows
        }

        stk_n = int(dm_cur.get("stock_count") or 473)
        tot_rows = int(dm_cur.get("total_panel_rows") or 686198)
        daily_archives.append({
            "model_scope": "daily_close_only",
            "model_name": m_name,
            "display_name": meta["display_name"],
            "short_name": meta["short_name"],
            "description": meta["desc"],
            "active": is_active,
            "inactive_reason": "" if is_active else str(st.get("reason") or ""),
            "model_version": str(man.get("model_bundle_version") or "v1.10.4.1-leakfree-calibrated-1"),
            "trained_at": str(man.get("trained_at") or ""),
            "training_window": f"2021-01 ~ 2024-12 训练，2025 校准，2026 历史复核（实际 {stk_n} 只主板股票，{tot_rows:,} 条日线行）；2027 起正式前向冻结验证",
            "features_and_basis": {
                "feature_version_full": str(man.get("feature_version") or "v11041-causal-daily-18f"),
                "feature_version_degraded": str(man.get("feature_version_degraded") or "v11041-causal-daily-17f-nobreadth"),
                "price_basis": "raw_unadjusted（强制可追溯原始未复权确认日线）",
                "calibration_method": str(man.get("calibration_method") or "vol_normalized_conformal"),
            },
            "artifact_hashes": {
                "data_sha256": str(man.get("data_sha256") or ""),
                "json_sha256": str(arts.get("json_sha256") or ""),
                "pkl_sha256": str(arts.get("pkl_sha256") or ""),
            },
            "initial_historical_review_2026": hist_eval,
            "environment_performance_t1_close": env_perf,
            "forward_2027_live": fw_2027,
            "version_history": [
                {"version": "v1.10.4.1-leakfree-calibrated-1", "date": "2027-01-01", "reason": "初始无泄漏日线收盘模型包与波动率标准化共形校准冻结为长期基线"},
                {"version": "v1.10.4.7-eval-only", "date": "2027-01-02", "reason": "保持模型零重训，补充7档价格分层、三分类混淆矩阵、A/B候选专项拆解与成长档案"},
                {"version": "v1.10.4.8-integrity-hotfix", "date": "2027-01-02", "reason": "严格交易日历映射复核、跌停顺延与<100股预算拒单纠错、统一三分类平盘口径与事前多数类基准（模型零重训）"},
            ],
            "governance": {
                "baseline_preserved": True,
                "candidate_promotion_rule": "任何新特征/新算法仅作为独立版本并行预测，严禁覆盖旧预测或回填历史榜；晋升须经独立前向验证及人工批准。",
            },
        })

    # Minute models (3 families across 1/3/5/15/30/60m) — strictly 2027 forward cohort!
    m_lb = _rf.compute_leaderboard(cohort="forward_2027")
    m_entries = m_lb.get("horizons") or []
    minute_archives: list[dict[str, Any]] = []
    for fam in _rm.MODEL_ORDER:
        fam_rows = [e for e in m_entries if e.get("model_family") == fam]
        minute_archives.append({
            "model_scope": "intraday_rolling_1_to_60m",
            "model_name": fam,
            "display_name": _rm.LABELS.get(fam, fam),
            "description": _rm.DESCRIPTIONS.get(fam, ""),
            "active": True,
            "model_version": str(_rf.ROLLING_MODEL_VERSION),
            "training_window": "无历史参数拟合（纯因果在线公式模型）；待积累30个协议有效完整分钟交易日探索研究、50日独立留出验证",
            "features_and_basis": {
                "price_basis": "real_completed_1m_ohlcv（排除形成中分钟与演示数据）",
                "calibration_method": "uncalibrated_ewma_reference_band（未校准参考带）",
            },
            "forward_by_horizon": {
                f"{e['horizon_min']}m": {
                    "verified_samples": e.get("verified_samples", 0),
                    "distinct_days": e.get("distinct_days", 0),
                    "mae": e.get("mae"),
                    "baseline_mae": e.get("baseline_mae"),
                    "skill": e.get("skill"),
                    "band_hit_rate_pct": e.get("band_hit_rate_pct"),
                    "coverage": e.get("coverage"),
                    "status": e.get("status"),
                }
                for e in fam_rows
            },
            "version_history": [
                {"version": str(_rf.ROLLING_MODEL_VERSION), "date": "2027-01-01", "reason": "保持三分钟模型参数不变，统一覆盖1/3/5/15/30/60分钟并行竞争与核验"},
            ],
            "governance": {
                "baseline_preserved": True,
                "candidate_promotion_rule": "研究观察状态，不得自动升级为正式交易依据或放宽持仓硬止损。",
            },
        })

    return {
        "ok": True,
        "protocol_version": FORWARD_PROTOCOL_VERSION,
        "generated_at": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "daily_models": daily_archives,
        "minute_models": minute_archives,
        "governance_note": "保留现有全部模型作为长期基线；未来任何新算法仅能以独立版本并行运行，严禁覆盖旧预测或回填历史排行榜；模型晋升须独立前向验证及人工批准。",
    }
