"""SQLite 本地存储层：策略模板、自选/重点盯盘池、实盘持仓与操盘日记、预警日志、全局设置与备份"""
import datetime as dt
import json
import os
import sqlite3
from contextlib import contextmanager

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORAGE_DIR = os.path.join(BASE_DIR, "storage")
DB_PATH = os.path.join(STORAGE_DIR, "workbench.db")

DEFAULT_SETTINGS = {
    "account": {
        "total_asset": 7700.0,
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
        "auto_scan_enabled": False,
        "auto_scan_time": "16:30",
        "scan_interval_days": 1,
        "intraday_poll_seconds": 30,
        "morning_guard_enabled": True,
        "auto_start_monitor": True,
        "near_alert_pct": 0.5,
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


def _deep_merge(base: dict, override: dict) -> dict:
    out = json.loads(json.dumps(base))
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


@contextmanager
def get_conn():
    os.makedirs(STORAGE_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.executescript(
            """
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
            """
        )
        # Safe backwards-compatible migration for existing SQLite databases
        trade_cols = [r["name"] for r in conn.execute("PRAGMA table_info(trades)").fetchall()]
        if "account_type" not in trade_cols:
            conn.execute("ALTER TABLE trades ADD COLUMN account_type TEXT NOT NULL DEFAULT 'real'")

        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # Seed default settings if missing
        cur = conn.execute("SELECT value_json FROM settings WHERE key = 'app_settings'")
        row = cur.fetchone()
        if not row:
            conn.execute(
                "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                ("app_settings", json.dumps(DEFAULT_SETTINGS, ensure_ascii=False), now),
            )

        # Seed builtin strategies if missing; refresh tag/summary on upgrade without overwriting user params
        for st in BUILTIN_STRATEGIES:
            exists = conn.execute("SELECT 1 FROM strategies WHERE id = ?", (st["id"],)).fetchone()
            if not exists:
                conn.execute(
                    """
                    INSERT INTO strategies (id, name, tag, author, summary, is_builtin, params_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        st["id"],
                        st["name"],
                        st["tag"],
                        st["author"],
                        st["summary"],
                        st["is_builtin"],
                        json.dumps(st["params"], ensure_ascii=False),
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE strategies SET tag = ?, summary = ? WHERE id = ? AND is_builtin = 1
                    """,
                    (st["tag"], st["summary"], st["id"]),
                )

        # Import initial holdings from sibling astock-monitor-v2/config.json if trades table is empty
        t_cnt = conn.execute("SELECT COUNT(*) AS c FROM trades").fetchone()["c"]
        if t_cnt == 0:
            v2_cfg_path = os.path.join(os.path.dirname(BASE_DIR), "astock-monitor-v2", "config.json")
            if os.path.exists(v2_cfg_path):
                try:
                    with open(v2_cfg_path, "r", encoding="utf-8") as f:
                        v2_cfg = json.load(f)
                    for h in v2_cfg.get("holdings", []):
                        code = str(h.get("code", "")).zfill(6)
                        name = h.get("name", code)
                        shares = int(h.get("shares", 100))
                        cost = float(h.get("cost", 0))
                        if code and cost > 0:
                            buy_fee = max(5.0, cost * shares * 0.00025) + cost * shares * 0.00001
                            conn.execute(
                                """
                                INSERT INTO trades (
                                    code, name, status, strategy_id, strategy_name,
                                    buy_date, buy_price, shares, buy_fee,
                                    soft_stop, hard_stop, target_price, planned_hold_days,
                                    buy_reason, emotion_score, created_at, updated_at
                                ) VALUES (?, ?, 'open', 'v2_slowbull', 'V2.1 低波慢牛波段', ?, ?, ?, ?, ?, ?, ?, 20, '从 V2.1 配置自动同步的初始持仓', 3, ?, ?)
                                """,
                                (
                                    code,
                                    name,
                                    dt.date.today().strftime("%Y-%m-%d"),
                                    cost,
                                    shares,
                                    round(buy_fee, 2),
                                    round(cost * 0.955, 2),
                                    round(cost * 0.925, 2),
                                    round(cost * 1.10, 2),
                                    now,
                                    now,
                                ),
                            )
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO watchlist (
                                    code, name, status, strategy_id, support_price, resistance_price,
                                    buy_plan_price, soft_stop_price, hard_stop_price, target_price,
                                    note, added_at, updated_at
                                ) VALUES (?, ?, 'holding', 'v2_slowbull', ?, ?, ?, ?, ?, ?, '持仓同步', ?, ?)
                                """,
                                (
                                    code,
                                    name,
                                    round(cost * 0.96, 2),
                                    round(cost * 1.10, 2),
                                    cost,
                                    round(cost * 0.955, 2),
                                    round(cost * 0.925, 2),
                                    round(cost * 1.10, 2),
                                    now,
                                    now,
                                ),
                            )
                except Exception:
                    pass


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
            out.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "tag": r["tag"],
                    "author": r["author"],
                    "summary": r["summary"],
                    "is_builtin": bool(r["is_builtin"]),
                    "params": json.loads(r["params_json"]),
                    "updated_at": r["updated_at"],
                }
            )
        return out


def get_strategy(strategy_id: str) -> dict | None:
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if not r:
            return None
        return {
            "id": r["id"],
            "name": r["name"],
            "tag": r["tag"],
            "author": r["author"],
            "summary": r["summary"],
            "is_builtin": bool(r["is_builtin"]),
            "params": json.loads(r["params_json"]),
            "updated_at": r["updated_at"],
        }


def save_strategy(payload: dict) -> dict:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sid = payload.get("id") or f"custom_{int(dt.datetime.now().timestamp())}"
    existing = get_strategy(sid)
    is_builtin = 1 if (existing and existing["is_builtin"]) else 0
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO strategies (id, name, tag, author, summary, is_builtin, params_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                payload.get("name", "自定义策略"),
                payload.get("tag", "自定义"),
                payload.get("author", "我的自定义"),
                payload.get("summary", ""),
                is_builtin,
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
                    UPDATE strategies SET name=?, tag=?, author=?, summary=?, params_json=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        st["name"],
                        st["tag"],
                        st["author"],
                        st["summary"],
                        json.dumps(st["params"], ensure_ascii=False),
                        now,
                        strategy_id,
                    ),
                )
            return get_strategy(strategy_id)
    return None


def list_watchlist(status: str | None = None) -> list:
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
    code = str(item["code"]).zfill(6)
    with get_conn() as conn:
        old = conn.execute("SELECT * FROM watchlist WHERE code = ?", (code,)).fetchone()
        if old:
            old_d = dict(old)
            merged = {**old_d, **{k: v for k, v in item.items() if v is not None}}
            conn.execute(
                """
                UPDATE watchlist SET name=?, status=?, strategy_id=?, sector=?,
                    support_price=?, resistance_price=?, buy_plan_price=?,
                    soft_stop_price=?, hard_stop_price=?, target_price=?,
                    note=?, updated_at=?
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
                    note, added_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        rows = conn.execute(f"SELECT * FROM trades{where_sql} {order_sql}", tuple(params)).fetchall()
        return [dict(r) for r in rows]


def create_trade(payload: dict) -> dict:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cfg = get_settings()["account"]
    code = str(payload["code"]).zfill(6)
    name = payload.get("name", code)
    account_type = "paper" if str(payload.get("account_type") or "real").strip().lower() == "paper" else "real"
    buy_price = float(payload["buy_price"])
    shares = int(payload["shares"])
    buy_amt = buy_price * shares
    buy_fee = payload.get("buy_fee")
    if buy_fee is None:
        buy_fee = calc_a_share_fee(buy_amt, False, cfg["commission_wan"], cfg["min_commission_5"])

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO trades (
                code, name, status, account_type, strategy_id, strategy_name,
                buy_date, buy_price, shares, buy_fee,
                soft_stop, hard_stop, target_price, planned_hold_days,
                buy_reason, emotion_score, created_at, updated_at
            ) VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                code,
                name,
                account_type,
                payload.get("strategy_id", "v1_ultrashort"),
                payload.get("strategy_name", "V1 超短缩量回踩企稳"),
                payload.get("buy_date") or dt.date.today().strftime("%Y-%m-%d"),
                buy_price,
                shares,
                float(buy_fee),
                float(payload.get("soft_stop") or round(buy_price * (1 - cfg["soft_stop_pct"] / 100), 2)),
                float(payload.get("hard_stop") or round(buy_price * (1 - cfg["hard_stop_pct"] / 100), 2)),
                float(payload.get("target_price") or round(buy_price * (1 + cfg["target_pct"] / 100), 2)),
                int(payload.get("planned_hold_days") or cfg["default_hold_days"]),
                payload.get("buy_reason", ""),
                int(payload.get("emotion_score") or 3),
                now,
                now,
            ),
        )
        tid = cur.lastrowid
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (tid,)).fetchone()
    # Only sync watchlist status to holding for real trades; paper trades stay isolated
    if account_type == "real":
        upsert_watchlist(
            {
                "code": code,
                "name": name,
                "status": "holding",
                "strategy_id": payload.get("strategy_id", "v1_ultrashort"),
                "buy_plan_price": buy_price,
                "soft_stop_price": row["soft_stop"],
                "hard_stop_price": row["hard_stop"],
                "target_price": row["target_price"],
            }
        )
    return dict(row)


