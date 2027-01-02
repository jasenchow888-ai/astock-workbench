"""A股一体化选股与盯盘工作台主程序（FastAPI + SQLite + 浅色交互前端）
启动方式：
  python app.py
  或直接双击【启动炒股工作台.bat】
"""
import argparse
import asyncio
import uuid
import sqlite3
from backend import net, operations, ledger, quotes as shared_quotes, trade_plan, review, portfolio_risk
import json
from backend.storage import store, TEST, MUTEX, atomic
from backend import windows, db
import csv
import datetime as dt
import io
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend.ai_service import ai_journal_review, ai_plan_critique, ai_risk_check, test_ai_connection
from backend.db import (
    BASE_DIR,
    CURRENT_PLAN_SCHEMA_VERSION,
    close_trade,
    create_trade,
    delete_strategy,
    delete_trade,
    dismiss_opportunity_event,
    export_backup,
    get_latest_scan,
    get_settings,
    import_backup,
    is_valid_cn_trading_date,
    list_alerts,
    list_strategies,
    list_trades,
    list_watchlist,
    mark_alerts_read,
    remove_watchlist,
    reset_builtin_strategy,
    save_settings,
    save_strategy,
    update_latest_scan_risks,
    update_trade_note,
    upsert_watchlist,
)
from backend.intraday_scanner import (
    auto_start_scanner_if_enabled,
    ensure_daily_universe,
    get_scanner_status,
    invalidate_universe_cache,
    run_discovery_round,
    start_scanner,
    stop_scanner,
)
from backend.market_data import (
    batch_fetch_announcements,
    fetch_five_day_series,
    fetch_intraday_series,
    fetch_orderbook_and_ticks,
    fetch_realtime_quotes,
    fetch_recent_announcements,
    get_data_inventory,
    get_fundamentals_status,
    get_update_status,
    is_demo_mode,
    is_quote_fresh_for_live,
    list_available_sectors,
    load_universe_map,
    now_beijing,
    resolve_data_dir,
    start_full_data_update,
    start_fundamentals_update,
)
from backend.monitor import (
    _enabled_external_channels,
    auto_start_if_enabled,
    dispatch_external_notification,
    evaluate_intraday_once,
    get_monitor_state,
    start_monitor,
    stop_monitor,
)
from backend.strategies import (
    calculate_position_plan,
    get_market_thermometer,
    get_real_portfolio_exposure,
    get_shared_market_state,
    get_stock_detail,
    run_strategy_scan,
)
from backend.telemetry import get_daily_telemetry_summary, record_lifecycle_event
from backend.version import APP_VERSION

STATIC_DIR = os.path.join(BASE_DIR, "static")

RESEARCH_REPORT_DIR = Path(BASE_DIR) / "docs" / "reports" / "v110"
RESEARCH_REPORTS = {
    "development": "development.json",
    "final": "final.json",
    "receipt": "final-opened.json",
    "report": "PHASE1.md",
}
READ_ONLY_RESEARCH_PREFIX = "/api/quant-research/"

