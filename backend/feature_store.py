"""Full-market precomputed historical feature store (Sections 1 & 2).

Precomputes and caches point-in-time daily features across all local A-share stocks
(not limited to the first 80), integrates real Shanghai index trend & historical market
breadth and sector relative strength, supports daily incremental updates, and queries
cached features in milliseconds without blocking patrol threads.
"""

import json
import threading
import time
from collections import defaultdict
from statistics import fmean

from . import db, indicators as ind_mod, similarity_engine as sim_mod
from .model_config import MODEL_CONFIG_VERSION, SIMILARITY_CONFIG

_BUILD_LOCK = threading.Lock()
_BUILD_STATE = {
    "running": False,
    "last_started": None,
    "last_finished": None,
    "last_elapsed_sec": 0.0,
    "stocks_processed": 0,
    "rows_inserted": 0,
    "total_rows": 0,
    "last_error": "",
}

_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS market_feature_store (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        next_date TEXT NOT NULL,
        close REAL NOT NULL,
        atr20 REAL NOT NULL,
        g_i REAL NOT NULL,
        u_i REAL NOT NULL,
        l_i REAL NOT NULL,
        r_i REAL NOT NULL,
        next_open REAL NOT NULL,
        ref_close REAL NOT NULL,
        sector TEXT NOT NULL DEFAULT '',
        vector_json TEXT NOT NULL,
        config_version TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (code, trade_date)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_mfs_next_date ON market_feature_store(next_date)",
    "CREATE INDEX IF NOT EXISTS idx_mfs_sector_date ON market_feature_store(sector, next_date)",
)


def ensure_schema(conn=None):
    if conn is not None:
        for sql in _SCHEMA_SQL:
            conn.execute(sql)
        return
    with db.get_conn() as c:
        for sql in _SCHEMA_SQL:
            c.execute(sql)


def compute_market_context_map(index_bars: list[dict], stock_bars_map: dict[str, list[dict]]) -> dict[str, dict]:
    """Compute point-in-time market context per date: mkt_ret5, mkt_ret20, mkt_above_ma20, breadth."""
    ctx: dict[str, dict] = {}
    # 1. Index trend features
    idx_sorted = sorted(index_bars or [], key=lambda b: str(b.get("date", "")))
    closes = [float(b["close"]) for b in idx_sorted]
    ma20_arr = ind_mod.sma_series(closes, 20)
    for i, b in enumerate(idx_sorted):
        d = str(b["date"])
        c = closes[i]
        r5 = round((c - closes[i - 5]) / closes[i - 5], 4) if i >= 5 and closes[i - 5] > 0 else None
        r20 = round((c - closes[i - 20]) / closes[i - 20], 4) if i >= 20 and closes[i - 20] > 0 else None
        ab20 = (1.0 if c >= ma20_arr[i] else 0.0) if ma20_arr[i] is not None else None
        ctx[d] = {
            "mkt_ret5": r5,
            "mkt_ret20": r20,
            "mkt_above_ma20": ab20,
            "breadth": None,
            "as_of": d,
        }

    # 2. Historical market breadth (up / (up + down)) per date from local stock bars
    up_cnt: dict[str, int] = defaultdict(int)
    tot_cnt: dict[str, int] = defaultdict(int)
    for bars in stock_bars_map.values():
        for i in range(1, len(bars)):
            d = str(bars[i]["date"])
            pc = float(bars[i - 1]["close"])
            c = float(bars[i]["close"])
            if pc > 0 and c != pc:
                tot_cnt[d] += 1
                if c > pc:
                    up_cnt[d] += 1
    for d, tot in tot_cnt.items():
        if tot >= 5:
            ctx.setdefault(d, {"mkt_ret5": None, "mkt_ret20": None, "mkt_above_ma20": None, "breadth": None, "as_of": d})
            ctx[d]["breadth"] = round(up_cnt[d] / tot, 4)
    return ctx


def compute_sector_returns_map(
    stock_bars_map: dict[str, list[dict]],
    sector_map: dict[str, str],
) -> dict[tuple[str, str], dict]:
    """Compute point-in-time sector 5d and 20d mean returns per (sector, date)."""
    by_sec_date_r5: dict[tuple[str, str], list[float]] = defaultdict(list)
    by_sec_date_r20: dict[tuple[str, str], list[float]] = defaultdict(list)
    for code, bars in stock_bars_map.items():
        sec = sector_map.get(code) or ""
        if not sec or sec in ("沪深主板", "行业未知"):
            continue
        closes = [float(b["close"]) for b in bars]
        for i, b in enumerate(bars):
            d = str(b["date"])
            if i >= 5 and closes[i - 5] > 0:
                by_sec_date_r5[(sec, d)].append((closes[i] - closes[i - 5]) / closes[i - 5])
            if i >= 20 and closes[i - 20] > 0:
                by_sec_date_r20[(sec, d)].append((closes[i] - closes[i - 20]) / closes[i - 20])
    out: dict[tuple[str, str], dict] = {}
    keys = set(by_sec_date_r5.keys()) | set(by_sec_date_r20.keys())
    for k in keys:
        r5s = by_sec_date_r5.get(k) or []
        r20s = by_sec_date_r20.get(k) or []
        out[k] = {
            "ret5": round(fmean(r5s), 4) if r5s else None,
            "ret20": round(fmean(r20s), 4) if r20s else None,
            "count": max(len(r5s), len(r20s)),
        }
    return out


