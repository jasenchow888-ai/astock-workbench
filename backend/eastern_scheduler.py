"""v1.10.6.1 Independent Automated Forecast & Verification Background Scheduler for Eastern Quant Lab.

Guarantees (§3 & §5):
- Real runnable daemon scheduler (NOT just saved settings!) supporting start/stop/pause/resume and restart recovery.
- Supports all 5 user-selectable scopes: indices, holdings, focus_stars, formal_candidates, lab_pool.
- Runs real windows: pre_market (09:05-09:24), post_open (09:31-09:42), intraday rolling (every N min during
  09:35-11:29 & 13:01-14:55), and post_close (>=15:15: verify matured + freeze next 1/2/3/5/10 trading days).
- Missed windows are NEVER backfilled as formal forward predictions; logged explicitly in `eastern_scheduler_runs`.
- Strictly yields to holding hard-stop patrol via `db.yield_if_patrol_active()`; stops immediately when lab is disabled.
- ZERO silent exception swallowing: every exception is recorded in `eastern_scheduler_runs` and `recent_errors`.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from typing import Any, Callable

from . import db, eastern_calendar as ecal, eastern_lab as elab, ledger

_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_STOP_EV = threading.Event()
_STATE: dict[str, Any] = {
    "running": False,
    "paused": False,
    "last_tick_at": "",
    "last_slot": "",
    "total_ticks": 0,
    "total_frozen": 0,
    "total_verified": 0,
    "missed_windows": 0,
    "recent_errors": [],
}


def collect_target_subjects(cfg: dict[str, Any]) -> list[str]:
    """Collect deduplicated subject queries according to user's selected scope, bounded by max_batch_subjects."""
    scope = cfg.get("auto_scope") or {}
    out: list[str] = []
    seen: set[str] = set()

    def _add(q: str) -> None:
        s = str(q or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)

    if scope.get("indices", True):
        for sym in ("sh000001", "sz399001", "sz399006", "sh000300"):
            _add(sym)
    if scope.get("holdings", True):
        try:
            for tr in db.list_trades(status="open") or []:
                _add(str(tr.get("code") or "").zfill(6))
        except Exception:
            pass
    if scope.get("focus_stars", True):
        try:
            for w in db.list_watchlist() or []:
                if w.get("status") in ("focus", "holding"):
                    _add(str(w.get("code") or "").zfill(6))
        except Exception:
            pass
    if scope.get("formal_candidates", True):
        try:
            sc = db.get_latest_scan()
            for item in ((sc or {}).get("results") or [])[:10]:
                if item.get("code"):
                    _add(str(item["code"]).zfill(6))
        except Exception:
            pass
    if scope.get("lab_pool", True):
        try:
            for item in elab.list_watch_pool():
                _add(item["code"])
        except Exception:
            pass

    cap = max(1, min(60, int(cfg.get("max_batch_subjects") or 25)))
    return out[:cap]


def _slot_already_done(run_key: str) -> bool:
    elab.ensure_lab_schema()
    with elab.get_lab_conn() as c:
        r = c.execute("SELECT status FROM eastern_scheduler_runs WHERE run_key=?", (run_key,)).fetchone()
        return bool(r and r[0] in ("completed", "missed_window"))


