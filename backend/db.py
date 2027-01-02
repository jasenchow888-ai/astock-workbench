"""SQLite 本地存储层：策略模板、自选/重点盯盘池、实盘持仓与操盘日记、预警日志、全局设置与备份"""
import datetime as dt
import json
import os
import sqlite3
import re
import math
from pathlib import Path
from contextlib import nullcontext
from .storage import store, TEST, HOME, identity
from contextlib import contextmanager

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORAGE_DIR = str(store.root)
DB_PATH = os.path.join(STORAGE_DIR, "workbench.db")

DEFAULT_SETTINGS = {
    "account": {
        "total_asset": 7700.0,
        "ledger_complete": False,
        "net_transfers": 0,
        "max_risk_yuan": 80.0,
        "min_rr": 1.5,
        "commission_wan": 2.5,
        "min_commission_5": True,
        "max_single_pos_pct": 40.0,
        "max_total_pos_pct": 80.0,
        "soft_stop_pct": 4.5,
        "hard_stop_pct": 7.5,
        "target_pct": 10.0,
        "default_hold_days": 20,
    },
    "notify": {
        "in_app_sound": True,
        "desktop_popup": True,
        "voice_tts": True,
        "cooldown_mode": "30m",  # 30m (30分钟冷却) | daily (当日仅提醒1次)
        "feishu_enabled": False,
        "feishu_webhook": "",
        "feishu_secret": "",
        "feishu_keyword": "",
        "dingtalk_enabled": False,
        "dingtalk_webhook": "",
        "dingtalk_secret": "",
        "dingtalk_keyword": "",
        "email": {
            "enabled": False,
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "sender": "",
            "auth_code": "",
            "receiver": "",
        },
    },
    "schedule": {
        "report_push": False,
        "watch_red": False,
        "auto_scan_enabled": False,
        "auto_scan_time": "16:30",
        "scan_interval_days": 1,
        "intraday_poll_seconds": 30,
        "morning_guard_enabled": True,
        "auto_start_monitor": True,
        "near_alert_pct": 0.5,
        "holding_exit_observation": False,
        "holding_add_observation": False,
        "v1_research_signal_watch": False,
    },
    "ai": {
        "provider": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "gemini_api_key": "",
        "gemini_model": "gemini-2.5-flash",
        "system_persona": "你是一位严谨、克制的 A 股风控官与交易复盘教练，擅长指出潜在风险和逻辑漏洞，绝不盲目喊多。",
    },
    "data": {
        "v2_data_dir": "",
        "last_update_date": "",
        "last_fundamentals_date": "",
        "data_mode": "auto",
    },
    "discovery": {
        "enabled": True,
        "push_live_enabled": False,  # 须用户1日工程验收后手动开启，绝不按日期自动解锁
        "v1_research_enabled": True,  # 五日低点研究全市场轮转独立启用开关
        "v1_research_external_push": False,  # 五日低点研究独立外部推送开关（且受 push_live_enabled 总开关约束）
        "poll_seconds": 60,
        "tail_poll_seconds": 45,
        "daily_max_alerts": 3,
        "morning_max_alerts": 2,
        "afternoon_max_alerts": 2,
        "obs_daily_max_alerts": 0,  # 0 = 不限制有效观察机会数量（可设为 0 / 6 / 10 / 20 / 自定义）
        "strategies": ["v1_ultrashort", "v2_slowbull"],
        "struct_stop_min_pct": 3.0,
        "struct_stop_max_pct": 7.5,
        "soft_stop_ratio": 0.6,
        "freshness_mode": "strict",
    },
}

BUILTIN_STRATEGIES = [
    {
        "id": "v2_slowbull",
        "name": "V2.1 低波慢牛波段",
        "tag": "推荐主力 · 1~4周",
        "author": "V2.1 稳健体系",
        "summary": "回测验证主力：大盘绿灯期优先做模式A（20日线>60日线低波回踩收阳），次日高开≤3%直接执行，尾盘确认软止损防洗盘。",
        "is_builtin": 1,
        "params": {
            "min_price": 5.0,
            "max_price": 25.0,
            "min_amt20_yi": 1.0,
            "min_turnover": 0.8,
            "max_turnover": 7.0,
            "max_day_chg": 9.5,
            "min_day_chg": -2.0,
            "require_ocf_pos": False,
            "min_deduct_profit_yoy": -999.0,
            "require_above_ma60": True,
            "pullback_ma": 20,
            "pullback_band_pct": 2.0,
            "max_vol_ratio": 2.5,
            "min_dist_to_high_pct": 0.0,
            "max_vol20_pct": 2.4,
            "min_rps": 0.0,
            "max_results": 25,
        },
    },
    {
        "id": "v1_ultrashort",
        "name": "V1 超短缩量回踩企稳",
        "tag": "震荡短线 · 2~7天",
        "author": "我的 V1 方案",
        "summary": "适合存量震荡市：重基本面排雷 + 活跃换手 + 上升趋势/突破后缩量回踩，不追当天大涨票（建议模拟盘验证）。",
        "is_builtin": 1,
        "params": {
            "min_price": 5.0,
            "max_price": 45.0,
            "min_amt20_yi": 1.0,
            "min_turnover": 1.5,
            "max_turnover": 8.0,
            "max_day_chg": 3.0,
            "min_day_chg": -4.0,
            "require_ocf_pos": True,
            "min_deduct_profit_yoy": 10.0,
            "require_above_ma60": True,
            "pullback_ma": 10,
            "pullback_band_pct": 2.5,
            "max_vol_ratio": 1.15,
            "min_dist_to_high_pct": 2.0,
            "max_vol20_pct": 4.2,
            "min_rps": 0.0,
            "max_results": 25,
        },
    },
    {
        "id": "minervini_vcp",
        "name": "米勒维尼 VCP 缩量蓄势",
        "tag": "窄止损爆发前夜",
        "author": "Mark Minervini",
        "summary": "上升趋势中振幅一次比一次收敛、成交量萎缩到地量，最适合“紧止损 + 高盈亏比”的埋伏买点。",
        "is_builtin": 1,
        "params": {
            "min_price": 6.0,
            "max_price": 60.0,
            "min_amt20_yi": 1.0,
            "min_turnover": 1.0,
            "max_turnover": 6.0,
            "max_day_chg": 3.5,
            "min_day_chg": -2.5,
            "require_ocf_pos": True,
            "min_deduct_profit_yoy": 5.0,
            "require_above_ma60": True,
            "pullback_ma": 20,
            "pullback_band_pct": 3.5,
            "max_vol_ratio": 0.85,
            "min_dist_to_high_pct": 1.0,
            "max_vol20_pct": 3.0,
            "min_rps": 60.0,
            "max_results": 25,
        },
    },
    {
        "id": "rps_leader_dip",
        "name": "RPS 强势股缩量低吸",
        "tag": "顺势做强者回调",
        "author": "欧奈尔 / 陶博士",
        "summary": "只从全市场近60日走势最强的前20%强势股里找缩量回踩10日线的买点，坚决杜绝抄弱势阴跌股。",
        "is_builtin": 1,
        "params": {
            "min_price": 5.0,
            "max_price": 80.0,
            "min_amt20_yi": 1.5,
            "min_turnover": 2.0,
            "max_turnover": 12.0,
            "max_day_chg": 2.5,
            "min_day_chg": -4.5,
            "require_ocf_pos": False,
            "min_deduct_profit_yoy": 0.0,
            "require_above_ma60": True,
            "pullback_ma": 10,
            "pullback_band_pct": 3.0,
            "max_vol_ratio": 1.0,
            "min_dist_to_high_pct": 1.5,
            "max_vol20_pct": 5.5,
            "min_rps": 75.0,
            "max_results": 25,
        },
    },
]


CN_PUBLIC_HOLIDAYS = {
    # 2025
    "2025-01-01",
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04",
    "2025-04-04",
    "2025-05-01", "2025-05-02", "2025-05-05",
    "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
    # 2026
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-06",
    "2026-05-01", "2026-05-04", "2026-05-05",
    "2026-06-19",
    "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
    # 2027
    "2027-01-01",
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11",
    "2027-04-05",
    "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
}

BUILTIN_STRATEGY_IDS = {st["id"] for st in BUILTIN_STRATEGIES}
CURRENT_PLAN_SCHEMA_VERSION = "1.6.2_hard_stop_rr"


def is_valid_cn_trading_date(date_str: str) -> bool:
    """校验 YYYY-MM-DD 是否为有效 A 股交易日（排除周末与已知法定节假日）"""
    if not date_str or len(str(date_str).strip()) != 10:
        return False
    s = str(date_str).strip()
    try:
        d = dt.date.fromisoformat(s)
    except Exception:
        return False
    if d.weekday() >= 5:
        return False
    if s in CN_PUBLIC_HOLIDAYS:
        return False
    return True


def _deep_merge(base: dict, override: dict) -> dict:
    out = json.loads(json.dumps(base))
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


import threading as _db_threading

PATROL_PRIORITY_EVENT = _db_threading.Event()
_PATROL_THREAD_ID: int | None = None


def set_patrol_active(active: bool) -> None:
    """Mark holding risk patrol active/inactive so background writers yield and patrol avoids WAL checkpoint stalls."""
    global _PATROL_THREAD_ID
    if active:
        _PATROL_THREAD_ID = _db_threading.get_ident()
        PATROL_PRIORITY_EVENT.set()
    else:
        PATROL_PRIORITY_EVENT.clear()
        _PATROL_THREAD_ID = None


_SCHEMA_GEN: int = 0


def bump_schema_gen() -> None:
    global _SCHEMA_GEN
    _SCHEMA_GEN += 1


def schema_cache_key() -> tuple[str, int, int, int, int]:
    """Return a unique (DB_PATH, dev, ino, ctime_ns, gen) key so ensure_schema() runs DDL once per live DB file."""
    p = str(DB_PATH)
    try:
        st = os.stat(p)
        return (p, int(st.st_dev), int(st.st_ino), int(st.st_ctime_ns), _SCHEMA_GEN)
    except OSError:
        return (p, 0, 0, 0, _SCHEMA_GEN)


def yield_if_patrol_active(max_wait: float = 0.04) -> None:
    """Allow heavy background forecast/scan/archive writers to yield briefly while holding risk patrol is active."""
    if PATROL_PRIORITY_EVENT.is_set() and _db_threading.get_ident() != _PATROL_THREAD_ID:
        import time as _t
        deadline = _t.monotonic() + max(0.005, float(max_wait))
        while PATROL_PRIORITY_EVENT.is_set() and _t.monotonic() < deadline:
            _t.sleep(0.003)