def close_trade(trade_id: int, payload: dict) -> dict | None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cfg = get_settings()["account"]
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
        if not row:
            return None
        sell_price = float(payload["sell_price"])
        shares = int(row["shares"])
        sell_amt = sell_price * shares
        sell_fee = payload.get("sell_fee")
        if sell_fee is None:
            sell_fee = calc_a_share_fee(sell_amt, True, cfg["commission_wan"], cfg["min_commission_5"])
        buy_cost = float(row["buy_price"]) * shares + float(row["buy_fee"])
        net_pnl = round(sell_amt - float(sell_fee) - buy_cost, 2)
        net_pnl_pct = round((net_pnl / buy_cost) * 100.0, 2) if buy_cost > 0 else 0.0
        conn.execute(
            """
            UPDATE trades SET status='closed', sell_date=?, sell_price=?, sell_fee=?,
                sell_reason=?, net_pnl=?, net_pnl_pct=?, review_note=?, updated_at=?
            WHERE id=?
            """,
            (
                payload.get("sell_date") or dt.date.today().strftime("%Y-%m-%d"),
                sell_price,
                float(sell_fee),
                payload.get("sell_reason", ""),
                net_pnl,
                net_pnl_pct,
                payload.get("review_note", ""),
                now,
                trade_id,
            ),
        )
        updated = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
        # Check if user still holds other open real trades for the same code
        if (row["account_type"] or "real") == "real":
            others = conn.execute(
                "SELECT COUNT(*) AS c FROM trades WHERE code = ? AND status = 'open' AND account_type = 'real'",
                (row["code"],),
            ).fetchone()["c"]
            if others == 0:
                conn.execute(
                    "UPDATE watchlist SET status='watch', updated_at=? WHERE code=? AND status='holding'",
                    (now, row["code"]),
                )
        return dict(updated)


