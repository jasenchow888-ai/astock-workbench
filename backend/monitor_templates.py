"""v1.10.5 §3: monitoring-template selection, alert screening modes and the pre-dispatch alert gate.

Design rules (see docs/reports/v1105):
- The gate is evaluated BEFORE any research/opportunity alert is created or dispatched.
- A stock that merely touches its prior-5-day low never qualifies as a "quality opportunity" by itself.
- Conditions are split into pre-market-known / intraday-live / pending-stabilisation / pending-final-audit.
  A condition without evidence is reported as pending, never as passed.
- Template params are read from the saved strategies (no copies); the config fingerprint is frozen into every
  alert record so historical alerts keep their original template version.
- Nothing here changes official V1 / V2.1 rules, formal quotas, cash reservation or risk budgets.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from . import db

MONITOR_TEMPLATES_VERSION = "v1.10.5-monitor-templates-1"

ALERT_MODES: dict[str, dict[str, str]] = {
    "strict": {
        "label": "严格筛选",
        "desc": "所选模板全部已启用且适用于当前阶段的条件均通过，并通过基础资格，才作为机会提醒。",
    },
    "basic_pattern": {
        "label": "基础筛选＋形态观察",
        "desc": "通过基本面/流动性/风险基础条件即可提前观察，技术条件或正式终审未完成时明确列出待核项。",
    },
    "full_research": {
        "label": "全量形态研究",
        "desc": "保留全部五日低点形态研究记录；未通过筛选的仅作形态研究提醒（默认仅本地记录），不视为优质选股或入场机会。",
    },
}

MATCH_MODES = {"any": "满足任一模板", "all": "同时满足全部模板"}

# Realtime support registry. Only templates with a causal intraday check implemented in
# intraday_scanner._template_live_check / the 5-day-low research funnel are selectable.
TEMPLATE_SUPPORT: dict[str, dict[str, str]] = {
    "v1_ultrashort": {"realtime": "intraday", "note": "盘中实时：价格/涨跌幅/MA60/波动/均额/换手/量比/距前高/回踩形态"},
    "v2_slowbull": {"realtime": "intraday_with_close_confirm", "note": "盘中实时回踩；收阳条件须尾盘/收盘确认（待核）"},
    "minervini_vcp": {"realtime": "intraday_with_premarket_features", "note": "VCP收缩比取上一完整交易日（盘前已知）+ 盘中实时条件"},
    "rps_leader_dip": {"realtime": "intraday_with_premarket_features", "note": "RPS取上一完整交易日排名（盘前已知）+ 盘中实时均线结构"},
    "v1_5d_low_research": {"realtime": "research_pool", "note": "五日低点A/B研究漏斗：硬排除+可配置过滤（盘中实时）"},
}

DEFAULT_MONITOR_TEMPLATES = {
    "templates": ["v1_5d_low_research"],
    "match": "any",
    "alert_mode": "strict",
}


def template_support(strategy_id: str, engine_type: str | None = None) -> dict[str, str]:
    if strategy_id in TEMPLATE_SUPPORT:
        return TEMPLATE_SUPPORT[strategy_id]
    et = engine_type or ""
    if et in TEMPLATE_SUPPORT:
        return TEMPLATE_SUPPORT[et]
    # user-defined templates run the generic causal intraday check (near-MA / volume) with their own params
    return {"realtime": "intraday", "note": "自定义模板：按其保存参数执行通用盘中因果检测（价格/均线/量比/均额等）"}


def list_selectable_templates() -> list[dict[str, Any]]:
    out = []
    for st in db.list_strategies():
        sid = st["id"]
        sup = template_support(sid, st.get("engine_type"))
        out.append({
            "id": sid,
            "name": st.get("name") or sid,
            "engine_type": st.get("engine_type") or "",
            "is_builtin": bool(st.get("is_builtin")),
            "realtime": sup["realtime"],
            "note": sup["note"],
            "selectable": sup["realtime"] not in ("none", ""),
            "updated_at": st.get("updated_at") or "",
        })
    if not any(x["id"] == "v1_5d_low_research" for x in out):
        sup = TEMPLATE_SUPPORT["v1_5d_low_research"]
        out.append({"id": "v1_5d_low_research", "name": "五日低点A/B研究", "engine_type": "v1_5d_low_research",
                    "is_builtin": True, "realtime": sup["realtime"], "note": sup["note"], "selectable": True, "updated_at": ""})
    return out


def _template_param_payload(template_ids: list[str]) -> list[dict[str, Any]]:
    payload = []
    for sid in template_ids:
        st = db.get_strategy(sid) or {}
        payload.append({"id": sid, "updated_at": st.get("updated_at") or "", "params": st.get("params") or {}})
    return payload


def get_monitor_config(settings: dict | None = None) -> dict[str, Any]:
    s = settings if settings is not None else db.get_settings()
    raw = {**DEFAULT_MONITOR_TEMPLATES, **(s.get("monitor_templates") or {})}
    known = {x["id"] for x in list_selectable_templates()}
    templates = [t for t in (raw.get("templates") or []) if t in known] or ["v1_5d_low_research"]
    match = raw.get("match") if raw.get("match") in MATCH_MODES else "any"
    mode = raw.get("alert_mode") if raw.get("alert_mode") in ALERT_MODES else "strict"
    payload = {"templates": templates, "match": match, "alert_mode": mode,
               "params": _template_param_payload(templates), "version": MONITOR_TEMPLATES_VERSION}
    fp = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    return {
        "templates": templates,
        "match": match,
        "alert_mode": mode,
        "alert_mode_label": ALERT_MODES[mode]["label"],
        "version": MONITOR_TEMPLATES_VERSION,
        "config_fingerprint": fp,
        "saved_at": str(raw.get("saved_at") or ""),
    }


def save_monitor_config(payload: dict[str, Any]) -> dict[str, Any]:
    """Only touches settings.monitor_templates — never strategy params, money, ledgers or risk limits."""
    import datetime as _dt
    known = {x["id"]: x for x in list_selectable_templates()}
    tpls = [t for t in (payload.get("templates") or []) if t in known and known[t]["selectable"]]
    if not tpls:
        raise ValueError("至少选择一个具备盘中因果检测的模板")
    match = payload.get("match") or "any"
    mode = payload.get("alert_mode") or "strict"
    if match not in MATCH_MODES:
        raise ValueError("未知模板组合方式")
    if mode not in ALERT_MODES:
        raise ValueError("未知提醒筛选模式")
    cur = db.get_settings()
    cur["monitor_templates"] = {
        "templates": tpls, "match": match, "alert_mode": mode,
        "saved_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    db.save_settings(cur)
    return get_monitor_config()


def evaluate_alert_gate(
    code: str,
    name: str,
    *,
    meta: dict[str, Any] | None,
    s1: dict[str, Any] | None,
    funnel: dict[str, Any] | None,
    quote_fresh: bool,
    market_level: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Decide — BEFORE any alert is created — whether this stock may be presented as a qualified opportunity.

    Returns event_class:
      - ``qualified``   : passes the selected templates (per match mode) and basic eligibility → P2 opportunity
      - ``basic_only``  : basic eligibility passed, technical/final items pending (only in basic_pattern mode → P2 early obs)
      - ``pattern_only``: failed or unverified → research record only (never a quality opportunity)
    """
    meta = meta or {}
    templates = list(cfg.get("templates") or [])
    mode = cfg.get("alert_mode") or "strict"
    match = cfg.get("match") or "any"
    premarket_known: list[str] = []
    intraday_live: list[str] = []
    pending: list[str] = []
    failed: list[str] = []

    # ---- basic eligibility (ST / liquidity / quote freshness / hard exclusions / fundamentals per template) ----
    basic_fail: list[str] = []
    nm = str(name or meta.get("name") or "")
    if "ST" in nm.upper() or "退" in nm:
        basic_fail.append("ST/退市风险股")
    if not quote_fresh:
        basic_fail.append("实时行情过期或无效")
    hard = (funnel or {}).get("hard_exclusions") or []
    for h in hard:
        basic_fail.append(str(h.get("label") or h.get("key")))
    amt20 = (s1 or {}).get("amt20_yi")
    if amt20 is None and funnel is None:
        pending.append("20日均额待核（实时成交额缺失）")
    fund = meta.get("fund") or meta.get("fundamentals") or {}
    reach = set(meta.get("strategies") or [])
    premarket_known.append("盘前可达池：价格/波动/MA60可达/基本面门槛按模板参数预筛")

    # ---- per-template verdicts ----
    per_tpl: dict[str, dict[str, Any]] = {}
    checks = (s1 or {}).get("template_checks") or {}
    for sid in templates:
        if sid == "v1_5d_low_research":
            if funnel is None:
                per_tpl[sid] = {"status": "pending", "failed": [], "pending": ["五日低点研究漏斗未评估"]}
                continue
            f_fail = [str(f.get("reason") or f.get("label")) for f in (funnel.get("configurable_filters") or []) if f.get("enabled") and not f.get("passed")]
            f_fail += [str(h.get("reason") or h.get("label")) for h in hard]
            per_tpl[sid] = {"status": "failed" if f_fail else "passed", "failed": f_fail, "pending": []}
            continue
        if sid not in reach:
            per_tpl[sid] = {"status": "failed", "failed": ["不在该模板盘前可达池（价格/波动/均线/基本面门槛未满足或数据未核验）"], "pending": []}
            continue
        ck = checks.get(sid)
        if not ck:
            per_tpl[sid] = {"status": "pending", "failed": [], "pending": ["盘中模板检测未完成（行情缺失/过期/除权待核）"]}
            continue
        if ck.get("failed"):
            per_tpl[sid] = {"status": "failed", "failed": list(ck["failed"]), "pending": list(ck.get("pending") or [])}
        elif ck.get("pending"):
            per_tpl[sid] = {"status": "pending_close", "failed": [], "pending": list(ck["pending"])}
        else:
            per_tpl[sid] = {"status": "passed", "failed": [], "pending": []}
        intraday_live.extend(ck.get("passed_items") or [])

    def _ok(v: dict[str, Any], allow_pending: bool) -> bool:
        return v["status"] == "passed" or (allow_pending and v["status"] in ("pending", "pending_close"))

    strict_vals = [_ok(v, False) for v in per_tpl.values()]
    loose_vals = [_ok(v, True) for v in per_tpl.values()]
    if match == "all":
        tpl_pass_strict = bool(strict_vals) and all(strict_vals)
        tpl_pass_loose = bool(loose_vals) and all(loose_vals)
    else:
        tpl_pass_strict = any(strict_vals)
        tpl_pass_loose = any(loose_vals)
    for sid, v in per_tpl.items():
        failed.extend(f"[{sid}] {x}" for x in v["failed"])
        pending.extend(f"[{sid}] {x}" for x in v["pending"])

    basic_pass = not basic_fail
    # Stabilisation & final audit are NEVER marked passed here; they are reported as pending items.
    pending.append("分钟企稳/突破回踩确认（待状态机证据）")
    pending.append("30天公告排雷与仓位/费用终审（动态巡检不替代正式终审）")
    if market_level == "red":
        pending.append("大盘红灯：正式入场受限，仅授权逆势研究观察")
    elif market_level not in ("green", "yellow"):
        pending.append("大盘状态未确认：按既有风控门禁暂停正式入场")

    if mode == "basic_pattern":
        qualified = basic_pass and tpl_pass_strict
        early = basic_pass and (not qualified) and tpl_pass_loose
        event_class = "qualified" if qualified else ("basic_only" if early else "pattern_only")
    else:
        event_class = "qualified" if (basic_pass and tpl_pass_strict) else "pattern_only"

    return {
        "event_class": event_class,
        "external_candidate": event_class in ("qualified", "basic_only"),
        "basic_pass": basic_pass,
        "basic_fail": basic_fail,
        "template_pass": tpl_pass_strict,
        "template_verdicts": per_tpl,
        "premarket_known": premarket_known,
        "intraday_live": sorted(set(intraday_live)),
        "pending": pending,
        "failed": basic_fail + failed,
        "alert_mode": mode,
        "match": match,
        "templates": templates,
        "config_fingerprint": cfg.get("config_fingerprint", ""),
        "config_version": cfg.get("version", MONITOR_TEMPLATES_VERSION),
        "fundamentals_present": bool(fund),
    }