@contextmanager
def get_conn():
    if TEST and not Path(DB_PATH).resolve().is_relative_to(HOME):
        raise RuntimeError("测试库越界")
    if TEST and not store.active:
        os.makedirs(STORAGE_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=15)
    else:
        if not store.active:
            raise RuntimeError("账本未就绪")
        conn = sqlite3.connect(Path(DB_PATH).as_uri()+"?mode=rw", uri=True, timeout=15)
        if identity(conn) != store.data["id"]:
            conn.close()
            raise RuntimeError("账本 ID 不匹配")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        if PATROL_PRIORITY_EVENT.is_set() and _db_threading.get_ident() == _PATROL_THREAD_ID:
            # Never force holding risk patrol to pay a synchronous WAL autocheckpoint fsync stall
            conn.execute("PRAGMA wal_autocheckpoint=0")
    except Exception:
        pass
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _reconcile_watchlist_holdings_conn(conn, now: str) -> None:
    """确保自选池中无孤立的 holding 状态（任何无实盘开仓交易的 holding 自动降级为 watch）"""
    conn.execute(
        """
        UPDATE watchlist
        SET status = 'watch', updated_at = ?
        WHERE status = 'holding'
          AND code NOT IN (
              SELECT DISTINCT code FROM trades WHERE status = 'open' AND COALESCE(account_type, 'real') = 'real'
          )
        """,
        (now,),
    )


def init_db(connection=None, *, preserve=False):
    bump_schema_gen()
    with (nullcontext(connection) if connection is not None else get_conn()) as conn:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            pass
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS alert_receipts (
                alert_id INTEGER PRIMARY KEY REFERENCES alerts(id), confirmed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS alert_delivery (
                alert_id INTEGER, channel TEXT, outcome TEXT NOT NULL, PRIMARY KEY(alert_id,channel)
            );
            CREATE TABLE IF NOT EXISTS trade_requests (
                request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, trade_id INTEGER NOT NULL, warning TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS strategies (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                tag TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '自定义',
                summary TEXT NOT NULL DEFAULT '',
                is_builtin INTEGER NOT NULL DEFAULT 0,
                engine_type TEXT NOT NULL DEFAULT 'generic',
                params_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS watchlist (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'watch', -- watch | focus | holding
                strategy_id TEXT DEFAULT '',
                sector TEXT DEFAULT '',
                support_price REAL DEFAULT 0,
                resistance_price REAL DEFAULT 0,
                buy_plan_price REAL DEFAULT 0,
                soft_stop_price REAL DEFAULT 0,
                hard_stop_price REAL DEFAULT 0,
                target_price REAL DEFAULT 0,
                plan_schema_version TEXT DEFAULT '',
                note TEXT DEFAULT '',
                added_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open', -- open | closed
                account_type TEXT NOT NULL DEFAULT 'real', -- real | paper
                strategy_id TEXT DEFAULT '',
                strategy_name TEXT DEFAULT '',
                buy_date TEXT NOT NULL,
                buy_price REAL NOT NULL,
                shares INTEGER NOT NULL,
                buy_fee REAL NOT NULL DEFAULT 0,
                soft_stop REAL DEFAULT 0,
                hard_stop REAL DEFAULT 0,
                target_price REAL DEFAULT 0,
                planned_hold_days INTEGER DEFAULT 20,
                buy_reason TEXT DEFAULT '',
                emotion_score INTEGER DEFAULT 3,
                sell_date TEXT DEFAULT '',
                sell_price REAL DEFAULT 0,
                sell_fee REAL DEFAULT 0,
                sell_reason TEXT DEFAULT '',
                net_pnl REAL DEFAULT 0,
                net_pnl_pct REAL DEFAULT 0,
                review_note TEXT DEFAULT '',
                peak_price REAL DEFAULT 0,
                market_level TEXT DEFAULT '',
                validation_batch TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                alert_type TEXT NOT NULL, -- stabilize | breakout | stop_loss | take_profit | info
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                trigger_price REAL DEFAULT 0,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scan_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_id TEXT NOT NULL,
                strategy_name TEXT NOT NULL,
                scan_date TEXT NOT NULL,
                market_light TEXT NOT NULL,
                result_count INTEGER NOT NULL DEFAULT 0,
                results_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_voids (
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'all',
                reason TEXT NOT NULL,
                invalid_price REAL DEFAULT 0,
                triggered_price REAL DEFAULT 0,
                triggered_at TEXT NOT NULL,
                PRIMARY KEY (trade_date, code, source, reason)
            );

            CREATE TABLE IF NOT EXISTS opportunity_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id TEXT NOT NULL UNIQUE,
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                strategy_id TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'dynamic',
                session_bucket TEXT NOT NULL DEFAULT 'morning',
                status TEXT NOT NULL DEFAULT 'observed',
                delivery_status TEXT NOT NULL DEFAULT 'none',
                buy_price REAL DEFAULT 0,
                max_buy_price REAL DEFAULT 0,
                soft_stop REAL DEFAULT 0,
                hard_stop REAL DEFAULT 0,
                target_price REAL DEFAULT 0,
                invalid_price REAL DEFAULT 0,
                shares INTEGER DEFAULT 0,
                hard_net_loss REAL DEFAULT 0,
                target_net_profit REAL DEFAULT 0,
                exact_rr REAL DEFAULT 0,
                buy_amt REAL DEFAULT 0,
                reserved_cash REAL DEFAULT 0,
                cash_released INTEGER NOT NULL DEFAULT 0,
                market_prev_light TEXT DEFAULT '',
                market_today_light TEXT DEFAULT '',
                idx_quote_time TEXT DEFAULT '',
                stk_quote_time TEXT DEFAULT '',
                ann_checked_at TEXT DEFAULT '',
                reason_text TEXT DEFAULT '',
                reject_reason TEXT DEFAULT '',
                payload_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS active_discovery_plans (
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                plan_id TEXT NOT NULL,
                strategy_id TEXT NOT NULL DEFAULT 'v1_ultrashort',
                effective_at TEXT NOT NULL,
                effective_hhmm TEXT NOT NULL,
                invalid_price REAL NOT NULL DEFAULT 0,
                pattern_upper_bound REAL DEFAULT 0,
                verified_through_hhmm TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (trade_date, code)
            );
            """
        )
        # Safe backwards-compatible migrations for existing SQLite databases
        trade_cols = [r["name"] for r in conn.execute("PRAGMA table_info(trades)").fetchall()]
        if "account_type" not in trade_cols:
            conn.execute("ALTER TABLE trades ADD COLUMN account_type TEXT NOT NULL DEFAULT 'real'")
        if "peak_price" not in trade_cols:
            conn.execute("ALTER TABLE trades ADD COLUMN peak_price REAL DEFAULT 0")
        if "market_level" not in trade_cols:
            conn.execute("ALTER TABLE trades ADD COLUMN market_level TEXT DEFAULT ''")
        if "validation_batch" not in trade_cols:
            conn.execute("ALTER TABLE trades ADD COLUMN validation_batch TEXT DEFAULT ''")

        strat_cols = [r["name"] for r in conn.execute("PRAGMA table_info(strategies)").fetchall()]
        if "engine_type" not in strat_cols:
            conn.execute("ALTER TABLE strategies ADD COLUMN engine_type TEXT NOT NULL DEFAULT 'generic'")
            for b_id in BUILTIN_STRATEGY_IDS:
                conn.execute("UPDATE strategies SET engine_type = ? WHERE id = ?", (b_id, b_id))

        wl_cols = [r["name"] for r in conn.execute("PRAGMA table_info(watchlist)").fetchall()]
        if "plan_schema_version" not in wl_cols:
            conn.execute("ALTER TABLE watchlist ADD COLUMN plan_schema_version TEXT DEFAULT ''")

        adp_cols = [r["name"] for r in conn.execute("PRAGMA table_info(active_discovery_plans)").fetchall()]
        if "verified_through_hhmm" not in adp_cols:
            conn.execute("ALTER TABLE active_discovery_plans ADD COLUMN verified_through_hhmm TEXT DEFAULT ''")

        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # Seed default settings if missing
        cur = conn.execute("SELECT value_json FROM settings WHERE key = 'app_settings'")
        row = cur.fetchone()
        if not row:
            conn.execute(
                "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                ("app_settings", json.dumps(DEFAULT_SETTINGS, ensure_ascii=False), now),
            )

        # Seed builtin strategies if missing; refresh tag/summary/engine_type without overwriting user params
        for st in BUILTIN_STRATEGIES:
            exists = conn.execute("SELECT 1 FROM strategies WHERE id = ?", (st["id"],)).fetchone()
            if not exists:
                conn.execute(
                    """
                    INSERT INTO strategies (id, name, tag, author, summary, is_builtin, engine_type, params_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        st["id"],
                        st["name"],
                        st["tag"],
                        st["author"],
                        st["summary"],
                        st["is_builtin"],
                        st["id"],
                        json.dumps(st["params"], ensure_ascii=False),
                        now,
                    ),
                )
            elif not preserve:
                conn.execute(
                    """
                    UPDATE strategies SET tag = ?, summary = ?, engine_type = ? WHERE id = ? AND is_builtin = 1
                    """,
                    (st["tag"], st["summary"], st["id"], st["id"]),
                )

        from . import ledger
        ledger.migrate(conn)
        # v1.6.2: 禁用无确认自动从相邻旧项目迁入持仓，并清理孤立的 watchlist.holding 状态
        if not preserve:
            _reconcile_watchlist_holdings_conn(conn, now)


def get_settings() -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT value_json FROM settings WHERE key = 'app_settings'").fetchone()
        if not row:
            return json.loads(json.dumps(DEFAULT_SETTINGS))
        try:
            saved = json.loads(row["value_json"])
            merged = _deep_merge(DEFAULT_SETTINGS, saved)
            saved_notify = saved.get("notify") or {}
            if "feishu_enabled" not in saved_notify and (merged["notify"].get("feishu_webhook") or "").strip():
                merged["notify"]["feishu_enabled"] = True
            if "dingtalk_enabled" not in saved_notify and (merged["notify"].get("dingtalk_webhook") or "").strip():
                merged["notify"]["dingtalk_enabled"] = True
            return merged
        except Exception:
            return json.loads(json.dumps(DEFAULT_SETTINGS))


def save_settings(new_settings: dict) -> dict:
    merged = _deep_merge(get_settings(), new_settings)
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("app_settings", json.dumps(merged, ensure_ascii=False), now),
        )
    return merged


def get_meta(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (f"meta:{key}",)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value_json"])
        except Exception:
            return row["value_json"] or default


def set_meta(key: str, value) -> None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            (f"meta:{key}", json.dumps(value, ensure_ascii=False), now),
        )


def _infer_engine_type(row_dict: dict) -> str:
    et = (row_dict.get("engine_type") or "").strip()
    if et in BUILTIN_STRATEGY_IDS or et == "generic":
        return et
    sid = row_dict.get("id") or ""
    return sid if sid in BUILTIN_STRATEGY_IDS else "generic"


def list_strategies() -> list:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM strategies
            ORDER BY
              CASE id
                WHEN 'v2_slowbull' THEN 1
                WHEN 'v1_ultrashort' THEN 2
                WHEN 'minervini_vcp' THEN 3
                WHEN 'rps_leader_dip' THEN 4
                ELSE 10
              END,
              updated_at DESC
            """
        ).fetchall()
        out = []
        for r in rows:
            rd = dict(r)
            out.append(
                {
                    "id": rd["id"],
                    "name": rd["name"],
                    "tag": rd["tag"],
                    "author": rd["author"],
                    "summary": rd["summary"],
                    "is_builtin": bool(rd["is_builtin"]),
                    "engine_type": _infer_engine_type(rd),
                    "params": json.loads(rd["params_json"]),
                    "updated_at": rd["updated_at"],
                }
            )
        if not any(x["id"] == "v1_5d_low_research" for x in out):
            out.append(_virtual_v1_5d_strategy())
        return out


def _virtual_v1_5d_strategy() -> dict:
    from .v1_research_chain import DEFAULT_V1_5D_PARAMS, V1_5D_RESEARCH_ID
    return {
        "id": V1_5D_RESEARCH_ID,
        "name": "V1 五日低点回踩研究（对照变体）",
        "tag": "研究对照 · 非正式策略",
        "author": "v1.10.2 研究变体",
        "summary": "基于前5个完整交易日低点 L5、MA5/10/20 三日斜率、ATRP/RSI 与四层透明漏斗的研究对照变体；保留官方 V1 不变，不自动放宽正式风控。",
        "is_builtin": True,
        "research_only": True,
        "engine_type": V1_5D_RESEARCH_ID,
        "params": dict(DEFAULT_V1_5D_PARAMS),
        "updated_at": "",
    }


def get_strategy(strategy_id: str) -> dict | None:
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if not r:
            if strategy_id == "v1_5d_low_research":
                return _virtual_v1_5d_strategy()
            return None
        rd = dict(r)
        return {
            "id": rd["id"],
            "name": rd["name"],
            "tag": rd["tag"],
            "author": rd["author"],
            "summary": rd["summary"],
            "is_builtin": bool(rd["is_builtin"]),
            "engine_type": _infer_engine_type(rd),
            "params": json.loads(rd["params_json"]),
            "updated_at": rd["updated_at"],
        }


def save_strategy(payload: dict) -> dict:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sid = payload.get("id") or f"custom_{int(dt.datetime.now().timestamp())}"
    existing = get_strategy(sid)
    is_builtin = 1 if (existing and existing["is_builtin"]) else 0

    req_engine = str(payload.get("engine_type") or "").strip()
    if is_builtin:
        engine_type = sid
    elif req_engine in BUILTIN_STRATEGY_IDS or req_engine == "generic":
        engine_type = req_engine
    elif payload.get("source_strategy_id"):
        src = get_strategy(str(payload["source_strategy_id"]))
        engine_type = src["engine_type"] if src else "generic"
    elif existing:
        engine_type = existing.get("engine_type", "generic")
    else:
        engine_type = sid if sid in BUILTIN_STRATEGY_IDS else "generic"

    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO strategies (id, name, tag, author, summary, is_builtin, engine_type, params_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                payload.get("name", "自定义策略"),
                payload.get("tag", "自定义"),
                payload.get("author", "我的自定义"),
                payload.get("summary", ""),
                is_builtin,
                engine_type,
                json.dumps(payload.get("params", {}), ensure_ascii=False),
                now,
            ),
        )
    return get_strategy(sid)


def delete_strategy(strategy_id: str) -> bool:
    st = get_strategy(strategy_id)
    if not st or st["is_builtin"]:
        return False
    with get_conn() as conn:
        conn.execute("DELETE FROM strategies WHERE id = ?", (strategy_id,))
    return True


def reset_builtin_strategy(strategy_id: str) -> dict | None:
    for st in BUILTIN_STRATEGIES:
        if st["id"] == strategy_id:
            now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with get_conn() as conn:
                conn.execute(
                    """
                    UPDATE strategies SET name=?, tag=?, author=?, summary=?, engine_type=?, params_json=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        st["name"],
                        st["tag"],
                        st["author"],
                        st["summary"],
                        st["id"],
                        json.dumps(st["params"], ensure_ascii=False),
                        now,
                        strategy_id,
                    ),
                )
            return get_strategy(strategy_id)
    return None