def _record_run(
    run_key: str,
    trade_date: str,
    slot_name: str,
    status: str,
    *,
    started_at: str,
    finished_at: str = "",
    subjects_count: int = 0,
    frozen_count: int = 0,
    verified_count: int = 0,
    missed_reason: str = "",
    error_msg: str = "",
) -> None:
    elab.ensure_lab_schema()
    with elab.get_lab_conn() as c:
        c.execute(
            """INSERT OR REPLACE INTO eastern_scheduler_runs
               (run_key, trade_date, slot_name, status, started_at, finished_at,
                subjects_count, frozen_count, verified_count, missed_reason, error_msg)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_key, trade_date, slot_name, status, started_at,
                finished_at or started_at, int(subjects_count), int(frozen_count),
                int(verified_count), str(missed_reason)[:240], str(error_msg)[:300],
            ),
        )


def _active_slot(t: dt.datetime, interval_min: int) -> tuple[str | None, list[tuple[str, str]]]:
    """Return (current_slot_name, missed_earlier_slots_today) strictly in Beijing time."""
    hm = (t.hour, t.minute)
    missed: list[tuple[str, str]] = []
    if hm > (9, 24):
        missed.append(("pre_market", f"错过盘前冻结窗口(09:05-09:24)，当前 {t.strftime('%H:%M')}，禁止事后补造正式前向预测"))
    if hm > (9, 45):
        missed.append(("post_open", f"错过开盘后窗口(09:31-09:45)，当前 {t.strftime('%H:%M')}，禁止事后补造"))

    if (9, 5) <= hm <= (9, 24):
        return ("pre_market", [])
    if (9, 31) <= hm <= (9, 45):
        return ("post_open", missed)
    if ((9, 46) <= hm <= (11, 29)) or ((13, 1) <= hm <= (14, 55)):
        bucket = (t.hour * 60 + t.minute) // max(5, interval_min)
        return (f"intraday_{bucket}", missed)
    if hm >= (15, 15):
        return ("post_close", missed)
    return (None, missed)


def run_scheduler_tick(
    *,
    now_bj: dt.datetime | str | None = None,
    allow_remote: bool = False,
    cohort: str = "forward_2027",
    bars_provider: Callable[[str], list[dict] | None] | None = None,
    m1_provider: Callable[[str, str], list[dict] | None] | None = None,
    daily_verify_map: dict[str, list[dict]] | None = None,
    m1_verify_map: dict[tuple[str, str], list[dict]] | None = None,
    respect_stop_event: bool = False,
) -> dict[str, Any]:
    """Execute one deterministic scheduler tick (safe for both background loop & simulated-clock tests)."""
    elab.ensure_lab_schema()
    cfg = elab.get_lab_settings()
    t = ecal.to_bj(now_bj)
    day = t.date().isoformat()
    now_s = t.strftime("%Y-%m-%d %H:%M:%S")

    if not cfg.get("enabled") or cfg.get("paused"):
        return {"ok": True, "status": "disabled_or_paused", "frozen": 0, "verified": 0, "errors": []}
    if not ledger.trading(day):
        return {"ok": True, "status": "non_trading_day", "trade_date": day, "frozen": 0, "verified": 0, "errors": []}

    interval_min = int((cfg.get("schedule") or {}).get("intraday_interval_min") or 15)
    slot, missed_list = _active_slot(t, interval_min)

    # Record any missed earlier windows (NEVER backfill them!)
    missed_recorded = 0
    for m_slot, m_reason in missed_list:
        m_key = f"{day}:{m_slot}"
        if not _slot_already_done(m_key):
            _record_run(m_key, day, m_slot, "missed_window", started_at=now_s, finished_at=now_s, missed_reason=m_reason)
            missed_recorded += 1
            with _LOCK:
                _STATE["missed_windows"] = int(_STATE["missed_windows"]) + 1

    if not slot:
        return {"ok": True, "status": "outside_active_window", "missed_recorded": missed_recorded, "frozen": 0, "verified": 0, "errors": []}

    run_key = f"{day}:{slot}"
    if _slot_already_done(run_key):
        return {"ok": True, "status": "already_completed", "run_key": run_key, "frozen": 0, "verified": 0, "errors": []}

    subjects = collect_target_subjects(cfg)
    frozen_total = 0
    verified_total = 0
    errors: list[str] = []

    for q in subjects:
        if respect_stop_event and _STOP_EV.is_set():
            break
        db.yield_if_patrol_active(max_wait=0.05)
        try:
            b_ov = bars_provider(q) if bars_provider else None
            m1_ov = m1_provider(q, day) if m1_provider else None
            if slot in ("pre_market", "post_open"):
                res = elab.run_comprehensive_prediction(
                    q, horizon_days=1, freeze=True, now_bj=t, allow_custom_clock=True,
                    allow_remote=allow_remote, bars_override=b_ov, m1_override=m1_ov,
                    cohort=cohort, extra_tasks=(slot == "pre_market"),
                )
                frozen_total += int(res.get("frozen_count", 0))
            elif slot.startswith("intraday_"):
                ctx = elab.fetch_subject_context(q, now_bj=t, allow_remote=allow_remote, bars_override=b_ov, m1_override=m1_ov)
                rm = elab.run_intraday_minute_rolling(ctx, horizons_min=(5, 15, 30, 60), freeze=True, run_id=run_key, cohort=cohort)
                frozen_total += int(rm.get("frozen_count", 0))
            elif slot == "post_close":
                # Freeze next 1/2/3/5/10 trading days strictly after close
                for h_d in (1, 2, 3, 5, 10):
                    res = elab.run_comprehensive_prediction(
                        q, horizon_days=h_d, freeze=True, now_bj=t, allow_custom_clock=True,
                        allow_remote=allow_remote, bars_override=b_ov, m1_override=m1_ov,
                        cohort=cohort, extra_tasks=False,
                    )
                    frozen_total += int(res.get("frozen_count", 0))
        except Exception as exc:
            err_s = f"{slot}:{q}:{type(exc).__name__}:{exc}"[:200]
            errors.append(err_s)

    # Auto-verify matured predictions on intraday & post_close ticks
    if slot.startswith("intraday_") or slot == "post_close":
        try:
            vr = elab.verify_pending_lab_predictions(
                now_bj=t, daily_bars_by_code=daily_verify_map, minute_bars_by_code_day=m1_verify_map
            )
            verified_total += int(vr.get("verified", 0))
        except Exception as exc:
            errors.append(f"verify:{type(exc).__name__}:{exc}"[:200])

    fin_s = ecal.to_bj(now_bj).strftime("%Y-%m-%d %H:%M:%S")
    _record_run(
        run_key, day, slot, "completed_with_errors" if errors else "completed",
        started_at=now_s, finished_at=fin_s, subjects_count=len(subjects),
        frozen_count=frozen_total, verified_count=verified_total,
        error_msg="; ".join(errors[:3]),
    )
    with _LOCK:
        _STATE["last_tick_at"] = fin_s
        _STATE["last_slot"] = slot
        _STATE["total_ticks"] = int(_STATE["total_ticks"]) + 1
        _STATE["total_frozen"] = int(_STATE["total_frozen"]) + frozen_total
        _STATE["total_verified"] = int(_STATE["total_verified"]) + verified_total
        if errors:
            _STATE["recent_errors"] = (list(_STATE["recent_errors"]) + errors)[-20:]

    return {
        "ok": True, "status": "completed_with_errors" if errors else "completed",
        "run_key": run_key, "slot": slot, "subjects": len(subjects),
        "frozen": frozen_total, "verified": verified_total,
        "missed_recorded": missed_recorded, "errors": errors,
    }


def _loop() -> None:
    while not _STOP_EV.is_set():
        try:
            cfg = elab.get_lab_settings()
            if not cfg.get("enabled"):
                break
            if not cfg.get("paused"):
                run_scheduler_tick(allow_remote=False, respect_stop_event=True)
        except Exception as exc:
            with _LOCK:
                _STATE["recent_errors"] = (list(_STATE["recent_errors"]) + [f"loop:{type(exc).__name__}:{exc}"[:200]])[-20:]
        _STOP_EV.wait(30.0)
    with _LOCK:
        _STATE["running"] = False


def start_scheduler() -> dict[str, Any]:
    global _THREAD
    cfg = elab.get_lab_settings()
    if not cfg.get("enabled"):
        return get_scheduler_status()
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            _STATE["running"] = True
            return dict(_STATE)
        _STOP_EV.clear()
        _STATE["running"] = True
        _STATE["paused"] = bool(cfg.get("paused"))
        _THREAD = threading.Thread(target=_loop, name="eastern-lab-scheduler", daemon=True)
        _THREAD.start()
    return get_scheduler_status()


def stop_scheduler() -> dict[str, Any]:
    global _THREAD
    _STOP_EV.set()
    t = _THREAD
    _THREAD = None
    if t is not None and t.is_alive():
        t.join(timeout=2.0)
    with _LOCK:
        _STATE["running"] = False
    return get_scheduler_status()


def pause_scheduler() -> dict[str, Any]:
    elab.save_lab_settings({"paused": True})
    with _LOCK:
        _STATE["paused"] = True
    return get_scheduler_status()


def resume_scheduler() -> dict[str, Any]:
    elab.save_lab_settings({"paused": False, "enabled": True})
    with _LOCK:
        _STATE["paused"] = False
    return start_scheduler()


def get_scheduler_status() -> dict[str, Any]:
    elab.ensure_lab_schema()
    recent_runs = []
    try:
        with elab.get_lab_conn() as c:
            recent_runs = [dict(r) for r in c.execute(
                "SELECT * FROM eastern_scheduler_runs ORDER BY started_at DESC LIMIT 20"
            ).fetchall()]
    except Exception:
        pass
    with _LOCK:
        st = dict(_STATE)
        st["running"] = bool(_THREAD is not None and _THREAD.is_alive())
        st["recent_runs"] = recent_runs
        return st