def build_or_update_store(
    stock_bars_map: dict[str, list[dict]],
    *,
    index_bars: list[dict] | None = None,
    sector_map: dict[str, str] | None = None,
    max_per_stock: int = 40,
    batch_size: int = 200,
) -> dict:
    """Incrementally build or update the full-market precomputed feature store.

    Only inserts missing (code, trade_date) rows; never overwrites existing rows or blocks patrol.
    """
    if not _BUILD_LOCK.acquire(blocking=False):
        return {"ok": False, "status": "busy", "state": dict(_BUILD_STATE)}
    t0 = time.perf_counter()
    _BUILD_STATE["running"] = True
    _BUILD_STATE["phase"] = "计算大盘与板块环境..."
    _BUILD_STATE["total_stocks"] = len(stock_bars_map)
    _BUILD_STATE["stocks_processed"] = 0
    _BUILD_STATE["rows_inserted"] = 0
    _BUILD_STATE["last_started"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _BUILD_STATE["last_error"] = ""
    try:
        sector_map = sector_map or {}
        mkt_ctx = compute_market_context_map(index_bars or [], stock_bars_map)
        sec_ctx = compute_sector_returns_map(stock_bars_map, sector_map)

        with db.get_conn() as c:
            ensure_schema(c)
            existing = {
                (r[0], r[1])
                for r in c.execute("SELECT code, trade_date FROM market_feature_store").fetchall()
            }

        min_bars = SIMILARITY_CONFIG["min_history_bars"]
        inserted = 0
        stocks_done = 0
        pending_rows = []
        _BUILD_STATE["phase"] = "提取全市场历史特征并入库..."

        def flush():
            nonlocal inserted
            if not pending_rows:
                return
            with db.get_conn() as c:
                ensure_schema(c)
                c.executemany(
                    """INSERT OR IGNORE INTO market_feature_store
                       (code, trade_date, next_date, close, atr20, g_i, u_i, l_i, r_i,
                        next_open, ref_close, sector, vector_json, config_version)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    pending_rows,
                )
            inserted += len(pending_rows)
            _BUILD_STATE["rows_inserted"] = inserted
            pending_rows.clear()

        for code, bars in stock_bars_map.items():
            stocks_done += 1
            if stocks_done % 25 == 0:
                _BUILD_STATE["stocks_processed"] = stocks_done
            if len(bars) < min_bars + 2:
                continue
            sec = sector_map.get(code) or ""
            start_idx = min_bars
            end_idx = len(bars) - 1
            indices = list(range(start_idx, end_idx))
            if len(indices) > max_per_stock:
                step = max(1, len(indices) // max_per_stock)
                indices = indices[::step][-max_per_stock:]
            for i in indices:
                cur_d = str(bars[i]["date"])
                if (code, cur_d) in existing:
                    continue
                nxt = bars[i + 1]
                mc = mkt_ctx.get(cur_d) or {}
                sc = sec_ctx.get((sec, cur_d)) if sec else None
                # Compute stock 5d return vs sector 5d return -> sector_rs5
                stk_r5 = (
                    (float(bars[i]["close"]) - float(bars[i - 5]["close"])) / float(bars[i - 5]["close"])
                    if i >= 5 and float(bars[i - 5]["close"]) > 0
                    else None
                )
                sec_rs5 = (
                    round(stk_r5 - sc["ret5"], 4)
                    if (stk_r5 is not None and sc and sc.get("ret5") is not None)
                    else None
                )
                feat = sim_mod.extract_feature_vector(
                    bars[: i + 1],
                    market_ret5=mc.get("mkt_ret5"),
                    market_above_ma20=mc.get("mkt_above_ma20"),
                    sector_rs5=sec_rs5,
                    market_breadth=mc.get("breadth"),
                )
                if not feat:
                    continue
                c_i = feat["close"]
                a_i = feat["atr20"]
                o_n = float(nxt["open"])
                h_n = float(nxt["high"])
                l_n = float(nxt["low"])
                c_n = float(nxt["close"])
                if min(o_n, h_n, l_n, c_n) <= 0:
                    continue
                pending_rows.append(
                    (
                        code,
                        cur_d,
                        str(nxt["date"]),
                        c_i,
                        a_i,
                        (o_n - c_i) / a_i,
                        (h_n - o_n) / a_i,
                        (l_n - o_n) / a_i,
                        (c_n - o_n) / a_i,
                        o_n,
                        c_i,
                        sec,
                        json.dumps(feat["vector"], separators=(",", ":")),
                        MODEL_CONFIG_VERSION,
                    )
                )
                if len(pending_rows) >= batch_size:
                    flush()
        flush()

        with db.get_conn() as c:
            total_rows = int(c.execute("SELECT COUNT(*) FROM market_feature_store").fetchone()[0] or 0)
        elapsed = round(time.perf_counter() - t0, 3)
        _BUILD_STATE.update(
            phase="已完成",
            last_finished=time.strftime("%Y-%m-%d %H:%M:%S"),
            last_elapsed_sec=elapsed,
            stocks_processed=stocks_done,
            rows_inserted=inserted,
            total_rows=total_rows,
        )
        return {
            "ok": True,
            "stocks_processed": stocks_done,
            "rows_inserted": inserted,
            "total_rows": total_rows,
            "elapsed_sec": elapsed,
        }
    except Exception as exc:
        _BUILD_STATE["last_error"] = str(exc)
        return {"ok": False, "error": str(exc)}
    finally:
        _BUILD_STATE["running"] = False
        _BUILD_LOCK.release()


def query_cached_samples(
    as_of_day: str,
    *,
    sector: str = "",
    max_rows: int = 12000,
) -> list[dict]:
    """Fast point-in-time query from precomputed store (next_date <= as_of_day).

    v1.9.3 fix (GPT Section 1.2): Never truncate to the latest 3-7 days via ORDER BY next_date DESC!
    Distributes per-date quotas evenly across ALL historical trading days in the store (preferring
    same-sector samples + diverse cross-market symbols per day) so Top50 matches span full market regimes.
    """
    with db.get_conn() as c:
        ensure_schema(c)
        c.execute("CREATE INDEX IF NOT EXISTS idx_mfs_date_code ON market_feature_store(next_date, code)")
        rows = []
        seen: set[tuple[str, str]] = set()

        def _append(fetched):
            for r in fetched:
                k = (r[0], r[1])
                if k not in seen:
                    rows.append(r)
                    seen.add(k)

        # 1) Prioritize same-sector rows spread across all historical dates
        sec_budget = max_rows // 2
        if sector and sector not in ("沪深主板", "行业未知"):
            sec_dates = [
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT next_date FROM market_feature_store WHERE next_date <= ? AND sector = ? ORDER BY next_date DESC",
                    (as_of_day, sector),
                ).fetchall()
            ]
            if sec_dates:
                per_day_sec = max(4, sec_budget // len(sec_dates))
                for d_str in sec_dates:
                    if len(rows) >= sec_budget:
                        break
                    _append(
                        c.execute(
                            """SELECT code, trade_date, next_date, close, atr20, g_i, u_i, l_i, r_i,
                                      next_open, ref_close, sector, vector_json
                               FROM market_feature_store
                               WHERE next_date = ? AND sector = ?
                               ORDER BY substr(code, 4, 3) ASC LIMIT ?""",
                            (d_str, sector, per_day_sec),
                        ).fetchall()
                    )

        # 2) Cross-market rows evenly stratified across ALL historical trading dates
        rem = max(0, max_rows - len(rows))
        if rem > 0:
            all_dates = [
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT next_date FROM market_feature_store WHERE next_date <= ? ORDER BY next_date DESC",
                    (as_of_day,),
                ).fetchall()
            ]
            if all_dates:
                per_day = max(3, rem // len(all_dates))
                for d_str in all_dates:
                    if len(rows) >= max_rows:
                        break
                    _append(
                        c.execute(
                            """SELECT code, trade_date, next_date, close, atr20, g_i, u_i, l_i, r_i,
                                      next_open, ref_close, sector, vector_json
                               FROM market_feature_store
                               WHERE next_date = ?
                               ORDER BY substr(code, 4, 3) ASC LIMIT ?""",
                            (d_str, per_day),
                        ).fetchall()
                    )

    out = []
    for r in rows:
        out.append(
            {
                "code": r[0],
                "date": r[1],
                "next_date": r[2],
                "close": r[3],
                "atr20": r[4],
                "g_i": r[5],
                "u_i": r[6],
                "l_i": r[7],
                "r_i": r[8],
                "next_open": r[9],
                "ref_close": r[10],
                "sector": r[11],
                "vector": json.loads(r[12]),
            }
        )
    return out


def get_latest_market_and_sector_context(
    as_of_day: str,
    *,
    sector: str = "",
    stock_bars: list[dict] | None = None,
    index_bars: list[dict] | None = None,
    sector_peer_bars: list[list[dict]] | None = None,
) -> dict:
    """Point-in-time market (mkt_ret5, mkt_above_ma20, market_breadth) and sector (sector_rs5) lookup.

    Strictly uses bars with date <= as_of_day; missing values stay None (never fabricated as 0).
    """
    mkt_ret5 = None
    mkt_above_ma20 = None
    mkt_breadth = None
    sector_rs5 = None
    as_of_used = as_of_day

    if index_bars:
        prior_idx = [b for b in index_bars if str(b.get("date", "")) <= as_of_day]
        if len(prior_idx) >= 20:
            as_of_used = str(prior_idx[-1]["date"])
            c0 = float(prior_idx[-1]["close"])
            c5 = float(prior_idx[-6]["close"])
            if c5 > 0:
                mkt_ret5 = round((c0 - c5) / c5, 4)
            ma20 = sum(float(b["close"]) for b in prior_idx[-20:]) / 20.0
            mkt_above_ma20 = 1.0 if c0 >= ma20 else 0.0

    try:
        with db.get_conn() as c:
            ensure_schema(c)
            row = c.execute(
                "SELECT trade_date, vector_json FROM market_feature_store WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT 1",
                (as_of_day,),
            ).fetchone()
            if row:
                vec = json.loads(row[1])
                if vec.get("mkt_breadth") is not None:
                    mkt_breadth = float(vec["mkt_breadth"])
                if mkt_ret5 is None and vec.get("mkt_ret5") is not None:
                    mkt_ret5 = float(vec["mkt_ret5"])
                if mkt_above_ma20 is None and vec.get("mkt_above_ma20") is not None:
                    mkt_above_ma20 = float(vec["mkt_above_ma20"])
    except Exception:
        pass

    if stock_bars and sector and sector not in ("沪深主板", "行业未知"):
        s_prior = [b for b in stock_bars if str(b.get("date", "")) <= as_of_day]
        if len(s_prior) >= 6 and float(s_prior[-6]["close"]) > 0:
            stk_r5 = (float(s_prior[-1]["close"]) - float(s_prior[-6]["close"])) / float(s_prior[-6]["close"])
            peer_r5s: list[float] = []
            if sector_peer_bars:
                for pb in sector_peer_bars:
                    pp = [b for b in pb if str(b.get("date", "")) <= as_of_day]
                    if len(pp) >= 6 and float(pp[-6]["close"]) > 0:
                        peer_r5s.append((float(pp[-1]["close"]) - float(pp[-6]["close"])) / float(pp[-6]["close"]))
            if len(peer_r5s) >= 2:
                sector_rs5 = round(stk_r5 - fmean(peer_r5s), 4)
            else:
                try:
                    with db.get_conn() as c:
                        ensure_schema(c)
                        srows = c.execute(
                            """SELECT vector_json FROM market_feature_store
                               WHERE sector = ? AND trade_date = (
                                   SELECT MAX(trade_date) FROM market_feature_store WHERE sector = ? AND trade_date <= ?
                               ) LIMIT 40""",
                            (sector, sector, as_of_day),
                        ).fetchall()
                        sr5 = [float(json.loads(r[0])["ret5"]) for r in srows if json.loads(r[0]).get("ret5") is not None]
                        if len(sr5) >= 2:
                            sector_rs5 = round(stk_r5 - fmean(sr5), 4)
                except Exception:
                    pass

    return {
        "as_of": as_of_used,
        "mkt_ret5": mkt_ret5,
        "mkt_above_ma20": mkt_above_ma20,
        "market_breadth": mkt_breadth,
        "sector_rs5": sector_rs5,
        "sector": sector or "",
    }


def store_stats() -> dict:
    try:
        with db.get_conn() as c:
            ensure_schema(c)
            r = c.execute(
                "SELECT COUNT(*), COUNT(DISTINCT code), COUNT(DISTINCT trade_date), MAX(trade_date) FROM market_feature_store"
            ).fetchone()
        return {
            "total_rows": int(r[0] or 0),
            "symbols": int(r[1] or 0),
            "trading_days": int(r[2] or 0),
            "latest_date": r[3],
            "build_state": dict(_BUILD_STATE),
        }
    except Exception:
        return {"total_rows": 0, "symbols": 0, "trading_days": 0, "latest_date": None, "build_state": dict(_BUILD_STATE)}