def ledger_cash(cfg, conn=None):
    """Real cash is independent of mark-to-market changes. Never mix paper trades."""
    with (nullcontext(conn) if conn is not None else get_conn()) as c:
        rows = c.execute("SELECT * FROM trades WHERE account_type='real'").fetchall()
        flows = float(cfg.get("net_transfers") or 0)
        flows += c.execute("SELECT COALESCE(SUM(cents),0) FROM cashflows WHERE kind='transfer' AND account_type='real' AND account='default'").fetchone()[0]/100
        flows += c.execute("SELECT COALESCE(SUM(cents),0) FROM cashflows WHERE kind='dividend' AND account_type='real' AND account='default'").fetchone()[0]/100
        verified = not rows or bool(cfg.get("ledger_complete"))
        try:
            frozen = c.execute("SELECT COALESCE(SUM(cash),0) FROM frozen_holds WHERE active=1 AND account_type='real' AND account='default'").fetchone()[0]/100
        except Exception:
            frozen = 0.0
        cost = realized = 0.0
        for r in rows:
            if not r["buy_price"] or not r["shares"] or r["buy_fee"] is None:
                verified = False
                continue
            spent = r["buy_price"] * r["shares"] + r["buy_fee"]
            if r["status"] == "open":
                cost += spent
            elif r["status"] == "closed" and r["sell_price"] and r["sell_fee"] is not None:
                realized += r["sell_price"] * r["shares"] - r["sell_fee"] - spent
            else:
                verified = False
        balance = round(float(cfg["total_asset"]) + flows + realized - cost - frozen, 2)
        return dict(verified=verified, cash=balance if verified else None,
                    realized=round(realized,2), open_cost=round(cost,2), net_transfers=flows,
                    frozen_cash=round(frozen, 2), estimate="local")


def real_cash_limit(cfg, conn=None):
    return max(0, ledger_cash(cfg, conn)["cash"] or 0)


def valid_code(raw):
    value = str(raw or "").strip()
    if not re.fullmatch("[0-9]{1,6}", value) or not int(value):
        raise ValueError("请输入有效的股票代码")
    return value.zfill(6)


def valid_price(value, allow_zero=False):
    if value is None or isinstance(value, bool):
        raise ValueError("金额无效")
    amount = float(value)
    if not math.isfinite(amount) or amount > 1e8 or amount < 0 or (not allow_zero and not amount):
        raise ValueError("金额无效或超出范围")
    return amount


def holding_rows():
    return [dict(t, status="holding", trade_id=t["id"], buy_plan_price=t["buy_price"],
                 soft_stop_price=t["soft_stop"], hard_stop_price=t["hard_stop"])
            for t in list_trades("open","real")]


def find_request(key, conn=None, fingerprint=None):
    with (nullcontext(conn) if conn is not None else get_conn()) as c:
        row = c.execute("SELECT * FROM trade_requests WHERE request_id=?", (key,)).fetchone()
        if row:
            if fingerprint and row["fingerprint"] != fingerprint:
                raise ValueError("请求号已使用，交易内容不同，请先核对日记")
            trade = c.execute("SELECT * FROM trades WHERE id=?", (row["trade_id"],)).fetchone()
            if not trade:
                raise ValueError("原请求已处理，交易已删除")
            return dict(trade, budget_warning=row["warning"])



def list_watchlist(status: str | None = None) -> list:
    if status == "holding":
        return holding_rows()
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM watchlist WHERE status = ? ORDER BY updated_at DESC", (status,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM watchlist ORDER BY CASE status WHEN 'holding' THEN 0 WHEN 'focus' THEN 1 ELSE 2 END, updated_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]


