"""v1.7.2 按日脱敏工程遥测采集器与收盘汇总（零密钥、零账本、零持仓明细）。

用途：
- 在交易日运行期间按追加 JSONL 记录每一轮自动/手动扫描、每一次持仓巡检耗时与生命周期事件；
- 收盘后通过 GET /api/telemetry/daily 或读取 storage/telemetry/summary_YYYY-MM-DD.json
  即可完整还原全天轮次、覆盖率分布、漏跑/重启缺口、各源失败与 429、严宽组样本及开关扫描前后持仓 P95 对照；
- 严格白名单脱敏：绝不记录 Webhook、授权码、密钥、交易账本或具体持仓代码/金额。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import threading
from typing import Any

from backend import db as _db
from backend.market_data import BJ_TZ, now_beijing
from backend.storage import TEST, store

_TELEM_LOCK = threading.Lock()


def _telemetry_dir() -> str:
    d = os.path.join(_db.STORAGE_DIR, "telemetry")
    return d


def get_telemetry_paths(trade_date: str | None = None) -> tuple[str, str]:
    t_date = dt.date.fromisoformat(trade_date).isoformat() if trade_date else now_beijing().date().isoformat()
    d = _telemetry_dir()
    return (
        os.path.join(d, f"telemetry_{t_date}.jsonl"),
        os.path.join(d, f"summary_{t_date}.json"),
    )


def _safe_str(val: Any, max_len: int = 160) -> str:
    s = str(val or "").strip()
    # Defensive scrub against accidental URLs/tokens
    for bad in ("http://", "https://", "access_token=", "secret=", "SEC"):
        if bad in s:
            s = s.split(bad, 1)[0] + "[REDACTED]"
    return s[:max_len]


def _append_record(trade_date: str, record: dict) -> None:
    jsonl_path, _ = get_telemetry_paths(trade_date)
    line = json.dumps(record, ensure_ascii=False)
    with _TELEM_LOCK:
        try:
            if not TEST:
                store.verify()
            os.makedirs(os.path.dirname(jsonl_path), exist_ok=True)
            with open(jsonl_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def _ts_str(now_bj: dt.datetime | None) -> tuple[str, str]:
    d = now_bj or now_beijing()
    if d.tzinfo is None:
        d = d.replace(tzinfo=BJ_TZ)
    return d.date().isoformat(), d.strftime("%Y-%m-%d %H:%M:%S")


def _bucket_for_ts(ts_str: str) -> str:
    hhmm = ts_str[11:16] if len(ts_str) >= 16 else ""
    if "09:30" <= hhmm < "10:30":
        return "09:30-10:30"
    if "10:30" <= hhmm <= "11:30":
        return "10:30-11:30"
    if "13:00" <= hhmm < "14:00":
        return "13:00-14:00"
    if "14:00" <= hhmm <= "15:00":
        return "14:00-15:00"
    return "other"


def record_scanner_round(
    *,
    now_bj: dt.datetime | None = None,
    source: str = "auto",
    ok: bool = True,
    duration_ms: float = 0.0,
    expected_interval_sec: int = 60,
    full_universe_count: int = 0,
    kline_complete_count: int = 0,
    reachable_count: int = 0,
    valid_count: int = 0,
    suspended_count: int = 0,
    stale_count: int = 0,
    missing_count: int = 0,
    coverage_pct: float = 0.0,
    stage1_total: int = 0,
    stage2_checked: int = 0,
    stage2_backlog: int = 0,
    rate_limited: bool = False,
    source_errors: dict[str, int] | None = None,
    dual_samples: int = 0,
    strict_ok_cnt: int = 0,
    wide_ok_cnt: int = 0,
    degrade_reason: str = "",
    session_phase: str = "trading",
    dispatched_count: int = 0,
    evaluation=None,
) -> None:
    t_date, ts = _ts_str(now_bj)
    clean_errs = {
        _safe_str(k, 32): int(v)
        for k, v in (source_errors or {}).items()
        if int(v or 0) > 0
    }
    rec = {
        "kind": "scanner_round",
        **(evaluation or {}),
        "ts": ts,
        "source": "manual" if source == "manual" else "auto",
        "session_phase": _safe_str(session_phase, 32),
        "ok": bool(ok),
        "duration_ms": round(float(duration_ms), 2),
        "expected_interval_sec": max(1, int(expected_interval_sec or 60)),
        "full_universe_count": int(full_universe_count),
        "kline_complete_count": int(kline_complete_count),
        "reachable_count": int(reachable_count),
        "valid_count": int(valid_count),
        "suspended_count": int(suspended_count),
        "stale_count": int(stale_count),
        "missing_count": int(missing_count),
        "coverage_pct": round(float(coverage_pct), 2),
        "stage1_total": int(stage1_total),
        "stage2_checked": int(stage2_checked),
        "stage2_backlog": int(stage2_backlog),
        "rate_limited": bool(rate_limited),
        "source_errors": clean_errs,
        "dual_samples": max(dual_samples,strict_ok_cnt,wide_ok_cnt),
        "strict_ok_cnt": int(strict_ok_cnt),
        "wide_ok_cnt": int(wide_ok_cnt),
        "degrade_reason": _safe_str(degrade_reason, 160),
        "dispatched_count": int(dispatched_count),
    }
    _append_record(t_date, rec)


def record_monitor_patrol(
    *,
    now_bj: dt.datetime | None = None,
    duration_ms: float = 0.0,
    interval_sec: float | None = None,
    checked_count: int = 0,
    holding_degraded: bool = False,
    scanner_running: bool = False,
    scanner_enabled: bool = False,
    quote_warning_count: int = 0,
    new_alert_count: int = 0,
) -> None:
    t_date, ts = _ts_str(now_bj)
    rec = {
        "kind": "monitor_patrol",
        "ts": ts,
        "duration_ms": round(float(duration_ms), 2),
        "interval_sec": round(float(interval_sec), 2) if interval_sec is not None else None,
        "checked_count": int(checked_count),
        "holding_degraded": bool(holding_degraded),
        "scanner_running": bool(scanner_running),
        "scanner_enabled": bool(scanner_enabled),
        "quote_warning_count": int(quote_warning_count),
        "new_alert_count": int(new_alert_count),
    }
    _append_record(t_date, rec)


def record_lifecycle_event(
    event: str,
    *,
    now_bj: dt.datetime | None = None,
    detail: str = "",
) -> None:
    t_date, ts = _ts_str(now_bj)
    rec = {
        "kind": "lifecycle",
        "ts": ts,
        "event": _safe_str(event, 48),
        "detail": _safe_str(detail, 160),
    }
    _append_record(t_date, rec)


def _percentile(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    if len(s) == 1:
        return round(s[0], 2)
    idx = (len(s) - 1) * (p / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(s[lo], 2)
    frac = idx - lo
    return round(s[lo] * (1.0 - frac) + s[hi] * frac, 2)


def _stats_block(vals: list[float]) -> dict:
    if not vals:
        return {"sample_count": 0, "status": "未验证", "min": None, "p50": None, "p95": None, "max": None}
    return {
        "sample_count": len(vals),
        "status": "已采样",
        "min": round(min(vals), 2),
        "p50": _percentile(vals, 50),
        "p95": _percentile(vals, 95),
        "max": round(max(vals), 2),
    }


def _parse_ts(ts: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
    except Exception:
        return None


def _trading_seconds_between(t1: dt.datetime, t2: dt.datetime) -> float:
    """Compute elapsed continuous-trading seconds between t1 and t2 on the same date (09:30-11:30 & 13:00-15:00)."""
    if t2 <= t1 or t1.date() != t2.date():
        return 0.0
    d = t1.date()
    sessions = [
        (dt.datetime(d.year, d.month, d.day, 9, 30, 0, tzinfo=BJ_TZ), dt.datetime(d.year, d.month, d.day, 11, 30, 0, tzinfo=BJ_TZ)),
        (dt.datetime(d.year, d.month, d.day, 13, 0, 0, tzinfo=BJ_TZ), dt.datetime(d.year, d.month, d.day, 15, 0, 0, tzinfo=BJ_TZ)),
    ]
    total = 0.0
    for s_start, s_end in sessions:
        a = max(t1, s_start)
        b = min(t2, s_end)
        if b > a:
            total += (b - a).total_seconds()
    return total


def get_daily_telemetry_summary(trade_date: str | None = None, *, write_snapshot: bool = True) -> dict:
    t_date = dt.date.fromisoformat(trade_date).isoformat() if trade_date else now_beijing().date().isoformat()
    jsonl_path, summary_path = get_telemetry_paths(t_date)
    records: list[dict] = []
    if os.path.exists(jsonl_path):
        with _TELEM_LOCK:
            try:
                with open(jsonl_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            records.append(json.loads(line))
                        except Exception:
                            continue
            except Exception:
                pass

    scan_rows = [r for r in records if r.get("kind") == "scanner_round"]
    mon_rows = [r for r in records if r.get("kind") == "monitor_patrol"]
    life_rows = [r for r in records if r.get("kind") == "lifecycle"]

    auto_rows = [r for r in scan_rows if r.get("source") == "auto"]
    manual_rows = [r for r in scan_rows if r.get("source") == "manual"]
    auto_ok_rows = [r for r in auto_rows if r.get("ok")]
    auto_err_rows = [r for r in auto_rows if not r.get("ok")]
    last_auto_ok = auto_ok_rows[-1]["ts"] if auto_ok_rows else ""
    last_manual_ok = next((r["ts"] for r in reversed(manual_rows) if r.get("ok")), "")

    # A whole trading day, excluding lunch. The faster tail interval begins at 14:30.
    auto_trading_ts = [
        _parse_ts(r["ts"])
        for r in auto_rows
        if r.get("session_phase") in ("trading", "morning", "afternoon") and _parse_ts(r["ts"])
    ]
    intervals = [int(r.get("expected_interval_sec") or 60) for r in auto_rows if r.get("expected_interval_sec")]
    median_interval = int(_percentile([float(x) for x in intervals], 50) or 60)
    cfg = _db.get_settings()["discovery"]
    regular = max(1,int(cfg.get("poll_seconds",60)))
    tail = max(1,int(cfg.get("tail_poll_seconds",45)))
    expected_auto_rounds = ((12600+regular-1)//regular + (1800+tail-1)//tail
                            if _db.is_valid_cn_trading_date(t_date) else 0)
    dual_total = sum(int(r.get("dual_samples",0)) for r in scan_rows)
    longest_outage_sec = 0.0
    restart_gaps: list[dict] = []
    if len(auto_trading_ts) >= 2:
        for i in range(1, len(auto_trading_ts)):
            gap_sec = _trading_seconds_between(auto_trading_ts[i - 1], auto_trading_ts[i])
            if gap_sec > median_interval * 1.5:
                longest_outage_sec = max(longest_outage_sec, gap_sec - median_interval)
            if gap_sec > max(120.0, median_interval * 2.5):
                restart_gaps.append({
                    "from_ts": auto_trading_ts[i - 1].strftime("%Y-%m-%d %H:%M:%S"),
                    "to_ts": auto_trading_ts[i].strftime("%Y-%m-%d %H:%M:%S"),
                    "gap_sec": round(gap_sec, 1),
                })


    # Also detect outage streaks from consecutive auto errors
    err_start_ts: dt.datetime | None = None
    for r in auto_rows:
        rt = _parse_ts(r["ts"])
        if not rt:
            continue
        if not r.get("ok"):
            if err_start_ts is None:
                err_start_ts = rt
        else:
            if err_start_ts is not None:
                out_sec = _trading_seconds_between(err_start_ts, rt)
                if out_sec > longest_outage_sec:
                    longest_outage_sec = out_sec
                err_start_ts = None

    from .operations import coverage, records as operation_records
    paused = not bool(cfg.get("enabled", True))
    try:
        op_rows = operation_records(t_date, export=True)
    except Exception:
        op_rows = []
    observation=coverage(
        auto_rows, t_date, regular, tail, lifecycle=life_rows, events=op_rows, paused=paused
    )
    if err_start_ts:
        end = min(now_beijing(),dt.datetime.fromisoformat(t_date+" 15:00:00").replace(tzinfo=BJ_TZ))
        remaining=_trading_seconds_between(err_start_ts,end)
        observation["open_failure_sec"]=max(0,remaining)
    # Time buckets
    bucket_names = ["09:30-10:30", "10:30-11:30", "13:00-14:00", "14:00-15:00", "other"]
    buckets: dict[str, dict] = {}
    total_source_errors: dict[str, int] = {}
    total_429 = 0
    total_strict_ok = 0
    total_wide_ok = 0

    for bname in bucket_names:
        brows = [r for r in scan_rows if _bucket_for_ts(r.get("ts", "")) == bname]
        covs = [float(r.get("coverage_pct") or 0.0) for r in brows if r.get("ok") and int(r.get("reachable_count") or 0) > 0]
        durs = [float(r.get("duration_ms") or 0.0) for r in brows]
        backlogs = [int(r.get("stage2_backlog") or 0) for r in brows]
        b_429 = sum(1 for r in brows if r.get("rate_limited"))
        b_strict = sum(int(r.get("strict_ok_cnt") or 0) for r in brows)
        b_wide = sum(int(r.get("wide_ok_cnt") or 0) for r in brows)
        b_errs: dict[str, int] = {}
        for r in brows:
            for k, v in (r.get("source_errors") or {}).items():
                b_errs[k] = b_errs.get(k, 0) + int(v or 0)
                total_source_errors[k] = total_source_errors.get(k, 0) + int(v or 0)
        total_429 += b_429
        total_strict_ok += b_strict
        total_wide_ok += b_wide
        buckets[bname] = {
            "sample_count": len(brows),
            "auto_count": sum(1 for r in brows if r.get("source") == "auto"),
            "manual_count": sum(1 for r in brows if r.get("source") == "manual"),
            "status": "已采样" if brows else "未验证",
            "coverage_pct": _stats_block(covs),
            "duration_ms": _stats_block(durs),
            "backlog_max": max(backlogs) if backlogs else 0,
            "rate_limit_hits": b_429,
            "source_errors": b_errs,
            "strict_ok_samples": b_strict,
            "wide_ok_samples": b_wide,
        }

    # Holding monitor latency (overall + scanner_on vs scanner_off comparison)
    mon_all_durs = [float(r.get("duration_ms") or 0.0) for r in mon_rows]
    mon_all_intv = [float(r["interval_sec"]) for r in mon_rows if r.get("interval_sec") is not None]
    mon_on_durs = [float(r.get("duration_ms") or 0.0) for r in mon_rows if r.get("scanner_running") and r.get("scanner_enabled")]
    mon_off_durs = [float(r.get("duration_ms") or 0.0) for r in mon_rows if not (r.get("scanner_running") and r.get("scanner_enabled"))]
    on_stats = _stats_block(mon_on_durs)
    off_stats = _stats_block(mon_off_durs)
    if on_stats["p95"] is not None and off_stats["p95"] is not None:
        p95_extra_ms: float | str = round(on_stats["p95"] - off_stats["p95"], 2)
    else:
        p95_extra_ms = "未验证（须在同负载下同时具备扫描开/关两组样本）"

    # Sanitized delivery counts from opportunity_events (counts ONLY, zero stock/amount/secret details!)
    delivery_counts = {
        "shadow_ready": 0,
        "platform_accepted": 0,
        "failed": 0,
        "unknown": 0,
        "local_only": 0,
        "cancelled": 0,
        "cash_conflict_standby": 0,
    }
    try:
        for ev in _db.list_opportunity_events(trade_date=t_date, limit=500):
            st = str(ev.get("status") or "")
            ds = str(ev.get("delivery_status") or "")
            if st == "shadow_ready":
                delivery_counts["shadow_ready"] += 1
            elif ds == "platform_accepted" or st == "sent":
                delivery_counts["platform_accepted"] += 1
            elif ds == "unknown" or st == "unknown":
                delivery_counts["unknown"] += 1
            elif ds == "local_only" or st == "local_only":
                delivery_counts["local_only"] += 1
            elif st == "cancelled":
                delivery_counts["cancelled"] += 1
            elif st == "cash_conflict_standby":
                delivery_counts["cash_conflict_standby"] += 1
            elif st == "failed" or ds == "failed":
                delivery_counts["failed"] += 1
    except Exception:
        pass

    total_hits = delivery_counts["shadow_ready"] + delivery_counts["platform_accepted"] + delivery_counts["local_only"]
    if any(total_source_errors.get(k) for k in ("m1","minute","minute_gap","stage2_exception")):
        scan_diagnosis = "分钟核验失败或不完整，请检查数据源与分钟缺口"
    elif len(auto_ok_rows) == 0:
        scan_diagnosis = "零自动扫描（未产生有效自动成功轮次，禁止把零扫描误判为零命中）"
    elif len(auto_ok_rows) < expected_auto_rounds or auto_err_rows:
        scan_diagnosis = f"全天覆盖不足，已成功 {len(auto_ok_rows)}/{expected_auto_rounds} 轮，候选 {total_hits} 条"
    elif total_hits==0:
        blocked={"MARKET_RED","MARKET_UNCONFIRMED","SHADOW_ONLY","UNVERIFIED","STAGE_SKIPPED","BACKLOG"}
        complete=not observation["missing"] and not blocked.intersection(observation["reason_counts"])
        scan_diagnosis = "未出现符合当前规则的机会" if complete else "存在未核验或拦截时段，请查看原因和时间轴"
    else:
        scan_diagnosis = f"已正常自动扫描 {len(auto_ok_rows)} 轮，产出 {total_hits} 条候选记录"

    summary = {
        "coverage": observation,
        "trade_date": t_date,
        "generated_at": now_beijing().strftime("%Y-%m-%d %H:%M:%S"),
        "sanitized": True,
        "contains_credentials_or_ledger": False,
        "paths": {
            "jsonl": jsonl_path,
            "summary": summary_path,
        },
        "rounds": {
            "expected_auto_rounds": expected_auto_rounds,
            "actual_total_rounds": len(scan_rows),
            "auto_rounds": len(auto_rows),
            "manual_rounds": len(manual_rows),
            "auto_success_rounds": len(auto_ok_rows),
            "auto_error_rounds": len(auto_err_rows),
            "lock_busy_skips": sum(1 for r in life_rows if r.get("event") == "lock_busy_skip"),
            "last_auto_success_at": last_auto_ok,
            "last_manual_success_at": last_manual_ok,
            "scan_vs_hit_diagnosis": scan_diagnosis,
        },
        "freshness_and_errors": {
            "dual_samples":dual_total,
            "status":"已采样" if dual_total else "未验证",
            "strict_ok_samples": total_strict_ok,
            "wide_ok_samples": total_wide_ok,
            "rate_limit_hits": total_429,
            "source_errors": total_source_errors,
        },
        "time_buckets": buckets,
        "monitor_latency": {
            "overall": _stats_block(mon_all_durs),
            "interval_sec": _stats_block(mon_all_intv),
            "scanner_on": on_stats,
            "scanner_off": off_stats,
            "p95_extra_delay_ms": p95_extra_ms,
            "degraded_patrol_count": sum(1 for r in mon_rows if r.get("holding_degraded")),
        },
        "outages_and_restarts": {
            "longest_outage_sec": round(longest_outage_sec, 1),
            "restart_count": sum(1 for r in life_rows if r.get("event") == "startup"),
            "restart_gaps": restart_gaps,
            "auto_error_events": sum(1 for r in life_rows if r.get("event") == "auto_error"),
            "auto_recover_events": sum(1 for r in life_rows if r.get("event") == "auto_recover"),
        },
        "delivery_summary": {
            **delivery_counts,
            "phone_delivery_note": "平台接受(platform_accepted)不等同于手机实际收到；手机送达时间须真机人工核对。",
        },
    }

    if write_snapshot:
        tmp_path = summary_path + ".tmp"
        with _TELEM_LOCK:
            try:
                if not TEST:
                    store.verify()
                os.makedirs(os.path.dirname(tmp_path), exist_ok=True)
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(summary, f, ensure_ascii=False, indent=2)
                os.replace(tmp_path, summary_path)
            except Exception:
                pass
    return summary
