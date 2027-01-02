"""v1.10.5 §4: unified P0–P4 alert policy, per-event channel/limit configuration and idempotent event log.

Invariants (tested in tests/test_v1105_alert_policy.py):
- P0 (critical holding risk) events are ALWAYS recorded locally and shown in-app, whatever the quick mode,
  research switches, opportunity limits or phone channels say. External channels for P0 still honour the
  user's explicit channel switches (never bypassed).
- The final external channel set = event rule ∩ globally enabled/configured channels ∩ existing master switches
  (push_live_enabled / v1_research_external_push for research). A policy can only NARROW delivery, never widen it.
- Research / ordinary opportunity counters are independent from formal trade quotas, cash reservation and risk
  budgets (those stay in db.reserve_opportunity_event and are never read or written here).
- Every decision is keyed by a deterministic event_uid stored with a UNIQUE constraint, so network retries,
  process restarts and repeated DB polling can never emit the same event twice.
- Switching quick modes only rewrites settings.alert_policy; strategy params, money, ledgers, holdings and
  risk monitoring are untouched.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import threading
from typing import Any

from . import db

ALERT_POLICY_VERSION = "v1.10.5-alert-policy-1"
BJ_TZ = dt.timezone(dt.timedelta(hours=8))
CHANNELS = ("in_app", "desktop", "voice", "dingtalk", "feishu", "email")
EXTERNAL = ("dingtalk", "feishu", "email")
COOLDOWN_CHOICES = (0, 1, 3, 5, 10, 15, 30, 60)
PRIORITIES = ("P0", "P1", "P2", "P3", "P4")
PRIORITY_LABEL = {"P0": "P0 紧急", "P1": "P1 重要", "P2": "P2 机会", "P3": "P3 观察", "P4": "P4 研究"}

# key, label, default priority, group, source event types (monitor event_type / scanner alert_type), note
EVENT_CATALOG: list[dict[str, Any]] = [
    # ---- P0 ----
    {"key": "hard_stop", "label": "实盘硬止损", "priority": "P0", "group": "holding", "critical": True,
     "sources": ["hard_stop"], "note": "全天最高优先级；不受任何模式/配额/研究开关影响"},
    {"key": "holding_quote_lost", "label": "持仓行情连续失联", "priority": "P0", "group": "holding", "critical": True,
     "sources": ["holding_quote_lost"], "note": "连续3轮无有效报价"},
    # ---- P1 ----
    {"key": "soft_stop_tail", "label": "尾盘软止损确认", "priority": "P1", "group": "holding", "sources": ["soft_stop_tail"]},
    {"key": "soft_stop_preview", "label": "盘中进入软止损观察区", "priority": "P1", "group": "holding", "sources": ["soft_stop_preview"]},
    {"key": "near_hard", "label": "接近硬止损", "priority": "P1", "group": "holding", "sources": ["near_hard"]},
    {"key": "tp_target", "label": "目标止盈", "priority": "P1", "group": "holding", "sources": ["tp_target"]},
    {"key": "near_target", "label": "接近目标价", "priority": "P1", "group": "holding", "sources": ["near_target"]},
    {"key": "tp_trail", "label": "移动止盈(+6%启动/尾盘破MA5)", "priority": "P1", "group": "holding", "sources": ["tp_trail6", "tp_ma5"]},
    {"key": "holding_cost_recovered", "label": "扣费回本观察", "priority": "P1", "group": "holding", "sources": ["holding_cost_recovered"]},
    {"key": "holding_peak_retreat", "label": "冲高回落观察", "priority": "P1", "group": "holding", "sources": ["holding_peak_retreat"]},
    {"key": "hold_expiry", "label": "计划持有期到期", "priority": "P1", "group": "holding", "sources": ["hold_expiry"]},
    {"key": "plan_void", "label": "计划作废(高开>3%/跌破软止损/结构失效)", "priority": "P1", "group": "plan",
     "sources": ["high_open_void", "buy_void_soft", "plan_invalidated"]},
    {"key": "market_light", "label": "大盘状态变化", "priority": "P1", "group": "market", "sources": ["mkt_switch"]},
    # ---- P2 ----
    {"key": "research_early", "label": "合格候选提前观察(未企稳)", "priority": "P2", "group": "opportunity", "opportunity": True,
     "sources": ["research_early"], "note": "已通过所选模板/基础资格，尚未企稳；非买入信号"},
    {"key": "research_stabilized", "label": "企稳确认", "priority": "P2", "group": "opportunity", "opportunity": True, "sources": ["research_stabilized"]},
    {"key": "research_breakout_retest", "label": "突破回踩确认", "priority": "P2", "group": "opportunity", "opportunity": True, "sources": ["research_breakout_retest"]},
    {"key": "research_revoked", "label": "机会撤销/风险复核", "priority": "P2", "group": "opportunity", "sources": ["research_revoked"]},
    {"key": "formal_candidate", "label": "正式候选复核(动态扫描)", "priority": "P2", "group": "opportunity", "opportunity": True,
     "sources": ["formal_candidate"], "note": "正式额度/资金仍按原规则核算"},
    {"key": "star_buy_hit", "label": "星标到价", "priority": "P2", "group": "star", "opportunity": True, "sources": ["buy_hit", "buy_hit_red"]},
    # ---- P3 ----
    {"key": "research_approaching", "label": "普通接近五日低点", "priority": "P3", "group": "research", "opportunity": True, "sources": ["research_approaching"]},
    {"key": "research_pattern_only", "label": "纯形态研究(未通过筛选)", "priority": "P3", "group": "research", "opportunity": True,
     "sources": ["research_pattern_only"], "note": "仅全量形态研究模式产生；不视为优质机会"},
    {"key": "buy_near", "label": "接近计划买价", "priority": "P3", "group": "star", "sources": ["buy_near"]},
    {"key": "window_obs", "label": "早盘/尾盘/竞价观察", "priority": "P3", "group": "observation", "opportunity": True,
     "sources": ["morning_observe", "tail_observe", "auction_observe", "window_obs"]},
    {"key": "holding_add_stabilized", "label": "持仓企稳/补仓复核(描述性，非加仓指令)", "priority": "P3", "group": "holding",
     "sources": ["holding_add_stabilized"]},
    # ---- P4 ----
    {"key": "forecast_research", "label": "日线/分钟预测、误差、核验与排行榜", "priority": "P4", "group": "research",
     "sources": ["forecast_research"], "note": "当前版本仅写本地研究记录，无主动弹窗/推送源"},
]
CATALOG_BY_KEY = {e["key"]: e for e in EVENT_CATALOG}
SOURCE_TO_KEY: dict[str, str] = {}
for _e in EVENT_CATALOG:
    for _s in _e["sources"]:
        SOURCE_TO_KEY[_s] = _e["key"]


def resolve_event_key(event_type: str, alert_type: str = "") -> str:
    et = str(event_type or "")
    if et in SOURCE_TO_KEY:
        return SOURCE_TO_KEY[et]
    if et.startswith("mkt_switch"):
        return "market_light"
    if alert_type in SOURCE_TO_KEY:
        return SOURCE_TO_KEY[alert_type]
    if str(alert_type).startswith("obs_"):
        return "window_obs"
    return "plan_void" if "void" in et else "near_target" if et.startswith("near") else "soft_stop_preview"


def _rule(key: str, *, local=True, in_app=True, desktop=True, voice=True, ext=True, cooldown=None,
          per_stock=0, daily=0, periodic=False) -> dict[str, Any]:
    return {
        "local_record": local, "in_app": in_app, "desktop": desktop, "voice": voice,
        "dingtalk": ext, "feishu": ext, "email": ext,
        "priority": CATALOG_BY_KEY[key]["priority"],
        "cooldown_min": cooldown,       # None = 沿用原有冷却规则（风险15分钟/其他30分钟或当日一次）
        "per_stock_daily_max": per_stock,  # 0 = 不限
        "daily_max": daily,             # 0 = 不限
        "periodic_recheck": periodic,
    }


def _mode_rules(mode: str) -> dict[str, dict[str, Any]]:
    rules: dict[str, dict[str, Any]] = {}
    for e in EVENT_CATALOG:
        k, p = e["key"], e["priority"]
        if mode == "full_research":
            r = _rule(k, ext=p in ("P0", "P1", "P2"), cooldown=None if e["group"] == "holding" else 5)
            if k == "research_pattern_only":
                r.update(in_app=True, desktop=False, voice=False, dingtalk=False, feishu=False, email=False)
            if p == "P4":
                r.update(in_app=False, desktop=False, voice=False, dingtalk=False, feishu=False, email=False)
        elif mode == "holding_focus":
            on = p in ("P0", "P1") and e["group"] in ("holding", "market", "plan")
            r = _rule(k, in_app=on, desktop=on, voice=on, ext=on)
        elif mode == "selected":  # 精选机会
            if p in ("P0", "P1"):
                r = _rule(k)
            elif p == "P2":
                r = _rule(k, cooldown=15, per_stock=3, daily=20)
            elif p == "P3":
                r = _rule(k, desktop=False, voice=False, ext=False, cooldown=30, per_stock=1, daily=20)
            else:
                r = _rule(k, in_app=False, desktop=False, voice=False, ext=False)
            if k == "research_pattern_only":
                r.update(in_app=False)
        else:  # default / custom baseline == behaviour equivalent to v1.10.4.9 channel semantics
            r = _rule(k, ext=p in ("P0", "P1", "P2", "P3"))
            if k == "research_pattern_only":
                r.update(in_app=False, desktop=False, voice=False, dingtalk=False, feishu=False, email=False)
            if p == "P4":
                r.update(in_app=False, desktop=False, voice=False, dingtalk=False, feishu=False, email=False)
        if e.get("critical"):
            r.update(local_record=True, in_app=True)
        rules[k] = r
    return rules


QUICK_MODES = {
    "full_research": {"label": "全量研究模式", "desc": "记录并显示全部研究/观察事件；P0–P2允许外发，纯形态研究仅应用内。"},
    "selected": {"label": "精选机会模式", "desc": "P0/P1全开；P2机会限频（冷却15分钟、单股3次、每日20次）；P3仅应用内；P4不弹出。"},
    "holding_focus": {"label": "持仓专注模式", "desc": "只提醒持仓风险/止盈/作废/大盘变化；机会与研究仅本地记录。"},
    "custom": {"label": "自定义模式", "desc": "逐事件自定义；以当前表格为准。"},
}

DEFAULT_POLICY = {"mode": "custom", "version": ALERT_POLICY_VERSION, "rules": _mode_rules("custom")}


def _merge_rules(saved: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    base = _mode_rules("custom")
    for k, v in (saved or {}).items():
        if k in base and isinstance(v, dict):
            for fld in base[k]:
                if fld in v:
                    base[k][fld] = v[fld]
    for k, e in CATALOG_BY_KEY.items():
        if e.get("critical"):
            base[k]["local_record"] = True
            base[k]["in_app"] = True
            base[k]["cooldown_min"] = None  # P0 keeps the original 15-minute re-alert cadence
            base[k]["priority"] = "P0"
        if base[k].get("priority") not in PRIORITIES:
            base[k]["priority"] = e["priority"]
    return base


def _merge_stock_overrides(raw_overrides: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for raw_code, ov in (raw_overrides or {}).items():
        if not isinstance(ov, dict):
            continue
        code = "".join(ch for ch in str(raw_code or "") if ch.isdigit())
        if len(code) != 6:
            continue
        inherit = bool(ov.get("inherit", True))
        rules_ov: dict[str, dict[str, Any]] = {}
        for k, r in (ov.get("rules") or {}).items():
            if k in CATALOG_BY_KEY and isinstance(r, dict):
                # P0 critical events can NEVER be muted or downgraded by per-stock override
                clean_r = dict(r)
                if CATALOG_BY_KEY[k].get("critical"):
                    clean_r["local_record"] = True
                    clean_r["in_app"] = True
                    clean_r["priority"] = "P0"
                    clean_r["cooldown_min"] = None
                rules_ov[k] = clean_r
        out[code] = {"inherit": inherit, "rules": rules_ov}
    return out


def get_policy(settings: dict | None = None) -> dict[str, Any]:
    s = settings if settings is not None else db.get_settings()
    raw = s.get("alert_policy") or {}
    mode = raw.get("mode") if raw.get("mode") in QUICK_MODES else "custom"
    return {
        "mode": mode,
        "mode_label": QUICK_MODES[mode]["label"],
        "version": ALERT_POLICY_VERSION,
        "rules": _merge_rules(raw.get("rules")),
        "stock_overrides": _merge_stock_overrides(raw.get("stock_overrides")),
        "saved_at": str(raw.get("saved_at") or ""),
    }


def _validate_rule(k: str, r: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for ch in ("local_record",) + CHANNELS + ("periodic_recheck",):
        if ch in r:
            out[ch] = bool(r[ch])
    if "priority" in r:
        if r["priority"] not in PRIORITIES:
            raise ValueError(f"{k}: 未知提醒等级")
        if CATALOG_BY_KEY[k].get("critical") and r["priority"] != "P0":
            raise ValueError(f"{k}: 关键风险事件不可降级为非P0")
        out["priority"] = r["priority"]
    if "cooldown_min" in r:
        cd = r["cooldown_min"]
        if cd in (None, "", "default"):
            out["cooldown_min"] = None
        else:
            cd = int(cd)
            if cd < 0 or cd > 24 * 60:
                raise ValueError(f"{k}: 冷却时间须在0~1440分钟")
            out["cooldown_min"] = cd
    for f in ("per_stock_daily_max", "daily_max"):
        if f in r:
            n = int(r[f] or 0)
            if n < 0 or n > 10000:
                raise ValueError(f"{k}: 次数限制须在0(不限)~10000")
            out[f] = n
    return out


def save_policy(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist only settings.alert_policy. Quick modes rebuild the rule table; custom merges edits."""
    mode = payload.get("mode") or "custom"
    if mode not in QUICK_MODES:
        raise ValueError("未知快捷提醒模式")
    cur = db.get_settings()
    prev_ap = cur.get("alert_policy") or {}
    if payload.get("apply_quick_mode") and mode != "custom":
        rules = _mode_rules(mode)
    else:
        rules = _merge_rules(prev_ap.get("rules"))
    for k, r in (payload.get("rules") or {}).items():
        if k in rules and isinstance(r, dict):
            rules[k].update(_validate_rule(k, r))
    bulk = payload.get("bulk")
    if bulk in ("select_all", "select_all_non_critical", "clear_non_critical"):
        for k, r in rules.items():
            crit = CATALOG_BY_KEY[k].get("critical")
            if bulk == "select_all" or (bulk == "select_all_non_critical" and not crit):
                for ch in ("local_record",) + CHANNELS:
                    r[ch] = True
            elif bulk == "clear_non_critical" and not crit:
                for ch in CHANNELS:
                    r[ch] = False
    stock_ov = _merge_stock_overrides(prev_ap.get("stock_overrides"))
    if "stock_overrides" in payload and isinstance(payload.get("stock_overrides"), dict):
        for raw_code, ov in payload["stock_overrides"].items():
            c6 = "".join(ch for ch in str(raw_code or "") if ch.isdigit())
            if len(c6) != 6:
                raise ValueError(f"无效股票代码: {raw_code}")
            if ov is None or (isinstance(ov, dict) and ov.get("remove")):
                stock_ov.pop(c6, None)
                continue
            if not isinstance(ov, dict):
                raise ValueError(f"{c6}: 个股配置必须为对象")
            inherit = bool(ov.get("inherit", False))
            cleaned_rules: dict[str, dict[str, Any]] = {}
            for rk, rv in (ov.get("rules") or {}).items():
                if rk in rules and isinstance(rv, dict):
                    cleaned_rules[rk] = _validate_rule(rk, rv)
            stock_ov[c6] = {"inherit": inherit, "rules": cleaned_rules}
    cur["alert_policy"] = {
        "mode": mode,
        "version": ALERT_POLICY_VERSION,
        "rules": _merge_rules(rules),
        "stock_overrides": stock_ov,
        "saved_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    db.save_settings(cur)
    return get_policy()


# ----------------------------------------------------------------------------------------------------------
# Idempotent event log
# ----------------------------------------------------------------------------------------------------------
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY: set[tuple[str, int]] = set()


def ensure_schema(conn=None) -> None:
    sql = [
        """CREATE TABLE IF NOT EXISTS alert_event_log (
            event_uid TEXT PRIMARY KEY,
            trade_date TEXT NOT NULL,
            event_key TEXT NOT NULL,
            priority TEXT NOT NULL,
            code TEXT NOT NULL DEFAULT '',
            cycle_id INTEGER NOT NULL DEFAULT 0,
            decision TEXT NOT NULL,
            reasons_json TEXT NOT NULL DEFAULT '[]',
            channels_json TEXT NOT NULL DEFAULT '[]',
            in_app INTEGER NOT NULL DEFAULT 0,
            desktop INTEGER NOT NULL DEFAULT 0,
            voice INTEGER NOT NULL DEFAULT 0,
            alert_id INTEGER,
            counts_toward_limits INTEGER NOT NULL DEFAULT 0,
            template_fingerprint TEXT NOT NULL DEFAULT '',
            gate_json TEXT NOT NULL DEFAULT '{}',
            policy_version TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_alert_event_log_day ON alert_event_log(trade_date, event_key, code)",
        "CREATE INDEX IF NOT EXISTS idx_alert_event_log_alert ON alert_event_log(alert_id)",
        """CREATE TABLE IF NOT EXISTS alert_user_marks (
            alert_id INTEGER PRIMARY KEY,
            mark TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            marked_at TEXT NOT NULL
        )""",
    ]
    if conn is not None:
        for q in sql:
            conn.execute(q)
        return
    key = db.schema_cache_key()
    if key[2] and key in _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        key = db.schema_cache_key()
        if key[2] and key in _SCHEMA_READY:
            return
        with db.get_conn() as c:
            for q in sql:
                c.execute(q)
        key_after = db.schema_cache_key()
        if key_after[2]:
            _SCHEMA_READY.add(key_after)


def _now_bj(now: dt.datetime | None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(BJ_TZ)
    return now if now.tzinfo else now.replace(tzinfo=BJ_TZ)


def decide_and_log(
    event_type: str,
    *,
    code: str,
    event_uid: str,
    now: dt.datetime | None = None,
    alert_type: str = "",
    enabled_external: list[str] | None = None,
    cycle_id: int = 0,
    gate: dict[str, Any] | None = None,
    event_key: str | None = None,
    settings: dict | None = None,
) -> dict[str, Any]:
    """Return the delivery decision for one event and durably log it (INSERT OR IGNORE on event_uid).

    decision: 'deliver' | 'local_only' | 'suppressed' | 'duplicate'
    """
    key = event_key or resolve_event_key(event_type, alert_type)
    cat = CATALOG_BY_KEY.get(key) or CATALOG_BY_KEY["soft_stop_preview"]
    pol = get_policy(settings)
    rule = dict(pol["rules"].get(key) or _mode_rules("custom")[key])
    # Per-stock override (when inherit=False); P0 critical events remain strictly un-suppressible
    c6 = "".join(ch for ch in str(code or "") if ch.isdigit())
    st_ov = (pol.get("stock_overrides") or {}).get(c6) if len(c6) == 6 else None
    if st_ov and not st_ov.get("inherit", True):
        ov_rule = (st_ov.get("rules") or {}).get(key)
        if isinstance(ov_rule, dict):
            rule.update(ov_rule)
    ref = _now_bj(now)
    day = ref.date().isoformat()
    critical = bool(cat.get("critical"))
    if critical:
        rule["local_record"] = True
        rule["in_app"] = True
        rule["priority"] = "P0"
        rule["cooldown_min"] = None
    else:
        db.yield_if_patrol_active(max_wait=0.05)
    reasons: list[str] = []
    ensure_schema()
    with db.get_conn() as c:
        existing = c.execute("SELECT * FROM alert_event_log WHERE event_uid=?", (event_uid,)).fetchone()
        if existing:
            d = dict(existing)
            return {"decision": "duplicate", "event_key": key, "priority": d["priority"], "critical": critical,
                    "alert_id": d.get("alert_id"), "external_channels": [], "in_app": False, "desktop": False,
                    "voice": False, "local_record": False, "reasons": ["同一事件已记录（重启/重试/轮询不重复发送）"]}

        local = True if critical else bool(rule.get("local_record", True))
        in_app = True if critical else bool(rule.get("in_app"))
        desktop = bool(rule.get("desktop")) and in_app
        voice = bool(rule.get("voice")) and in_app
        ext = [ch for ch in (enabled_external or []) if ch in EXTERNAL and rule.get(ch)]
        counts = bool(cat.get("opportunity")) and not critical

        if not critical:
            cd = rule.get("cooldown_min")
            if cd is not None and int(cd) > 0 and code:
                last = c.execute(
                    """SELECT created_at FROM alert_event_log WHERE trade_date=? AND event_key=? AND code=?
                       AND decision IN ('deliver','local_only') ORDER BY created_at DESC LIMIT 1""",
                    (day, key, code),
                ).fetchone()
                if last:
                    try:
                        last_dt = dt.datetime.fromisoformat(str(last[0])).replace(tzinfo=BJ_TZ)
                        if (ref - last_dt).total_seconds() < int(cd) * 60:
                            reasons.append(f"冷却中（{cd}分钟）")
                    except ValueError:
                        pass
            if counts:
                ps = int(rule.get("per_stock_daily_max") or 0)
                if ps > 0 and code:
                    n = c.execute(
                        """SELECT count(*) FROM alert_event_log WHERE trade_date=? AND event_key=? AND code=?
                           AND counts_toward_limits=1 AND decision='deliver'""", (day, key, code)).fetchone()[0]
                    if n >= ps:
                        reasons.append(f"单股当日独立机会次数已达{ps}")
                dm = int(rule.get("daily_max") or 0)
                if dm > 0:
                    n = c.execute(
                        """SELECT count(*) FROM alert_event_log WHERE trade_date=? AND event_key=?
                           AND counts_toward_limits=1 AND decision='deliver'""", (day, key)).fetchone()[0]
                    if n >= dm:
                        reasons.append(f"该类提醒当日总数已达{dm}")

        if reasons and not critical:
            decision = "local_only" if local else "suppressed"
            in_app = desktop = voice = False
            ext = []
        elif not (in_app or ext):
            decision = "local_only" if local else "suppressed"
        else:
            decision = "deliver"
        c.execute(
            """INSERT OR IGNORE INTO alert_event_log
               (event_uid, trade_date, event_key, priority, code, cycle_id, decision, reasons_json, channels_json,
                in_app, desktop, voice, alert_id, counts_toward_limits, template_fingerprint, gate_json,
                policy_version, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?)""",
            (event_uid, day, key, str(rule.get("priority") or cat["priority"]), str(code or ""), int(cycle_id or 0),
             decision, json.dumps(reasons, ensure_ascii=False), json.dumps(ext), int(in_app), int(desktop), int(voice),
             int(counts), str((gate or {}).get("config_fingerprint") or ""),
             json.dumps(_compact_gate(gate), ensure_ascii=False), ALERT_POLICY_VERSION,
             ref.strftime("%Y-%m-%d %H:%M:%S")),
        )
    return {"decision": decision, "event_key": key, "priority": str(rule.get("priority") or cat["priority"]),
            "critical": critical, "local_record": local or critical, "in_app": in_app, "desktop": desktop,
            "voice": voice, "external_channels": ext, "reasons": reasons, "event_uid": event_uid}


def _compact_gate(gate: dict[str, Any] | None) -> dict[str, Any]:
    if not gate:
        return {}
    keep = ("event_class", "alert_mode", "match", "templates", "config_fingerprint", "config_version",
            "basic_pass", "template_pass", "failed", "pending", "intraday_live")
    return {k: gate.get(k) for k in keep if k in gate}


def attach_alert(event_uid: str, alert_id: int | None) -> None:
    if not alert_id:
        return
    ensure_schema()
    with db.get_conn() as c:
        c.execute("UPDATE alert_event_log SET alert_id=? WHERE event_uid=?", (int(alert_id), event_uid))


def annotate_alerts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add policy fields (priority / in_app / desktop / voice / marks) to alert rows for the UI."""
    if not rows:
        return rows
    ensure_schema()
    ids = [int(r["id"]) for r in rows if r.get("id") is not None]
    if not ids:
        return rows
    qmarks = ",".join("?" * len(ids))
    with db.get_conn() as c:
        logs = {int(r["alert_id"]): dict(r) for r in c.execute(
            f"SELECT alert_id, event_key, priority, in_app, desktop, voice, decision, gate_json FROM alert_event_log WHERE alert_id IN ({qmarks})", ids)}
        marks = {int(r["alert_id"]): dict(r) for r in c.execute(
            f"SELECT alert_id, mark, marked_at FROM alert_user_marks WHERE alert_id IN ({qmarks})", ids)}
    for r in rows:
        lg = logs.get(int(r.get("id") or 0))
        if lg:
            r["event_key"] = lg["event_key"]
            r["priority"] = lg["priority"]
            r["policy_in_app"] = bool(lg["in_app"])
            r["policy_desktop"] = bool(lg["desktop"])
            r["policy_voice"] = bool(lg["voice"])
            try:
                g = json.loads(lg.get("gate_json") or "{}")
            except ValueError:
                g = {}
            if g:
                r["gate"] = g
        mk = marks.get(int(r.get("id") or 0))
        if mk:
            r["user_mark"] = mk["mark"]
            r["user_marked_at"] = mk["marked_at"]
    return rows


USER_MARKS = {"viewed": "已查看", "ignore": "暂不关注", "watch": "继续观察"}


def mark_alert(alert_id: int, mark: str, note: str = "") -> dict[str, Any]:
    """User-side acknowledgement. Reflects ONLY what the software knows; never claims a phone read receipt."""
    if mark not in USER_MARKS:
        raise ValueError("未知标记")
    ensure_schema()
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn() as c:
        if not c.execute("SELECT 1 FROM alerts WHERE id=?", (int(alert_id),)).fetchone():
            raise ValueError("提醒不存在")
        c.execute(
            """INSERT INTO alert_user_marks(alert_id, mark, note, marked_at) VALUES(?,?,?,?)
               ON CONFLICT(alert_id) DO UPDATE SET mark=excluded.mark, note=excluded.note, marked_at=excluded.marked_at""",
            (int(alert_id), mark, str(note or "")[:200], now),
        )
    return {"ok": True, "alert_id": int(alert_id), "mark": mark, "label": USER_MARKS[mark], "marked_at": now}


def ignored_codes_today(day: str) -> set[str]:
    """Codes the user marked 暂不关注 today (suppresses non-critical repeats; P0 unaffected)."""
    ensure_schema()
    with db.get_conn() as c:
        rows = c.execute(
            """SELECT a.code FROM alert_user_marks m JOIN alerts a ON a.id=m.alert_id
               WHERE m.mark='ignore' AND substr(m.marked_at,1,10)=?""", (day,)).fetchall()
    return {str(r[0]) for r in rows}


def daily_stats(day: str | None = None) -> dict[str, Any]:
    ensure_schema()
    d = day or dt.datetime.now(BJ_TZ).date().isoformat()
    with db.get_conn() as c:
        rows = c.execute(
            "SELECT priority, event_key, decision, count(*) n FROM alert_event_log WHERE trade_date=? GROUP BY 1,2,3", (d,)
        ).fetchall()
    by_p: dict[str, dict[str, int]] = {p: {} for p in PRIORITIES}
    by_key: dict[str, dict[str, int]] = {}
    for r in rows:
        by_p.setdefault(r["priority"], {})[r["decision"]] = by_p.get(r["priority"], {}).get(r["decision"], 0) + int(r["n"])
        by_key.setdefault(r["event_key"], {})[r["decision"]] = int(r["n"])
    return {"trade_date": d, "by_priority": by_p, "by_event": by_key}


def catalog_payload() -> dict[str, Any]:
    return {
        "version": ALERT_POLICY_VERSION,
        "events": copy.deepcopy(EVENT_CATALOG),
        "channels": list(CHANNELS),
        "cooldown_choices": list(COOLDOWN_CHOICES),
        "priorities": [{"id": p, "label": PRIORITY_LABEL[p]} for p in PRIORITIES],
        "quick_modes": QUICK_MODES,
        "marks": USER_MARKS,
        "notes": [
            "最终外发渠道 = 本表事件开关 ∩ 渠道总开关(场景按钮/设置页) ∩ 动态推送总开关/研究推送授权；本表只能收窄，不能越权放宽。",
            "P0 关键风险始终本地记录并在应用内显示，不受快捷模式、研究开关、机会次数或手机渠道影响。",
            "研究与普通机会次数限制独立于正式交易额度、资金占用与风险预算（后者仍按原规则）。",
            "桌面弹窗与中文语音依赖浏览器页面在线；关闭浏览器后仅本地记录与手机渠道继续工作。",
        ],
    }