def upsert_watchlist(item: dict) -> dict:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    code = valid_code(item["code"])
    with get_conn() as conn:
        old = conn.execute("SELECT * FROM watchlist WHERE code = ?", (code,)).fetchone()
        if old:
            old_d = dict(old)
            merged = {**old_d, **{k: v for k, v in item.items() if v is not None}}
            schema_v = merged.get("plan_schema_version", old_d.get("plan_schema_version", ""))
            conn.execute(
                """
                UPDATE watchlist SET name=?, status=?, strategy_id=?, sector=?,
                    support_price=?, resistance_price=?, buy_plan_price=?,
                    soft_stop_price=?, hard_stop_price=?, target_price=?,
                    plan_schema_version=?, note=?, updated_at=?
                WHERE code=?
                """,
                (
                    merged.get("name", code),
                    merged.get("status", "watch"),
                    merged.get("strategy_id", ""),
                    merged.get("sector", ""),
                    float(merged.get("support_price") or 0),
                    float(merged.get("resistance_price") or 0),
                    float(merged.get("buy_plan_price") or 0),
                    float(merged.get("soft_stop_price") or 0),
                    float(merged.get("hard_stop_price") or 0),
                    float(merged.get("target_price") or 0),
                    str(schema_v or ""),
                    merged.get("note", ""),
                    now,
                    code,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO watchlist (
                    code, name, status, strategy_id, sector,
                    support_price, resistance_price, buy_plan_price,
                    soft_stop_price, hard_stop_price, target_price,
                    plan_schema_version, note, added_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    code,
                    item.get("name", code),
                    item.get("status", "watch"),
                    item.get("strategy_id", ""),
                    item.get("sector", ""),
                    float(item.get("support_price") or 0),
                    float(item.get("resistance_price") or 0),
                    float(item.get("buy_plan_price") or 0),
                    float(item.get("soft_stop_price") or 0),
                    float(item.get("hard_stop_price") or 0),
                    float(item.get("target_price") or 0),
                    str(item.get("plan_schema_version") or CURRENT_PLAN_SCHEMA_VERSION),
                    item.get("note", ""),
                    now,
                    now,
                ),
            )
        row = conn.execute("SELECT * FROM watchlist WHERE code = ?", (code,)).fetchone()
        return dict(row)


def remove_watchlist(code: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM watchlist WHERE code = ?", (str(code).zfill(6),))
        return cur.rowcount > 0


def calc_a_share_fee(amount: float, is_sell: bool, comm_wan: float = 2.5, min5: bool = True) -> float:
    comm = amount * (comm_wan / 10000.0)
    if min5:
        comm = max(5.0, comm)
    transfer = amount * 0.00001
    stamp = amount * 0.0005 if is_sell else 0.0
    return round(comm + transfer + stamp, 2)


def list_trades(status: str | None = None, account_type: str | None = None) -> list:
    with get_conn() as conn:
        conds = []
        params = []
        if status:
            conds.append("status = ?")
            params.append(status)
        if account_type in ("real", "paper"):
            conds.append("account_type = ?")
            params.append(account_type)
        where_sql = (" WHERE " + " AND ".join(conds)) if conds else ""
        order_sql = "ORDER BY buy_date DESC, id DESC" if status else "ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, buy_date DESC, id DESC"
        rows = conn.execute(f"""SELECT *,COALESCE((SELECT account FROM lots JOIN current_fills ON current_fills.id=lots.buy_id WHERE trade_id=trades.id),"default") AS account_id FROM trades{where_sql} {order_sql}""", tuple(params)).fetchall()
        return [dict(r) for r in rows]


def create_trade(payload: dict,*,connection=None) -> dict:
    from . import ledger
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cfg = get_settings()["account"]
    code = valid_code(payload.get("code"))
    name = payload.get("name", code)
    account_type = str(payload.get("account_type", "real")).lower()
    if account_type not in ("real","paper"):
        raise ValueError("账本类型无效")
    buy_price = valid_price(payload.get("buy_price"))
    if not re.fullmatch(r"[1-9][0-9]{0,8}", str(payload.get("shares"))):
        raise ValueError("股数须为正整数且小于十亿")
    shares = int(payload["shares"])
    for field in ("soft_stop","hard_stop","target_price"):
        if field in payload:
            valid_price(payload[field])
    key = str(payload.get("request_id") or "")
    fingerprint = json.dumps({k:v for k,v in payload.items() if k!="market_level"},sort_keys=True)
    if key:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}",key):
            raise ValueError("请求号无效")
        existing = find_request(key,connection,fingerprint=fingerprint)
        if existing:
            return existing

    buy_date = str(payload.get("buy_date") or dt.date.today().strftime("%Y-%m-%d")).strip()[:10]
    try:
        dt.date.fromisoformat(buy_date)
    except Exception:
        raise ValueError(f"买入日期格式无效：{buy_date}")

    if account_type == "paper":
        if shares % 100 != 0:
            raise ValueError("模拟盘普通 A 股买入股数必须为 100 股整数倍")
        if not is_valid_cn_trading_date(buy_date):
            raise ValueError(f"模拟盘买入日期 {buy_date} 不是有效 A 股交易日（周末或节假日）")

    buy_amt = buy_price * shares
    buy_fee = payload.get("buy_fee")
    if buy_fee is None:
        buy_fee = calc_a_share_fee(buy_amt, False, cfg["commission_wan"], cfg["min_commission_5"])

    buy_fee = valid_price(buy_fee, True)
    if any(ledger.cents(v)!=ledger.Decimal(str(v))*100 for v in (buy_price,buy_fee)):raise ValueError("成交价及费用最多两位小数")
    # Paper account independent cash verification (do not let paper trades exceed simulated cash)
    if account_type == "paper" and not payload.get("skip_cash_check"):
        paper_open = list_trades("open", account_type="paper")
        paper_closed = list_trades("closed", account_type="paper")
        paper_realized_pnl = sum(float(x.get("net_pnl") or 0.0) for x in paper_closed)
        paper_used_cost = sum(float(x["buy_price"]) * int(x["shares"]) + float(x.get("buy_fee") or 0.0) for x in paper_open)
        paper_avail = float(cfg.get("total_asset", 7700.0)) + paper_realized_pnl - paper_used_cost
        need_cash = buy_amt + float(buy_fee)
        if need_cash > paper_avail + 0.01:
            raise ValueError(f"模拟盘可用资金不足（需 {need_cash:.2f} 元，模拟可用 {max(0.0, paper_avail):.2f} 元）")

    strategy_id = str(payload.get("strategy_id") or "v1_ultrashort")
    strategy_name = str(payload.get("strategy_name") or "V1 超短缩量回踩企稳")
    market_level = str(payload.get("market_level") or "").strip().lower()
    validation_batch = str(payload.get("validation_batch") or "").strip()
    if account_type == "paper" and not validation_batch and strategy_id == "v1_ultrashort":
        validation_batch = "v1_100_b1"

    warning = ""
    hard = float(payload.get("hard_stop") or round(buy_price * (1 - cfg["hard_stop_pct"]/100),2))
    loss = buy_amt + buy_fee - hard * shares + calc_a_share_fee(hard*shares,True,cfg["commission_wan"],cfg["min_commission_5"])
    if account_type == "real" and loss > cfg["max_risk_yuan"] + 0.005:
        warning = f"手工记录已成交，按硬止损估算风险超预算 {loss-cfg['max_risk_yuan']:.2f} 元"
    with (nullcontext(connection) if connection is not None else get_conn()) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        if key:
            existing = find_request(key,conn,fingerprint)
            if existing:
                return existing
        cur = conn.execute(
            """
            INSERT INTO trades (
                code, name, status, account_type, strategy_id, strategy_name,
                buy_date, buy_price, shares, buy_fee,
                soft_stop, hard_stop, target_price, planned_hold_days,
                buy_reason, emotion_score, peak_price, market_level, validation_batch,
                created_at, updated_at
            ) VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                code,
                name,
                account_type,
                strategy_id,
                strategy_name,
                buy_date,
                buy_price,
                shares,
                float(buy_fee),
                float(payload.get("soft_stop") or round(buy_price * (1 - cfg["soft_stop_pct"] / 100), 2)),
                float(payload.get("hard_stop") or round(buy_price * (1 - cfg["hard_stop_pct"] / 100), 2)),
                float(payload.get("target_price") or round(buy_price * (1 + cfg["target_pct"] / 100), 2)),
                int(payload.get("planned_hold_days") or cfg["default_hold_days"]),
                payload.get("buy_reason", ""),
                int(payload.get("emotion_score") or 3),
                0.0,
                market_level,
                validation_batch,
                now,
                now,
            ),
        )
        tid = cur.lastrowid
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (tid,)).fetchone()
        if key:
            conn.execute("INSERT INTO trade_requests VALUES(?,?,?,?)",(key,fingerprint,tid,warning))
        if account_type == "real":
            conn.execute("""INSERT OR IGNORE INTO watchlist(code,name,status,added_at,updated_at)
                            VALUES (?,?,'holding',?,?)""", (code,name,now,now))
            if warning:
                conn.execute("UPDATE trades SET buy_reason=? WHERE id=?",(warning+" "+str(row["buy_reason"]),tid))
                row = conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
        ledger.record_buy(conn,row,payload)
        if account_type=="real" and payload.get("signal_id"):
            conn.execute("""UPDATE opportunity_events SET cash_released=1 WHERE signal_id=? AND trade_date=? AND code=?
            AND cash_released=0 AND shares<=?""",(payload["signal_id"],buy_date,code,shares))
    return dict(row,budget_warning=warning)


def update_trade_peak_price(trade_id: int, observed_price: float) -> float:
    """仅记录建仓后经核验的盘中/后续最高价（单调递增），防止买入日买前冲高污染 +6% 移动止盈"""
    p = float(observed_price or 0.0)
    if p <= 0:
        return 0.0
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        row = conn.execute("SELECT peak_price FROM trades WHERE id = ? AND status = 'open'", (trade_id,)).fetchone()
        if not row:
            return 0.0
        cur_peak = float(row["peak_price"] or 0.0)
        if p > cur_peak:
            conn.execute("UPDATE trades SET peak_price = ?, updated_at = ? WHERE id = ?", (round(p, 2), now, trade_id))
            return round(p, 2)
        return cur_peak


def close_trade(trade_id: int, payload: dict) -> dict | None:
    from . import ledger
    cfg=get_settings()["account"]
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("""SELECT t.*,f.account FROM trades t JOIN lots l ON t.id=l.trade_id
              JOIN current_fills f ON f.id=l.buy_id WHERE t.id=?""",(trade_id,)).fetchone()
        if not row: return None
        if row["status"]!="open":raise ValueError("该笔交易已平仓，不可重复平仓")
        p=dict(payload,code=row["code"],account_id=row["account"],account_type=row["account_type"],shares=row["shares"])
        ledger.sell(conn,p,cfg,commit=True,specific=trade_id)
        return dict(conn.execute("SELECT * FROM trades WHERE id=?",(trade_id,)).fetchone())


def update_trade_note(trade_id: int, payload: dict) -> dict | None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for k in ("soft_stop","hard_stop","target_price"):
        if k in payload:
            valid_price(payload[k])
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
        if not row:
            return None
        if any(k in payload for k in ("soft_stop","hard_stop","target_price")) and row["status"] != "open":
            raise ValueError("已平仓，无法修改风控")
        conn.execute(
            """
            UPDATE trades SET soft_stop=?, hard_stop=?, target_price=?,
                planned_hold_days=?, buy_reason=?, review_note=?, updated_at=?
            WHERE id=?
            """,
            (
                float(payload.get("soft_stop", row["soft_stop"])),
                float(payload.get("hard_stop", row["hard_stop"])),
                float(payload.get("target_price", row["target_price"])),
                int(payload.get("planned_hold_days", row["planned_hold_days"])),
                payload.get("buy_reason", row["buy_reason"]),
                payload.get("review_note", row["review_note"]),
                now,
                trade_id,
            ),
        )
        from . import ledger
        updated=dict(conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone())
        ledger.audit(conn,"保护计划与备注",dict(row),updated)
        return updated


def delete_trade(trade_id: int) -> bool:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        row = conn.execute("SELECT id, code, account_type FROM trades WHERE id = ?", (trade_id,)).fetchone()
        if not row:
            return False
        from . import ledger
        ledger.retire_legacy(conn,trade_id)
        cur = conn.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
        if cur.rowcount > 0 and (row["account_type"] or "real") == "real":
            _reconcile_watchlist_holdings_conn(conn, now)
        return cur.rowcount > 0


def add_alert(code: str, name: str, alert_type: str, title: str, message: str, trigger_price: float = 0.0) -> dict:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO alerts (code, name, alert_type, title, message, trigger_price, is_read, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (str(code).zfill(6), name, alert_type, title, message, float(trigger_price), now),
        )
        row = conn.execute("SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def list_alerts(limit=50, after=None):
    with get_conn() as conn:
        if after is None:
            rows = conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM alerts WHERE id>? ORDER BY id LIMIT ?", (after,limit)).fetchall()
        return [dict(r) for r in rows]


def unread_count():
    with get_conn() as conn:
        return conn.execute("SELECT count(*) FROM alerts WHERE is_read=0").fetchone()[0]


def mark_alerts_read(ids):
    with get_conn() as conn:
        conn.executemany("UPDATE alerts SET is_read=1 WHERE id=?", [(int(i),) for i in ids])


def save_scan_history(strategy_id: str, strategy_name: str, scan_date: str, market_light: str, results: list):
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO scan_history (strategy_id, strategy_name, scan_date, market_light, result_count, results_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (strategy_id, strategy_name, scan_date, market_light, len(results), json.dumps(results, ensure_ascii=False), now),
        )


def get_latest_scan(strategy_id: str | None = None) -> dict | None:
    with get_conn() as conn:
        if strategy_id:
            r = conn.execute(
                "SELECT * FROM scan_history WHERE strategy_id = ? ORDER BY id DESC LIMIT 1", (strategy_id,)
            ).fetchone()
        else:
            r = conn.execute("SELECT * FROM scan_history ORDER BY id DESC LIMIT 1").fetchone()
        if not r:
            return None
        d = dict(r)
        d["results"] = json.loads(d.pop("results_json"))
        return d


def update_latest_scan_risks(risk_map: dict, strategy_id: str | None = None) -> bool:
    """将批量公告排雷结果回写到最近一次选股记录中，使「今日作战台」与「策略选股」完全同步"""
    if not risk_map:
        return False
    with get_conn() as conn:
        if strategy_id:
            r = conn.execute(
                "SELECT id, results_json FROM scan_history WHERE strategy_id = ? ORDER BY id DESC LIMIT 1",
                (strategy_id,),
            ).fetchone()
        else:
            r = conn.execute("SELECT id, results_json FROM scan_history ORDER BY id DESC LIMIT 1").fetchone()
        if not r:
            return False
        results = json.loads(r["results_json"])
        changed = False
        for item in results:
            c = str(item.get("code") or "").zfill(6)
            if c in risk_map:
                item["risk"] = risk_map[c]
                changed = True
        if changed:
            conn.execute(
                "UPDATE scan_history SET results_json = ? WHERE id = ?",
                (json.dumps(results, ensure_ascii=False), r["id"]),
            )
        return changed


REDACTED_PLACEHOLDER = "[REDACTED]"


def _redact_settings_secrets(settings_obj: dict) -> dict:
    """导出备份时默认剥离所有密钥、Webhook、邮箱授权码和收发邮箱地址"""
    s = json.loads(json.dumps(settings_obj))
    notify = s.get("notify")
    if isinstance(notify, dict):
        for k in ("feishu_webhook", "feishu_secret", "dingtalk_webhook", "dingtalk_secret"):
            if k in notify:
                notify[k] = ""
        email = notify.get("email")
        if isinstance(email, dict):
            for k in ("sender", "auth_code", "receiver"):
                if k in email:
                    email[k] = ""
    ai_cfg = s.get("ai")
    if isinstance(ai_cfg, dict):
        for k in ("api_key", "gemini_api_key"):
            if k in ai_cfg:
                ai_cfg[k] = ""
    return s


def _preserve_local_secrets(current_settings: dict, incoming_settings: dict) -> dict:
    """从脱敏备份恢复设置时，若导入字段为空或占位符，严禁清空现有本机凭据"""
    merged = _deep_merge(current_settings, incoming_settings)
    cur_n = current_settings.get("notify") or {}
    inc_n = incoming_settings.get("notify") or {}
    out_n = merged.get("notify") or {}
    for k in ("feishu_webhook", "feishu_secret", "dingtalk_webhook", "dingtalk_secret"):
        v = str(inc_n.get(k) or "").strip()
        if (not v or v == REDACTED_PLACEHOLDER) and cur_n.get(k):
            out_n[k] = cur_n[k]
    cur_e = cur_n.get("email") or {}
    inc_e = inc_n.get("email") or {}
    out_e = out_n.get("email") or {}
    for k in ("sender", "auth_code", "receiver"):
        v = str(inc_e.get(k) or "").strip()
        if (not v or v == REDACTED_PLACEHOLDER) and cur_e.get(k):
            out_e[k] = cur_e[k]

    cur_ai = current_settings.get("ai") or {}
    inc_ai = incoming_settings.get("ai") or {}
    out_ai = merged.get("ai") or {}
    for k in ("api_key", "gemini_api_key"):
        v = str(inc_ai.get(k) or "").strip()
        if (not v or v == REDACTED_PLACEHOLDER) and cur_ai.get(k):
            out_ai[k] = cur_ai[k]
    return merged


def export_backup(include_secrets: bool = False) -> dict:
    raw_settings = get_settings()
    settings_out = raw_settings if include_secrets else _redact_settings_secrets(raw_settings)
    return {
        "exported_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.8.0",
        "secrets_redacted": not include_secrets,
        "settings": settings_out,
        "strategies": list_strategies(),
        "watchlist": list_watchlist(),
        "trades": list_trades(),
        "alerts": list_alerts(200),
        "backup_kind": "json_partial",
        "includes_fills": False,
        "includes_cashflows": False,
        "full_backup": False,
    }


def import_backup(data: dict, legacy_account_type: str | None = None) -> dict:
    """全量单事务原子恢复：先做完整结构与字段校验，再在单一事务内写入，任一失败全量回滚。
    - 脱敏备份恢复绝不清空本机现有密钥/授权码/Webhook。
    - 严格区分省略 'trades' 键（保留现有交易）与显式 'trades': []（清空两本账本并清理自选 holding）。
    - 缺少 account_type 的旧交易不可静默归为实盘，必须显式传入 legacy_account_type ('real' 或 'paper')。
    """
    if not isinstance(data, dict):
        raise ValueError("备份数据必须为 JSON 对象")

    if "settings" in data and not isinstance(data["settings"], dict):
        raise ValueError("settings 字段格式无效")
    if "strategies" in data and not isinstance(data["strategies"], list):
        raise ValueError("strategies 字段必须为列表")
    if "watchlist" in data and not isinstance(data["watchlist"], list):
        raise ValueError("watchlist 字段必须为列表")
    if "trades" in data and not isinstance(data["trades"], list):
        raise ValueError("trades 字段必须为列表")

    # Pre-validate strategies, watchlist, and trades completely BEFORE touching the database
    validated_strategies = []
    if "strategies" in data:
        for idx, st in enumerate(data["strategies"]):
            if not isinstance(st, dict) or not st.get("name"):
                raise ValueError(f"strategies[{idx}] 缺少有效策略名称")
            validated_strategies.append(st)

    validated_watchlist = []
    if "watchlist" in data:
        for idx, w in enumerate(data["watchlist"]):
            if not isinstance(w, dict) or not str(w.get("code") or "").strip():
                raise ValueError(f"watchlist[{idx}] 缺少有效股票代码")
            valid_code(w.get("code"))
            validated_watchlist.append(w)

    validated_trades = None
    if "trades" in data:
        validated_trades = []
        for idx, t in enumerate(data["trades"]):
            if not isinstance(t, dict):
                raise ValueError(f"trades[{idx}] 格式无效")
            raw_code = str(t.get("code") or "").strip()
            valid_code(raw_code)
            bp = valid_price(t.get("buy_price"))
            if not re.fullmatch(r"[1-9][0-9]{0,8}", str(t.get("shares"))):
                raise ValueError("备份内股数无效")
            sh = int(t["shares"])
            raw_acct = str(t.get("account_type") or "").strip().lower()
            if raw_acct in ("real", "paper"):
                acct_type = raw_acct
            elif legacy_account_type in ("real", "paper"):
                acct_type = legacy_account_type
            else:
                raise ValueError(
                    f"trades[{idx}]({raw_code}) 缺少账本标记(account_type)，旧版记录不会静默归入实盘，请先明确选择目标账本（real 或 paper）"
                )
            validated_trades.append((t, raw_code.zfill(6), acct_type, bp, sh))

    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    current_settings = get_settings()

    with get_conn() as conn:
        if "settings" in data:
            merged_settings = _preserve_local_secrets(current_settings, data["settings"])
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                ("app_settings", json.dumps(merged_settings, ensure_ascii=False), now),
            )

        if "strategies" in data:
            for st in validated_strategies:
                sid = str(st.get("id") or f"custom_{int(dt.datetime.now().timestamp())}")
                existing = conn.execute("SELECT is_builtin, engine_type FROM strategies WHERE id = ?", (sid,)).fetchone()
                is_builtin = 1 if (existing and existing["is_builtin"]) else (1 if sid in BUILTIN_STRATEGY_IDS else 0)
                et = str(st.get("engine_type") or "").strip()
                if is_builtin:
                    engine_type = sid
                elif et in BUILTIN_STRATEGY_IDS or et == "generic":
                    engine_type = et
                elif existing:
                    engine_type = existing["engine_type"] or "generic"
                else:
                    engine_type = "generic"
                conn.execute(
                    """
                    INSERT OR REPLACE INTO strategies (id, name, tag, author, summary, is_builtin, engine_type, params_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        st.get("name", "自定义策略"),
                        st.get("tag", "自定义"),
                        st.get("author", "我的自定义"),
                        st.get("summary", ""),
                        is_builtin,
                        engine_type,
                        json.dumps(st.get("params", {}), ensure_ascii=False),
                        now,
                    ),
                )

        if "watchlist" in data:
            conn.execute("DELETE FROM watchlist")
            for w in validated_watchlist:
                c = str(w["code"]).zfill(6)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO watchlist (
                        code, name, status, strategy_id, sector,
                        support_price, resistance_price, buy_plan_price,
                        soft_stop_price, hard_stop_price, target_price,
                        plan_schema_version, note, added_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        c,
                        w.get("name", c),
                        w.get("status", "watch"),
                        w.get("strategy_id", ""),
                        w.get("sector", ""),
                        float(w.get("support_price") or 0),
                        float(w.get("resistance_price") or 0),
                        float(w.get("buy_plan_price") or 0),
                        float(w.get("soft_stop_price") or 0),
                        float(w.get("hard_stop_price") or 0),
                        float(w.get("target_price") or 0),
                        str(w.get("plan_schema_version") or ""),
                        w.get("note", ""),
                        w.get("added_at", now),
                        now,
                    ),
                )

        if validated_trades is not None:
            # A partial JSON export cannot establish whether cash flows are complete.
            row = conn.execute("SELECT value_json FROM settings WHERE key='app_settings'").fetchone()
            restored = json.loads(row["value_json"])
            restored.setdefault("account",{})["ledger_complete"] = False
            conn.execute("UPDATE settings SET value_json=? WHERE key='app_settings'",
                         (json.dumps(restored,ensure_ascii=False),))
            from . import ledger
            ledger.retire_legacy(conn)
            conn.execute("DELETE FROM trades")
            for t, c, acct_type, bp, sh in validated_trades:
                conn.execute(
                    """
                    INSERT INTO trades (
                        code, name, status, account_type, strategy_id, strategy_name,
                        buy_date, buy_price, shares, buy_fee,
                        soft_stop, hard_stop, target_price, planned_hold_days,
                        buy_reason, emotion_score, sell_date, sell_price, sell_fee,
                        sell_reason, net_pnl, net_pnl_pct, review_note,
                        peak_price, market_level, validation_batch,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        c,
                        t.get("name", ""),
                        t.get("status", "open"),
                        acct_type,
                        t.get("strategy_id", ""),
                        t.get("strategy_name", ""),
                        t.get("buy_date", dt.date.today().strftime("%Y-%m-%d")),
                        bp,
                        sh,
                        float(t.get("buy_fee", 0)),
                        float(t.get("soft_stop", 0)),
                        float(t.get("hard_stop", 0)),
                        float(t.get("target_price", 0)),
                        int(t.get("planned_hold_days", 5)),
                        t.get("buy_reason", ""),
                        int(t.get("emotion_score", 3)),
                        t.get("sell_date", ""),
                        float(t.get("sell_price", 0)),
                        float(t.get("sell_fee", 0)),
                        t.get("sell_reason", ""),
                        float(t.get("net_pnl", 0)),
                        float(t.get("net_pnl_pct", 0)),
                        t.get("review_note", ""),
                        float(t.get("peak_price", 0)),
                        str(t.get("market_level") or ""),
                        str(t.get("validation_batch") or ""),
                        t.get("created_at", now),
                        now,
                    ),
                )

        if validated_trades is not None:
            ledger.migrate(conn)
        # Ensure watchlist holding states stay strictly consistent with restored real open trades
        _reconcile_watchlist_holdings_conn(conn, now)

    return {
        "ok": True,
        "imported_at": now,
        "trades_replaced": validated_trades is not None,
        "trades_count": len(validated_trades) if validated_trades is not None else None,
    }


# ---------------- v1.7 盘中作废记录、原子额度占位与资金互斥辅助 ----------------
def record_daily_void(
    trade_date: str,
    code: str,
    reason: str,
    *,
    source: str = "all",
    invalid_price: float = 0.0,
    triggered_price: float = 0.0,
    triggered_at: str = "",
) -> None:
    c = str(code).zfill(6)
    ts = triggered_at or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO daily_voids (
                trade_date, code, source, reason, invalid_price, triggered_price, triggered_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (trade_date, c, source, reason, float(invalid_price or 0), float(triggered_price or 0), ts),
        )


def list_daily_voids(trade_date: str, code: str | None = None) -> list[dict]:
    with get_conn() as conn:
        if code:
            rows = conn.execute(
                "SELECT * FROM daily_voids WHERE trade_date = ? AND code = ? ORDER BY triggered_at ASC",
                (trade_date, str(code).zfill(6)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM daily_voids WHERE trade_date = ? ORDER BY triggered_at ASC",
                (trade_date,),
            ).fetchall()
        return [dict(r) for r in rows]


def is_code_voided_today(trade_date: str, code: str, reasons: tuple[str, ...] | None = None) -> dict | None:
    rows = list_daily_voids(trade_date, code)
    for r in rows:
        if reasons is None or r["reason"] in reasons:
            return r
    return None


def get_quota_usage(trade_date: str, *, include_shadow: bool = False) -> dict:
    """统计当日新机会额度：
    - 默认仅计实盘动态推送占位（pending / sent / unknown 且 delivery_status 为 pending/platform_accepted/unknown）；
    - include_shadow=True 时另统计工程观察模式拟推送（shadow_ready）额度，便于 1 日实网演练验证 2+1/1+2/0+2，且不污染实盘额度；
    - occupied_codes 额外包含手动星标已进入发送或已提醒（watchlist_sending / watchlist_notified / source='watchlist' & unknown）的代码，但绝不占用动态额度。
    """
    with get_conn() as conn:
        live_rows = conn.execute(
            """
            SELECT code, session_bucket, status, delivery_status, source
            FROM opportunity_events
            WHERE trade_date = ?
              AND COALESCE(source, 'dynamic') != 'watchlist'
              AND status IN ('pending', 'sent', 'unknown')
              AND delivery_status IN ('pending', 'platform_accepted', 'unknown')
            """,
            (trade_date,),
        ).fetchall()
        shadow_rows = conn.execute(
            """
            SELECT code, session_bucket, status, delivery_status, source
            FROM opportunity_events
            WHERE trade_date = ?
              AND COALESCE(source, 'dynamic') != 'watchlist'
              AND status = 'shadow_ready'
            """,
            (trade_date,),
        ).fetchall()
        wl_rows = conn.execute(
            """
            SELECT code
            FROM opportunity_events
            WHERE trade_date = ?
              AND source = 'watchlist'
              AND status IN ('watchlist_sending', 'watchlist_notified', 'unknown', 'local_only')
            """,
            (trade_date,),
        ).fetchall()
        obs_rows = conn.execute(
            """
            SELECT code, session_bucket, status
            FROM opportunity_events
            WHERE trade_date = ?
              AND status IN (
                'countertrend_shadow', 'countertrend_local', 'countertrend_pending',
                'countertrend_sent', 'countertrend_unknown',
                'pattern_obs_shadow', 'pattern_obs_local', 'pattern_obs_sent'
              )
            """,
            (trade_date,),
        ).fetchall()
    rows = list(live_rows) + (list(shadow_rows) if include_shadow else [])
    morning = sum(1 for r in rows if r["session_bucket"] == "morning")
    afternoon = sum(1 for r in rows if r["session_bucket"] == "afternoon")
    codes = sorted({r["code"] for r in rows} | {r["code"] for r in wl_rows})
    return {
        "trade_date": trade_date,
        "total_used": len(rows),
        "morning_used": morning,
        "afternoon_used": afternoon,
        "occupied_codes": codes,
        "live_total_used": len(live_rows),
        "live_morning_used": sum(1 for r in live_rows if r["session_bucket"] == "morning"),
        "live_afternoon_used": sum(1 for r in live_rows if r["session_bucket"] == "afternoon"),
        "shadow_total_used": len(shadow_rows),
        "shadow_morning_used": sum(1 for r in shadow_rows if r["session_bucket"] == "morning"),
        "shadow_afternoon_used": sum(1 for r in shadow_rows if r["session_bucket"] == "afternoon"),
        "observation_used": len(obs_rows),
        "observation_codes": sorted({r["code"] for r in obs_rows}),
    }


def get_active_reserved_cash(trade_date: str, *, include_shadow: bool = False) -> tuple[float, list[dict]]:
    """返回当日未释放的已推送/待发实盘机会计划资金占位总额（防同一笔钱同时推两只股票）。
    include_shadow=True 时同时计入 shadow_ready，用于工程观察模式演练资金互斥。
    注意：红灯逆势观察(countertrend_*)与形态观察(pattern_obs_*)绝不计入正式资金占位。
    """
    statuses = ("pending", "sent", "unknown", "shadow_ready") if include_shadow else ("pending", "sent", "unknown")
    placeholders = ",".join("?" for _ in statuses)
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT signal_id, code, name, reserved_cash, buy_price, shares, status, created_at
            FROM opportunity_events
            WHERE trade_date = ?
              AND cash_released = 0
              AND reserved_cash > 0
              AND status IN ({placeholders})
            ORDER BY id ASC
            """,
            (trade_date, *statuses),
        ).fetchall()
    items = [dict(r) for r in rows]
    total = round(sum(float(x["reserved_cash"] or 0.0) for x in items), 2)
    return total, items