def update_trade_note(trade_id: int, payload: dict) -> dict | None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
        if not row:
            return None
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
        return dict(conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone())


def delete_trade(trade_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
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


def list_alerts(limit: int = 50) -> list:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def mark_alerts_read() -> None:
    with get_conn() as conn:
        conn.execute("UPDATE alerts SET is_read = 1 WHERE is_read = 0")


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


def export_backup() -> dict:
    return {
        "exported_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.3",
        "settings": get_settings(),
        "strategies": list_strategies(),
        "watchlist": list_watchlist(),
        "trades": list_trades(),
        "alerts": list_alerts(200),
    }


def import_backup(data: dict) -> dict:
    if "settings" in data:
        save_settings(data["settings"])
    for st in data.get("strategies", []):
        save_strategy(st)
    for w in data.get("watchlist", []):
        upsert_watchlist(w)
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if data.get("trades"):
        with get_conn() as conn:
            conn.execute("DELETE FROM trades")
            for t in data["trades"]:
                acct_type = "paper" if str(t.get("account_type") or "real").strip().lower() == "paper" else "real"
                conn.execute(
                    """
                    INSERT INTO trades (
                        code, name, status, account_type, strategy_id, strategy_name,
                        buy_date, buy_price, shares, buy_fee,
                        soft_stop, hard_stop, target_price, planned_hold_days,
                        buy_reason, emotion_score, sell_date, sell_price, sell_fee,
                        sell_reason, net_pnl, net_pnl_pct, review_note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(t["code"]).zfill(6),
                        t.get("name", ""),
                        t.get("status", "open"),
                        acct_type,
                        t.get("strategy_id", ""),
                        t.get("strategy_name", ""),
                        t.get("buy_date", dt.date.today().strftime("%Y-%m-%d")),
                        float(t.get("buy_price", 0)),
                        int(t.get("shares", 100)),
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
                        t.get("created_at", now),
                        now,
                    ),
                )
    return {"ok": True, "imported_at": now}