app = FastAPI(title="A股一体化选股与盯盘工作台", version=APP_VERSION)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def _no_store_api_cache(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        if not TEST:
            if request.url.hostname not in ("localhost", "127.0.0.1", "::1") or request.client is None or request.client.host not in ("127.0.0.1", "::1"):
                return JSONResponse({"detail":"仅限本机使用"}, 403)
            if request.headers.get("origin", str(request.base_url).rstrip("/")) != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail":"禁止跨站请求"}, 403)
        token = operations.correlation_id.set(uuid.uuid4().hex)
        request.state.correlation = operations.correlation_id.get()
        if path not in ("/api/healthz","/api/live-status") and not path.startswith(("/api/storage", READ_ONLY_RESEARCH_PREFIX)) and (not TEST or store.lock):
            if store.active:
                try:
                    await asyncio.to_thread(store.verify)
                except sqlite3.OperationalError:
                    return JSONResponse({"detail":"账本忙或离线，请稍后重试"},503)
                except Exception:
                    store.active = False
                    store.problem = "账本不可用，请退出并重新验证"
            if not store.active:
                return JSONResponse({"detail":"账本未就绪，请刷新进入恢复页面"}, 503)
    resp = await call_next(request)
    operations.audit_action(path,request.method,resp.status_code<400)
    path = request.url.path
    if path == "/" or path.startswith("/api/") or path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    return resp


@app.on_event("startup")
def _on_startup():
    if not TEST:
        print("[启动进度] 1/3 正在校验本地账本...", flush=True)
    store.acquire()
    if store.problem:
        if not TEST:
            print(f"[启动进度] 进入恢复/首次引导模式：{store.problem}", flush=True)
        return
    try:
        store.verify()
        if str(store.root) != os.path.dirname(db.DB_PATH):
            raise ValueError("绑定已变化，请重启")
        if store.data["version"] != "1.8.0":
            store.needs_upgrade = True
            return
        store.activate()
        db.init_db()
    except Exception:
        store.active = False
        store.problem = "账本缺失、忙、版本、权限或 ID 异常。已暂停，核对后重启。"
        if not TEST:
            print(f"[启动进度] 账本校验未通过，将打开恢复页：{store.problem}", flush=True)
        return
    if TEST:
        return
    print("[启动进度] 2/3 数据库与账本已就绪，正在开放本地端口...", flush=True)
    threading.Thread(target=review.worker, daemon=True, name="daily-review").start()
    net.observe(lambda reason, group: operations.event(group, reason))
    net.observe_detail(lambda reason, group, detail=None: operations.event(group, reason, detail=detail))
    try:
        from backend import model_inference as _mi_boot
        _rt = _mi_boot.get_runtime_environment_summary()
        operations.event("app", "START", detail={
            "category": "START",
            "summary": f"Python {_rt['python_version']} | {_rt['quant_env_status']} | 激活模型 {_rt['models_active_count']}/{_rt['models_total_count']}",
        })
    except Exception:
        operations.event("app", "START")
    threading.Thread(target=_publish_loop, daemon=True, name="status-publisher").start()
    try:
        record_lifecycle_event("startup", detail=f"AStockWorkbench v{app.version} started")
    except Exception:
        pass

    def initial_bootstrap():
        try:
            windows.validated_start()
        except Exception:
            store.problem = "旧计划任务未修复，请在设置中检查"
        try:
            auto_start_if_enabled()
        except Exception:
            pass
        try:
            auto_start_scanner_if_enabled()
        except Exception:
            pass
        try:
            from backend.forecast_scheduler import start_forecast_scheduler
            start_forecast_scheduler()
        except Exception:
            pass
        try:
            if not os.environ.get("ASTOCK_DISABLE_AUTO_MONITOR"):
                from backend import eastern_lab as _elab, eastern_scheduler as _esched
                if _elab.get_lab_settings().get("enabled", True):
                    _esched.start_scheduler()
        except Exception:
            pass
        try:
            if not get_latest_scan():
                run_strategy_scan("v2_slowbull")
        except Exception:
            operations.event("scanner", "FAILED")

    threading.Thread(target=initial_bootstrap, daemon=True, name="initial-bootstrap").start()


@app.on_event("shutdown")
def _on_shutdown():
    try:
        from backend.forecast_scheduler import stop_forecast_scheduler
        stop_forecast_scheduler()
    except Exception:
        pass
    try:
        from backend import eastern_scheduler as _esched
        _esched.stop_scheduler()
    except Exception:
        pass


@app.get("/")
def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html" if store.active else "recovery.html"))


@app.get(READ_ONLY_RESEARCH_PREFIX + "minute-protocol")
def api_quant_research_minute_protocol():
    """P2-13: Return pre-registered minute playbook verification protocol & honest archive readiness."""
    from backend import minute_study
    return minute_study.get_minute_playbook_protocol(db.DB_PATH)


@app.get(READ_ONLY_RESEARCH_PREFIX + "v1104-summary")
def api_quant_research_v1104_summary():
    """Return latest v1.10.4.8, v1.10.4.7, v1.10.4.1 & v1.10.4 leak-free expanded studies + historical comparison (never mutates old reports)."""
    v11048_path = Path(BASE_DIR) / "docs" / "reports" / "v11048" / "v11048_ab_and_precision_study.json"
    v11047_path = Path(BASE_DIR) / "docs" / "reports" / "v11047" / "v11047_ab_and_precision_study.json"
    v11041_path = Path(BASE_DIR) / "docs" / "reports" / "v11041" / "v11041_study.json"
    v1104_path = Path(BASE_DIR) / "docs" / "reports" / "v1104" / "v1104_leakfree_study.json"
    v1103_path = Path(BASE_DIR) / "docs" / "reports" / "v1103" / "expanded_2021_2026_benchmark.json"
    out = {
        "has_v11048": v11048_path.is_file(),
        "has_v11047": v11047_path.is_file(),
        "has_v11041": v11041_path.is_file(),
        "has_v1104": v1104_path.is_file(),
        "has_v1103": v1103_path.is_file(),
        "has_v1100": (RESEARCH_REPORT_DIR / "development.json").is_file(),
        "v11041": None,
        "v1104": None,
        "history_comparison": [],
    }
    if v11048_path.is_file():
        try:
            d48 = json.loads(v11048_path.read_text(encoding="utf-8"))
            dm48 = d48.get("dataset_meta") or {}
            out["history_comparison"].append({
                "version": "v1.10.4.8",
                "label": "严格交易日历映射修正版（跌停顺延+不足100股拒单+统一150元预算+A/B同日配对检验+事前多数类基准，零重训）",
                "symbols": dm48.get("stock_count"),
                "rows": dm48.get("total_panel_rows"),
                "test_window": "2026-01-05..2026-12-31 (2026严格日历复核，2027前向协议冻结)",
                "leak_free": True,
            })
        except Exception:
            pass
    if v11047_path.is_file():
        try:
            d47 = json.loads(v11047_path.read_text(encoding="utf-8"))
            dm47 = d47.get("dataset_meta") or {}
            out["history_comparison"].append({
                "version": "v1.10.4.7",
                "label": "A/B双类型5日低点实证 + 冻结四模型7档价位/环境/三分类深度精度拆解（旧版留档）",
                "symbols": dm47.get("stock_count", 473),
                "rows": dm47.get("total_panel_rows", 686198),
                "test_window": "2026-01-05..2026-12-31 (2026历史复核留档)",
                "leak_free": True,
            })
        except Exception:
            pass
    if v11041_path.is_file():
        data41 = json.loads(v11041_path.read_text(encoding="utf-8"))
        out["v11041"] = data41
        pm41 = data41.get("panel_meta") or {}
        out["history_comparison"].append({
            "version": "v1.10.4.1",
            "label": "可执行T+1开盘回测 + 分波动率共形校准 + 18f/17f双模型复核",
            "symbols": pm41.get("panel_symbols"),
            "rows": pm41.get("panel_rows"),
            "test_window": "2026-01-05..2026-12-31 (2026复核测试，非首次未揭封)",
            "leak_free": True,
        })
    if v1104_path.is_file():
        data4 = json.loads(v1104_path.read_text(encoding="utf-8"))
        out["v1104"] = data4
        pm4 = data4.get("panel_meta") or {}
        out["history_comparison"].append({
            "version": "v1.10.4",
            "label": "无泄漏日历对齐扩展复核（含Purge/Embargo与零未来过滤）",
            "symbols": pm4.get("panel_symbols"),
            "rows": pm4.get("panel_rows_with_features"),
            "test_window": "2026-01-05..2026-12-31 (2026复核测试)",
            "leak_free": True,
        })
    if v1103_path.is_file():
        data3 = json.loads(v1103_path.read_text(encoding="utf-8"))
        pm3 = data3.get("panel_meta") or {}
        out["history_comparison"].append({
            "version": "v1.10.3",
            "label": "首版扩展对比（2026首次揭封，未做Purge与曾按>22%过滤）",
            "symbols": pm3.get("panel_symbols"),
            "rows": pm3.get("panel_rows"),
            "test_window": "2026-01-05..2026-12-31 (历史存档)",
            "leak_free": False,
        })
    if (RESEARCH_REPORT_DIR / "development.json").is_file():
        out["history_comparison"].append({
            "version": "v1.10.0",
            "label": "59股首版前推与2025 H2封存终测（历史存档）",
            "symbols": 59,
            "rows": 71095,
            "test_window": "2025-07-01..2025-12-31 (历史存档)",
            "leak_free": True,
        })
    return out


@app.get(READ_ONLY_RESEARCH_PREFIX + "{artifact}")
def api_quant_research(artifact: str):
    filename = RESEARCH_REPORTS.get(artifact)
    if filename is None or not (path := RESEARCH_REPORT_DIR / filename).is_file():
        raise HTTPException(404, "研究结果文件未找到")
    if artifact == "report":
        return FileResponse(path, filename="v1.10.0-研究验收报告.md", media_type="text/markdown")
    return FileResponse(path, media_type="application/json")


@app.get("/api/models/leaderboard")
def api_models_leaderboard(
    horizon: str = "",
    window_days: int | None = None,
    breakdown_by: str = "",
    feature_mode: str = "",
    cohort: str = "all",
):
    from backend import model_inference
    return model_inference.get_daily_model_leaderboard(
        horizon=horizon.strip() or None,
        window_days=window_days,
        breakdown_by=breakdown_by.strip() or None,
        feature_mode=feature_mode.strip() or None,
        cohort=cohort.strip() or "all",
    )


@app.get("/api/models/self-check")
def api_models_self_check(smoke: bool = True):
    from backend import model_inference
    return model_inference.dependency_self_check(run_smoke_predict=smoke)


@app.get("/api/forecast/status")
def api_forecast_status():
    from backend import forecast_scheduler, model_inference
    return {
        "scheduler": forecast_scheduler.get_scheduler_status(with_stats=True),
        "daily_models": model_inference.get_bundle_status(),
        "verification_counts": model_inference.get_verification_counts(),
    }


@app.get("/api/operations/forecast-dashboard")
def api_operations_forecast_dashboard():
    """v1.10.4.6 P1 (§7): Strictly read-only background forecast runtime dashboard & 2027 forward milestones."""
    from backend import forecast_scheduler
    return forecast_scheduler.get_forecast_dashboard()


@app.get("/api/research/ab-pool")
def api_research_ab_pool(ab_type: str = "all"):
    """v1.10.4.7 P1-07: Strictly read-only A/B dual-type dynamic observation pool & daily counts."""
    from backend import intraday_scanner
    return intraday_scanner.get_ab_observation_pool(
        ab_filter=ab_type.strip() or "all",
        today_str=now_beijing().date().isoformat(),
        include_scanner_meta=True,
    )


@app.get("/api/research/v11047-study")
def api_research_v11047_study():
    """Archived v1.10.4.7 A/B empirical & frozen 4-model precision study (preserved untouched)."""
    from backend import model_inference
    data = model_inference.load_v11047_precision_study()
    if not data:
        raise HTTPException(404, "v1.10.4.7 深度实证报告文件未找到")
    return data


@app.get("/api/research/v11048-study")
def api_research_v11048_study():
    """v1.10.4.8 Calendar-strict A/B empirical & frozen 4-model precision study (read-only)."""
    from backend import model_inference
    data = model_inference.load_v11048_precision_study()
    if not data:
        raise HTTPException(404, "v1.10.4.8 严格日历复核报告文件未找到")
    return data


@app.get("/api/models/growth-archives")
def api_models_growth_archives():
    """v1.10.4.7/v1.10.4.8 Part II §9: Strictly read-only long-term Model Growth Archives (4 daily + 3 minute models)."""
    from backend import model_inference
    return model_inference.get_model_growth_archives()


@app.get("/api/research/accuracy-summary")
def api_research_accuracy_summary(
    model_type: str = "daily",
    horizon: str = "T+1_close",
    price_tier: str = "focus_5_45",
    market_state: str = "all",
    ab_type: str = "all",
    cohort: str = "review_2026",
    window_days: int = 0,
):
    """v1.10.4.8 #6: Concise, unit-accurate unified Model Accuracy Table with honest filter support.

    Fixes:
    - Uncalibrated minute reference bands NEVER populate cov80_pct or width80_yuan (dedicated ref_band_hit_pct / ref_band_width_pct).
    - window_days=0 passes window_days=None (ALL trading days — NEVER silently truncated to 60!).
    - Minute & 2027 filters genuinely apply where supported, and explicitly report disabled_filters / filter_support where unsupported.
    - Separates three_class_overall_acc_pct, balanced_acc_pct, sign_direction_acc_pct with unified flat threshold.
    """
    from backend import model_inference, rolling_forecast, rolling_models

    mtype = (model_type or "daily").strip().lower()
    coh = (cohort or "review_2026").strip().lower()
    wd = int(window_days or 0)
    wd_param: int | None = wd if wd > 0 else None

    def _ev_label(code_s: str, distinct_days: int, beats: bool | None) -> str:
        c = str(code_s or "")
        if c == "baseline":
            return "永久基准"
        if c == "statistically_better_than_baseline" or beats is True:
            return "优于基准(95%CI显著)"
        if c == "statistically_worse_than_baseline":
            return "劣于基准(95%CI)"
        if distinct_days < 20 or c in ("insufficient_evidence", "observing", "unverified", "experimental", "data_insufficient"):
            return f"证据不足({distinct_days}交易日)"
        if distinct_days < 30:
            return f"初步观察({distinct_days}日，未满30日)"
        return "与基准无显著差异"

    # 1) Minute models (3 families × 1/3/5/15/30/60m)
    if mtype == "minute":
        h_min = 5
        try:
            h_min = int("".join(ch for ch in str(horizon) if ch.isdigit()) or 5)
        except Exception:
            h_min = 5
        if h_min not in (1, 3, 5, 15, 30, 60):
            h_min = 5
        min_coh = "forward_2027" if coh in ("forward_2027", "2027") else "all"
        lb = rolling_forecast.compute_leaderboard(window_days=wd_param, cohort=min_coh)
        entries = [e for e in (lb.get("horizons") or []) if int(e.get("horizon_min") or 0) == h_min]

        ab_f = (ab_type or "all").strip()
        mkt_f = (market_state or "all").strip()
        _MIN_AB_ALLOWED = {
            "type_a_uptrend_pullback",
            "type_b_post_correction_repair",
            "mixed_pattern",
            "trend_broken",
            "insufficient_evidence",
            "pending_audit_unproved_cutoff_ab",
            "unclassified_or_legacy_no_cutoff_ab",
        }
        _MIN_SESS_ALLOWED = {"opening", "morning", "afternoon", "tail"}
        _MIN_VOL_ALLOWED = {"low_vol", "high_vol"}

        applied_slice = "全样本"
        filter_support = {
            "cohort": {"supported": True, "options": ["forward_2027", "all"]},
            "window_days": {"supported": True, "note": "0代表全部交易日（绝不截断为60日）"},
            "price_tier": {"supported": False, "reason": "分钟榜暂未按信号股价层建索引，已禁用避免假筛选"},
            "market_state": {"supported": True, "options": ["all", "opening", "morning", "afternoon", "tail", "low_vol", "high_vol"], "note": "分钟榜支持时段与波动率真实切片"},
            "ab_type": {"supported": True, "options": ["all", *sorted(_MIN_AB_ALLOWED)], "note": "仅使用预测截止时冻结的事前cutoff_ab_type"},
        }

        rows = []
        for e in entries:
            d3 = e.get("three_class") or {}
            src = e
            if ab_f and ab_f != "all":
                if ab_f in _MIN_AB_ALLOWED:
                    applied_slice = f"事前A/B类型：{ab_f}"
                    src = (e.get("by_ab_type") or {}).get(ab_f) or {}
                else:
                    applied_slice = f"不支持的分钟A/B筛选({ab_f})"
                    src = {}
            elif mkt_f and mkt_f != "all":
                if mkt_f in _MIN_SESS_ALLOWED:
                    applied_slice = f"盘中时段：{mkt_f}"
                    src = (e.get("by_session") or {}).get(mkt_f) or {}
                elif mkt_f in _MIN_VOL_ALLOWED:
                    applied_slice = f"波动环境：{mkt_f}"
                    src = (e.get("by_volatility") or {}).get(mkt_f) or {}
                else:
                    applied_slice = f"不支持的分钟环境筛选({mkt_f})"
                    src = {}

            is_sliced = src is not e
            d_days = int(src.get("distinct_days") or 0) if src else 0
            n_val = int(src.get("n" if is_sliced else "verified_samples") or 0) if src else 0
            sk = src.get("skill") if src else None
            sk_pct = round(float(sk) * 100.0, 2) if sk is not None else None
            ci95 = src.get("skill_ci95_pct") if src else None
            beats = bool(src.get("beats_baseline_95ci")) if src else False
            ref_hit = src.get("band_hit_pct" if is_sliced else "band_hit_rate_pct") if src else None
            ref_w_pct = src.get("avg_band_width_pct") if src else None

            rows.append({
                "model_name": e.get("model_family"),
                "display_name": rolling_models.LABELS.get(e.get("model_family"), e.get("label")),
                "model_version": e.get("model_version"),
                "config_fingerprint": e.get("config_fingerprint"),
                "horizon": f"{h_min}m",
                "n": n_val,
                "distinct_days": d_days,
                "mae_yuan": src.get("mae") if src else None,
                "mean_rel_err_pct": src.get("rel_error_pct") if src else None,
                "hit_001": None,
                "hit_003": None,
                "hit_005": None,
                "hit_010": None,
                "direction_acc_pct": src.get("direction_hit_rate_pct") if src else None,
                "three_class_overall_acc_pct": None if is_sliced else d3.get("overall_accuracy_pct"),
                "balanced_acc_pct": None if is_sliced else d3.get("balanced_accuracy_pct"),
                "three_class": (d3 if d3.get("per_class") else None) if not is_sliced else None,
                # v1.10.4.8 #6: NEVER put uncalibrated reference band into cov80_pct or % width into width80_yuan!
                "is_uncalibrated_ref_band": True,
                "cov80_pct": None,
                "cov90_pct": None,
                "width80_yuan": None,
                "ref_band_hit_pct": ref_hit,
                "ref_band_width_pct": ref_w_pct,
                "interval_score_80": src.get("interval_score") if src else None,
                "skill_pct": sk_pct,
                "skill_ci95_pct": ci95,
                "beats_baseline": beats,
                "evidence_status": e.get("status", "unverified") if not is_sliced else ("candidate" if beats else "observing"),
                "evidence_label": _ev_label(str(e.get("status") or "") if not is_sliced else ("statistically_better_than_baseline" if beats else "observing"), d_days, beats),
                "coverage_info": e.get("coverage"),
                "slices": {
                    "by_session": e.get("by_session") or {},
                    "by_volatility": e.get("by_volatility") or {},
                    "by_ab_type": e.get("by_ab_type") or {},
                },
            })
        return {
            "ok": True,
            "model_type": "minute",
            "cohort": min_coh,
            "cohort_label": "2027 真实分钟前向核验（未校准参考带）" if min_coh == "forward_2027" else "全部真实分钟滚动核验（未校准参考带）",
            "horizon": f"{h_min}m",
            "window_days": wd_param if wd_param is not None else "all",
            "slice_label": f"未来{h_min}分钟 · {applied_slice} · 窗口{wd_param if wd_param is not None else '全部'}交易日",
            "filter_support": filter_support,
            "comparable_comparison": (lb.get("comparable_comparison") or {}).get(str(h_min)),
            "rows": rows,
            "note": "三分钟模型严格按(周期,模型族,版本,配置指纹)隔离分子分母；参考带为未校准EWMA研究带（独立以ref_band_hit_pct/ref_band_width_pct%展示，不冒充80%校准区间或元单位）；须经按日分块95%CI显著大于0且满30日方可宣称优于基准。",
        }

    # 2) Daily models — 2027 live forward cohort (from SQLite strictly read-only)
    h_daily = horizon if horizon in model_inference.DAILY_HORIZON_ORDER else "T+1_close"
    if coh == "forward_2027":
        lb27 = model_inference.get_daily_model_leaderboard(
            horizon=h_daily,
            window_days=wd_param,
            cohort="forward_2027",
        )
        rows = []
        for r in (lb27.get("rows") or []):
            m_k = str(r.get("model_name") or "")
            meta = model_inference.DAILY_MODEL_META.get(m_k) or {}
            p_days = int(r.get("paired_days") or 0)
            sk = r.get("skill_pct")
            ci = r.get("skill_ci95_pct")
            beats = bool(sk is not None and float(sk) > 0 and p_days >= 30 and isinstance(ci, list) and len(ci) == 2 and float(ci[0]) > 0)
            rows.append({
                "model_name": m_k,
                "display_name": f"{meta.get('display_name', m_k)} ({r.get('feature_mode', '')})",
                "horizon": h_daily,
                "feature_mode": r.get("feature_mode"),
                "n": int(r.get("verified_n") or 0),
                "distinct_days": p_days,
                "mae_yuan": r.get("mae"),
                "mean_rel_err_pct": r.get("mean_rel_err_pct"),
                "hit_001": r.get("hit_1fen_pct"),
                "hit_003": r.get("hit_3fen_pct"),
                "hit_005": r.get("hit_5fen_pct"),
                "hit_010": r.get("hit_1jiao_pct"),
                "direction_acc_pct": r.get("dir_acc_pct"),
                "three_class_overall_acc_pct": None,
                "balanced_acc_pct": None,
                "is_uncalibrated_ref_band": False,
                "cov80_pct": r.get("cov80_pct"),
                "cov90_pct": r.get("cov90_pct"),
                "width80_yuan": r.get("avg_width80"),
                "interval_score_80": r.get("interval_score_80"),
                "skill_pct": sk,
                "skill_ci95_pct": ci,
                "beats_baseline": None if m_k == "naive_persistence" else beats,
                "evidence_status": "baseline" if m_k == "naive_persistence" else str(r.get("lifecycle") or "observing"),
                "evidence_label": _ev_label("baseline" if m_k == "naive_persistence" else str(r.get("lifecycle") or "observing"), p_days, beats if m_k != "naive_persistence" else None),
            })
        return {
            "ok": True,
            "model_type": "daily",
            "cohort": "forward_2027",
            "cohort_label": "2027 正式前向验证（实时冻结·按特征模式隔离）",
            "horizon": h_daily,
            "window_days": wd_param if wd_param is not None else "all",
            "slice_label": f"{h_daily} · 窗口{wd_param if wd_param is not None else '全部'}交易日",
            "filter_support": {
                "window_days": {"supported": True, "note": "0代表全部2027已核验交易日"},
                "price_tier": {"supported": False, "reason": "2027实时前向当前按特征模式统计，待积累足够交易日后再按价位切片"},
                "market_state": {"supported": False, "reason": "2027实时前向待样本积累后开放市场环境切片"},
                "ab_type": {"supported": False, "reason": "2027实时前向待样本积累后开放事前A/B切片"},
            },
            "rows": rows,
            "note": "仅纳入符合2027-forward-protocol-v1且价格口径已证实的正式冻结记录；迟到、历史补算与未证实口径记录已严格排除。",
        }

    # 3) Daily models — 2026 historical review (calendar-strict v1.10.4.8 preferred, fallback v1.10.4.7)
    study_doc = model_inference.load_v11048_precision_study()
    study_ver = "v1.10.4.8"
    if not study_doc:
        study_doc = model_inference.load_v11047_precision_study() or {}
        study_ver = "v1.10.4.7"
    dm = study_doc.get("dataset_meta") or {}
    stk_cnt = int(dm.get("stock_count") or 473)
    h_node = (study_doc.get("daily_precision_breakdown") or {}).get(h_daily) or {}
    bucket: dict = {}
    slice_desc = "全样本"

    ab_f = (ab_type or "all").strip()
    mkt_f = (market_state or "all").strip()
    pt_f = (price_tier or "focus_5_45").strip()

    if ab_f and ab_f != "all":
        bucket = (h_node.get("by_v1_ab_candidate") or {}).get(ab_f) or {}
        slice_desc = f"五日低点研究分组：{ab_f}"
    elif mkt_f and mkt_f != "all":
        for env_key in ("by_market_light", "by_market_trend", "by_volatility", "by_relative_strength", "posthoc_open_gap_attribution"):
            if mkt_f in (h_node.get(env_key) or {}):
                bucket = (h_node.get(env_key) or {}).get(mkt_f) or {}
                posthoc_tag = "（事后归因，非在线输入）" if env_key == "posthoc_open_gap_attribution" else ""
                slice_desc = f"市场环境：{mkt_f}{posthoc_tag}"
                break
    elif pt_f == "focus_5_45":
        bucket = h_node.get("focus_5_45") or {}
        slice_desc = "重点关注价格层：5~45元"
    elif pt_f and pt_f != "all":
        bucket = (h_node.get("by_price_tier") or {}).get(pt_f) or {}
        slice_desc = f"信号时点股价层：{pt_f}"
    else:
        bucket = h_node.get("overall") or {}
        slice_desc = f"全市场{stk_cnt}股全部价位"

    rows = []
    for m_k in model_inference.DAILY_MODEL_ORDER:
        m = bucket.get(m_k)
        if not isinstance(m, dict):
            continue
        meta = model_inference.DAILY_MODEL_META[m_k]
        hy = m.get("hit_yuan") or {}
        hr = m.get("hit_rel_pct") or {}
        tc = m.get("three_class") or {}
        d_days = int(m.get("distinct_days") or 0)
        beats = None if m_k == "naive_persistence" else bool(m.get("beats_baseline_95ci"))
        rows.append({
            "model_name": m_k,
            "display_name": meta["display_name"],
            "horizon": h_daily,
            "n": int(m.get("n") or 0),
            "distinct_days": d_days,
            "mae_yuan": m.get("mae_yuan"),
            "rmse_yuan": m.get("rmse_yuan"),
            "medae_yuan": m.get("medae_yuan"),
            "p90_err_yuan": m.get("p90_err_yuan"),
            "p95_err_yuan": m.get("p95_err_yuan"),
            "mean_rel_err_pct": m.get("mean_rel_err_pct"),
            "hit_001": hy.get("0.01"),
            "hit_003": hy.get("0.03"),
            "hit_005": hy.get("0.05"),
            "hit_010": hy.get("0.10"),
            "hit_020": hy.get("0.20"),
            "hit_050": hy.get("0.50"),
            "hit_rel_025": hr.get("0.25"),
            "hit_rel_050": hr.get("0.50"),
            "hit_rel_100": hr.get("1.00"),
            "hit_rel_200": hr.get("2.00"),
            "hit_rel_300": hr.get("3.00"),
            # v1.10.4.8 #6: Separate unified 3-class overall accuracy, balanced accuracy, and non-flat sign direction!
            "direction_acc_pct": tc.get("overall_accuracy_pct") if tc.get("overall_accuracy_pct") is not None else m.get("direction_acc_pct"),
            "three_class_overall_acc_pct": tc.get("overall_accuracy_pct"),
            "sign_direction_acc_pct": m.get("sign_direction_acc_pct"),
            "balanced_acc_pct": tc.get("balanced_accuracy_pct"),
            "three_class": tc,
            "is_uncalibrated_ref_band": False,
            "cov80_pct": m.get("cov80_pct"),
            "cov90_pct": m.get("cov90_pct"),
            "width80_yuan": m.get("mean_width80_yuan"),
            "width90_yuan": m.get("mean_width90_yuan"),
            "interval_score_80": m.get("interval_score_80"),
            "skill_pct": m.get("skill_pct"),
            "skill_ci95_pct": m.get("skill_ci95_pct"),
            "beats_baseline": beats,
            "evidence_status": m.get("evidence_status", ""),
            "evidence_label": _ev_label(str(m.get("evidence_status") or ""), d_days, beats),
        })

    return {
        "ok": True,
        "model_type": "daily",
        "cohort": "review_2026",
        "study_version": study_ver,
        "cohort_label": f"2026 严格交易日历历史复核（{stk_cnt}股·冻结v1.10.4.1四模型·非首次未揭封）",
        "horizon": h_daily,
        "window_days": "all",
        "slice_label": f"{h_daily} · {slice_desc}",
        "filter_support": {
            "price_tier": {"supported": True},
            "market_state": {"supported": True},
            "ab_type": {"supported": True},
            "window_days": {"supported": False, "reason": "2026历史复核固定覆盖全年243个交易日完整样本"},
        },
        "rows": rows,
        "causal_direction_baselines": h_node.get("causal_direction_baselines") or {},
        "note": f"本表基于{study_ver}严格交易日历映射复核（实际{stk_cnt}只主板股票，零重训）；三分类统一使用真实与预测±0.3%平盘阈值，历史多数类基准仅来自2026评价窗口之前（2021~2025）的已核验标签；方向命中率≠扣费交易胜率。",
    }


def _clean_code6(code: str) -> str:
    c6 = "".join(ch for ch in str(code or "") if ch.isdigit())[-6:]
    if len(c6) != 6:
        raise HTTPException(status_code=400, detail=f"无效股票代码: {code}")
    return c6


@app.get("/api/models/daily-forecast/{code}")
def api_models_daily_forecast_readonly(
    code: str,
    include_preview: bool = False,
    signal_date: str = "",
):
    """v1.10.4.6 P0 (§2/§3): Strictly READ-ONLY 4-model × 4-target daily forecast query.

    - ZERO SQLite writes (never creates tables, never runs verify_matured_predictions, never writes events or cache).
    - Works for ANY stock (search/star/dynamic/holding) and offline when frozen rows exist.
    - Never overwrites frozen predictions; optional include_preview=true runs non-persistent research preview only.
    """
    from backend import model_inference
    c6 = _clean_code6(code)
    return model_inference.query_daily_forecasts_readonly(
        c6,
        include_preview=bool(include_preview),
        signal_date=signal_date.strip(),
        now_bj=now_beijing(),
    )


@app.get("/api/stocks/{code}/rolling-forecast/readonly")
def api_stock_rolling_readonly(code: str, trade_date: str = ""):
    """v1.10.4.6 P1 (§6): Strictly read-only 1/3/5/15/30/60m rolling forecast & same-cutoff 3-model comparison."""
    from backend import rolling_forecast
    c6 = _clean_code6(code)
    day = trade_date.strip() or now_beijing().date().isoformat()
    return rolling_forecast.get_stock_rolling_summary_readonly(c6, day)


@app.get("/api/stocks/{code}/forecast-history")
def api_stock_forecast_history(code: str, trade_date: str = "", model_name: str = ""):
    """v1.10.4.6 P1 (§8): Strictly read-only per-stock historical frozen forecast review (V0/V1/V2 + 1~60m + T+1..T+3)."""
    from backend import model_inference
    c6 = _clean_code6(code)
    return model_inference.query_stock_forecast_history_readonly(
        c6, trade_date=trade_date.strip(), model_name=model_name.strip()
    )


@app.get("/api/stocks/{code}/forecast-history/export")
def api_stock_forecast_history_export(code: str, trade_date: str = "", model_name: str = "", fmt: str = "md"):
    """v1.10.4.6 P1 (§8): Strictly sanitized CSV/Markdown export of a stock's historical frozen forecasts."""
    from fastapi.responses import Response
    from backend import model_inference
    c6 = _clean_code6(code)
    content, media_type, fname = model_inference.export_stock_forecast_history_readonly(
        c6, trade_date=trade_date.strip(), model_name=model_name.strip(), fmt=fmt
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/api/forecast-history")
def api_global_forecast_history(code: str = "", trade_date: str = "", model_name: str = ""):
    """v1.10.4.6 P1 (§8): Strictly read-only historical frozen forecast review filterable by stock/date/model."""
    from backend import model_inference
    c6 = _clean_code6(code) if code.strip() else ""
    return model_inference.query_stock_forecast_history_readonly(
        c6, trade_date=trade_date.strip(), model_name=model_name.strip()
    )


@app.get("/api/forecast-history/export")
def api_global_forecast_history_export(code: str = "", trade_date: str = "", model_name: str = "", fmt: str = "md"):
    """v1.10.4.6 P1 (§8): Strictly sanitized CSV/Markdown export of historical frozen forecasts."""
    from fastapi.responses import Response
    from backend import model_inference
    c6 = _clean_code6(code) if code.strip() else ""
    content, media_type, fname = model_inference.export_stock_forecast_history_readonly(
        c6, trade_date=trade_date.strip(), model_name=model_name.strip(), fmt=fmt
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/api/models/predict/{code}")
def api_models_predict(code: str):
    from backend import market_data, model_inference
    c6 = _clean_code6(code)
    now_bj = now_beijing()
    fresh_res = market_data.load_stock_bars_for_forecast(c6, now_bj=now_bj)
    if fresh_res.get("is_demo") or fresh_res.get("status") in ("basis_mismatch", "unknown_basis", "unverified_basis_source") or not fresh_res.get("bars"):
        return {
            "ok": False, "code": c6,
            "reason_code": fresh_res.get("status", "demo_rejected"),
            "price_basis": fresh_res.get("price_basis"),
            "reason": fresh_res.get("reason") or "缺少可追溯的原始未复权历史日线，拒绝预测",
        }
    bars = fresh_res["bars"]
    ver = model_inference.verify_matured_predictions(
        c6, bars, now_bj=now_beijing(),
        data_source_error=bool(fresh_res.get("data_source_error")),
        price_basis=fresh_res.get("price_basis"),
        price_basis_source=fresh_res.get("price_basis_source"),
    )
    idx_b, idx_demo = market_data.load_index_bars()
    fmap = market_data.load_fundamentals_map() or {}
    umap = market_data.load_universe_map() or {}
    sec = (fmap.get(c6) or {}).get("sector") or (umap.get(c6) or {}).get("sector") or ""
    nm = (umap.get(c6) or {}).get("name") or ""
    res = model_inference.predict_parallel_t1_t3(
        c6,
        bars,
        index_bars=None if idx_demo else idx_b,
        sector=sec,
        stock_name=nm,
        clock_fn=now_beijing,
        persist_frozen=True,
        enforce_fresh_daily=not fresh_res.get("fresh", True),
        price_basis=fresh_res.get("price_basis"),
        price_basis_source=fresh_res.get("price_basis_source"),
        price_basis_evidence=fresh_res.get("price_basis_evidence"),
        corporate_action_flag=bool(fresh_res.get("corporate_action_detected")),
    )
    res["data_freshness"] = {
        "fresh": bool(fresh_res.get("fresh")),
        "status": fresh_res.get("status"),
        "source": fresh_res.get("source"),
        "price_basis": fresh_res.get("price_basis"),
        "price_basis_source": fresh_res.get("price_basis_source"),
        "basis_provenance_verified": bool(fresh_res.get("basis_provenance_verified")),
        "confirmed_close_phase": fresh_res.get("confirmed_close_phase"),
        "last_date": fresh_res.get("last_date"),
        "expected_date": fresh_res.get("expected_date"),
        "reason": fresh_res.get("reason"),
    }
    res["matured_verified_now"] = ver.get("verified", 0)
    res["unobservable_marked_now"] = ver.get("unobservable", 0)
    return res


@app.get("/api/plan/active-monitor/{code}")
def api_active_monitor_plan(code: str):
    """Item #15: Show exactly which plan & price set the monitor is actively watching (distinct from temporary trial)."""
    from backend import trade_plan
    c6 = _clean_code6(code)
    day = now_beijing().date().isoformat()
    open_real = [t for t in list_trades("open", account_type="real") if t["code"] == c6]
    wl = next((w for w in list_watchlist() if w["code"] == c6), None)
    frozen = trade_plan.current_version(c6, day)
    if open_real:
        t0 = open_real[0]
        return {
            "code": c6,
            "active_source": "holding_risk",
            "active_label": "实盘持仓风控计划（最高优先级）",
            "plan_version": f"trade#{t0['id']}",
            "updated_at": t0.get("updated_at") or t0.get("created_at") or "",
            "prices": {
                "buy_price": t0.get("buy_price"),
                "soft_stop": t0.get("soft_stop"),
                "hard_stop": t0.get("hard_stop"),
                "target_price": t0.get("target_price"),
            },
            "note": "计算器临时修改不会改动实盘持仓风控价；如需调整请到操盘日记明确编辑对应批次。",
        }
    if wl and wl.get("status") == "focus" and float(wl.get("buy_plan_price") or 0) > 0:
        return {
            "code": c6,
            "active_source": "saved_watchlist",
            "active_label": "已保存星标观察计划",
            "plan_version": f"wl:{wl.get('plan_schema_version') or 'v1'}" + (f" / {frozen['plan_id']} v{frozen['version']}" if frozen else ""),
            "updated_at": wl.get("updated_at") or "",
            "prices": {
                "buy_price": wl.get("buy_plan_price"),
                "soft_stop": wl.get("soft_stop_price"),
                "hard_stop": wl.get("hard_stop_price"),
                "target_price": wl.get("target_price"),
            },
            "note": "盯盘引擎当前正按此组已保存星标价位巡检；右侧计算器未点「保存」前仅为临时试算。",
        }
    if frozen:
        return {
            "code": c6,
            "active_source": "live_strategy_plan",
            "active_label": f"实时策略冻结计划（{frozen.get('status')}）",
            "plan_version": f"{frozen['plan_id']} v{frozen['version']}",
            "updated_at": frozen.get("created") or "",
            "prices": {
                "buy_price": frozen.get("buy_price"),
                "hard_stop": frozen.get("hard_stop"),
                "target_price": frozen.get("target_price"),
            },
            "note": "由盘中发现生成的版本化观察计划，临时试算不会改写此版本。",
        }
    return {
        "code": c6,
        "active_source": "trial_only",
        "active_label": "临时试算（未纳入星标或持仓监控）",
        "plan_version": "unsaved",
        "updated_at": "",
        "prices": {},
        "note": "当前仅作计算器试算，未产生真实提醒监控；点击保存为星标观察计划后才进入自动盯盘。",
    }


@app.get("/favicon.ico", include_in_schema=False)
def serve_favicon():
    return Response(status_code=204)


# ---------------- 1. 首页总览与市场温度计 ----------------
def market_display(market, now):
    day = now.date().isoformat()
    pending = (is_valid_cn_trading_date(day) and now.hour >= 15 and
               (market.get("freshness") != "confirmed_close" or market.get("date") != day))
    return dict(market,close_pending=pending)


@app.get("/api/overview")
def api_overview():
    now_bj = now_beijing()
    market = get_shared_market_state(max_age_sec=12.0, allow_live_fetch=True)
    settings = get_settings()
    watchlist = list_watchlist()
    open_trades = list_trades("open", account_type="real")
    closed_trades = list_trades("closed", account_type="real")
    paper_open = list_trades("open", account_type="paper")
    paper_closed = list_trades("closed", account_type="paper")
    alerts = list_alerts(20)
    latest_scan = get_latest_scan()
    data_dir, has_real = resolve_data_dir()

    # Enrich open real trades with verified live quotes ONLY (never let demo quotes trigger Sell-4-Questions!)
    codes = list(dict.fromkeys([t["code"] for t in open_trades] + [w["code"] for w in watchlist[:20]]))
    quotes = fetch_realtime_quotes(codes) if codes else {}

    holdings_enriched = []
    today = now_bj.date()
    used_mv = 0.0
    for t in open_trades:
        q = quotes.get(t["code"], {})
        q_ok, q_reason = is_quote_fresh_for_live(q, now_bj=now_bj, allow_post_close=True)
        # Only use live non-demo price; if unavailable, fall back to cost price for local MV estimate and disable live q4 triggers
        price = float(q["price"]) if (q_ok and q) else float(t["buy_price"])
        mv = round(price * t["shares"], 2)
        used_mv += mv
        cost_total = t["buy_price"] * t["shares"] + t["buy_fee"]
        unrealized = round(mv - cost_total, 2) if q_ok else None
        unrealized_pct = round((unrealized / cost_total) * 100.0, 2) if (q_ok and cost_total > 0) else 0.0
        try:
            hold_days = max(0, (today - dt.date.fromisoformat(t["buy_date"])).days)
        except Exception:
            hold_days = 0
        # Sell 4 questions status (strictly gated on non-demo valid quote!)
        q4 = {
            "quote_valid": q_ok,
            "quote_warning": "" if q_ok else q_reason,
            "hit_target": bool(q_ok and t["target_price"] > 0 and price >= t["target_price"]),
            "hit_hard_stop": bool(q_ok and t["hard_stop"] > 0 and price <= t["hard_stop"]),
            "hit_soft_stop": bool(q_ok and t["soft_stop"] > 0 and price <= t["soft_stop"]),
            "over_days": t["planned_hold_days"] > 0 and hold_days >= t["planned_hold_days"],
            "hold_days": hold_days,
        }
        holdings_enriched.append(
            {
                **t,
                "current_price": price if q_ok else None,
                "quote_valid": q_ok,
                "quote_warning": "" if q_ok else q_reason,
                "market_value": mv if q_ok else None,
                "net_if_sold": round(unrealized - db.calc_a_share_fee(mv,True,settings["account"]["commission_wan"],settings["account"]["min_commission_5"]),2) if q_ok else None,
                "unrealized_pnl": unrealized,
                "unrealized_pct": unrealized_pct,
                "q4": q4,
            }
        )

    cash = db.ledger_cash(settings["account"])
    cash["valuation_ok"] = all(t["quote_valid"] for t in holdings_enriched)
    cash["net_value"] = round(cash["cash"]+used_mv,2) if cash["valuation_ok"] and cash["verified"] else None
    # Real journal quick stats
    win_cnt = sum(1 for t in closed_trades if t["net_pnl"] > 0)
    total_net_pnl = round(sum(t["net_pnl"] for t in closed_trades), 2)
    total_fees = round(sum(t["buy_fee"] + t["sell_fee"] for t in closed_trades), 2)
    win_rate = round((win_cnt / len(closed_trades)) * 100.0, 1) if closed_trades else 0.0

    # Paper ledger quick stats
    p_win_cnt = sum(1 for t in paper_closed if t["net_pnl"] > 0)
    p_total_pnl = round(sum(t["net_pnl"] for t in paper_closed), 2)
    p_win_rate = round((p_win_cnt / len(paper_closed)) * 100.0, 1) if paper_closed else 0.0

    from backend import forecast_scheduler as _fs_dash, intraday_scanner as _sc_dash, model_inference as _mi_dash
    _fs_now = _fs_dash.get_scheduler_status(with_stats=False)
    _bm_now = _mi_dash.get_bundle_status()
    _pms_now = (_bm_now.get("per_model_status") or {}) if isinstance(_bm_now, dict) else {}
    _m_active = sum(
        1 for mk in _mi_dash.DAILY_MODEL_ORDER
        if mk == "naive_persistence" or bool((_pms_now.get(mk) or {}).get("active"))
    )

    return {
        "version": app.version,
        "plan_schema_version": CURRENT_PLAN_SCHEMA_VERSION,
        "market": market_display(market,now_bj),
        "account": settings["account"],
        "used_mv": round(used_mv, 2),
        "ledger": cash,
        "positions":ledger.positions(today.isoformat(),{h["code"]:quotes[h["code"]] for h in holdings_enriched if h["quote_valid"]}),
        "holdings": holdings_enriched,
        "watchlist_counts": {
            "total": len(watchlist),
            "focus": sum(1 for w in watchlist if w["status"] == "focus"),
            "holding": len(open_trades),
            "watch": sum(1 for w in watchlist if w["status"] == "watch"),
        },
        "unread_alerts": db.unread_count(),
        "recent_alerts": alerts[:8],
        "latest_scan": latest_scan,
        "journal_summary": {
            "open_count": len(open_trades),
            "closed_count": len(closed_trades),
            "win_rate": win_rate,
            "total_net_pnl": total_net_pnl,
            "total_fees": total_fees,
        },
        "paper_summary": {
            "open_count": len(paper_open),
            "closed_count": len(paper_closed),
            "win_rate": p_win_rate,
            "total_net_pnl": p_total_pnl,
        },
        "discovery": get_scanner_status(trade_date=now_bj.date().isoformat()),
        "ab_observation_summary": _sc_dash.get_ab_observation_pool(
            ab_filter="all",
            today_str=now_bj.date().isoformat(),
            include_scanner_meta=True,
        ),
        "forecast_status_brief": {
            "scheduler_running": bool(_fs_now.get("running")),
            "scheduler_thread_alive": bool(_fs_now.get("thread_alive")),
            "models_active": _m_active,
            "models_total": len(_mi_dash.DAILY_MODEL_ORDER),
            "minute_active": len((_fs_now.get("queue_status") or {}).get("active_codes") or []),
            "minute_capacity": int((_fs_now.get("queue_status") or {}).get("capacity") or 25),
            "last_forecast_ok_at": str(_fs_now.get("last_daily_forecast_ok_at") or _fs_now.get("last_rolling_ok_at") or ""),
        },
        "data_info": {
            "is_demo": not has_real,
            "data_dir": data_dir,
            "last_update_date": settings.get("data", {}).get("last_update_date", ""),
            "update_state": get_update_status(),
            "monitor_state": get_monitor_state(),
        },
    }


_instance=uuid.uuid4().hex
_started=now_beijing().isoformat(timespec="seconds")
_heartbeat=None
_status={}
_last_status=0

@app.on_event("startup")
async def start_pulse():
    async def pulse():
        global _heartbeat
        while True:
            _heartbeat=now_beijing().isoformat(timespec="seconds")
            await asyncio.sleep(2)
    app.state.pulse=asyncio.create_task(pulse())

@app.get("/api/healthz")
async def healthz():
    return dict(instance=_instance,version=app.version,started=_started,heartbeat=_heartbeat,ready=store.active)

def _publish_loop():
    global _status,_last_status
    while store.active:
        try:
            snapshot=_read_status()
            _status=snapshot
            _last_status=time.monotonic()
            if snapshot["discovery"]["enabled"] and not snapshot["discovery"]["thread_alive"]:
                start_scanner()
            if snapshot["monitor_state"]["running"] and not snapshot["monitor_state"]["thread_alive"]:
                start_monitor()
        except Exception:
            operations.event("health","LOCAL_API_ERROR")
        time.sleep(4)

@app.get("/api/live-status")
async def api_live_status():
    if TEST and not _status:
        return _read_status()
    if not store.active or not _status:
        raise HTTPException(503,"账本未就绪或状态尚未发布")
    age=round(time.monotonic()-_last_status,1)
    if age>15:
        raise HTTPException(503,"状态缓存超时，后台进程可达")
    return dict(_status,status_age_sec=age)

_RT_ENV_CACHE: tuple[float, dict] | None = None


def _cached_runtime_env() -> dict:
    global _RT_ENV_CACHE
    now_m = time.monotonic()
    if _RT_ENV_CACHE is not None and (now_m - _RT_ENV_CACHE[0]) < 60.0:
        return dict(_RT_ENV_CACHE[1])
    try:
        from backend import model_inference as _mi_rt
        info = _mi_rt.get_runtime_environment_summary()
    except Exception:
        info = {"python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}", "python_executable": sys.executable, "models_active_count": 0, "models_total_count": 4}
    _RT_ENV_CACHE = (now_m, info)
    return dict(info)


def _read_status():
    """严格只读实时状态快照（零外网请求、绝不延长旧报价源时间戳寿命），供首屏立即加载与 15 秒轮询"""
    from backend import forecast_scheduler, market_data as _md_st
    now_bj = now_beijing()
    market = get_shared_market_state(max_age_sec=12.0, allow_live_fetch=False)
    return {
        "version": app.version,
        "instance": _instance,
        "report": dict(review.state),
        "scheduler": forecast_scheduler.get_scheduler_status(with_stats=False),
        "server_time": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "market": market_display(market, now_bj),
        "monitor_state": get_monitor_state(),
        "discovery": get_scanner_status(trade_date=now_bj.date().isoformat()),
        "unread_alerts": db.unread_count(),
        "quote_diagnostics": _md_st.get_quote_diagnostics(),
        "runtime_env": _cached_runtime_env(),
    }


# ---------------- 2. 策略与选股中心 ----------------
@app.get("/api/strategies")
def api_list_strategies():
    return {"strategies": list_strategies()}


@app.post("/api/strategies")
def api_save_strategy(payload: dict):
    st = save_strategy(payload)
    invalidate_universe_cache()
    return {"strategy": st}


@app.delete("/api/strategies/{strategy_id}")
def api_delete_strategy(strategy_id: str):
    ok = delete_strategy(strategy_id)
    if ok:
        invalidate_universe_cache()
    if not ok:
        raise HTTPException(status_code=400, detail="内置策略模板不可删除，可使用「恢复默认」")
    return {"ok": True}


@app.post("/api/strategies/{strategy_id}/reset")
def api_reset_strategy(strategy_id: str):
    st = reset_builtin_strategy(strategy_id)
    if not st:
        raise HTTPException(status_code=404, detail="未找到内置策略")
    return {"strategy": st}


@app.post("/api/scan")
def api_run_scan(payload: dict):
    strategy_id = payload.get("strategy_id", "v1_ultrashort")
    override_params = payload.get("params")
    try:
        return run_strategy_scan(strategy_id, override_params)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/scan/latest")
def api_latest_scan(strategy_id: str | None = None):
    return {"scan": get_latest_scan(strategy_id)}


# ---------------- 3. 个股详情、K线、分时与联动计算器 ----------------
@app.get("/api/stocks/search")
def api_search_stocks(q: str = Query("", min_length=1)):
    q_low = q.strip().lower()
    u_map = load_universe_map()
    matches = []
    for code, info in u_map.items():
        if q_low in code or q_low in info.get("name", "").lower():
            matches.append(info)
            if len(matches) >= 15:
                break
    if q_low.isdigit() and len(q_low) == 6 and not any(m["code"] == q_low for m in matches):
        matches.insert(0, {"code": q_low, "name": f"股票 {q_low}", "sector": "沪深A股"})
    return {"items": matches}


@app.get("/api/stocks/{code}/detail")
def api_stock_detail(code: str, announcements: bool = False, period: str = "day"):
    return get_stock_detail(code, with_announcements=announcements, period=period)


@app.get("/api/stocks/{code}/announcements")
def api_stock_announcements(code: str, days: int = 30, force: bool = False):
    return fetch_recent_announcements(code, days=days, force_refresh=force)


@app.get("/api/stocks/{code}/intraday")
def api_stock_intraday(code: str):
    return fetch_intraday_series(code)


@app.get("/api/stocks/{code}/fiveday")
def api_stock_fiveday(code: str):
    return fetch_five_day_series(code)


@app.get("/api/stocks/{code}/orderbook")
def api_stock_orderbook(code: str):
    try:
        return shared_quotes.book(db.valid_code(code))
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@app.get("/api/stocks/{code}/forecast")
def forecast(code:str,as_of:str=""):
    try:
        return review.read(db.valid_code(code),as_of)
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@app.post("/api/forecast/jobs")
def submit_forecast(payload:dict):
    try:
        return review.submit(payload.get("codes"))
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@app.get("/api/forecast/jobs/{key}")
def forecast_status(key:str):
    if key not in review.progress: raise HTTPException(404,"任务不存在或已过期")
    return review.progress[key]

@app.get("/api/forecast/validation")
def forecast_validation():
    from backend.forecast_engine import db_validation
    return db_validation()

@app.get("/api/research/status")
def research_status():
    return dict(
        profit_conclusion="unavailable",
        probability_status="unavailable",
        note="仅完成研究回放/验证流水线与夹具测试，尚无真实样本外盈利结论",
        strategies=["v1_ultrashort", "v2_slowbull", "minervini_vcp", "rps_leader_dip"],
    )

@app.get("/api/v19/config")
def api_v19_config():
    from backend import model_config, minute_archive, feature_store, forecast_scheduler
    return {
        "model_config": model_config.config_snapshot(),
        "minute_archive": minute_archive.archive_stats(),
        "feature_store": feature_store.store_stats(),
        "scheduler": forecast_scheduler.get_scheduler_status(),
    }

@app.post("/api/v19/feature-store/build")
def api_v19_build_feature_store():
    from backend import feature_store, market_data as md_mod
    if feature_store._BUILD_STATE.get("running"):
        return {"ok": True, "started": False, "status": "busy", "feature_store": feature_store.store_stats()}
    feature_store._BUILD_STATE["running"] = True
    feature_store._BUILD_STATE["phase"] = "正在扫描本地日线 CSV..."
    feature_store._BUILD_STATE["last_error"] = ""
    feature_store._BUILD_STATE["stocks_processed"] = 0
    feature_store._BUILD_STATE["total_stocks"] = 0

    def _bg():
        try:
            codes = md_mod.list_local_stock_codes()
            feature_store._BUILD_STATE["total_stocks"] = len(codes)
            stock_map = {}
            for idx, c in enumerate(codes, 1):
                if idx % 100 == 0:
                    feature_store._BUILD_STATE["phase"] = f"正在读取日线 ({idx}/{len(codes)})..."
                bars, is_demo = md_mod.load_stock_bars(c, limit=200)
                if not is_demo and len(bars) >= 67:
                    stock_map[c] = bars
            idx_bars, idx_demo = md_mod.load_index_bars()
            if idx_demo:
                idx_bars = []
            fmap = md_mod.load_fundamentals_map() or {}
            umap = md_mod.load_universe_map() or {}
            sec_map = {c: (fmap.get(c) or {}).get("sector") or (umap.get(c) or {}).get("sector") or "" for c in stock_map}
            feature_store.build_or_update_store(stock_map, index_bars=idx_bars, sector_map=sec_map)
        except Exception as exc:
            feature_store._BUILD_STATE["last_error"] = str(exc)
            feature_store._BUILD_STATE["running"] = False
            feature_store._BUILD_STATE["phase"] = "构建异常"

    threading.Thread(target=_bg, name="v19-feature-store-build", daemon=True).start()
    return {"ok": True, "started": True, "status": "started", "feature_store": feature_store.store_stats()}

def _load_similarity_corpus(as_of_day: str, target_code: str, sector: str = "") -> list[dict]:
    from backend import feature_store, similarity_engine as sim_mod, market_data as md_mod
    cached = feature_store.query_cached_samples(as_of_day, sector=sector, max_rows=8000)
    if cached:
        return cached
    # Stratified fallback across full code list (never hardcoded to first 80!) if store not yet built
    codes = md_mod.list_local_stock_codes()
    if len(codes) > 120:
        step = max(1, len(codes) // 120)
        codes = codes[::step][:120]
    if target_code not in codes:
        codes = [target_code] + codes
    stock_map = {}
    for c in codes:
        bars, is_demo = md_mod.load_stock_bars(c, limit=180)
        if not is_demo and len(bars) >= 67:
            stock_map[c] = bars
    return sim_mod.build_historical_samples(stock_map, as_of_day, max_per_stock=20)

@app.get("/api/stocks/{code}/minute-bars")
def api_stock_minute_bars(code: str, period: str = "5m", trade_date: str = ""):
    """Chapter 3.1: Real 1/3/5/15/30/60m K-lines strictly aggregated from completed 1m OHLC bars (zero fabrication)."""
    from backend import minute_archive, market_data as md_mod, forecast_scheduler, rolling_forecast
    try:
        code = db.valid_code(code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    pm_map = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60}
    p_min = pm_map.get(str(period or "5m").lower())
    if not p_min:
        raise HTTPException(400, "period 必须为 1m/3m/5m/15m/30m/60m")
    now = now_beijing()
    day = trade_date or str(now.date())
    forecast_scheduler.register_active_view_code(code)

    # Views register interest; the bounded scheduler owns network acquisition.
    ready = rolling_forecast.completed_minute_bars(
        minute_archive.get_bars(code, day, "minute_ohlc"), day, now,
    )
    last_ready = ready[-1]["time"] if ready else ""
    agg = minute_archive.aggregate_bars(code, day, p_min, eligible_minutes={b["time"] for b in ready})
    bars_out = [
        {
            "date": f"{day[5:]} {b['time']}",
            "time": b["time"],
            "open": b["open"],
            "high": b["high"],
            "low": b["low"],
            "close": b["close"],
            "volume": b["volume"],
            "amount": b["amount"],
            "source": b["source"],
            "volume_unit": b["volume_unit"],
            "amount_unit": b["amount_unit"],
            "complete": b["complete"],
            "amount_complete": b["amount_complete"],
            "bars_count": b["bars_count"],
            "expected_bars": b["expected_bars"],
        }
        for b in agg if b["complete"] and b["end_time"] <= last_ready
    ]
    return {
        "code": code,
        "trade_date": day,
        "period": period,
        "period_min": p_min,
        "bars": bars_out,
        "m1_complete_count": len(ready),
        "completeness": minute_archive.day_completeness(code, day, now_bj=now),
        "unavailable_reason": "" if bars_out else f"{day} 暂无真实已完成 1 分钟行情数据，无法聚合 {period} K线（禁止插值伪造）",
    }


@app.get("/api/v19/leaderboard")
def api_v19_leaderboard(window_days: int = 20, code: str = "", cohort: str = "all"):
    from backend import rolling_forecast, trajectory_engine as traj_mod
    c_clean = db.valid_code(code) if code else None
    wd = None if int(window_days or 0) <= 0 else int(window_days)
    lb = rolling_forecast.cached_leaderboard(window_days=wd, code=c_clean, cohort=cohort)
    lb["daily_breakdown"] = traj_mod.evaluate_accuracy_breakdown(code=c_clean)
    return lb


@app.post("/api/stocks/{code}/rolling-forecast/run")
def api_run_rolling_forecast(code: str, payload: dict | None = Body(default=None)):
    """On-demand causal 1/3/5/15/30m rolling forecast + verification for any searched stock."""
    from backend import rolling_forecast, minute_archive, market_data as md_mod, forecast_scheduler
    try:
        code = db.valid_code(code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    body = payload or {}
    now = now_beijing()
    day = str(body.get("trade_date") or now.date())
    research = body.get("research") is True
    if day != str(now.date()) and not research:
        raise HTTPException(400, "历史补算须显式选择研究模式")
    if research:
        cutoff_time = body.get("as_of")
        try:
            now = dt.datetime.fromisoformat(f"{day} {cutoff_time}").replace(tzinfo=md_mod.BJ_TZ)
        except (ValueError, TypeError):
            raise HTTPException(400, "研究补算需要有效的 as_of（HH:MM:SS）")
        if now > now_beijing():
            raise HTTPException(400, "禁止使用未来时间补算")
    else:
        forecast_scheduler.register_active_view_code(code)
    fetch_warning = ""
    if not research and day == str(now.date()) and (9, 31) <= (now.hour, now.minute) <= (15, 30):
        try:
            raw = md_mod.fetch_intraday_m1_ohlc(code, count=260, target_date=day, route_group="domestic", cache_ttl=15.0)
            m1_list = raw.get("bars", []) if isinstance(raw, dict) and raw.get("is_live", True) else []
            comp_bars = rolling_forecast.completed_minute_bars(m1_list, day, now_beijing())
            if comp_bars:
                minute_archive.archive_bars(code, day, comp_bars, source="tencent_m1", bar_kind="minute_ohlc")
                md_mod._record_quote_diag("m1", ok=True, source="腾讯分钟线(ifzq.gtimg.cn)", summary=f"{code} 已归档 {len(comp_bars)} 根完成分钟K")
            else:
                fetch_warning = "上游未返回当日已完成 1 分钟 K 线（可能休市、停牌或数据暂缺）"
                md_mod._record_quote_diag("m1", ok=False, source="腾讯分钟线(ifzq.gtimg.cn)", category="M1_MISSING", summary=f"{code} 未获取到当日完成分钟K")
                operations.event("forecast", "M1_MISSING", code, manual=True, detail={"source": "腾讯分钟线(ifzq.gtimg.cn)", "category": "M1_MISSING", "summary": fetch_warning})
        except Exception as exc:
            cat = md_mod._classify_quote_exception(exc)
            fetch_warning = f"1分钟行情拉取失败（{operations.LABELS.get(cat, cat)}）"
            md_mod._record_quote_diag("m1", ok=False, source="腾讯分钟线(ifzq.gtimg.cn)", category=cat, summary=f"{code} {fetch_warning}")
            operations.event("forecast", cat, code, manual=True, detail={"source": "腾讯分钟线(ifzq.gtimg.cn)", "category": cat, "summary": fetch_warning, "retry_status": "手动触发失败，已回退检查本地已归档分钟"})
    m1_bars = [b for b in minute_archive.get_bars(code, day, "minute_ohlc") if b["complete"]]
    if not m1_bars:
        return {
            "ok": False,
            "reason": fetch_warning or "当日暂无真实已完成 1 分钟行情，暂无法生成盘中滚动预测",
            "fetch_warning": fetch_warning,
            "horizons": list(rolling_forecast.HORIZONS_EXTENDED),
            "summary": rolling_forecast.get_stock_rolling_summary(code, day),
        }
    ver_res = {"verified": 0} if research else rolling_forecast.verify_pending_predictions(code, day, m1_bars, now_bj=now)
    gen_res = rolling_forecast.generate_rolling_forecasts(
        code, day, m1_bars, now_bj=now if research else now_beijing(), run_mode="research" if research else "live",
        horizons=rolling_forecast.HORIZONS_EXTENDED,
        families=tuple(rolling_forecast.rolling_models.MODELS), clock_fn=now_beijing,
    )
    return {
        "ok": True,
        "verified": ver_res["verified"],
        "generated": len(gen_res),
        "horizons": list(rolling_forecast.HORIZONS_EXTENDED),
        "run_mode": "research" if research else "live",
        "fetch_warning": fetch_warning,
        "reason": "" if gen_res else (fetch_warning or "无新增：已生成、数据过期或目标时间已到"),
        "summary": rolling_forecast.get_stock_rolling_summary(code, day),
    }


@app.get("/api/stocks/{code}/trajectory")
def api_stock_trajectory(code: str, trade_date: str = ""):
    from backend import indicators as ind_mod, trajectory_engine as traj_mod, minute_archive, feature_store, forecast_scheduler, market_data as md_mod, rolling_forecast
    try:
        code = db.valid_code(code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    now = now_beijing()
    day = trade_date or str(now.date())
    from backend.strategies import get_market_session_info
    forecast_scheduler.register_active_view_code(code)
    versions = traj_mod.get_versions(code, day)
    checks = traj_mod.get_node_checks(code, day)
    acc = traj_mod.evaluate_accuracy(code=code)
    breakdown = traj_mod.evaluate_accuracy_breakdown(code=code)
    bars, is_demo = md_mod.load_stock_bars(code, limit=180)
    ind = ind_mod.compute_all(bars) if bars else {}
    last_close = float(bars[-1]["close"]) if bars else 0.0
    gap_stress = traj_mod.gap_stress_test(last_close, 100) if last_close > 0 else []
    real_m1 = [b for b in minute_archive.get_bars(code, day, "minute_ohlc") if b["complete"]]
    rolling = rolling_forecast.get_stock_rolling_summary(code, day)
    # Compare each frozen version only with actual minutes that occurred AFTER issuance.
    # A same-time interpolated reference is descriptive, not an extra scored node.
    deviations = {}
    latest_px = float(real_m1[-1]["close"]) if real_m1 else None
    vwap_info = rolling_forecast.compute_vwap_verified(real_m1) if real_m1 else {"vwap": None}
    for vk, version in versions.items():
        deviations[vk] = traj_mod.describe_frozen_deviation(
            version, day, real_m1[-1] if real_m1 else None, vwap=vwap_info.get("vwap")
        )
    deviation = deviations.get("V2") or deviations.get("V1") or deviations.get("V0") or rolling_forecast.analyze_deviation(
        actual_price=latest_px, pred_price=None, pred_low=None, pred_high=None
    )
    return {
        "code": code,
        "trade_date": day,
        "market_session": get_market_session_info(now),
        "is_demo": bool(is_demo),
        "versions": versions,
        "node_checks": checks,
        "accuracy": acc,
        "accuracy_breakdown": breakdown,
        "indicators": ind,
        "gap_stress_100": gap_stress,
        "real_m1_bars": [{"time": b["time"], "close": b["close"], "high": b["high"], "low": b["low"], "volume": b["volume"]} for b in real_m1],
        "rolling": rolling,
        "deviation": deviation,
        "deviation_by_version": deviations,
        "leaderboard": rolling_forecast.cached_leaderboard(window_days=20),
        "minute_archive": minute_archive.archive_stats(),
        "minute_day_completeness": minute_archive.day_completeness(code, day, now_bj=now),
        "feature_store": feature_store.store_stats(),
        "scheduler": forecast_scheduler.get_scheduler_status(),
    }

@app.post("/api/stocks/{code}/trajectory/generate")
def api_generate_trajectory(code: str, payload: dict | None = Body(default=None)):
    from backend import trajectory_engine as traj_mod, market_data as md_mod, feature_store
    try:
        code = db.valid_code(code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    body = payload or {}
    version = str(body.get("version") or "V0").upper()
    is_backfill = bool(body.get("is_backfill", False))
    now = now_beijing()
    day = str(body.get("trade_date") or now.date())
    now_str = now.isoformat(timespec="seconds")

    # If this immutable version is already frozen for today, return it cleanly instead of failing
    existing_vers = traj_mod.get_versions(code, day)
    if version in existing_vers:
        ex = existing_vers[version]
        return {
            "ok": True,
            "already_exists": True,
            "version": version,
            "message": f"今日 {version} 已于 {ex.get('created_at', '')} 冻结保存（不可篡改覆盖）",
            "data": ex,
        }

    try:
        bars, is_demo_bars = md_mod.load_stock_bars(code, limit=200)
        prior_day = max((b["date"] for b in bars if b["date"] < day), default=day)
        mkt = get_market_thermometer()
        mkt_level = str(mkt.get("level") or "unknown")
        idx_bars: list[dict] = []
        try:
            ib, idx_demo = md_mod.load_index_bars()
            if not idx_demo:
                idx_bars = ib
        except Exception:
            idx_bars = []
        fmap = md_mod.load_fundamentals_map() or {}
        umap = md_mod.load_universe_map() or {}
        sector = (fmap.get(code) or {}).get("sector") or (umap.get(code) or {}).get("sector") or ""
        stock_name = (umap.get(code) or {}).get("name") or code
        ctx = feature_store.get_latest_market_and_sector_context(
            prior_day, sector=sector, stock_bars=bars, index_bars=idx_bars
        )
        if version == "V0":
            samples = _load_similarity_corpus(prior_day, code, sector=sector)
            res = traj_mod.generate_v0(
                code, day, bars, samples,
                created_at=now_str, now_bj=now, is_demo=bool(is_demo_bars), is_backfill=is_backfill,
                market_level=mkt_level, market_ret5=ctx["mkt_ret5"], market_above_ma20=ctx["mkt_above_ma20"],
                market_breadth=ctx["market_breadth"], sector_rs=ctx["sector_rs5"], name=stock_name,
            )
        elif version == "V1":
            actual_open = float(body.get("actual_open") or 0.0)
            q_demo = bool(is_demo_bars)
            q_verified = True
            if actual_open <= 0:
                q = fetch_realtime_quotes([code]).get(code) or {}
                actual_open = float(q.get("open") or 0.0)
                q_demo = q_demo or bool(q.get("is_demo"))
                q_verified = bool(q.get("is_live")) and not bool(q.get("is_demo"))
            samples = _load_similarity_corpus(prior_day, code, sector=sector)
            res = traj_mod.generate_v1(
                code, day, actual_open, bars, samples,
                created_at=now_str, now_bj=now, is_demo=q_demo, quote_verified=q_verified,
                is_backfill=is_backfill, market_level=mkt_level, market_ret5=ctx["mkt_ret5"],
                market_above_ma20=ctx["mkt_above_ma20"], market_breadth=ctx["market_breadth"],
                sector_rs=ctx["sector_rs5"], name=stock_name,
            )
        elif version == "V2":
            mid = float(body.get("midday_price") or 0.0)
            hi = float(body.get("morning_high") or mid)
            lo = float(body.get("morning_low") or mid)
            vwap = body.get("morning_vwap")
            q_demo = bool(is_demo_bars)
            q_verified = True
            if mid <= 0:
                q = fetch_realtime_quotes([code]).get(code) or {}
                mid = float(q.get("price") or 0.0)
                hi = float(q.get("high") or mid)
                lo = float(q.get("low") or mid)
                vwap = q.get("vwap")
                q_demo = q_demo or bool(q.get("is_demo"))
                q_verified = bool(q.get("is_live")) and not bool(q.get("is_demo"))
            res = traj_mod.generate_v2(
                code, day, mid, hi, lo, vwap,
                created_at=now_str, now_bj=now, is_demo=q_demo, quote_verified=q_verified,
                is_backfill=is_backfill, market_level=mkt_level,
            )
        else:
            raise ValueError("版本仅支持 V0 / V1 / V2")
    except ValueError as exc:
        return {
            "ok": False,
            "status": "rejected_by_guard",
            "version": version,
            "trade_date": day,
            "message": str(exc),
            "data": None,
        }
    except Exception as exc:
        operations.event("forecast", "TRAJECTORY_GENERATE_ERROR", correlation=f"{code}:{version}:{type(exc).__name__}:{exc}"[:180])
        return {
            "ok": False,
            "status": "runtime_error",
            "version": version,
            "trade_date": day,
            "message": f"生成 {version} 时发生异常（已记录日志，不产生 500 崩溃）：{type(exc).__name__}: {exc}",
            "data": None,
        }
    return {"ok": True, "version": version, "data": res}

@app.post("/api/stocks/{code}/trajectory/verify-node")
def api_verify_trajectory_node(code: str, payload: dict):
    from backend import trajectory_engine as traj_mod
    try:
        res = traj_mod.record_node_check(
            db.valid_code(code),
            str(payload.get("trade_date") or now_beijing().date()),
            str(payload.get("version") or "V0").upper(),
            str(payload.get("node_time") or ""),
            payload.get("actual_price"),
            str(payload.get("source_time") or now_beijing().isoformat(timespec="seconds")),
            scenario=str(payload.get("scenario") or ""),
            is_demo=bool(payload.get("is_demo", False)),
            stale=bool(payload.get("stale", False)),
            backfilled_from_m1=bool(payload.get("backfilled_from_m1", False)),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not res:
        raise HTTPException(404, "对应预测版本或核验节点不存在")
    return {"ok": True, "check": res}

@app.get("/api/stocks/{code}/trajectory/export")
def api_export_trajectory(code: str, trade_date: str = ""):
    from backend import trajectory_engine as traj_mod
    try:
        code = db.valid_code(code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    day = trade_date or str(now_beijing().date())
    return traj_mod.export_sanitized_analysis(code, day)

@app.get("/api/reports/daily")
def close_review(day:str=""):
    return review.daily(day or str(now_beijing().date()))

@app.get("/api/reports/daily/export")
def export_research_review(day: str = ""):
    from backend import rolling_forecast
    from fastapi.responses import PlainTextResponse

    try:
        report_date = dt.date.fromisoformat(day or str(now_beijing().date())).isoformat()
    except ValueError:
        raise HTTPException(400, "交易日格式无效")
    rows = rolling_forecast.daily_scorecard(report_date)
    lines = [
        f"# 研究评分复盘 {report_date}",
        "",
        "滚动区间为未校准研究参考。预测评分和交易盈亏分别核算。",
        "",
        "| 模型 | 分钟 | 样本 | 已核验 | 价格 MAE | 基准 MAE | 区间命中 | 缺路径 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        def score(key, decimals=4):
            value = row[key]
            return f"{value:.{decimals}f}" if value is not None else "待核"

        label = rolling_forecast.rolling_models.LABELS.get(row["model_family"], "其他研究模型")
        lines.append(
            f"| {label} | {row['horizon_min']} | {row['total']} | {row['verified']} | "
            f"{score('mae')} | {score('baseline_mae')} | {score('coverage', 3)} | {row['path_missing']} |"
        )
    if not rows:
        lines.extend(["", "该日无可核验的实时研究样本。"])
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        headers={"Content-Disposition": f'attachment; filename="research-{report_date}.md"'},
    )


@app.post("/api/trade-plans/{code}/evaluate")
def evaluate_preview(code:str):
    try:
        return trade_plan.request_snapshot(code)
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@app.get("/api/trade-plans/{code}")
def plan_snapshot(code:str):
    try:
        return trade_plan.published(code)
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@app.get("/api/trade-plans/{code}/history")
def plan_history(code:str, as_of:str=""):
    try:
        return trade_plan.history(code, as_of)
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@app.get("/api/portfolio/risk")
def portfolio_snapshot():
    return portfolio_risk.snapshot()

@app.get("/api/portfolio/trade-replay")
def portfolio_trade_replay(account_type:str="real", limit:int=100, since_date:str="2026-12-15"):
    from backend import trade_replay
    try:
        return trade_replay.review(account_type=account_type, limit=limit, since_date=since_date)
    except ValueError as exc:
        raise HTTPException(400,str(exc))
    except sqlite3.OperationalError:
        raise HTTPException(503,"本地复盘数据暂不可用，请核对账本与分钟归档")

@app.get("/api/journal/personal-replay")
def journal_personal_replay(account_type:str="real", limit:int=200, since_date:str="2026-12-15"):
    """P2-11: One-click personal trade replay from local ledger since 2026-12-15."""
    from backend import trade_replay
    try:
        return trade_replay.review(account_type=account_type, limit=limit, since_date=since_date)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except sqlite3.OperationalError:
        raise HTTPException(503, "本地复盘数据暂不可用，请核对账本与分钟归档")

@app.post("/api/portfolio/add-preview")
def add_preview(payload:dict):
    try:
        return portfolio_risk.add_preview(payload["code"], payload["shares"], payload["price"], payload.get("hard_stop"))
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(400, str(exc))

@app.post("/api/portfolio/add-scenarios")
def add_scenarios(payload:dict):
    try:
        qtys = payload.get("quantities") or [100, 200, 300]
        return portfolio_risk.add_scenarios_preview(payload["code"], payload["price"], payload.get("hard_stop"), quantities=tuple(int(x) for x in qtys))
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(400, str(exc))

@app.get("/api/portfolio/holding-outlook/{code}")
def holding_outlook(code: str, account_type: str = "real"):
    from backend import holding_observations
    try:
        c6 = db.valid_code(code)
        q_map = fetch_realtime_quotes([c6]) if not TEST else {}
        return holding_observations.holding_conditional_outlook(
            c6, quote=q_map.get(c6), account_type=account_type, clock_fn=now_beijing,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.get("/api/v1-research/signal-state/{code}")
def v1_research_signal_state(code: str):
    from backend import market_data, minute_archive, v1_research_chain as v1r
    try:
        c6 = db.valid_code(code)
        now_dt = dt.datetime.now(market_data.BJ_TZ)
        day = now_dt.date().isoformat()
        ab_raw = market_data.load_stock_bars_for_ab_research(
            c6, limit=160, now_bj=now_dt, allow_remote_refresh=(not TEST), enqueue_async_backfill=False
        )
        bars = ab_raw.get("bars") if ab_raw.get("basis_provenance_verified") else ab_raw.get("trend_bars")
        m1_bars = minute_archive.get_bars(c6, day)
        q = (fetch_realtime_quotes([c6]) if not TEST else {}).get(c6)
        mkt = get_shared_market_state() or {}
        feat = v1r.compute_v1_5d_low_features(
            bars or [], today_quote=q, m1_bars=m1_bars,
            now_bj=now_dt, is_demo_daily=bool(ab_raw.get("is_demo")),
            trend_bars=ab_raw.get("trend_bars") or None,
        )
        w = next((x for x in db.list_watchlist() if x["code"] == c6), {})
        sig = v1r.evaluate_signal_state_machine(
            feat,
            m1_bars,
            hard_stop=w.get("hard_stop_price"),
            target_price=w.get("target_price"),
            open_price=(q or {}).get("open"),
            prev_close=(q or {}).get("prev_close"),
            market_level=str(mkt.get("level") or "unknown"),
            now_bj=now_dt,
        )
        strat_cfg = (db.get_settings().get("strategies") or {}).get("v1") or {}
        fmap = market_data.load_fundamentals_map() or {}
        fund_status = v1r._classify_fundamentals_status(fmap.get(c6), strat_cfg)
        persisted = None
        try:
            persisted = v1r.get_persisted_state(day, c6, "dynamic") or v1r.get_persisted_state(day, c6, "star")
        except Exception:
            persisted = None
        return {
            "code": c6,
            "features": feat,
            "signal_state": sig,
            "raw_daily_provenance": {
                "verified": bool(ab_raw.get("basis_provenance_verified")),
                "status": ab_raw.get("status"),
                "execution_price_basis": ab_raw.get("execution_price_basis"),
                "trend_price_basis": ab_raw.get("trend_price_basis"),
                "price_basis_source": ab_raw.get("price_basis_source"),
                "legacy_qfq_suspected": bool(ab_raw.get("legacy_qfq_suspected")),
                "backfill_queued": bool(ab_raw.get("backfill_queued")),
                "reason": ab_raw.get("reason", ""),
            },
            "fundamentals_status": fund_status,
            "announcements_status": "请在公告区单独核验最近公告（研究状态机不替代公告排雷）",
            "persisted_state": persisted,
        }
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.post("/api/portfolio/exit-preview")
def exit_preview(payload:dict):
    try:
        return portfolio_risk.exit_preview(payload["code"], payload.get("shares"))
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(400, str(exc))

@app.post("/api/trade-plans/{code}/preview")
def trial(code:str,payload:dict):
    try:
        snap=trade_plan.assessment(code)
        if snap["ledger_revision"]!=payload.get("ledger_revision"):raise ValueError("资金或持仓已变，请更新后试算")
        pos=next((p for p in snap["holdings"] if p["account_id"]==payload.get("account_id")),None)
        if not pos:raise ValueError("请确认当前持仓")
        return trade_plan.t_trial(pos,payload,db.get_settings()["account"])
    except (ValueError,KeyError,ArithmeticError,TypeError) as exc:
        raise HTTPException(400,str(exc))


def _strict_float(val, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except Exception:
        return default


@app.post("/api/calculator/evaluate")
def api_calc_eval(payload: dict):
    """严格参数解析：绝不把显式 0 或非法价格静默替换成 10/9.55 等默认值；
    实时从本地实盘账本核查已有持仓市值与同股持仓，防止前端未加载仓位时按空仓放行。
    """
    acct = {**get_settings()["account"], **(payload.get("account_override") or {})}
    code = str(payload.get("code") or "").strip()
    db_used_mv, db_same_mv = get_real_portfolio_exposure(code_for_same=code if code else None)

    if payload.get("used_mv") is not None and payload.get("respect_used_mv"):
        used_mv = max(0.0, _strict_float(payload.get("used_mv"), 0.0))
        same_mv = max(0.0, _strict_float(payload.get("same_code_mv"), db_same_mv))
        used_mv_loaded = True
    else:
        used_mv = db_used_mv
        same_mv = db_same_mv
        used_mv_loaded = bool(payload.get("used_mv_loaded", True))

    return calculate_position_plan(
        buy_price=_strict_float(payload.get("buy_price"), 0.0),
        soft_stop=_strict_float(payload.get("soft_stop"), 0.0),
        hard_stop=_strict_float(payload.get("hard_stop"), 0.0),
        target_price=_strict_float(payload.get("target_price"), 0.0),
        acct_cfg=acct,
        used_mv=used_mv,
        same_code_mv=same_mv,
        custom_shares=payload.get("shares"),
        market=get_shared_market_state(max_age_sec=12.0, allow_live_fetch=True),
        used_mv_loaded=used_mv_loaded,
        is_demo_data=bool(payload.get("is_demo_data", False)),
    )


# ---------------- 4. 自选池 / 重点盯盘流转 ----------------
@app.get("/api/watchlist")
def api_get_watchlist(status: str | None = None):
    items = list_watchlist(status)
    if status is None:
        items = [w for w in items if w["status"]!="holding"] + db.holding_rows()
    codes = [it["code"] for it in items]
    quotes = fetch_realtime_quotes(codes) if codes else {}
    enriched = []
    for it in items:
        q = quotes.get(it["code"], {})
        enriched.append(
            {
                **it,
                "price": q.get("price", it["buy_plan_price"] or 0),
                "open": q.get("open", 0),
                "prev_close": q.get("prev_close", 0),
                "chg_pct": q.get("chg_pct", 0.0),
                "vwap": q.get("vwap", 0.0),
                "turnover": q.get("turnover"),
            }
        )
    return {"items": enriched}


@app.post("/api/watchlist")
def api_upsert_watchlist(payload: dict):
    if not payload.get("code"):
        raise HTTPException(status_code=400, detail="缺少股票代码")
    try:
        return {"item": upsert_watchlist(payload)}
    except ValueError as exc:
        raise HTTPException(400,str(exc))


@app.delete("/api/watchlist/{code}")
def api_delete_watchlist(code: str):
    return {"ok": remove_watchlist(code)}


# ---------------- 5. 实盘 / 模拟盘双账本操盘日记与复盘统计 ----------------
def _classify_paper_closed_trade(t: dict) -> str:
    """将模拟盘已平仓样本严格归类，避免异常单/红灯单/非V1单污染 V1 100 笔验证进度：
    返回 'v1_valid' | 'v1_red_light' | 'other_strategy' | 'anomalous'
    """
    b_date = str(t.get("buy_date") or "")[:10]
    s_date = str(t.get("sell_date") or "")[:10]
    shares = int(t.get("shares") or 0)
    if (
        not is_valid_cn_trading_date(b_date)
        or not is_valid_cn_trading_date(s_date)
        or s_date <= b_date
        or shares <= 0
        or (shares % 100 != 0)
    ):
        return "anomalous"
    if str(t.get("strategy_id") or "") != "v1_ultrashort":
        return "other_strategy"
    if str(t.get("market_level") or "").strip().lower() in ("red", "unconfirmed"):
        return "v1_red_light"
    return "v1_valid"


@app.get("/api/trades")
def api_list_trades(account_type: str = Query("real")):
    acct_type = "paper" if account_type == "paper" else "real"
    now_bj = now_beijing()
    trades = list_trades(account_type=acct_type)
    open_t = [t for t in trades if t["status"] == "open"]
    closed_t = [t for t in trades if t["status"] == "closed"]
    quotes = fetch_realtime_quotes([t["code"] for t in open_t]) if open_t else {}
    today = now_bj.date()

    enriched = []
    for t in trades:
        if t["status"] == "open":
            q = quotes.get(t["code"], {})
            q_ok, q_reason = is_quote_fresh_for_live(q, now_bj=now_bj, allow_post_close=True)
            cp = float(q["price"]) if (q_ok and q) else float(t["buy_price"])
            cost = t["buy_price"] * t["shares"] + t["buy_fee"]
            upnl = round(cp * t["shares"] - cost, 2) if q_ok else None
            upct = round((upnl / cost) * 100.0, 2) if (q_ok and cost > 0) else 0.0
            try:
                hdays = max(0, (today - dt.date.fromisoformat(t["buy_date"])).days)
            except Exception:
                hdays = 0
            enriched.append(
                {
                    **t,
                    "current_price": cp if q_ok else None,
                    "quote_valid": q_ok,
                    "quote_warning": "" if q_ok else q_reason,
                    "unrealized_pnl": upnl,
                    "unrealized_pct": upct,
                    "hold_days": hdays,
                }
            )
        else:
            sample_class = _classify_paper_closed_trade(t) if acct_type == "paper" else "real"
            enriched.append({**t, "sample_class": sample_class})

    # Strategy attribution summary (strictly isolated to current ledger)
    by_strategy = {}
    for t in closed_t:
        sn = t["strategy_name"] or "未分类"
        b = by_strategy.setdefault(sn, {"name": sn, "count": 0, "wins": 0, "net_pnl": 0.0, "fees": 0.0})
        b["count"] += 1
        if t["net_pnl"] > 0:
            b["wins"] += 1
        b["net_pnl"] = round(b["net_pnl"] + t["net_pnl"], 2)
        b["fees"] = round(b["fees"] + t["buy_fee"] + t["sell_fee"], 2)
    for b in by_strategy.values():
        b["win_rate"] = round((b["wins"] / b["count"]) * 100.0, 1) if b["count"] else 0.0

    win_trades = [t for t in closed_t if t["net_pnl"] > 0]
    lose_trades = [t for t in closed_t if t["net_pnl"] <= 0]
    avg_win = round(sum(t["net_pnl"] for t in win_trades) / len(win_trades), 2) if win_trades else 0.0
    avg_loss = round(abs(sum(t["net_pnl"] for t in lose_trades) / len(lose_trades)), 2) if lose_trades else 0.0
    realized_rr = round(avg_win / avg_loss, 2) if avg_loss > 0 else 0.0
    total_pnl = round(sum(t["net_pnl"] for t in closed_t), 2)
    total_fees = round(sum(t["buy_fee"] + t["sell_fee"] for t in closed_t), 2)

    all_trades = list_trades()
    real_open_cnt = sum(1 for x in all_trades if (x.get("account_type") or "real") == "real" and x["status"] == "open")
    real_closed_cnt = sum(1 for x in all_trades if (x.get("account_type") or "real") == "real" and x["status"] == "closed")
    paper_all_open = [x for x in all_trades if x.get("account_type") == "paper" and x["status"] == "open"]
    paper_all_closed = [x for x in all_trades if x.get("account_type") == "paper" and x["status"] == "closed"]

    # Strict V1 100-trade validation breakdown (exclude anomalous, red-light, and non-V1 samples from V1 valid progress)
    v1_valid = [x for x in paper_all_closed if _classify_paper_closed_trade(x) == "v1_valid"]
    v1_red = [x for x in paper_all_closed if _classify_paper_closed_trade(x) == "v1_red_light"]
    paper_other = [x for x in paper_all_closed if _classify_paper_closed_trade(x) == "other_strategy"]
    paper_anom = [x for x in paper_all_closed if _classify_paper_closed_trade(x) == "anomalous"]

    v1_wins = sum(1 for x in v1_valid if x["net_pnl"] > 0)
    v1_win_rate = round((v1_wins / len(v1_valid)) * 100.0, 1) if v1_valid else 0.0
    v1_pnl = round(sum(x["net_pnl"] for x in v1_valid), 2)

    cfg = get_settings()["account"]
    paper_used_cost = round(sum(float(x["buy_price"]) * int(x["shares"]) + float(x.get("buy_fee") or 0) for x in paper_all_open), 2)
    paper_realized_all = round(sum(float(x.get("net_pnl") or 0) for x in paper_all_closed), 2)
    paper_avail_cash = round(float(cfg.get("total_asset", 7700.0)) + paper_realized_all - paper_used_cost, 2)

    return {
        "account_type": acct_type,
        "trades": enriched,
        "counts": {
            "real_total": real_open_cnt + real_closed_cnt,
            "real_open": real_open_cnt,
            "real_closed": real_closed_cnt,
            "paper_total": len(paper_all_open) + len(paper_all_closed),
            "paper_open": len(paper_all_open),
            "paper_closed": len(paper_all_closed),
            "v1_valid_closed": len(v1_valid),
            "v1_red_light_closed": len(v1_red),
            "paper_other_strategy_closed": len(paper_other),
            "paper_anomalous_closed": len(paper_anom),
        },
        "v1_validation": {
            "batch": "v1_100_b1",
            "valid_closed": len(v1_valid),
            "target_count": 100,
            "valid_win_rate": v1_win_rate,
            "valid_net_pnl": v1_pnl,
            "red_light_closed": len(v1_red),
            "other_strategy_closed": len(paper_other),
            "anomalous_closed": len(paper_anom),
            "paper_available_cash": paper_avail_cash,
            "paper_used_cost": paper_used_cost,
        },
        "stats": {
            "open_count": len(open_t),
            "closed_count": len(closed_t),
            "win_rate": round((len(win_trades) / len(closed_t)) * 100.0, 1) if closed_t else 0.0,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "realized_rr": realized_rr,
            "total_net_pnl": total_pnl,
            "total_fees": total_fees,
            "by_strategy": list(by_strategy.values()),
        },
    }


@app.get("/api/trade-requests/{key}")
def trade_request(key: str):
    return {"trade": db.find_request(key)}


@app.post("/api/trades")
def api_create_trade(payload: dict):
    try:
        if not payload.get("market_level"):
            buy_d = str(payload.get("buy_date") or "").strip()
            today_d = now_beijing().date().isoformat()
            if buy_d and buy_d < today_d:
                payload = {**payload, "market_level": "unknown_historical"}
            else:
                try:
                    payload = {**payload, "market_level": get_shared_market_state(max_age_sec=12.0, allow_live_fetch=False).get("level", "")}
                except Exception:
                    pass
        if payload.get("account_type","real")=="real":
            d=payload.get("buy_date") or now_beijing().date().isoformat()
            if not ledger.trading(d) or d>now_beijing().date().isoformat():
                raise ValueError("买入日期不在已知交易日历内，请核对")
            if ledger.quantity(payload.get("shares"))%100:raise ValueError("普通主板买入须为 100 股整数倍")
        return {"trade": create_trade(payload)}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/ledger/sales/{action}")
def record_sale(action:str,payload:dict):
    if action not in ("preview","confirm"):raise HTTPException(404)
    try:
        return ledger.sale(payload,action=="confirm")
    except (TypeError,ValueError) as e:
        raise HTTPException(400,str(e))

@app.post("/api/ledger/reverse/{sid}")
def reverse(sid:int,payload:dict):
    try:
        return ledger.reverse_sale(sid,payload.get("confirmed") is True)
    except ValueError as e:
        raise HTTPException(400,str(e))

@app.post("/api/ledger/import")
def import_csv(payload:dict):
    try:
        with MUTEX:
            token=payload.get("preview_id")
            if token and not TEST: store.backup()
            return ledger.broker_csv(payload["text"],token)
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise HTTPException(400,str(exc))

@app.post("/api/ledger/transfer")
def transfer(payload:dict):
    try:
        return ledger.cash_entry(payload)
    except (ValueError,TypeError,KeyError,ArithmeticError):
        raise HTTPException(400,"资金变动日期、请求号或金额无效")

@app.post("/api/ledger/snapshot/{action}")
def broker_balance(action:str,payload:dict):
    if action not in ("preview","confirm"):
        raise HTTPException(404)
    try:
        return ledger.broker_snapshot(payload, action=="confirm")
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise HTTPException(400,str(exc))

@app.post("/api/ledger/freeze/{action}")
def freeze_assets(action:str,payload:dict):
    if action not in ("preview","confirm"):
        raise HTTPException(404)
    try:
        return ledger.freeze_hold(payload, action=="confirm")
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise HTTPException(400,str(exc))

@app.post("/api/ledger/corporate/{action}")
def corporate(action:str,payload:dict):
    if action not in ("preview","confirm"):
        raise HTTPException(404)
    try:
        return ledger.apply_corporate_action(payload, action=="confirm")
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise HTTPException(400,str(exc))

@app.post("/api/ledger/correct/{action}")
def correct(action:str,payload:dict):
    if action not in ("preview","confirm"):
        raise HTTPException(404)
    try:
        return ledger.correct_fill(payload, action=="confirm")
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise HTTPException(400,str(exc))

@app.get("/api/ledger/fills")
def executions(account_type:str="real"):
    with db.get_conn() as c:
        return dict(fills=[dict(r) for r in c.execute("SELECT * FROM current_fills WHERE account_type=? ORDER BY day DESC,clock DESC,id DESC",(account_type,))],
            review=[dict(r) for r in c.execute("SELECT * FROM ledger_review WHERE resolved=0")])

@app.post("/api/trades/{trade_id}/close")
def api_close_trade(trade_id: int, payload: dict):
    try:
        tr = close_trade(trade_id, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not tr:
        raise HTTPException(status_code=404, detail="未找到该笔交易")
    return {"trade": tr}


@app.put("/api/trades/{trade_id}")
def api_update_trade(trade_id: int, payload: dict):
    try:
        tr = update_trade_note(trade_id, payload)
    except ValueError as exc:
        raise HTTPException(400,str(exc))
    if not tr:
        raise HTTPException(status_code=404, detail="未找到该笔交易")
    return {"trade": tr}


@app.delete("/api/trades/{trade_id}")
def api_delete_trade(trade_id: int):
    return {"ok": delete_trade(trade_id)}


@app.get("/api/trades/export-csv")
def api_export_trades_csv(account_type: str = Query("real")):
    acct_filter = account_type if account_type in ("real", "paper") else None
    trades = list_trades(account_type=acct_filter)
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for Windows Excel
    cols = [
        "id", "account_type", "code", "name", "status", "strategy_name", "market_level", "validation_batch",
        "buy_date", "buy_price", "shares", "buy_fee",
        "soft_stop", "hard_stop", "target_price",
        "sell_date", "sell_price", "sell_fee", "net_pnl", "net_pnl_pct",
        "buy_reason", "sell_reason", "review_note",
    ]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(trades)
    tag = acct_filter or "all"
    filename = f"astock_journal_{tag}_{dt.date.today().strftime('%Y%m%d')}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ---------------- 6. 盘中监控、全市场机会发现、行情更新与预警 ----------------
@app.get("/api/monitor/status")
def api_monitor_status():
    return get_monitor_state()


@app.post("/api/monitor/start")
def api_monitor_start():
    start_monitor()
    return get_monitor_state()


@app.post("/api/monitor/stop")
def api_monitor_stop():
    stop_monitor()
    return get_monitor_state()


@app.post("/api/monitor/check-now")
def api_monitor_check_now():
    return evaluate_intraday_once(force=True)


@app.get("/api/discovery/status")
def api_discovery_status():
    return get_scanner_status()


@app.post("/api/discovery/toggle")
def api_discovery_toggle(payload: dict):
    """独立切换全市场盘中发现开关、五日低点研究开关与外部手机推送开关（绝不按日期自动解锁）"""
    patch_disc = {}
    if "enabled" in payload:
        patch_disc["enabled"] = bool(payload["enabled"])
    if "v1_research_enabled" in payload:
        patch_disc["v1_research_enabled"] = bool(payload["v1_research_enabled"])
    if "v1_research_external_push" in payload:
        want_v1r_push = bool(payload["v1_research_external_push"])
        if want_v1r_push and not _enabled_external_channels():
            raise HTTPException(
                status_code=400,
                detail="尚未启用任何手机通知通道（钉钉/飞书/QQ邮箱），禁止开启五日低点研究外部推送。",
            )
        patch_disc["v1_research_external_push"] = want_v1r_push
    if "push_live_enabled" in payload:
        want_live = bool(payload["push_live_enabled"])
        if want_live and not _enabled_external_channels():
            raise HTTPException(
                status_code=400,
                detail="尚未启用任何手机通知通道（钉钉/飞书/QQ邮箱），禁止开启正式推手机；请先到「设置与 AI」配置并单测通道后再开启。",
            )
        patch_disc["push_live_enabled"] = want_live
    if patch_disc:
        save_settings({"discovery": patch_disc})
    if "enabled" in patch_disc:
        if patch_disc["enabled"]:
            start_scanner()
        else:
            stop_scanner()
    return get_scanner_status()


@app.post("/api/discovery/run-once")
def api_discovery_run_once():
    return run_discovery_round(force=True, source="manual")


@app.post("/api/discovery/rebuild-universe")
def api_discovery_rebuild_universe():
    ensure_daily_universe(force_rebuild=True)
    return get_scanner_status()


@app.post("/api/discovery/dismiss/{signal_id:path}")
def api_discovery_dismiss(signal_id: str):
    ok = dismiss_opportunity_event(signal_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到该候选事件")
    return {"ok": True, "discovery": get_scanner_status()}


@app.get("/api/telemetry/daily")
def api_telemetry_daily(trade_date: str | None = Query(default=None)):
    """只读脱敏全天工程遥测汇总（零密钥、零账本、零持仓明细），收盘可直接核验全天轮次/覆盖率/严宽组/持仓P95"""
    try:
        result=get_daily_telemetry_summary(trade_date=trade_date,write_snapshot=False)
    except ValueError:
        raise HTTPException(400,"日期无效")
    result.pop("paths",None)
    return result

@app.get("/api/operations")
def operation_log(day:str="",source:str="",symbol:str="",severity:str="",reason:str="",page:int=0):
    from backend import forecast_scheduler, market_data as _md_ops
    day=day or now_beijing().date().isoformat()
    summary=api_telemetry_daily(day)
    return dict(
        day=day,
        events=operations.records(day,source,symbol,severity,reason,page),
        labels=operations.LABELS,
        taxonomy=[{"code": c, "label": l, "desc": d} for c, l, d in operations.DIAGNOSTIC_TAXONOMY],
        quote_diagnostics=_md_ops.get_quote_diagnostics(),
        forecast_dashboard=forecast_scheduler.get_forecast_dashboard(),
        summary=summary,
        lost=operations.lost,
    )

@app.get("/api/diagnostics")
def export_diagnostics(day:str=""):
    day=day or now_beijing().date().isoformat()
    summary=api_telemetry_daily(day)
    data=dict(version=app.version,timezone="Asia/Shanghai",summary=summary,
              timeline=operations.records(day,export=True),lost=operations.lost)
    return JSONResponse(data,headers={"Content-Disposition":f'attachment; filename="diagnostic-{summary["trade_date"]}.json"'})


@app.get("/api/alerts")
def api_list_alerts(after: int | None = None, history: bool = False):
    alerts = list_alerts(-1 if history else 100, after)
    if history:
        with db.get_conn() as c:
            by_id = {}
            for row in c.execute("SELECT * FROM alert_delivery"):
                by_id.setdefault(row["alert_id"],{})[row["channel"]]=row["outcome"]
            receipts = dict(c.execute("SELECT alert_id,confirmed_at FROM alert_receipts"))
            for a in alerts:
                a["confirmed"] = receipts.get(a["id"])
                a["delivery"] = by_id.get(a["id"],{})
                channel_receipts = dict(c.execute("SELECT channel,confirmed_at FROM alert_channel_receipts WHERE alert_id=?", (a["id"],)))
                a["phone"] = {
                    ch: ("phone_received" if ch in channel_receipts or a["confirmed"] else
                         "pending_confirmation" if outcome=="platform_accepted" else outcome)
                    for ch, outcome in a["delivery"].items()
                }
    try:
        from backend import alert_policy as _ap
        alerts = _ap.annotate_alerts(alerts)
    except Exception:
        pass
    return {
        "alerts": alerts, "unread": db.unread_count(),
        "ledger": store.data.get("id", "test"), "instance": store.data.get("revision", ""),
    }


@app.post("/api/alerts/{alert_id}/mark")
def api_mark_alert(alert_id: int, payload: dict):
    from backend import alert_policy as _ap
    try:
        return _ap.mark_alert(alert_id, str(payload.get("mark") or ""), str(payload.get("note") or ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/v1105/monitor_templates")
def api_v1105_get_monitor_templates():
    from backend import monitor_templates as _mt
    return {
        "config": _mt.get_monitor_config(),
        "templates": _mt.list_selectable_templates(),
        "alert_modes": _mt.ALERT_MODES,
        "match_modes": _mt.MATCH_MODES,
    }


@app.post("/api/v1105/monitor_templates")
def api_v1105_save_monitor_templates(payload: dict):
    from backend import monitor_templates as _mt
    try:
        cfg = _mt.save_monitor_config(payload or {})
        invalidate_universe_cache()
        return {"ok": True, "config": cfg}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/v1105/alert_policy")
def api_v1105_get_alert_policy():
    from backend import alert_policy as _ap
    return {
        "policy": _ap.get_policy(),
        "catalog": _ap.catalog_payload(),
        "today_stats": _ap.daily_stats(),
    }


@app.post("/api/v1105/alert_policy")
def api_v1105_save_alert_policy(payload: dict):
    from backend import alert_policy as _ap
    try:
        pol = _ap.save_policy(payload or {})
        return {"ok": True, "policy": pol}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/v1105/alert_stats")
def api_v1105_alert_stats(
    day: str | None = None,
    priority: str | None = None,
    ab_type: str | None = None,
    stage: str | None = None,
    cycle_filter: str = "all",
    limit: int = 200,
):
    from backend import v1105_workbench as _wb
    return _wb.alert_review_stats(
        day=day, priority=priority, ab_type=ab_type, stage=stage,
        cycle_filter=cycle_filter, limit=max(1, min(1000, int(limit))),
    )


@app.post("/api/v1105/calc/plan")
def api_v1105_calc_plan(payload: dict):
    from backend import v1105_workbench as _wb
    try:
        return _wb.build_calculator_plan(payload or {})
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/v1105/premarket/readiness")
def api_v1105_premarket_readiness():
    from backend import v1105_workbench as _wb
    return _wb.premarket_readiness_check()


@app.get("/api/v1105/premarket/funnel_report")
def api_v1105_premarket_funnel(
    strategy_id: str | None = None,
    strategy_ids: str | None = None,
    set_mode: str = "union",
):
    from backend import v1105_workbench as _wb
    sids = [s.strip() for s in str(strategy_ids).split(",") if s.strip()] if strategy_ids else None
    return _wb.premarket_funnel_report(strategy_id=strategy_id, strategy_ids=sids, set_mode=set_mode)


@app.get("/api/v1105/prep_schedule")
def api_v1105_get_prep_schedule():
    from backend import v1105_workbench as _wb
    return _wb.get_prep_schedule()


@app.post("/api/v1105/prep_schedule")
def api_v1105_save_prep_schedule(payload: dict):
    from backend import v1105_workbench as _wb
    try:
        return {"ok": True, "schedule": _wb.save_prep_schedule(payload or {})}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/v1105/health/why_no_alert")
def api_v1105_why_no_alert():
    from backend import v1105_workbench as _wb
    return _wb.why_no_alert_diagnostics()


# ==================== v1.10.6 / v1.10.6.1 东方象数量化实验室（严格隔离实验路由） ====================
@app.get("/api/v1106/eastern/overview")
def api_v1106_eastern_overview():
    from backend import eastern_lab as _elab
    return _elab.lab_overview_payload()


@app.post("/api/v1106/eastern/settings")
def api_v1106_eastern_settings(payload: dict):
    from backend import eastern_lab as _elab, eastern_scheduler as _esched
    try:
        saved = _elab.save_lab_settings(payload or {})
        if not saved.get("enabled", True):
            _esched.stop_scheduler()
        elif saved.get("paused", False):
            _esched.pause_scheduler()
        return {"ok": True, "settings": saved, "scheduler": _esched.get_scheduler_status()}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/v1106/eastern/predict")
def api_v1106_eastern_predict(payload: dict):
    from backend import eastern_lab as _elab
    body = payload or {}
    try:
        # Section 5: External HTTP API NEVER accepts client-forged historical timestamps for forward_2027 freeze!
        return _elab.run_comprehensive_prediction(
            str(body.get("query") or "上证指数"),
            horizon_days=int(body.get("horizon_days") or 1),
            target_price=float(body["target_price"]) if body.get("target_price") not in (None, "") else None,
            stop_price=float(body["stop_price"]) if body.get("stop_price") not in (None, "") else None,
            timeline_step_min=int(body.get("timeline_step_min") or 15),
            freeze=bool(body.get("freeze", False)),
            now_bj=body.get("now_bj"),
            allow_custom_clock=False,
            allow_remote=bool(body.get("allow_remote", not TEST)),
            extra_tasks=bool(body.get("extra_tasks", False)),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/v1106/eastern/minute-rolling")
def api_v1106_eastern_minute_rolling(payload: dict):
    from backend import eastern_lab as _elab
    body = payload or {}
    if bool(body.get("freeze", False)) and body.get("now_bj") is not None:
        raise HTTPException(400, "正式前向分钟滚动预测禁止外部指定历史时间（必须使用服务器真实北京时间）")
    try:
        ctx = _elab.fetch_subject_context(
            str(body.get("query") or "上证指数"),
            allow_remote=bool(body.get("allow_remote", not TEST)),
        )
        return _elab.run_intraday_minute_rolling(
            ctx,
            freeze=bool(body.get("freeze", False)),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/v1106/eastern/verify")
def api_v1106_eastern_verify(payload: dict | None = Body(default=None)):
    from backend import eastern_lab as _elab
    # Always verify against server real Beijing time via external HTTP
    return _elab.verify_pending_lab_predictions(now_bj=None)


@app.get("/api/v1106/eastern/leaderboard")
def api_v1106_eastern_leaderboard(
    cohort: str = "forward_2027",
    task_key: str | None = None,
    subject_code: str | None = None,
    horizon_label: str | None = None,
    session_group: str | None = None,
    price_tier: str | None = None,
    market_regime: str | None = None,
    ab_type: str | None = None,
    model_version: str | None = None,
):
    from backend import eastern_lab as _elab
    return _elab.get_forward_leaderboard(
        cohort=cohort,
        task_key=task_key or None,
        subject_code=subject_code or None,
        horizon_label=horizon_label or None,
        session_group=session_group or None,
        price_tier=price_tier or None,
        market_regime=market_regime or None,
        ab_type=ab_type or None,
        model_version=model_version or None,
    )


@app.get("/api/v1106/eastern/backtest")
def api_v1106_eastern_backtest():
    from backend import eastern_lab as _elab
    bt = _elab.load_backtest_report()
    return {"ok": bt is not None, "report": bt}


@app.get("/api/v1106/eastern/scheduler/status")
def api_v1106_eastern_sched_status():
    from backend import eastern_scheduler as _esched
    return {"ok": True, "scheduler": _esched.get_scheduler_status()}


@app.post("/api/v1106/eastern/scheduler/start")
def api_v1106_eastern_sched_start():
    from backend import eastern_scheduler as _esched
    return {"ok": True, "scheduler": _esched.start_scheduler()}


@app.post("/api/v1106/eastern/scheduler/stop")
def api_v1106_eastern_sched_stop():
    from backend import eastern_scheduler as _esched
    return {"ok": True, "scheduler": _esched.stop_scheduler()}


@app.post("/api/v1106/eastern/scheduler/pause")
def api_v1106_eastern_sched_pause():
    from backend import eastern_scheduler as _esched
    return {"ok": True, "scheduler": _esched.pause_scheduler()}


@app.post("/api/v1106/eastern/scheduler/resume")
def api_v1106_eastern_sched_resume():
    from backend import eastern_scheduler as _esched
    return {"ok": True, "scheduler": _esched.resume_scheduler()}


@app.post("/api/v1106/eastern/scheduler/run-tick")
def api_v1106_eastern_sched_run_tick(payload: dict | None = Body(default=None)):
    from backend import eastern_scheduler as _esched
    body = payload or {}
    return _esched.run_scheduler_tick(now_bj=None, allow_remote=bool(body.get("allow_remote", not TEST)))


@app.post("/api/v1106/eastern/backup")
def api_v1106_eastern_backup():
    from backend import eastern_lab as _elab
    return _elab.backup_lab_db()


@app.post("/api/v1106/eastern/restore")
def api_v1106_eastern_restore(payload: dict):
    from backend import eastern_lab as _elab
    body = payload or {}
    bp = str(body.get("backup_path") or "").strip()
    if not bp:
        raise HTTPException(400, "缺少 backup_path")
    try:
        return _elab.restore_lab_db(bp, expected_sha256=body.get("expected_sha256"))
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/v1106/eastern/pool")
def api_v1106_eastern_pool_add(payload: dict):
    from backend import eastern_lab as _elab
    try:
        body = payload or {}
        item = _elab.add_to_watch_pool(str(body.get("query") or ""), note=str(body.get("note") or ""))
        return {"ok": True, "item": item, "pool": _elab.list_watch_pool()}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/v1106/eastern/pool/{code}")
def api_v1106_eastern_pool_remove(code: str):
    from backend import eastern_lab as _elab
    _elab.remove_from_watch_pool(code)
    return {"ok": True, "pool": _elab.list_watch_pool()}


@app.get("/api/v1106/eastern/charts")
def api_v1106_eastern_charts(bj_time: str | None = None):
    from backend import eastern_engines as _eeng
    return {"ok": True, "charts": _eeng.compute_all_eastern_charts(bj_time)}


@app.post("/api/alerts/{alert_id}/received")
def confirm_receipt(alert_id: int, payload: dict | None = Body(default=None)):
    stamp = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
    channel = (payload or {}).get("channel")
    with db.get_conn() as c:
        c.execute("""INSERT OR IGNORE INTO alert_receipts
                     SELECT id,? FROM alerts WHERE id=?""",
                  (stamp, alert_id))
        channels = [channel] if channel else [r[0] for r in c.execute("SELECT channel FROM alert_delivery WHERE alert_id=?", (alert_id,))]
        for ch in channels:
            if ch:
                c.execute("INSERT OR IGNORE INTO alert_channel_receipts VALUES(?,?,?)", (alert_id, ch, stamp))
    operations.event("notification", "PHONE_RECEIVED", manual=True)
    return {"ok":True, "phone":"user_confirmed", "note":"用户确认收到，仍须与真机实收区分；平台接受不等于手机到达"}


@app.post("/api/alerts/read-all")
def api_read_all_alerts(payload: dict):
    mark_alerts_read(payload.get("ids",[]))
    return {"ok": True}


@app.post("/api/data/update")
def api_start_update(payload: dict):
    scope = payload.get("scope", "watchlist")
    invalidate_universe_cache()
    return start_full_data_update(scope=scope)


@app.get("/api/data/update-status")
def api_update_status():
    return get_update_status()


@app.post("/api/data/fundamentals-update")
def api_start_fundamentals():
    invalidate_universe_cache()
    return start_fundamentals_update()


@app.get("/api/data/fundamentals-status")
def api_fundamentals_status():
    return get_fundamentals_status()


@app.get("/api/data/inventory")
def api_data_inventory():
    return get_data_inventory()


@app.get("/api/sectors")
def api_list_sectors():
    return {"sectors": list_available_sectors()}


@app.post("/api/scan/batch-risk")
def api_batch_risk(payload: dict):
    codes = payload.get("codes") or []
    days = int(payload.get("days") or 30)
    force = bool(payload.get("force", False))
    strategy_id = payload.get("strategy_id")
    res = batch_fetch_announcements(codes[:40], days=days, force_refresh=force)
    try:
        update_latest_scan_risks(res, strategy_id=strategy_id)
    except Exception:
        pass
    return {"results": res}


# ---------------- 7. AI 助手接口（GPT / Gemini / DeepSeek 等） ----------------
@app.post("/api/ai/test")
def api_ai_test():
    return test_ai_connection()


@app.post("/api/ai/risk-check/{code}")
def api_ai_risk_check(code: str):
    return ai_risk_check(code)


@app.post("/api/ai/critique-plan")
def api_ai_critique_plan(payload: dict):
    return ai_plan_critique(payload)


@app.post("/api/ai/journal-review")
def api_ai_journal_review(payload: dict | None = Body(default=None)):
    acct_type = (payload or {}).get("account_type", "real")
    return ai_journal_review(account_type="paper" if acct_type == "paper" else "real")


# ---------------- 8. 系统设置、通知测试、备份恢复与 Windows 定时任务 ----------------
SECRET_FIELDS = ("ai.api_key","ai.gemini_api_key","notify.feishu_webhook","notify.feishu_secret",
                 "notify.dingtalk_webhook","notify.dingtalk_secret","notify.email.sender",
                 "notify.email.receiver","notify.email.auth_code")


def _field(obj,key):
    *parts, field = key.split(".")
    for part in parts:
        obj = obj[part]
    return obj,field


def masked(cfg):
    result = db._redact_settings_secrets(cfg)
    for key in SECRET_FIELDS:
        obj,k = _field(cfg,key)
        if obj.get(k):
            _field(result,key)[0][k] = db.REDACTED_PLACEHOLDER
    return result


def prepare_config(payload, channel=None):
    import math
    import re
    from urllib.parse import urlsplit, parse_qs
    cfg = db._preserve_local_secrets(get_settings(),payload)
    for key in payload.get("clear_fields",[]):
        if key not in SECRET_FIELDS:
            raise HTTPException(400,"未知清除字段")
        obj,k = _field(cfg,key)
        obj[k] = ""
    cfg.pop("clear_fields",None)
    if "account" in payload:
        a = cfg["account"]
        for k in ("total_asset","commission_wan","net_transfers","max_risk_yuan","min_rr"):
            v = a.get(k,0)
            if not isinstance(v,(int,float)) or not math.isfinite(v) or (k!="net_transfers" and v<0):
                raise HTTPException(400,"资金或费率输入无效")
        if a["total_asset"] <= 0 or a["commission_wan"]>100 or not isinstance(a["ledger_complete"],bool):
            raise HTTPException(400,"本金、费率或流水确认无效")
    if "notify" not in payload and channel is None:
        return cfg
    n = cfg["notify"]
    for ch in ("feishu","dingtalk"):
        if channel not in (None,"all",ch):
            continue
        value = n[ch+"_webhook"].strip()
        if channel=="all" and not n[ch+"_enabled"]:
            continue
        if value or channel==ch or n[ch+"_enabled"]:
            try:
                u = urlsplit(value)
                good = (u.netloc=="open.feishu.cn" and re.fullmatch("/open-apis/bot/v2/hook/[a-zA-Z0-9-]+",u.path)
                        if ch=="feishu" else u.netloc=="oapi.dingtalk.com" and u.path=="/robot/send"
                        and parse_qs(u.query).get("access_token"))
                if not good or u.scheme!="https" or re.search(r"\s",value):
                    raise ValueError()
            except ValueError:
                raise HTTPException(400,("飞书" if ch=="feishu" else "钉钉")+" Webhook 地址无效")
    em = n["email"]
    if channel in (None,"email") or channel=="all" and em["enabled"]:
        for k in ("sender","receiver"):
            if (em.get(k) or em["enabled"] or channel=="email") and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",em[k]):
                raise HTTPException(400,"发件或收件邮箱格式无效")
        if (em["enabled"] or channel=="email") and not em["auth_code"]:
            raise HTTPException(400,"请填写邮箱授权码")
    return cfg


@app.get("/api/settings")
def api_get_settings():
    return {"settings": masked(get_settings())}


@app.put("/api/settings")
def api_save_settings(payload: dict):
    prepared = prepare_config(payload)
    sections = {k:prepared[k] for k in payload if k in db.DEFAULT_SETTINGS}
    for key in payload.get("clear_fields",[]):
        section = key.split(".")[0]
        sections[section] = prepared[section]
    return {"settings":masked(save_settings(sections))}


@app.post("/api/notify/test")
def api_notify_test(payload: dict):
    ch = payload.get("channel")
    if ch not in ("all","email","feishu","dingtalk"):
        raise HTTPException(400,"请选择通道")
    temporary = prepare_config({"notify":payload.get("notify",{})},ch)["notify"]
    return dispatch_external_notification("测试提醒","这是工作台通道测试，请手动确认收到。",
                                          return_detail=True,only_channel=ch,temporary=temporary)



@app.get("/api/storage")
def storage_status():
    try:
        last = json.loads((store.home/"last-backup.json").read_text("utf8"))
    except Exception:
        last = {}
    try:
        task = windows.query()
    except Exception:
        task = {"status": "读取失败，请核实旧任务"}
    return dict(active=store.active, upgrade=store.data.get("version")=="1.7.3" and not store.problem, reason="先备份并升级已绑定账本" if getattr(store,"needs_upgrade",False) else store.problem, path=str(store.root),
                default=str(store.default), id=store.data.get("id"), backup=last, task=task,
                pending=store.pending.exists(), restart=getattr(store, "restart", False))


@app.post("/api/storage/{action}")
def storage_action(action: str, payload: dict):
    try:
        with MUTEX:
            if action == "preview":
                return {"items": store.discover(payload.get("source"))}
            if action=="upgrade" and payload.get("confirmed") is True and not getattr(store,"restart",False):
                store.upgrade()
                store.restart=True
            elif action == "bind" and not store.active and not getattr(store, "restart", False):
                if payload.get("confirmed") is not True:
                    raise ValueError("请确认旧版已退出及原账本信息")
                store.bind(payload.get("source"), payload.get("target"),
                           fresh=payload.get("fresh") is True, external=payload.get("external"),
                           reuse=payload.get("reuse") is True)
                store.restart = True
            elif action == "backup" and store.active:
                store.backup()
                if payload.get("other"):
                    store.backup(other=payload["other"])
            elif action == "open" and store.active and os.name == "nt" and not TEST:
                os.startfile(store.root)
            elif action == "recover" and store.active:
                store.backup()
                atomic(store.home/"recover", True)
            elif action == "cancel" and not store.pending.exists():
                (store.home/"recover").unlink(missing_ok=True)
            else:
                raise ValueError("当前状态不支持此操作")
            return storage_status()
    except ValueError as err:
        raise HTTPException(400, str(err))
    except Exception:
        raise HTTPException(409, "操作停止。请检查磁盘、权限、锁库、源文件和备份空间，原账本保留。")



@app.get("/api/backup/export")
def api_export_backup(include_secrets: bool = Query(False)):
    """默认导出脱敏备份（排除所有密钥/Webhook/授权码），绝不默认泄露敏感凭据"""
    if include_secrets is True:
        raise HTTPException(400,"含凭据数据仅允许使用本机完整备份")
    data = export_backup(include_secrets=False)
    tag = "with_secrets" if include_secrets else "redacted"
    filename = f"astock_workbench_backup_{tag}_{dt.date.today().strftime('%Y%m%d')}.json"
    return JSONResponse(
        content=data,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.post("/api/backup/import")
def api_import_backup(payload: dict, legacy_account_type: str | None = Query(None)):
    try:
        if payload.get("trades")==[] and payload.get("_confirm_empty") is not True:
            raise ValueError("空 trades 会清空实盘和模拟账本，必须单独确认")
        if not TEST:
            store.backup()
        lat = payload.get("_legacy_account_type") or payload.get("legacy_account_type") or (legacy_account_type if isinstance(legacy_account_type,str) else None)
        clean_payload = {k: v for k, v in payload.items() if k != "_legacy_account_type"}
        return import_backup(clean_payload, legacy_account_type=lat)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/schedule/windows")
def api_windows_schedule(payload: dict):
    enabled = bool(payload.get("enabled", False))
    scan_time = str(payload.get("time") or "16:30")
    try:
        dt.datetime.strptime(scan_time, "%H:%M")
    except ValueError:
        raise HTTPException(400,"时间无效")
    if TEST or not sys.platform.startswith("win"):
        save_settings({"schedule": {"auto_scan_enabled": enabled, "auto_scan_time": scan_time}})
        return {
            "ok": True,
            "message": f"已保存定时偏好（每日 {scan_time}）。在 Windows 电脑上运行即可自动写入系统计划任务。",
        }
    try:
        windows.schedule(enabled, scan_time)
        save_settings({"schedule": {"auto_scan_enabled": enabled, "auto_scan_time": scan_time}})
        return {"ok": True, "message": "已更新 Windows 工作日启动任务"}
    except Exception:
        return {"ok": False, "message": "系统任务操作失败，请检查权限和任务目标"}


def main():
    import socket

    parser = argparse.ArgumentParser(description="A股一体化选股与盯盘工作台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()
    net.local_bypass()

    if args.host not in ("127.0.0.1", "localhost"):
        parser.error("仅允许本机启动")
    args.host = "127.0.0.1"
    url = f"http://{args.host}:{args.port}"

    def _port_listening(p: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            return probe.connect_ex(("127.0.0.1", p)) == 0

    # 若刚关闭旧窗口立刻重开，给操作系统短暂时间释放文件锁
    lock_err = None
    for attempt in range(4):
        try:
            store.acquire()
            lock_err = None
            break
        except RuntimeError as err:
            lock_err = err
            if attempt < 3:
                time.sleep(0.5)

    if lock_err is not None:
        print(f"[提示] {lock_err}", flush=True)
        if _port_listening(args.port):
            print(f"[提示] 检测到已有工作台正在 {url} 运行，正在为你打开该页面...", flush=True)
            if not args.no_browser:
                webbrowser.open(url)
        else:
            print(
                "[提示] 检测到旧进程仍占用锁文件但端口未就绪。"
                "请先关闭所有旧的黑色命令行窗口（或在任务管理器结束残留的 python.exe）后重新双击启动。",
                flush=True,
            )
        return

    if _port_listening(args.port):
        print(f"[提示] 端口 {args.port} 已被其他程序占用，请确认并退出旧版后重试。", flush=True)
        return

    print("========================================", flush=True)
    print(f"  A股一体化选股与盯盘工作台 v{app.version}", flush=True)
    print(f"  访问地址: {url}", flush=True)
    print(f"  备用地址: http://localhost:{args.port}", flush=True)
    try:
        from backend import model_inference as _mi_main
        _rt = _mi_main.get_runtime_environment_summary()
        print(f"  运行 Python: {_rt['python_version']} ({_rt['python_executable']})", flush=True)
        print(f"  量化环境状态: {_rt['quant_env_status']} | 四模型激活: {_rt['models_active_count']}/{_rt['models_total_count']}", flush=True)
    except Exception:
        print(f"  运行 Python: {sys.version.split()[0]} ({sys.executable})", flush=True)
    print("  提示: 保持此窗口运行，关闭即停止软件", flush=True)
    print("========================================", flush=True)

    if not args.no_browser:
        def _open():
            # 严格等待本地端口真正监听就绪后再弹出浏览器，杜绝 127.0.0.1 拒绝连接 (ERR_CONNECTION_REFUSED)
            deadline = time.time() + 30.0
            warned = False
            start_t = time.time()
            while time.time() < deadline:
                if _port_listening(args.port):
                    break
                if not warned and time.time() - start_t >= 15.0:
                    warned = True
                    print(f"[提示] 端口 {args.port} 仍在初始化，如长时间未打开请手动访问 {url}", flush=True)
                time.sleep(0.2)
            else:
                print(f"[警告] 等待端口 {args.port} 就绪超时，请把本窗口全部文字截图发给我排查。", flush=True)
                return
            time.sleep(0.15)
            print(f"[启动进度] 3/3 本地服务已就绪，正在打开浏览器 ({url}) ...", flush=True)
            try:
                webbrowser.open(url)
            except Exception:
                print(f"[提示] 自动打开浏览器失败，请手动复制地址到浏览器打开：{url}", flush=True)

        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