def reserve_opportunity_event(
    event: dict,
    *,
    consume_quota: bool = True,
    shadow_mode: bool = False,
    check_cash_mutex: bool = True,
    check_per_code_dedup: bool | None = None,
    observation_mode: bool = False,
) -> dict:
    """在单一短写事务（BEGIN IMMEDIATE）中原子校验并落盘机会事件（绝不把网络调用放入事务）。
    1. 当 observation_mode=True（红灯逆势观察或低级形态观察）：
       - 强制不占正式额度、不占正式资金（reserved_cash=0, cash_released=1）；
       - 使用独立观察配额（默认每日 obs_daily_max_alerts=6）与观察层单股去重，绝不阻断变灯后的正式重检与正式入场！
    2. 当 consume_quota=True 或 check_per_code_dedup=True（含手动星标发送前原子占位）时，在同一写事务内原子核验同交易日、同代码唯一占位，
       彻底消除「星标发送中 vs 动态终审」并发双发窗口；
    3. 当 consume_quota=True（仅正式动态机会）时，原子核验：
       - 上午 ≤ morning_max_alerts (默认2)、下午 ≤ afternoon_max_alerts (默认2)、全天 ≤ daily_max_alerts (默认3)；
       - 当 check_cash_mutex=True 且 reserved_cash > 0 时，原子核对实时持仓市值、单股/总仓上限与未释放共享资金占位。
    """
    settings = get_settings()
    cfg = settings.get("discovery", {})
    acct_cfg = settings.get("account", {})
    max_daily = int(cfg.get("daily_max_alerts", 3))
    max_morning = int(cfg.get("morning_max_alerts", 2))
    max_afternoon = int(cfg.get("afternoon_max_alerts", 2))
    # Chapter 2.2: 0 = unlimited observation alerts (default); >0 enforces user-selected cap while STILL recording overflow!
    obs_daily_max = int(cfg.get("obs_daily_max_alerts", 0))

    trade_date = str(event["trade_date"])
    code = str(event["code"]).zfill(6)
    bucket = str(event.get("session_bucket") or "morning")
    now = event.get("created_at") or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if observation_mode:
        consume_quota = False
        check_cash_mutex = False
        need_cash = 0.0
        event = dict(event, reserved_cash=0.0, cash_released=1)
    else:
        need_cash = float(event.get("reserved_cash") or 0.0)
    buy_amt = float(event.get("buy_amt") or 0.0)
    enforced_dedup = consume_quota if check_per_code_dedup is None else bool(check_per_code_dedup)

    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if event.get("plan_id"):
            active = conn.execute("""SELECT 1 FROM active_discovery_plans WHERE trade_date=? AND code=?
                        AND plan_id=? AND status='active' AND NOT EXISTS
                        (SELECT 1 FROM daily_voids WHERE trade_date=? AND code=?)""",
                        (trade_date, code, event["plan_id"], trade_date, code)).fetchone()
            if not active:
                return {"ok":False, "reason":"voided", "message":"计划已作废或被替换"}
        if observation_mode:
            from .model_config import ALERT_STAGE_RANKS
            obs_rows = conn.execute(
                """
                SELECT code, status, payload_json FROM opportunity_events
                WHERE trade_date = ?
                  AND status IN (
                    'countertrend_shadow', 'countertrend_local', 'countertrend_pending',
                    'countertrend_sent', 'countertrend_unknown',
                    'pattern_obs_shadow', 'pattern_obs_local', 'pattern_obs_sent',
                    'window_obs_local', 'window_obs_sent'
                  )
                ORDER BY id ASC
                """,
                (trade_date,),
            ).fetchall()
            ev_payload_dict = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            new_stage = str(event.get("event_stage") or ev_payload_dict.get("event_stage") or "red_countertrend")
            new_rank = int(ALERT_STAGE_RANKS.get(new_stage, 40))

            # Chapter 2.3: Same-stage dedup, but state escalation (higher rank) or re-arming after voided is ALLOWED!
            same_code_rows = [r for r in obs_rows if r["code"] == code]
            # v1.10.5 §5.2: an independent, debounced research cycle (left the watch zone and came back) is scoped by
            # its explicit research_cycle id. Only OBSERVATION rows carrying the same marker are compared; formal
            # quota / cash / per-code formal dedup are never reached from observation_mode.
            new_cycle_marker = ev_payload_dict.get("research_cycle")
            if new_cycle_marker is not None:
                def _row_cycle(r):
                    try:
                        return json.loads(r["payload_json"] or "{}").get("research_cycle")
                    except Exception:
                        return None
                same_code_rows = [r for r in same_code_rows if _row_cycle(r) in (None, new_cycle_marker)
                                  and not (_row_cycle(r) is None and int(new_cycle_marker) > 1)]
            if same_code_rows:
                last_stage = ""
                last_rank = 0
                for r in same_code_rows:
                    try:
                        pj = json.loads(r["payload_json"] or "{}")
                        st_s = str(pj.get("event_stage") or "red_countertrend")
                        st_r = int(ALERT_STAGE_RANKS.get(st_s, 40))
                    except Exception:
                        st_s, st_r = "red_countertrend", 40
                    if st_s == "voided":
                        # Condition voided resets prior cycle so a fresh valid re-signal can fire!
                        last_stage, last_rank = "voided", 0
                    elif st_r >= last_rank:
                        last_stage, last_rank = st_s, st_r
                if new_stage != "voided" and new_rank <= last_rank:
                    return {
                        "ok": False,
                        "reason": "obs_per_code_dedup",
                        "message": f"{code} 今日已发过同级或更高级观察提醒({last_stage})，观察通道去重跳过",
                    }

            obs_distinct_codes = {r["code"] for r in obs_rows}
            if obs_daily_max > 0 and code not in obs_distinct_codes and len(obs_distinct_codes) >= obs_daily_max and new_stage != "voided":
                # Chapter 2.2: Overflow candidates MUST still be recorded in dynamic list & logs!
                ov_sig = str(event.get("signal_id") or f"{trade_date}:{code}:obs_overflow") + ":ov"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO opportunity_events (
                        signal_id, trade_date, code, name, strategy_id, source, session_bucket,
                        status, delivery_status, buy_price, max_buy_price, soft_stop, hard_stop,
                        target_price, invalid_price, shares, hard_net_loss, target_net_profit,
                        exact_rr, buy_amt, reserved_cash, cash_released, market_prev_light,
                        market_today_light, idx_quote_time, stk_quote_time, ann_checked_at,
                        reason_text, reject_reason, payload_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'obs_quota_overflow', 'none', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ov_sig, trade_date, code, str(event.get("name") or code),
                        str(event.get("strategy_id") or ""), str(event.get("source") or "dynamic"), bucket,
                        float(event.get("buy_price") or 0.0), float(event.get("max_buy_price") or 0.0),
                        float(event.get("soft_stop") or 0.0), float(event.get("hard_stop") or 0.0),
                        float(event.get("target_price") or 0.0), float(event.get("invalid_price") or 0.0),
                        int(event.get("shares") or 0), float(event.get("hard_net_loss") or 0.0),
                        float(event.get("target_net_profit") or 0.0), float(event.get("exact_rr") or 0.0),
                        buy_amt, str(event.get("market_prev_light") or ""), str(event.get("market_today_light") or ""),
                        str(event.get("idx_quote_time") or ""), str(event.get("stk_quote_time") or ""),
                        str(event.get("ann_checked_at") or ""), str(event.get("reason_text") or ""),
                        f"已达用户设定观察提醒上限({obs_daily_max}只)，保留在动态列表供查看",
                        json.dumps(ev_payload_dict, ensure_ascii=False), now, now,
                    ),
                )
                return {
                    "ok": False,
                    "reason": "obs_quota_full",
                    "overflow_recorded": True,
                    "message": f"今日观察提醒配额({obs_daily_max}只)已满，候选已记入动态列表（不影响正式额度）",
                }
        elif enforced_dedup or consume_quota:
            if shadow_mode:
                rows = conn.execute(
                    """
                    SELECT code, session_bucket, source, status
                    FROM opportunity_events
                    WHERE trade_date = ?
                      AND (
                        status = 'shadow_ready'
                        OR (status IN ('pending', 'sent', 'unknown') AND delivery_status IN ('pending', 'platform_accepted', 'unknown'))
                      )
                    """,
                    (trade_date,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT code, session_bucket, source, status
                    FROM opportunity_events
                    WHERE trade_date = ?
                      AND status IN ('pending', 'sent', 'unknown')
                      AND delivery_status IN ('pending', 'platform_accepted', 'unknown')
                    """,
                    (trade_date,),
                ).fetchall()

            # Atomic per-code daily dedup across BOTH dynamic opportunities AND watchlist sending/notified/unknown!
            if any(r["code"] == code for r in rows):
                return {"ok": False, "reason": "per_code_daily_limit", "message": f"{code} 今日已占用过 1 次提醒占位（动态/星标原子互斥）"}

            wl_dup = conn.execute(
                """
                SELECT status FROM opportunity_events
                WHERE trade_date = ? AND code = ? AND source = 'watchlist'
                  AND status IN ('watchlist_sending', 'watchlist_notified', 'unknown', 'local_only')
                LIMIT 1
                """,
                (trade_date, code),
            ).fetchone()
            if wl_dup:
                return {"ok": False, "reason": "per_code_daily_limit", "message": f"{code} 今日已由手动星标占用或触发买点提醒({wl_dup['status']})，原子去重跳过"}

        if consume_quota:
            dyn_rows = [r for r in rows if (r["source"] or "dynamic") != "watchlist"]
            if len(dyn_rows) >= max_daily:
                return {"ok": False, "reason": "daily_quota_full", "message": f"今日全天新机会额度({max_daily}只)已用满"}
            if bucket == "morning" and sum(1 for r in dyn_rows if r["session_bucket"] == "morning") >= max_morning:
                return {"ok": False, "reason": "morning_quota_full", "message": f"上午新机会额度({max_morning}只)已用满（保留名额给下午）"}
            if bucket == "afternoon" and sum(1 for r in dyn_rows if r["session_bucket"] == "afternoon") >= max_afternoon:
                return {"ok": False, "reason": "afternoon_quota_full", "message": f"下午新机会额度({max_afternoon}只)已用满"}

            # Atomic cash & position-cap mutex inside the SAME BEGIN IMMEDIATE transaction!
            if check_cash_mutex and need_cash > 0:
                total_asset = float(acct_cfg.get("total_asset", 7700.0))
                max_single_pct = float(acct_cfg.get("max_single_pos_pct", 40.0)) / 100.0
                max_total_pct = float(acct_cfg.get("max_total_pos_pct", 80.0)) / 100.0

                open_real = conn.execute(
                    "SELECT code, buy_price, shares FROM trades WHERE status = 'open' AND COALESCE(account_type, 'real') = 'real'"
                ).fetchall()
                used_mv = round(sum(float(t["buy_price"]) * int(t["shares"]) for t in open_real), 2)
                same_code_mv = round(
                    sum(float(t["buy_price"]) * int(t["shares"]) for t in open_real if str(t["code"]).zfill(6) == code),
                    2,
                )

                cash_statuses = ("pending", "sent", "unknown", "shadow_ready") if shadow_mode else ("pending", "sent", "unknown")
                ph = ",".join("?" for _ in cash_statuses)
                res_rows = conn.execute(
                    f"""
                    SELECT reserved_cash, buy_amt, code
                    FROM opportunity_events
                    WHERE trade_date = ?
                      AND cash_released = 0
                      AND reserved_cash > 0
                      AND status IN ({ph})
                    """,
                    (trade_date, *cash_statuses),
                ).fetchall()
                already_reserved = round(sum(float(r["reserved_cash"] or 0.0) for r in res_rows), 2)
                reserved_mv_total = round(sum(float(r["buy_amt"] or 0.0) for r in res_rows), 2)
                reserved_mv_same = round(
                    sum(float(r["buy_amt"] or 0.0) for r in res_rows if str(r["code"]).zfill(6) == code),
                    2,
                )

                base_cash = real_cash_limit(acct_cfg, conn)
                eff_cash = max(0.0, round(base_cash - already_reserved, 2))
                single_mv_cap = max(0.0, round(total_asset * max_single_pct - same_code_mv - reserved_mv_same, 2))
                total_mv_cap = max(0.0, round(total_asset * max_total_pct - used_mv - reserved_mv_total, 2))

                if buy_amt > 0 and (buy_amt > single_mv_cap + 0.005 or buy_amt > total_mv_cap + 0.005):
                    return {
                        "ok": False,
                        "reason": "cash_conflict_standby" if already_reserved > 0 else "position_cap_exceeded",
                        "reserved_cash": already_reserved,
                        "eff_cash": eff_cash,
                        "need_cash": need_cash,
                        "message": f"仓位上限互斥：本计划需市值 {buy_amt:.2f} 元，扣除持仓与已占位后单股上限剩余 {single_mv_cap:.2f} 元、总仓上限剩余 {total_mv_cap:.2f} 元",
                    }
                if need_cash > eff_cash + 0.005:
                    reason_code = "cash_conflict_standby" if already_reserved > 0 else "insufficient_cash"
                    return {
                        "ok": False,
                        "reason": reason_code,
                        "reserved_cash": already_reserved,
                        "eff_cash": eff_cash,
                        "need_cash": need_cash,
                        "message": f"共享可用资金互斥：本计划需 {need_cash:.2f} 元，今日未放弃候选已占位 {already_reserved:.2f} 元，剩余可用约 {eff_cash:.2f} 元；暂列为互斥备选，不推送手机。",
                    }

        conn.execute(
            """
            INSERT INTO opportunity_events (
                signal_id, trade_date, code, name, strategy_id, source, session_bucket,
                status, delivery_status, buy_price, max_buy_price, soft_stop, hard_stop,
                target_price, invalid_price, shares, hard_net_loss, target_net_profit,
                exact_rr, buy_amt, reserved_cash, cash_released, market_prev_light,
                market_today_light, idx_quote_time, stk_quote_time, ann_checked_at,
                reason_text, reject_reason, payload_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(signal_id) DO UPDATE SET
                status = excluded.status,
                delivery_status = excluded.delivery_status,
                reject_reason = excluded.reject_reason,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                str(event["signal_id"]),
                trade_date,
                code,
                str(event.get("name") or code),
                str(event.get("strategy_id") or ""),
                str(event.get("source") or "dynamic"),
                bucket,
                str(event.get("status") or ("shadow_ready" if shadow_mode else ("pending" if consume_quota else "observed"))),
                str(event.get("delivery_status") or ("shadow" if shadow_mode else ("pending" if consume_quota else "none"))),
                float(event.get("buy_price") or 0.0),
                float(event.get("max_buy_price") or 0.0),
                float(event.get("soft_stop") or 0.0),
                float(event.get("hard_stop") or 0.0),
                float(event.get("target_price") or 0.0),
                float(event.get("invalid_price") or 0.0),
                int(event.get("shares") or 0),
                float(event.get("hard_net_loss") or 0.0),
                float(event.get("target_net_profit") or 0.0),
                float(event.get("exact_rr") or 0.0),
                buy_amt,
                need_cash,
                int(event.get("cash_released") or 0),
                str(event.get("market_prev_light") or ""),
                str(event.get("market_today_light") or ""),
                str(event.get("idx_quote_time") or ""),
                str(event.get("stk_quote_time") or ""),
                str(event.get("ann_checked_at") or ""),
                str(event.get("reason_text") or ""),
                str(event.get("reject_reason") or ""),
                json.dumps(event.get("payload") or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
    return {"ok": True, "signal_id": str(event["signal_id"])}


def update_opportunity_delivery(
    signal_id: str,
    *,
    status: str,
    delivery_status: str,
    reject_reason: str | None = None,
    release_cash: bool = False,
    payload_patch: dict | None = None,
) -> None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        new_payload_json = None
        if payload_patch:
            row = conn.execute("SELECT payload_json FROM opportunity_events WHERE signal_id = ?", (signal_id,)).fetchone()
            cur_p = {}
            if row and row["payload_json"]:
                try:
                    cur_p = json.loads(row["payload_json"])
                except Exception:
                    cur_p = {}
            cur_p.update(payload_patch)
            new_payload_json = json.dumps(cur_p, ensure_ascii=False)

        if reject_reason is not None and new_payload_json is not None:
            conn.execute(
                """
                UPDATE opportunity_events
                SET status = ?, delivery_status = ?, reject_reason = ?, payload_json = ?,
                    cash_released = CASE WHEN ? THEN 1 ELSE cash_released END,
                    updated_at = ?
                WHERE signal_id = ?
                """,
                (status, delivery_status, reject_reason, new_payload_json, 1 if release_cash else 0, now, signal_id),
            )
        elif reject_reason is not None:
            conn.execute(
                """
                UPDATE opportunity_events
                SET status = ?, delivery_status = ?, reject_reason = ?,
                    cash_released = CASE WHEN ? THEN 1 ELSE cash_released END,
                    updated_at = ?
                WHERE signal_id = ?
                """,
                (status, delivery_status, reject_reason, 1 if release_cash else 0, now, signal_id),
            )
        elif new_payload_json is not None:
            conn.execute(
                """
                UPDATE opportunity_events
                SET status = ?, delivery_status = ?, payload_json = ?,
                    cash_released = CASE WHEN ? THEN 1 ELSE cash_released END,
                    updated_at = ?
                WHERE signal_id = ?
                """,
                (status, delivery_status, new_payload_json, 1 if release_cash else 0, now, signal_id),
            )
        else:
            conn.execute(
                """
                UPDATE opportunity_events
                SET status = ?, delivery_status = ?,
                    cash_released = CASE WHEN ? THEN 1 ELSE cash_released END,
                    updated_at = ?
                WHERE signal_id = ?
                """,
                (status, delivery_status, 1 if release_cash else 0, now, signal_id),
            )


def dismiss_opportunity_event(signal_id: str, reason: str = "用户主动放弃该计划，释放资金占用") -> bool:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE opportunity_events
            SET cash_released = 1, reject_reason = CASE WHEN reject_reason = '' THEN ? ELSE reject_reason END,
                updated_at = ?
            WHERE signal_id = ?
            """,
            (reason, now, signal_id),
        )
        return cur.rowcount > 0


def list_opportunity_events(trade_date: str | None = None, limit: int = 80) -> list[dict]:
    with get_conn() as conn:
        if trade_date:
            rows = conn.execute(
                "SELECT * FROM opportunity_events WHERE trade_date = ? ORDER BY id DESC LIMIT ?",
                (trade_date, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM opportunity_events ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.pop("payload_json", "{}") or "{}")
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out


# ---------------- v1.7.1 持久化动态跟踪计划（生效时间、失效价与计划 ID 跨重启与午休保留） ----------------
def upsert_active_discovery_plan(
    trade_date: str,
    code: str,
    *,
    plan_id: str,
    strategy_id: str,
    effective_at: str,
    effective_hhmm: str,
    invalid_price: float,
    pattern_upper_bound: float = 0.0,
) -> dict:
    """首次建立动态追踪计划时固化生效时间与失效价，重启或再次命中时绝不覆盖原生效时间与原失效价"""
    c = str(code).zfill(6)
    now = effective_at or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM active_discovery_plans WHERE trade_date = ? AND code = ?",
            (trade_date, c),
        ).fetchone()
        if existing:
            return dict(existing)
        conn.execute(
            """
            INSERT INTO active_discovery_plans (
                trade_date, code, plan_id, strategy_id, effective_at, effective_hhmm,
                invalid_price, pattern_upper_bound, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                trade_date,
                c,
                plan_id,
                strategy_id,
                effective_at,
                effective_hhmm,
                float(invalid_price or 0.0),
                float(pattern_upper_bound or 0.0),
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM active_discovery_plans WHERE trade_date = ? AND code = ?",
            (trade_date, c),
        ).fetchone()
        return dict(row)


def get_active_discovery_plan(trade_date: str, code: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM active_discovery_plans WHERE trade_date = ? AND code = ?",
            (trade_date, str(code).zfill(6)),
        ).fetchone()
        return dict(row) if row else None


def list_active_discovery_plans(trade_date: str, status: str | None = None) -> list[dict]:
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM active_discovery_plans WHERE trade_date = ? AND status = ? ORDER BY created_at ASC",
                (trade_date, status),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM active_discovery_plans WHERE trade_date = ? ORDER BY created_at ASC",
                (trade_date,),
            ).fetchall()
        return [dict(r) for r in rows]


def update_active_discovery_plan_status(trade_date: str, code: str, status: str) -> None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "UPDATE active_discovery_plans SET status = ?, updated_at = ? WHERE trade_date = ? AND code = ?",
            (status, now, trade_date, str(code).zfill(6)),
        )


def update_active_discovery_plan_verified(trade_date: str, code: str, verified_through_hhmm: str) -> None:
    """仅向后推进已连续核验无破位的分钟水位（绝不倒退）"""
    if not verified_through_hhmm:
        return
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE active_discovery_plans
            SET verified_through_hhmm = CASE
                    WHEN COALESCE(verified_through_hhmm, '') = '' OR verified_through_hhmm < ? THEN ?
                    ELSE verified_through_hhmm
                END,
                updated_at = ?
            WHERE trade_date = ? AND code = ? AND status = 'active'
            """,
            (verified_through_hhmm, verified_through_hhmm, now, trade_date, str(code).zfill(6)),
        )



def void_plan(day, code, plan_id, price, stamp):
    """Close only the version that actually saw the breach, atomically with its daily veto."""
    with get_conn() as c:
        c.execute("BEGIN IMMEDIATE")
        plan = c.execute("SELECT * FROM active_discovery_plans WHERE trade_date=? AND code=? AND plan_id=?",
                         (day,code,plan_id)).fetchone()
        if not plan or stamp < plan["effective_at"]:
            return False
        c.execute("""INSERT OR IGNORE INTO daily_voids
                     (trade_date, code, source, reason, invalid_price, triggered_price, triggered_at)
                     VALUES (?, ?, 'dynamic', 'dynamic_post_effective_breach', ?, ?, ?)""",
                  (day, code, plan["invalid_price"], price, stamp))
        c.execute("UPDATE active_discovery_plans SET status='voided', updated_at=? WHERE trade_date=? AND code=? AND plan_id=?",
                  (stamp,day,code,plan_id))
        return True

