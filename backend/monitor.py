"""盘中实时盯盘监控与多渠道提醒（桌面/应用内弹窗 + QQ邮箱推微信 + 飞书 + 钉钉）"""
import base64
from concurrent.futures import ThreadPoolExecutor, wait
import datetime as dt
import hashlib
import hmac
import json
import smtplib
import ssl
from .operations import event
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.mime.text import MIMEText

from backend.db import (
    add_alert, get_conn,
    get_meta,
    get_quota_usage,
    get_settings,
    is_code_voided_today,
    list_trades,
    list_watchlist,
    record_daily_void,
    reserve_opportunity_event,
    set_meta,
    update_opportunity_delivery,
    update_trade_peak_price,
)
from backend.market_data import (
    fetch_intraday_series,
    fetch_realtime_quotes,
    is_quote_fresh_for_live,
    local_holding_bars,
    now_beijing,
)
from backend.net import AmbiguousDeliveryError, smart_post_json
from backend.strategies import get_market_session_info, get_market_thermometer, update_shared_market_state
from backend.telemetry import record_monitor_patrol

MONITOR_STATE = {
    "running": False,
    "last_check_at": "",
    "last_duration_ms": 0.0,
    "checked_count": 0,
    "last_summary": "盘中监控尚未启动",
    "quote_warnings": {},
    "holding_protection_degraded": False,
    "holding_quote_fail_streak": {},
    "snapshots": {},
}
_STOP_EVENT = threading.Event()
_MONITOR_THREAD: threading.Thread | None = None
_EVAL_LOCK = threading.Lock()
_RECENT_ALERT_KEYS: dict[str, dict] = {}
_HOLDING_OBS_PREV: dict = {}
_LAST_PATROL_TS: float | None = None
_MAX_PUSH_RETRIES = 3
_RETRY_BACKOFF_SEC = 60.0

_CHANNEL_NAME_MAP = {
    "feishu": "feishu",
    "飞书": "feishu",
    "dingtalk": "dingtalk",
    "钉钉": "dingtalk",
    "email": "email",
    "qq邮箱": "email",
    "QQ邮箱": "email",
    "邮箱": "email",
}


def _enabled_external_channels(settings: dict | None = None) -> list[str]:
    cfg = (settings or get_settings()).get("notify", {})
    out: list[str] = []
    if bool(cfg.get("feishu_enabled", False)) and (cfg.get("feishu_webhook") or "").strip():
        out.append("feishu")
    if bool(cfg.get("dingtalk_enabled", False)) and (cfg.get("dingtalk_webhook") or "").strip():
        out.append("dingtalk")
    em = cfg.get("email", {}) or {}
    if bool(em.get("enabled")) and (em.get("sender") or "").strip() and (em.get("auth_code") or "").strip() and (em.get("receiver") or "").strip():
        out.append("email")
    return out


def _normalize_channel_list(raw_channels) -> list[str]:
    if not raw_channels:
        return []
    out = []
    for item in raw_channels:
        s = str(item or "").split("(",1)[0].strip()
        mapped = _CHANNEL_NAME_MAP.get(s) or _CHANNEL_NAME_MAP.get(s.lower())
        if mapped and mapped not in out:
            out.append(mapped)
    return out


def _load_delivery_state(today_str: str) -> dict[str, dict]:
    """加载当日持久化告警送达状态，重启后仍保持已成功通道的去重与失败通道的有限重试"""
    saved = get_meta("alert_delivery_state", {})
    if isinstance(saved, dict):
        for k, v in saved.items():
            if k.startswith(today_str + ":") and isinstance(v, dict) and k not in _RECENT_ALERT_KEYS:
                _RECENT_ALERT_KEYS[k] = dict(v)
    # Prune prior days
    for k in list(_RECENT_ALERT_KEYS.keys()):
        if not k.startswith(today_str + ":"):
            _RECENT_ALERT_KEYS.pop(k, None)
    return _RECENT_ALERT_KEYS


def _save_delivery_state(today_str: str) -> None:
    pruned = {k: v for k, v in _RECENT_ALERT_KEYS.items() if k.startswith(today_str + ":")}
    set_meta("alert_delivery_state", pruned)


def _is_voided_today(today_str: str, code: str, reason: str) -> bool:
    try:
        if is_code_voided_today(today_str, code, reasons=(reason,)):
            return True
    except Exception:
        pass
    voids = get_meta("watchlist_daily_voids", {})
    if not isinstance(voids, dict):
        return False
    return bool(voids.get(f"{today_str}:{code}:{reason}"))


def _mark_voided_today(
    today_str: str,
    code: str,
    reason: str,
    *,
    source: str = "watchlist",
    invalid_price: float = 0.0,
    triggered_price: float = 0.0,
    triggered_at: str = "",
) -> None:
    try:
        record_daily_void(
            today_str,
            code,
            reason,
            source=source,
            invalid_price=invalid_price,
            triggered_price=triggered_price,
            triggered_at=triggered_at,
        )
    except Exception:
        pass
    voids = get_meta("watchlist_daily_voids", {})
    if not isinstance(voids, dict):
        voids = {}
    pruned = {k: v for k, v in voids.items() if k.startswith(today_str + ":")}
    pruned[f"{today_str}:{code}:{reason}"] = True
    try:
        set_meta("watchlist_daily_voids", pruned)
    except Exception:
        pass


def _post_json_smart(url: str, payload: dict) -> tuple[dict, str]:
    """智能发送非幂等 Webhook JSON（idempotent=False：仅可证明发前失败时允许换路，读超时/中断绝不换路二次提交）"""
    return smart_post_json(url, payload, timeout=5.0, route_group="notification", return_route=True, idempotent=False)


def _build_feishu_payload(title: str, body: str, secret: str = "", keyword: str = "") -> dict:
    kw_prefix = f"[{keyword}] " if (keyword and keyword not in title and keyword not in body) else ""
    text = f"{kw_prefix}【A股工作台】{title}\n{body}"
    payload: dict = {"msg_type": "text", "content": {"text": text}}
    if secret:
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{secret}"
        hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        payload["timestamp"] = ts
        payload["sign"] = base64.b64encode(hmac_code).decode("utf-8")
    return payload


def _build_dingtalk_request(webhook: str, title: str, body: str, secret: str = "", keyword: str = "") -> tuple[str, dict]:
    url = webhook
    if secret:
        ts = str(round(time.time() * 1000))
        string_to_sign = f"{ts}\n{secret}"
        hmac_code = hmac.new(
            secret.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}timestamp={ts}&sign={sign}"
    kw_prefix = f"[{keyword}] " if (keyword and keyword not in title and keyword not in body) else ""
    content = f"{kw_prefix}【A股工作台】{title}\n{body}"
    # 钉钉官方字段必须为 msgtype（无下划线），之前误写为 msg_type 会被钉钉静默拒收
    payload = {"msgtype": "text", "text": {"content": content}}
    return url, payload


def _explain_feishu_error(resp: dict) -> str:
    code = resp.get("code", resp.get("StatusCode"))
    msg = str(resp.get("msg") or resp.get("StatusMessage") or resp.get("_raw") or "未知错误")
    if code == 19024 or "Key Words" in msg:
        return f"飞书拒收(code={code})：未命中机器人【自定义关键词】，请把飞书里设置的关键词填到上方「飞书关键词」框中"
    if code == 19021 or "sign" in msg.lower():
        return f"飞书拒收(code={code})：签名校验失败，请检查「飞书加签密钥」是否完整复制"
    if code == 19022 or "ip" in msg.lower():
        return f"飞书拒收(code={code})：开启了 IP 白名单（开梯子会变 IP），建议在飞书机器人设置改用「自定义关键词」或「签名校验」"
    return f"飞书返回失败(code={code})"


def _explain_dingtalk_error(resp: dict) -> str:
    errcode = resp.get("errcode")
    errmsg = str(resp.get("errmsg") or resp.get("_raw") or "未知错误")
    low = errmsg.lower()
    if errcode == 310000 and "keyword" in low:
        return "钉钉拒收(310000)：未命中机器人【自定义关键词】，请把钉钉里设置的关键词填到上方「钉钉关键词」框中（或把钉钉关键词设为“A股”）"
    if errcode == 310000 and ("sign" in low or "timestamp" in low):
        return "钉钉拒收(310000)：开启了【加签】，请把钉钉机器人的 SEC... 密钥复制到上方「钉钉加签密钥」框中"
    if errcode == 310000 and "ip" in low:
        return "钉钉拒收(310000)：开启了【IP白名单】（开梯子后 IP 会变化），建议在钉钉机器人设置改用「自定义关键词」或「加签」"
    return f"钉钉返回失败(errcode={errcode})"


def _is_ambiguous_transport_error(exc: Exception) -> bool:
    """区分「响应超时/连接中断（服务端可能已收，结果未知）」与「明确拒绝/配置缺失」"""
    if isinstance(exc, (AmbiguousDeliveryError, TimeoutError, socket.timeout, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
        return True
    low = str(exc or "").lower()
    return any(tok in low for tok in ("timed out", "timeout", "read timed out", "connection reset", "remote end closed", "结果未知"))


def dispatch_external_notification(
    title: str,
    body: str,
    return_detail: bool = False,
    only_channel: str | None = None,
    temporary: dict | None = None,
):
    cfg = temporary if temporary is not None else get_settings().get("notify", {})
    sent = []
    errors = []
    details = []

    want_feishu = only_channel in (None, "all", "feishu")
    want_ding = only_channel in (None, "all", "dingtalk")
    want_email = only_channel in (None, "all", "email")

    # 1. Feishu (飞书)
    feishu_enabled = bool(cfg.get("feishu_enabled")) if only_channel in (None, "all") else want_feishu
    feishu = (cfg.get("feishu_webhook") or "").strip()
    feishu_secret = (cfg.get("feishu_secret") or "").strip()
    feishu_keyword = (cfg.get("feishu_keyword") or "").strip()
    if want_feishu and feishu_enabled:
        if not feishu:
            err_txt = "飞书已开启，但尚未填写 Webhook 地址"
            errors.append(err_txt)
            details.append({"channel": "feishu", "ok": False, "outcome": "failed", "route": "", "message": err_txt})
        else:
            try:
                payload = _build_feishu_payload(title, body, secret=feishu_secret, keyword=feishu_keyword)
                resp, route = _post_json_smart(feishu, payload)
                ok_feishu = (resp.get("code") == 0) or (resp.get("StatusCode") == 0)
                if ok_feishu:
                    sent.append(f"飞书({route})")
                    details.append({"channel": "feishu", "ok": True, "outcome": "platform_accepted", "route": route, "message": f"平台已接受（{route}）"})
                else:
                    err_txt = _explain_feishu_error(resp)
                    errors.append(err_txt)
                    details.append({"channel": "feishu", "ok": False, "outcome": "failed", "route": route, "message": err_txt})
            except Exception as e:
                outcome = "unknown" if _is_ambiguous_transport_error(e) else "failed"
                err_txt = f"飞书网络{'超时/结果未知' if outcome == 'unknown' else '发送失败'}"
                errors.append(err_txt)
                details.append({"channel": "feishu", "ok": False, "outcome": outcome, "route": "", "message": err_txt})

    # 2. DingTalk (钉钉)
    ding_enabled = bool(cfg.get("dingtalk_enabled")) if only_channel in (None, "all") else want_ding
    ding = (cfg.get("dingtalk_webhook") or "").strip()
    ding_secret = (cfg.get("dingtalk_secret") or "").strip()
    ding_keyword = (cfg.get("dingtalk_keyword") or "").strip()
    if want_ding and ding_enabled:
        if not ding:
            err_txt = "钉钉已开启，但尚未填写 Webhook 地址"
            errors.append(err_txt)
            details.append({"channel": "dingtalk", "ok": False, "outcome": "failed", "route": "", "message": err_txt})
        else:
            try:
                url, payload = _build_dingtalk_request(ding, title, body, secret=ding_secret, keyword=ding_keyword)
                resp, route = _post_json_smart(url, payload)
                if resp.get("errcode") == 0:
                    sent.append(f"钉钉({route})")
                    details.append({"channel": "dingtalk", "ok": True, "outcome": "platform_accepted", "route": route, "message": f"平台已接受（{route}）"})
                else:
                    err_txt = _explain_dingtalk_error(resp)
                    errors.append(err_txt)
                    details.append({"channel": "dingtalk", "ok": False, "outcome": "failed", "route": route, "message": err_txt})
            except Exception as e:
                outcome = "unknown" if _is_ambiguous_transport_error(e) else "failed"
                err_txt = f"钉钉网络{'超时/结果未知' if outcome == 'unknown' else '发送失败'}"
                errors.append(err_txt)
                details.append({"channel": "dingtalk", "ok": False, "outcome": outcome, "route": "", "message": err_txt})

    # 3. Email (QQ邮箱免费推微信：自动兼容 SSL 465 与 STARTTLS 587 双端口，并自动去除授权码空格)
    ecfg = cfg.get("email", {})
    email_enabled = bool(ecfg.get("enabled")) if only_channel in (None, "all") else want_email
    sender = (ecfg.get("sender") or "").strip()
    auth_code = (ecfg.get("auth_code") or "").replace(" ", "").strip()
    receiver = (ecfg.get("receiver") or "").strip()
    if want_email and email_enabled:
        if not (sender and auth_code and receiver):
            err_txt = "QQ邮箱已开启，请补全发件邮箱、16位授权码和收件邮箱"
            errors.append(err_txt)
            details.append({"channel": "email", "ok": False, "outcome": "failed", "route": "", "message": err_txt})
        else:
            msg = MIMEText(body, "plain", "utf-8")
            msg["Subject"] = f"【A股工作台】{title}"
            msg["From"] = sender
            msg["To"] = receiver
            host = (ecfg.get("smtp_host") or "smtp.qq.com").strip()
            port = int(ecfg.get("smtp_port") or 465)
            methods = [("starttls", 587), ("ssl", 465)] if port == 587 else [("ssl", port), ("starttls", 587)]
            last_err = None
            ok_email = False
            submitted = False
            for mode, p in methods:
                try:
                    if mode == "ssl":
                        with smtplib.SMTP_SSL(host, p, timeout=8,context=ssl.create_default_context()) as s:
                            s.login(sender, auth_code)
                            submitted = True
                            s.sendmail(sender, [receiver], msg.as_string())
                    else:
                        with smtplib.SMTP(host, p, timeout=12) as s:
                            s.ehlo()
                            s.starttls(context=ssl.create_default_context())
                            s.ehlo()
                            s.login(sender, auth_code)
                            submitted = True
                            s.sendmail(sender, [receiver], msg.as_string())
                    sent.append("QQ邮箱")
                    details.append({"channel": "email", "ok": True, "outcome": "platform_accepted", "route": f"SMTP:{p}", "message": f"平台已接受（SMTP {p}）"})
                    ok_email = True
                    break
                except Exception as e:
                    last_err = e
                    if submitted:
                        break
            if not ok_email and last_err is not None:
                outcome = "unknown" if submitted or _is_ambiguous_transport_error(last_err) else "failed"
                err_txt = f"邮箱{'超时/结果未知' if outcome == 'unknown' else '发送失败'}"
                errors.append(err_txt)
                details.append({"channel": "email", "ok": False, "outcome": outcome, "route": "", "message": err_txt})

    if return_detail:
        return {
            "ok": len(sent) > 0 and len(errors) == 0,
            "partial_ok": len(sent) > 0,
            "has_unknown": any(d.get("outcome") == "unknown" for d in details),
            "channels": sent,
            "errors": errors,
            "details": details,
        }
    return sent


def _calc_holding_trail_metrics(
    code: str,
    buy_date: str,
    live_price: float,
    high_today: float,
    today_str: str,
    peak_price_db: float = 0.0,
    trade_id: int | None = None,
) -> tuple[float, float]:
    """用本地历史 K 线 + 经核验的买入后峰值计算 (实时MA5, 买入后可核对最高价)，用于 +6% 启动后的尾盘破 MA5 移动止盈。
    v1.6.2 纠偏（Q5）：
    - 历史 K 线严格只统计 date > buy_date（绝不包含买入日全天高点）。
    - 买入当日（today_str == buy_date）严格屏蔽 high_today（可能含买入前早盘冲高），仅以建仓后实际观测到的 live_price 与 DB peak_price 为准。
    - 买入次日及之后（today_str > buy_date），high_today 必然发生在持股期间，可与历史高点合并并回写 peak_price。
    """
    is_buy_day = bool(buy_date) and (today_str <= buy_date)
    if is_buy_day:
        observed = max(float(peak_price_db or 0.0), float(live_price or 0.0))
    else:
        observed = max(float(peak_price_db or 0.0), float(live_price or 0.0), float(high_today or 0.0))

    if trade_id is not None and observed > float(peak_price_db or 0.0):
        try:
            observed = max(observed, update_trade_peak_price(trade_id, observed))
        except Exception:
            pass

    max_high = observed
    try:
        bars = local_holding_bars(code)
        if not bars:
            return 0.0, max_high
        hist_before_today = [b for b in bars if str(b.get("date", "")) < today_str]
        if buy_date:
            for b in hist_before_today:
                # Strictly AFTER buy_date only! Never include buy_date's full-day high!
                if str(b.get("date", "")) > buy_date:
                    bh = float(b.get("high") or b.get("close") or 0.0)
                    if bh > max_high:
                        max_high = bh
        closes = [float(b["close"]) for b in hist_before_today]
        if len(closes) < 4:
            closes = [float(b["close"]) for b in bars[:-1]]
        recent4 = closes[-4:]
        ma5_live = round((sum(recent4) + float(live_price)) / 5.0, 2) if len(recent4) == 4 else 0.0
        return ma5_live, max_high
    except Exception:
        return 0.0, max_high


def _check_market_light_transition(mkt: dict, emit_fn) -> None:
    """监测大盘红绿灯切换（如红/黄转绿、绿转红），仅在确认/实时有效指数下触发，推送失败可重试且不提前吞掉状态"""
    try:
        cur_level = str(mkt.get("level") or "")
        freshness = str(mkt.get("freshness") or "")
        if mkt.get("is_demo") or cur_level not in ("green", "yellow", "red") or freshness not in ("confirmed_close", "intraday_live"):
            return

        prev_level = str(get_meta("last_market_light", "") or "")
        pending_sw = get_meta("pending_market_switch", None)

        if not prev_level:
            set_meta("last_market_light", cur_level)
            return

        target_switch = None
        if cur_level != prev_level:
            target_switch = {"from": prev_level, "to": cur_level}
            set_meta("pending_market_switch", target_switch)
        elif isinstance(pending_sw, dict) and pending_sw.get("to") == cur_level:
            # Previous dispatch failed while light remained at cur_level -> allow retry!
            target_switch = pending_sw

        if not target_switch:
            return

        from_lvl = target_switch["from"]
        to_lvl = target_switch["to"]
        label_map = {"green": "绿灯", "yellow": "黄灯", "red": "红灯"}
        prev_lbl = label_map.get(from_lvl, from_lvl)
        fresh_tag = "（盘中观察，最终以15:00收盘确认为准）" if freshness == "intraday_live" else "（收盘已确认）"

        if to_lvl == "green":
            title = f"大盘状态变化：由{prev_lbl}转绿灯"
            msg = (
                f"上证指数 {mkt['close']:.2f} 位于20日线({mkt['ma20']:.2f})上方{fresh_tag}。"
                "注：此为大盘状态变化通知，非自动开仓许可，实盘仍须满足全部仓位与盈亏比纪律。"
            )
        elif to_lvl == "red":
            title = f"大盘状态变化：由{prev_lbl}转红灯防守"
            msg = f"上证指数 {mkt['close']:.2f} 跌破20日线({mkt['ma20']:.2f})与60日线({mkt['ma60']:.2f}){fresh_tag}，暂停实盘新开仓，优先管好现有持仓。"
        else:
            title = f"大盘状态变化：由{prev_lbl}转黄灯震荡"
            msg = f"上证指数 {mkt['close']:.2f} 位于60日线上方但低于20日线({mkt['ma20']:.2f}){fresh_tag}，V2.1 不具备绿灯开仓资格，严控追高。"

        res_state = emit_fn("000001", "上证指数", "mkt_000001", f"mkt_switch_{from_lvl}_to_{to_lvl}", to_lvl, "info", title, msg, float(mkt["close"]))
        if res_state in ("delivered", "local_only", "exhausted","cooled","unknown"):
            set_meta("last_market_light", to_lvl)
            set_meta("pending_market_switch", None)
    except Exception:
        pass


def _is_high_open_gt_3pct(open_p: float, prev_c: float) -> bool:
    """严格按分单位整数交叉相乘判断高开是否严格大于 +3%：open_cents * 100 > prev_cents * 103。
    例：10.00 -> 10.30 (1030*100 == 1000*103) 返回 False；19.98 -> 20.58 (205800 > 205794) 返回 True。
    """
    if open_p <= 0 or prev_c <= 0:
        return False
    open_cents = int(round(open_p * 100))
    prev_cents = int(round(prev_c * 100))
    return open_cents * 100 > prev_cents * 103


# Dedicated per-channel pools: critical/holding alerts are strictly isolated from research alerts
# so slow/timeout research webhooks can NEVER block or starve holding hard-stop risk alerts!
_POOLS = {ch: ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"crit-{ch}")
          for ch in ("feishu", "dingtalk", "email")}
_SLOTS = {ch: threading.BoundedSemaphore(32) for ch in _POOLS}
_RESEARCH_POOLS = {ch: ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"res-{ch}")
                   for ch in ("feishu", "dingtalk", "email")}
_RESEARCH_SLOTS = {ch: threading.BoundedSemaphore(16) for ch in _RESEARCH_POOLS}

_QUEUE_LOCK = threading.Lock()
_NOTIFY_QUEUE_STATS: dict[str, dict] = {
    ch: {
        "queued": 0, "in_flight": 0, "platform_accepted": 0,
        "failed": 0, "unknown": 0, "queue_full_drops": 0,
        "last_outcome": "", "last_error": "", "last_error_at": "",
    }
    for ch in ("feishu", "dingtalk", "email")
}
_RECOVERY_QUEUE: list[dict] = []  # Bounded retry buffer for queue-full / explicit-failed items (TTL <= 180s)
_RECOVERY_TTL_SEC = 180.0
_RECOVERY_MAX_LEN = 32


def get_notification_queue_status() -> dict:
    with _QUEUE_LOCK:
        per_ch = {ch: dict(st) for ch, st in _NOTIFY_QUEUE_STATS.items()}
        rec_n = len(_RECOVERY_QUEUE)
    degraded = any(
        st["queue_full_drops"] > 0 or st["last_outcome"] in ("failed", "unknown")
        for st in per_ch.values()
    )
    return {
        "channels": per_ch,
        "recovery_pending": rec_n,
        "degraded": degraded,
        "status_note": (
            f"部分外部通知通道存在失败/超时或队列满（待恢复 {rec_n} 条）；持仓硬止损使用独立高优先级通道不受影响"
            if degraded
            else "外部通知异步队列正常（平台受理≠手机已读，持仓风控与研究通知通道严格隔离）"
        ),
    }


def _sync_opportunity_outcome(sig_id: str | None, outcome: str, *, is_red: bool = False, detail: str = "") -> None:
    if not sig_id:
        return
    try:
        if outcome == "platform_accepted":
            update_opportunity_delivery(
                sig_id,
                status="countertrend_sent" if is_red else "pattern_obs_sent",
                delivery_status="platform_accepted",
            )
        elif outcome == "unknown":
            update_opportunity_delivery(
                sig_id,
                status="countertrend_unknown" if is_red else "unknown",
                delivery_status="unknown",
                reject_reason=detail or "外部通知超时或结果未知（保留防重占位，不视为手机已送达）",
            )
        elif outcome == "queued":
            update_opportunity_delivery(
                sig_id,
                status="countertrend_local" if is_red else "pattern_obs_local",
                delivery_status="queued",
            )
        elif outcome == "queue_full":
            update_opportunity_delivery(
                sig_id,
                status="countertrend_local" if is_red else "pattern_obs_local",
                delivery_status="queue_full",
                reject_reason=detail or "外部通知队列已满，已转本地提醒并加入有限恢复队列",
            )
        elif outcome == "failed":
            update_opportunity_delivery(
                sig_id,
                status="failed",
                delivery_status="failed",
                reject_reason=detail or "外部通知发送明确失败",
            )
    except Exception as exc:
        event("notification", "FAILED", correlation=f"sync_opp({sig_id}): {exc}"[:140])


def _deliver(alert_id, ch, title, msg, *, sig_id: str | None = None, is_red: bool = False, slots_map=None):
    outcome = "unknown"
    err_detail = ""
    slots = slots_map if slots_map is not None else _SLOTS
    with _QUEUE_LOCK:
        _NOTIFY_QUEUE_STATS[ch]["in_flight"] += 1
    try:
        if ch not in _enabled_external_channels():
            outcome = "failed"
            err_detail = "通道未启用或缺少配置"
        else:
            result = dispatch_external_notification(title, msg, return_detail=True, only_channel=ch)
            if isinstance(result, dict):
                detail = next((d for d in result.get("details", []) if d.get("channel") == ch), {})
                channels = _normalize_channel_list(result.get("channels"))
                if detail.get("outcome") == "unknown" or result.get("has_unknown"):
                    outcome = "unknown"
                    err_detail = str(detail.get("error") or "网络超时或结果未知")
                elif detail.get("ok") or ch in channels:
                    outcome = "platform_accepted"
                else:
                    outcome = "failed"
                    err_detail = str(detail.get("error") or "平台拒收或发送失败")
            elif isinstance(result, list):
                outcome = "platform_accepted" if ch in _normalize_channel_list(result) else "failed"
    except Exception as exc:
        outcome = "unknown"
        err_detail = f"{type(exc).__name__}: {exc}"
    finally:
        slots[ch].release()
        with _QUEUE_LOCK:
            st = _NOTIFY_QUEUE_STATS[ch]
            st["in_flight"] = max(0, st["in_flight"] - 1)
            st[outcome] = st.get(outcome, 0) + 1
            st["last_outcome"] = outcome
            if err_detail:
                st["last_error"] = err_detail[:140]
                st["last_error_at"] = now_beijing().strftime("%H:%M:%S")

    if alert_id is not None:
        try:
            with get_conn() as c:
                c.execute("UPDATE alert_delivery SET outcome=? WHERE alert_id=? AND channel=?", (outcome, alert_id, ch))
        except Exception as exc:
            event("notification", "FAILED", correlation=f"alert_delivery_upd: {exc}"[:140])
    _sync_opportunity_outcome(sig_id, outcome, is_red=is_red, detail=err_detail)
    event(ch, {"platform_accepted": "PLATFORM_ACCEPTED", "failed": "DELIVERY_FAILED"}.get(outcome, "DELIVERY_UNKNOWN"))
    return outcome


def _enqueue(alert_id, channel, title, msg, *, sig_id: str | None = None, is_red: bool = False, priority: str = "critical"):
    # Reserve before network I/O. An interrupted request must stay unknown, even after restart.
    pools = _RESEARCH_POOLS if priority == "research" else _POOLS
    slots = _RESEARCH_SLOTS if priority == "research" else _SLOTS
    got = slots[channel].acquire(False)
    if not got:
        with _QUEUE_LOCK:
            st = _NOTIFY_QUEUE_STATS[channel]
            st["queue_full_drops"] += 1
            st["last_outcome"] = "queue_full"
            st["last_error"] = "通知队列已满，暂跳过外发"
            st["last_error_at"] = now_beijing().strftime("%H:%M:%S")
            if len(_RECOVERY_QUEUE) < _RECOVERY_MAX_LEN:
                _RECOVERY_QUEUE.append({
                    "alert_id": alert_id, "channel": channel, "title": title, "msg": msg,
                    "sig_id": sig_id, "is_red": is_red, "priority": priority, "enqueued_at": time.monotonic(),
                })
        event(channel, "DELIVERY_FAILED", correlation="queue_full")
    try:
        if alert_id is not None:
            with get_conn() as c:
                changed = c.execute(
                    """INSERT INTO alert_delivery(alert_id,channel,outcome) VALUES(?,?,?)
                       ON CONFLICT(alert_id,channel) DO UPDATE SET outcome=excluded.outcome
                       WHERE alert_delivery.outcome='failed'""",
                    (alert_id, channel, "unknown" if got else "failed"),
                ).rowcount
        else:
            changed = 1
        if got and changed:
            with _QUEUE_LOCK:
                _NOTIFY_QUEUE_STATS[channel]["queued"] += 1
            return pools[channel].submit(_deliver, alert_id, channel, title, msg, sig_id=sig_id, is_red=is_red, slots_map=slots)
    except Exception:
        if got:
            slots[channel].release()
        raise
    if got:
        slots[channel].release()
    return None


def retry_dropped_notifications() -> dict:
    """Recover non-expired queue-full items once channel slots free up (never retries expired alerts > 180s!)."""
    now_m = time.monotonic()
    retried = 0
    expired = 0
    remaining = []
    with _QUEUE_LOCK:
        batch = list(_RECOVERY_QUEUE)
        _RECOVERY_QUEUE.clear()
    for item in batch:
        if (now_m - float(item.get("enqueued_at", 0.0))) > _RECOVERY_TTL_SEC:
            expired += 1
            continue
        fut = _enqueue(
            item["alert_id"], item["channel"], item["title"], item["msg"],
            sig_id=item.get("sig_id"), is_red=bool(item.get("is_red")), priority=item.get("priority", "research"),
        )
        if fut is not None:
            retried += 1
        else:
            remaining.append(item)
    if remaining:
        with _QUEUE_LOCK:
            for it in remaining:
                if len(_RECOVERY_QUEUE) < _RECOVERY_MAX_LEN:
                    _RECOVERY_QUEUE.append(it)
    return {"retried": retried, "expired_dropped": expired, "still_pending": len(remaining)}


def delivery_results(alert_id):
    with get_conn() as c:
        return dict(c.execute("SELECT channel,outcome FROM alert_delivery WHERE alert_id=?", (alert_id,)).fetchall())


def enqueue_external_alert(
    alert_id: int | None,
    title: str,
    msg: str,
    *,
    sig_id: str | None = None,
    is_red: bool = False,
    priority: str = "research",
    channels: list[str] | None = None,
) -> dict:
    """Non-blocking external notification enqueue across enabled DingTalk/Feishu/Email pools.
    - Uses dedicated isolated research pool when priority=='research' so holding hard-stop patrol is NEVER blocked!
    - Always writes async final delivery result back to `opportunity_events` when `sig_id` is supplied!
    - Explicitly distinguishes queued / queue_full / local_only / platform_accepted / failed / unknown.
    - v1.10.5: `channels` (from alert_policy) can only narrow the globally enabled channel set.
    """
    chs = _enabled_external_channels()
    if channels is not None:
        chs = [ch for ch in chs if ch in channels]
    if not chs:
        return {"ok": False, "outcome": "local_only", "channels": [], "queued": False, "futures": []}
    # Set queued state BEFORE submitting async workers so fast worker completion can NEVER be overwritten by 'queued'!
    _sync_opportunity_outcome(sig_id, "queued", is_red=is_red)
    queued_chs = []
    busy_chs = []
    futures = []
    for ch in chs:
        fut = _enqueue(alert_id, ch, title, msg, sig_id=sig_id, is_red=is_red, priority=priority)
        if fut is not None:
            queued_chs.append(ch)
            futures.append(fut)
        else:
            busy_chs.append(ch)
    if queued_chs:
        outcome = "queued"
    elif busy_chs:
        _sync_opportunity_outcome(sig_id, "queue_full", is_red=is_red, detail=f"通道 {', '.join(busy_chs)} 队列已满")
        outcome = "queue_full"
    else:
        outcome = "local_only"
    return {
        "ok": bool(queued_chs),
        "outcome": outcome,
        "channels": queued_chs,
        "busy_channels": busy_chs,
        "queued": bool(queued_chs),
        "phone_delivery_note": "异步投递中；平台受理仅代表网关接收，手机实收需用户确认",
        "futures": futures,
    }


def evaluate_intraday_once(force: bool = False, now_bj: dt.datetime | None = None) -> dict:
    """v1.6.2 严格风控盘中巡检引擎（执行 03 / 04 / 10 / Q5 / Q6 / 4-A）：
    1) 严格校验实时报价时间戳（北京时间、交易日、非演示、非降级、非冻结过期）；失效报价绝不触发动作也不占冷却。
    2) 指数异常不阻断有效报价的持仓风险检查；大盘红灯或指数未确认时静默实盘自选买点提醒（4-A）。
    3) 持仓风险优先于止盈：同笔持仓触发硬/软止损时不再并发报止盈；买入日屏蔽 high_today 防买前冲高误启 +6%。
    4) 高开 > 3% 按分单位整数判定；near_alert_pct=0 仅关闭接近提醒；跌破软止损当日作废买点（回升不重报）。
    5) 按 (实体, 事件, 阈值, 日期, 通道) 精确去重；推送失败有限重试且仅重发失败通道，不重复轰炸已成功通道。
    6) 已移除无实盘订单的幽灵 watchlist.holding 兜底预警。
    """
    with _EVAL_LOCK:
        from .db import PATROL_PRIORITY_EVENT as _PATROL_EVT
        _PATROL_EVT.set()
        try:
            return _evaluate_intraday_once_body(force=force, now_bj=now_bj)
        finally:
            _PATROL_EVT.clear()


def _evaluate_intraday_once_body(force: bool = False, now_bj: dt.datetime | None = None) -> dict:
    if True:
        now_dt = now_bj or now_beijing()
        session = get_market_session_info(now_bj=now_dt)
        if not force and not session["is_open"]:
            MONITOR_STATE["last_summary"] = f"{session['status']}，已跳过盘中轮询"
            return dict(MONITOR_STATE)

        settings = get_settings()
        raw_near = settings.get("schedule", {}).get("near_alert_pct", 0.5)
        near_pct = max(0.0, float(0.5 if raw_near is None else raw_near)) / 100.0
        cooldown_mode = str(settings.get("notify", {}).get("cooldown_mode") or "30m").strip().lower()
        enabled_channels = _enabled_external_channels(settings)
        try:
            from . import alert_policy as _ap_mod
            _pol_rules = _ap_mod.get_policy(settings)["rules"]
        except Exception:
            _pol_rules = {}

        is_tail_window = bool(session.get("is_tail_confirm", False))
        today_str = now_dt.date().isoformat()
        _load_delivery_state(today_str)

        new_alerts: list[dict] = []
        quote_warnings: dict[str, str] = {}
        state_dirty = False
        holding_jobs = []

        def _emit(
            code: str,
            name: str,
            entity_key: str,
            event_type: str,
            threshold_tag: str,
            alert_type: str,
            title: str,
            msg: str,
            live_price: float,
            *,
            bypass_cooldown: bool = False,
        ) -> str:
            """返回状态：'delivered' | 'local_only' | 'retrying' | 'exhausted' | 'cooled'"""
            nonlocal state_dirty
            full_key = f"{today_str}:{entity_key}:{event_type}:{threshold_tag}"
            now_ts = now_dt.timestamp()
            rec = _RECENT_ALERT_KEYS.get(full_key)
            # Chapter 2.3: Risk/invalidation/escalation events use their own key & bypass lower-tier cooldown
            is_high_priority = bypass_cooldown or alert_type in ("stop_loss", "take_profit") or event_type in (
                "hard_stop", "soft_stop", "buy_void_soft", "high_open_void", "holding_quote_lost",
            )

            # Determine if a previous completed cycle has cooled down (only in 30m mode)
            if rec and rec.get("alert_id") and "unknown" in delivery_results(rec["alert_id"]).values() and rec.get("completed"):
                return "unknown"
            if rec and rec.get("completed") and not bypass_cooldown:
                pol_rule = {}
                try:
                    from . import alert_policy as _ap
                    pol_rule = _pol_rules.get(_ap.resolve_event_key(event_type, alert_type)) or {}
                except Exception:
                    pol_rule = {}
                cd_min = pol_rule.get("cooldown_min")
                if cd_min is not None:
                    # v1.10.5 §4.3: explicit per-event cooldown; without periodic re-check a persisting state
                    # is reported once per day (P0 keeps its own event key so new hard-stop cycles still fire).
                    if not pol_rule.get("periodic_recheck"):
                        return "cooled"
                    if now_ts - float(rec.get("completed_at") or 0.0) < float(cd_min) * 60.0:
                        return "cooled"
                    rec = None
                else:
                    if cooldown_mode == "daily":
                        return "cooled"
                    cooldown_sec = 900.0 if is_high_priority else 1800.0
                    if now_ts - float(rec.get("completed_at") or 0.0) < cooldown_sec:
                        return "cooled"
                    # Cooldown window expired -> start fresh cycle
                    rec = None

            if rec is None:
                rec = {
                    "local_logged": False,
                    "sent_channels": [],
                    "attempts": 0,
                    "last_attempt_at": 0.0,
                    "completed": False,
                    "completed_at": 0.0,
                }

            # v1.10.5 §4: one policy decision per alert cycle (idempotent event_uid, survives restart via rec).
            if not rec["local_logged"] and "policy_ext" not in rec:
                try:
                    from . import alert_policy as _ap
                    pol = _ap.decide_and_log(
                        event_type, code=code, alert_type=alert_type, now=now_dt,
                        event_uid=f"mon:{full_key}:{int(now_ts)}", enabled_external=enabled_channels,
                        settings=settings,
                    )
                except Exception:
                    pol = {"decision": "deliver", "external_channels": list(enabled_channels), "critical": True,
                           "event_uid": ""}
                if pol["decision"] == "duplicate":
                    return "cooled"
                if pol["decision"] == "suppressed":
                    rec.update(completed=True, completed_at=now_ts, local_logged=True, policy_ext=[])
                    _RECENT_ALERT_KEYS[full_key] = rec
                    state_dirty = True
                    return "policy_suppressed"
                rec["policy_ext"] = list(pol.get("external_channels") or [])
                rec["policy_uid"] = pol.get("event_uid") or ""
            ev_channels = [ch for ch in enabled_channels if ch in (rec.get("policy_ext") if "policy_ext" in rec else enabled_channels)]

            # Local alert log: write at most once per cycle (not duplicated on external retries)
            if not rec["local_logged"]:
                al = add_alert(code, name, alert_type, title, msg, live_price)
                new_alerts.append(al)
                rec.update(local_logged=True,alert_id=al["id"])
                state_dirty = True
                if rec.get("policy_uid"):
                    try:
                        from . import alert_policy as _ap
                        _ap.attach_alert(rec["policy_uid"], al["id"])
                    except Exception:
                        pass

            # If all external channels are intentionally disabled by user -> no retry loop!
            if threading.current_thread() is _MONITOR_THREAD and _STOP_EVENT.is_set():
                return "cooled"
            if not ev_channels:
                rec["completed"] = True
                rec["completed_at"] = now_ts
                _RECENT_ALERT_KEYS[full_key] = rec
                state_dirty = True
                return "local_only"

            outcomes = delivery_results(rec.get("alert_id"))
            rec["sent_channels"] = list(set(rec["sent_channels"]) |
                                        {ch for ch,v in outcomes.items() if v=="platform_accepted"})
            pending = [ch for ch in ev_channels if ch not in rec["sent_channels"]
                       and outcomes.get(ch) != "unknown"]
            if not pending or rec["attempts"] >= _MAX_PUSH_RETRIES:
                rec.update(completed=True,completed_at=now_ts)
                state_dirty = True
                if "unknown" in outcomes.values():
                    return "unknown"
                return "exhausted" if pending else "delivered"
            if rec["attempts"] and now_ts - rec["last_attempt_at"] < _RETRY_BACKOFF_SEC:
                return "retrying"

            rec["attempts"] += 1
            rec["last_attempt_at"] = now_ts
            _RECENT_ALERT_KEYS[full_key] = rec
            state_dirty = True
            if not rec.get("alert_id"):
                # Legacy partial delivery without a durable event ID.
                return "unknown"
            jobs = [(rec["alert_id"], ch,title,msg) for ch in pending]
            if entity_key.startswith("trade_"):
                holding_jobs.extend(jobs)
                return "queued"
            _save_delivery_state(today_str)
            futures = [_enqueue(*job) for job in jobs]
            wait([f for f in futures if f],timeout=0.10)
            outcomes = delivery_results(rec["alert_id"])
            if "unknown" in outcomes.values():
                return "unknown"
            if all(outcomes.get(ch)=="platform_accepted" for ch in pending):
                rec.update(completed=True,completed_at=now_ts,sent_channels=ev_channels)
                return "delivered"
            if "platform_accepted" in outcomes.values():
                return "partial"
            return "retrying"


        t_start = time.perf_counter()
        morning_guard_enabled = bool(settings.get("schedule", {}).get("morning_guard_enabled", True))
        in_morning_guard = bool(session.get("morning_guard", False)) and morning_guard_enabled
        mins_now = now_dt.hour * 60 + now_dt.minute
        after_buy_cutoff = mins_now >= (14 * 60 + 50)

        wl = list_watchlist()
        focus_items = [w for w in wl if w["status"] == "focus"]
        open_trades = list_trades("open", account_type="real")
        codes = list(dict.fromkeys([t["code"] for t in open_trades] + [w["code"] for w in focus_items]))

        holding_codes = list(dict.fromkeys(t["code"] for t in open_trades))
        try:
            from .net import _TLS
            _TLS.holding = True
            try:
                quotes = fetch_realtime_quotes(holding_codes) if holding_codes else {}
            finally:
                _TLS.holding = False
        except Exception:
            quotes = {}
        streak_map: dict[str, int] = dict(MONITOR_STATE.get("holding_quote_fail_streak") or {})
        holding_degraded = False
        counted = set()

        # A. 实盘持仓股：硬止损全天生效，软止损与破MA5仅尾盘 14:40-14:57 确认；风险严格优先于止盈；不受早盘保护与额度限制
        pending_risk={}
        obs_candidates=[]
        obs_enabled = settings.get("schedule", {})
        obs_open = session["is_open"] and (570<=mins_now<690 or 780<=mins_now<900)
        for key in list(_HOLDING_OBS_PREV):
            if key[0]!=today_str or key[1] not in {t["id"] for t in open_trades}:
                _HOLDING_OBS_PREV.pop(key,None)
        def risk_alert(code,name,key,reason,threshold,kind,title,body,price):
            group=pending_risk.setdefault((t.get("account_id"),code,reason),[])
            group.append((code,name,key,reason,threshold,kind,title,body,price))

        for t in open_trades:
            c = t["code"]
            name = t["name"]
            q = quotes.get(c)
            q_ok, q_reason = is_quote_fresh_for_live(q, now_bj=now_dt, require_afternoon_fresh=True)
            if not q_ok:
                _HOLDING_OBS_PREV.pop((today_str,t["id"]),None)
                quote_warnings[c] = q_reason
                holding_degraded = True
                if c not in counted:
                    streak_map[c] = int(streak_map.get(c, 0)) + 1
                    counted.add(c)
                # 连续 3 轮以上持仓行情失联时主动提示监控失联（单次抖动仅记入 quote_warnings 不误报）
                if streak_map[c] >= 3:
                    msg = f"持仓监控失联：{name}({c}) 连续 {streak_map[c]} 轮未获有效实时报价（{q_reason}），请直接在券商App核对持仓与条件单。"
                    risk_alert(c, name, f"trade_{t['id']}", "holding_quote_lost", "lost", "info", "持仓行情失联警示", msg, 0.0)
                continue
            streak_map[c] = 0

            price = float(q["price"])
            high_today = float(q.get("high") or price)
            buy_p = float(t.get("buy_price") or 0)
            buy_date = str(t.get("buy_date") or "")
            soft_stop = float(t.get("soft_stop") or 0)
            hard_stop = float(t.get("hard_stop") or 0)
            target_p = float(t.get("target_price") or 0)
            peak_db = float(t.get("peak_price") or 0)
            trail6 = round(buy_p * 1.06, 2) if buy_p > 0 else 0.0
            is_bought_today = buy_date == today_str
            from .ledger import trading
            locked=is_bought_today or not trading(buy_date) or buy_date>today_str
            t1_note=f" 批次 #{t['id']} · {t['shares']} 股 · 行情 {q.get('time')}。"
            t1_note+=("T+1 锁定，当日不可卖。" if is_bought_today else "可卖待核。" if locked else f"本地估计可卖 {t['shares']} 股。")
            t1_note+=("买一缺失。" if not q.get("bid1") else f"买一 {q['bid1']}。")+"跳空、跌停或冻结可能无法成交，须券商人工复核。"
            entity = f"trade_{t['id']}"

            # Always record verified post-buy peak price (shielding buy-day high_today!)
            ma5_live, max_high_since_buy = _calc_holding_trail_metrics(
                c,
                buy_date,
                price,
                high_today,
                today_str,
                peak_price_db=peak_db,
                trade_id=t["id"],
            )

            risk_triggered = False
            # 1) 盘中硬止损（全天最高优先级）
            if hard_stop > 0 and price <= hard_stop:
                risk_triggered = True
                msg = f"注意，{name}已跌破盘中硬止损价 {hard_stop:.2f} 元，现价 {price:.2f} 元。{t1_note}"
                risk_alert(c, name, entity, "hard_stop", f"{hard_stop:.2f}", "stop_loss", "触及盘中硬止损", msg, price)
            # 2) 尾盘软止损（14:40-14:57 确认，风险优先于止盈）
            elif soft_stop > 0 and price <= soft_stop:
                if is_tail_window:
                    risk_triggered = True
                    msg = f"尾盘确认：{name}仍低于软止损价 {soft_stop:.2f} 元，现价 {price:.2f} 元，请在收盘前核对风险。{t1_note}"
                    risk_alert(c, name, entity, "soft_stop_tail", f"{soft_stop:.2f}", "stop_loss", "尾盘确认触及软止损", msg, price)
                elif force:
                    risk_triggered = True
                    msg = f"{name}盘中暂低于软止损 {soft_stop:.2f} 元（现价 {price:.2f} 元），尚未到 14:40 尾盘确认窗口，切勿盘中慌割。"
                    risk_alert(c, name, entity, "soft_stop_preview", f"{soft_stop:.2f}", "info", "盘中进入软止损观察区", msg, price)

            # 3) 止盈提醒：仅当本轮未触发止损风险时执行（避免同笔同时报止损与止盈）
            if not risk_triggered:
                if target_p > 0 and price >= target_p:
                    msg = f"注意，{name}已到达目标止盈价 {target_p:.2f} 元，现价 {price:.2f} 元。{t1_note}"
                    risk_alert(c, name, entity, "tp_target", f"{target_p:.2f}", "take_profit", "触及目标止盈价", msg, price)
                elif trail6 > 0 and max_high_since_buy >= trail6:
                    if is_tail_window and ma5_live > 0 and price < ma5_live:
                        msg = (
                            f"尾盘移动止盈：{name}买入后最高 {max_high_since_buy:.2f} 元已启动+6%保护，"
                            f"尾盘跌破MA5({ma5_live:.2f}元)，现价 {price:.2f} 元，请核对移动保护。{t1_note}"
                        )
                        risk_alert(c, name, entity, "tp_ma5", f"{trail6:.2f}", "take_profit", "尾盘破MA5移动止盈", msg, price)
                    elif price >= trail6:
                        msg = f"注意，{name}已到达+6%移动止盈启动价 {trail6:.2f} 元（现价 {price:.2f} 元），后续改按尾盘跌破5日线止盈。"
                        risk_alert(c, name, entity, "tp_trail6", f"{trail6:.2f}", "take_profit", "触及+6%移动止盈", msg, price)

                elif near_pct and target_p>price>=target_p*(1-near_pct):
                    risk_alert(c,name,entity,"near_target",str(target_p),"info","接近目标价",f"{name} 现价 {price} 接近目标 {target_p}。"+t1_note,price)
            if not risk_triggered and near_pct and hard_stop<price<=hard_stop*(1+near_pct):
                risk_alert(c,name,entity,"near_hard",str(hard_stop),"info","接近硬止损",f"{name} 现价 {price} 接近硬止损 {hard_stop}。"+t1_note,price)
            planned = int(t.get("planned_hold_days") or 0)
            if planned > 0:
                try:
                    held_days = (now_dt.date() - dt.date.fromisoformat(buy_date)).days
                except Exception:
                    held_days = 0
                if held_days >= planned:
                    risk_alert(c, name, entity, "hold_expiry", str(planned), "info", "计划持有期到期",
                               f"{name} 已持有 {held_days} 天，达到计划 {planned} 天。请人工复核是否继续持有。{t1_note}", price)

            if obs_open and (obs_enabled.get("holding_exit_observation") or obs_enabled.get("holding_add_observation")):
                obs_candidates.append((t,q,locked,risk_triggered,high_today))
        # All existing risk events are enqueued before any observation work.
        for group in sorted(pending_risk.values(),key=lambda g:g[0][3]!="hard_stop"):
            if len(group)==1:
                _emit(*group[0])
            else:
                code,name,_,reason,_,kind,title,_,last=group[0]
                ordered=sorted(group,key=lambda x:x[2])
                _emit(code,name,"trade_"+"_".join(x[2][6:] for x in ordered),reason,"_".join(x[4] for x in ordered),
                      kind,title,"\n".join(x[7] for x in ordered),last)
        MONITOR_STATE.update(holding_count=len(holding_codes),holding_at=now_dt.isoformat(timespec="seconds"),
            holding_protection_degraded=holding_degraded,star_count=len(focus_items),
            holding_duration_ms=round((time.perf_counter()-t_start)*1000,2))
        if holding_codes and not holding_degraded:
            MONITOR_STATE["last_valid_at"]=now_dt.isoformat(timespec="seconds")
        event("holding","QUOTE_STALE" if holding_degraded else "PATROL",elapsed=MONITOR_STATE["holding_duration_ms"],at=now_dt,manual=force)
        if holding_jobs:
            _save_delivery_state(today_str)
            jobs = []
            for job in holding_jobs:
                try:
                    jobs.append(_enqueue(*job))
                except Exception as _exc:
                    event("notification", "DELIVERY_FAILED", correlation=str(_exc)[:120])
            if force:
                wait([f for f in jobs if f], timeout=0.10)

        # 1. Check market thermometer & light transition (index failure NEVER stops holding risk checks!)
        mkt = {}
        try:
            mkt = get_market_thermometer(now_bj=now_dt, require_afternoon_fresh=True)
            if now_bj is None:
                update_shared_market_state(mkt)
            _check_market_light_transition(mkt, _emit)
        except Exception:
            mkt = {"level": "unconfirmed", "entry_blocked": True, "freshness": "stale", "is_demo": False}
            quote_warnings["000001"] = f"大盘指数状态异常"

        if obs_candidates:
            from . import holding_observations as ho, portfolio_risk, minute_archive, ledger
            from .strategies import pullback_research_features
            try:
                def observe(code,name,entity,reason,title,body,price):
                    key=f"{today_str}:{entity}:{reason}:daily"
                    rec=_RECENT_ALERT_KEYS.get(key) or {}
                    if rec.get("completed") or rec.get("local_logged"):
                        return
                    _emit(code,name,entity,reason,"daily","info",title,body,price)
                for t,q,locked,risk,peak in obs_candidates:
                    c,n=t["code"],t["name"]
                    key=(today_str,t["id"])
                    previous=_HOLDING_OBS_PREV.get(key)
                    bid=ho.valid_px(q.get("bid1"))
                    if bid:
                        _HOLDING_OBS_PREV[key]=(bid,now_dt.timestamp())
                    else:
                        _HOLDING_OBS_PREV.pop(key,None)
                    if obs_enabled.get("holding_exit_observation") and not risk and previous and 0<now_dt.timestamp()-previous[1]<=120:
                        for reason,title,body in ho.exit_observations(t,bid,previous[0],peak,settings["account"],locked=locked):
                            observe(c,n,f"holding_obs_{t['id']}",reason,title,
                                f"{n} 批次 #{t['id']}：{body} 不是卖出指令，券商可卖数量、费用与成交须复核。",bid)
                if obs_enabled.get("holding_add_observation") and mkt.get("level") in ("red","yellow","green"):
                    for c in {x[0]["code"] for x in obs_candidates}:
                        batch=[x for x in obs_candidates if x[0]["code"]==c]
                        # Every open lot must have fresh quotes, defined protection and no adverse risk.
                        if len(batch)!=sum(t["code"]==c for t in open_trades):
                            continue
                        t,q,_,_,_=batch[0]
                        ask,bid=ho.valid_px(q.get("ask1")),ho.valid_px(q.get("bid1"))
                        if not ask or not bid or any(r or not ho.valid_px(b["hard_stop"]) or not ho.valid_px(b["soft_stop"])
                            or bid<=max(float(b["hard_stop"]),float(b["soft_stop"])) for b,_,_,r,_ in batch):
                            continue
                        key=f"{today_str}:holding_obs_{c}:holding_add_stabilized:daily"
                        if (_RECENT_ALERT_KEYS.get(key) or {}).get("local_logged"):
                            continue
                        recent=[b for b in local_holding_bars(c) if b.get("date","")<today_str]
                        if not recent or ledger.next_day(recent[-1]["date"])!=today_str:
                            continue
                        feat=pullback_research_features(recent)
                        if not feat or feat["ma_slope_3d_pct"]["20"]<=0:
                            continue
                        stable=ho.stabilization(minute_archive.get_bars(c,today_str),now_dt,bid,ask)
                        if not stable:
                            continue
                        hard=max(float(b["hard_stop"]) for b,_,_,_,_ in batch)
                        preview=portfolio_risk.add_preview(c,100,ask,hard,today_str)
                        if not preview.get("constraints_passed"):
                            continue
                        observe(c,t["name"],f"holding_obs_{c}","holding_add_stabilized","持仓企稳复核（非加仓指令）",
                            f"{t['name']} 最新6根真实分钟线企稳，短窗VWAP {stable['vwap']:.4f}，MA20三日斜率向上；"
                            f"100股仅作风险试算，整仓保护净亏估计 {preview['after']['risk']:.2f} 元。"
                            f"大盘{mkt.get('level')}，未通过正式新仓终审，未占用现金或额度，不因下跌摊薄成本。",bid)
            except Exception:
                event("holding","FAILED",at=now_dt,manual=force)

        market_entry_blocked = bool(mkt.get("entry_blocked", True)) or mkt.get("level") in ("red", "unconfirmed")
        if not codes:
            if state_dirty:
                _save_delivery_state(today_str)
            MONITOR_STATE["last_check_at"] = now_dt.strftime("%H:%M:%S")
            MONITOR_STATE["last_check_stamp"] = now_dt.isoformat()
            if not force:
                MONITOR_STATE["last_auto_patrol_stamp"] = now_dt.isoformat()
            MONITOR_STATE["last_duration_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            MONITOR_STATE["checked_count"] = 0
            MONITOR_STATE["quote_warnings"] = quote_warnings
            MONITOR_STATE["holding_protection_degraded"] = False
            MONITOR_STATE["last_summary"] = "当前暂无重点盯盘或实盘持仓标的（已同步监测大盘红绿灯）"
            return {**MONITOR_STATE, "new_alerts": new_alerts}

        missing_focus = [w["code"] for w in focus_items if w["code"] not in quotes]
        if missing_focus:
            try:
                quotes.update(fetch_realtime_quotes(missing_focus))
            except Exception:
                pass
        if now_bj is None:
            now_dt = now_beijing()
            after_buy_cutoff = now_dt.hour * 60 + now_dt.minute >= 890 or now_dt.date().isoformat() != today_str
        occupied_dynamic_codes = set(get_quota_usage(today_str).get("occupied_codes") or [])
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        wl_bucket = "afternoon" if mins_now >= 13 * 60 else "morning"

        # B. 重点盯盘池（仅 status == 'focus'；无实盘持仓的幽灵 holding 不再触发兜底预警）
        # 顺序严格修正（GPT v0.4 3⑤）：先校验源时间戳与午后新鲜度，再记录高开/破位作废（即使红灯或早盘保护期内也立即落盘持久化），再执行大盘与时段限制！
        for w in focus_items:
            c = w["code"]
            name = w["name"]
            q = quotes.get(c)
            q_ok, q_reason = is_quote_fresh_for_live(q, now_bj=now_dt, require_afternoon_fresh=True)
            if not q_ok:
                quote_warnings[c] = q_reason
                continue

            price = float(q["price"])
            open_p = float(q.get("open") or 0)
            prev_c = float(q.get("prev_close") or 0)
            buy_plan = float(w.get("buy_plan_price") or 0)
            soft_stop = float(w.get("soft_stop_price") or 0)
            hard_stop = float(w.get("hard_stop_price") or 0)
            if buy_plan <= 0:
                continue

            entity = f"wl_{c}"

            # 1) 高开严格 > 3%（分单位整数判定）-> 无论红绿灯/早盘保护期，立即持久化当日作废！
            if _is_high_open_gt_3pct(open_p, prev_c):
                was_voided = _is_voided_today(today_str, c, "high_open")
                _mark_voided_today(
                    today_str,
                    c,
                    "high_open",
                    source="watchlist",
                    invalid_price=round(prev_c * 1.03, 2) if prev_c > 0 else 0.0,
                    triggered_price=open_p,
                    triggered_at=now_str,
                )
                if not was_voided and not market_entry_blocked:
                    open_pct = (open_p / prev_c - 1.0) * 100.0
                    msg = f"纪律作废：{name}今日高开 +{open_pct:.2f}%（严格超+3%上限），放弃追高，今日不再播报买点。"
                    _emit(c, name, entity, "high_open_void", f"{buy_plan:.2f}", "info", "高开超3%·今日放弃", msg, open_p)
                continue

            # 2) 跌破计划软止损（或硬止损）-> 无论红绿灯/早盘保护期，立即持久化当日作废，防红转绿或反弹复活！
            if (soft_stop > 0 and price <= soft_stop) or (hard_stop > 0 and price <= hard_stop):
                was_voided = _is_voided_today(today_str, c, "soft_stop")
                inv_ref = soft_stop if soft_stop > 0 else hard_stop
                _mark_voided_today(
                    today_str,
                    c,
                    "soft_stop",
                    source="watchlist",
                    invalid_price=inv_ref,
                    triggered_price=price,
                    triggered_at=now_str,
                )
                if not was_voided and mkt.get("level") != "unconfirmed":
                    msg = f"计划作废：{name}现价 {price:.2f} 元已跌破计划软止损({inv_ref:.2f}元)，今日不再触发买点提醒。"
                    _emit(c, name, entity, "buy_void_soft", f"{inv_ref:.2f}", "info", "跌破计划软止损·今日作废", msg, price)
                continue

            if _is_voided_today(today_str, c, "high_open") or _is_voided_today(today_str, c, "soft_stop"):
                continue

            # 3) v1.9.3 两层解耦：指数数据未确认时暂停；大盘红灯时不再静默个股星标买点，正常推送并显式标注逆势观察与正式策略受限
            is_red_market = (mkt.get("level") == "red")
            if mkt.get("level") == "unconfirmed":
                event("star", "MARKET_UNCONFIRMED", c, at=now_dt)
                continue
            if is_red_market:
                event("star", "RED_COUNTERTREND_OBS", c, at=now_dt)

            # 3.5) 午休时段（11:30 < t < 13:00）严禁将旧行情伪装为实时机会
            if (11 * 60 + 30) < mins_now < (13 * 60):
                event("star", "LUNCH_BREAK", c, at=now_dt)
                continue

            red_tag = "【红灯逆势机会】" if is_red_market else ""
            red_note = (
                " 大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行。"
                if is_red_market
                else ""
            )

            # 4) P0-3: 早盘保护期(09:25-09:55) & 尾盘保护期(14:50-15:00)：保留正式策略时间保护（不发 buy_hit，不占正式槽位），
            #    改为发送独立观察提醒（竞价观察 / 早盘形态机会观察 / 尾盘机会观察与次日候选），绝不冒充正式入场信号！
            if in_morning_guard or after_buy_cutoff:
                if 9 * 60 + 25 <= mins_now < 9 * 60 + 30:
                    obs_type, obs_ev, obs_title, obs_note = (
                        "obs_auction",
                        "auction_observe",
                        f"{red_tag}【竞价观察·非正式】{name}({c})",
                        "集合竞价阶段观察，非正式入场信号，正式策略须待09:55后确认。",
                    )
                elif 9 * 60 + 30 <= mins_now < 9 * 60 + 55:
                    obs_type, obs_ev, obs_title, obs_note = (
                        "obs_morning",
                        "morning_observe",
                        f"{red_tag}【早盘形态机会观察·非正式】{name}({c})",
                        "09:30–09:55 早盘保护期观察，非正式入场信号，正式策略须待09:55后重新确认。",
                    )
                elif 14 * 60 + 50 <= mins_now <= 15 * 60:
                    obs_type, obs_ev, obs_title, obs_note = (
                        "obs_tail",
                        "tail_observe",
                        f"{red_tag}【尾盘机会观察·次日候选】{name}({c})",
                        "14:50后非正式入场信号，仅作尾盘观察与下一交易日候选参考。",
                    )
                else:
                    event("star", "WINDOW_CLOSED", c, at=now_dt)
                    continue
                if price <= buy_plan or (near_pct > 0.0 and price <= buy_plan * (1.0 + near_pct)):
                    obs_msg = (
                        f"{obs_title}：现价 {price:.2f} 元（计划买价 {buy_plan:.2f}，防守参考软{soft_stop:.2f}/硬{hard_stop:.2f}，目标 {float(w.get('target_price') or 0.0):.2f}）。"
                        f"{obs_note}{red_note}"
                    )
                    _emit(c, name, entity, obs_ev, f"{buy_plan:.2f}", obs_type, obs_title, obs_msg, price)
                event("star", "WINDOW_CLOSED", c, at=now_dt)
                continue

            # 5) 同代码当日去重：若动态扫描或星标当日已占位/触发，先快速跳过（最终由下方 BEGIN IMMEDIATE 原子锁裁决）
            if (not is_red_market and c in occupied_dynamic_codes) or is_code_voided_today(today_str,c):
                event("star","DEDUP" if c in occupied_dynamic_codes else "VOIDED",c,at=now_dt)
                continue

            if price <= buy_plan:
                wl_sig_id = f"{today_str}:{c}:{'wl_red_obs' if is_red_market else 'wl_buy_hit'}"
                is_shadow_mode = not bool(settings.get("discovery", {}).get("push_live_enabled", False))
                resv = reserve_opportunity_event(
                    {
                        "signal_id": wl_sig_id,
                        "trade_date": today_str,
                        "code": c,
                        "name": name,
                        "strategy_id": w.get("strategy_id") or "watchlist",
                        "source": "watchlist",
                        "session_bucket": wl_bucket,
                        "status": "countertrend_local" if is_red_market else "watchlist_sending",
                        "delivery_status": "local_only" if is_red_market else "pending",
                        "buy_price": buy_plan,
                        "soft_stop": soft_stop,
                        "hard_stop": hard_stop,
                        "target_price": float(w.get("target_price") or 0.0),
                        "reserved_cash": 0.0,
                        "cash_released": 1,
                        "market_today_light": mkt.get("light", ""),
                        "created_at": now_str,
                    },
                    consume_quota=False,
                    shadow_mode=is_shadow_mode,
                    check_cash_mutex=False,
                    check_per_code_dedup=not is_red_market,
                    observation_mode=is_red_market,
                )
                if not resv.get("ok"):
                    continue
                shared = None
                try:
                    from backend.trade_plan import current_version, freeze
                    shared = current_version(c, today_str)
                    if not shared or shared.get("status") in ("EXPIRED", "PLAN_CHANGED", "VOIDED"):
                        shared = freeze(dict(
                            plan_id=f"{'星标逆势观察' if is_red_market else '星标'}-{today_str}-{c}",
                            code=c,
                            trade_date=today_str,
                            source="star",
                            status="COUNTERTREND_OBSERVED" if is_red_market else "OBSERVED",
                            formal_allowed=not is_red_market,
                            red_countertrend=is_red_market,
                            shares=0,
                            buy_price=buy_plan,
                            max_buy_price=buy_plan,
                            hard_stop=hard_stop,
                            target_price=float(w.get("target_price") or 0.0),
                            expires=now_str,
                        ))
                except Exception:
                    shared = None
                shares_txt = (
                    f"，正式计划 {shared['plan_id']} v{shared['version']} · {shared['shares']} 股"
                    if (not is_red_market) and shared and shared.get("formal_allowed", True) and int(shared.get("shares") or 0) > 0
                    else ("（红灯逆势星标观察，不占正式额度与资金）" if is_red_market else "（仅星标到价观察，未做仓位终审）")
                )
                msg = (
                    f"价格触达：{name}({c})已到达计划买价 {buy_plan:.2f} 元（现价 {price:.2f} 元，防守参考软{soft_stop:.2f}/硬{hard_stop:.2f}，目标 {float(w.get('target_price') or 0.0):.2f}）"
                    f"{shares_txt}。{red_note}请人工核对大盘、分时与仓位纪律后再决定。"
                )
                em_res = _emit(
                    c, name, entity,
                    "buy_hit_red" if is_red_market else "buy_hit",
                    f"{buy_plan:.2f}",
                    "obs_red" if is_red_market else "buy_hit",
                    f"{red_tag}到达计划买价",
                    msg,
                    price,
                )
                try:
                    if em_res in ("delivered","partial"):
                        update_opportunity_delivery(
                            wl_sig_id,
                            status="countertrend_sent" if is_red_market else "watchlist_notified",
                            delivery_status="platform_accepted",
                        )
                    elif em_res == "local_only":
                        update_opportunity_delivery(
                            wl_sig_id,
                            status="countertrend_local" if is_red_market else "watchlist_notified",
                            delivery_status="local_only",
                        )
                    elif em_res == "unknown":
                        # 超时/结果未知：保留防重占位，重启不重发
                        update_opportunity_delivery(
                            wl_sig_id,
                            status="countertrend_unknown" if is_red_market else "unknown",
                            delivery_status="unknown",
                            reject_reason="手动星标到价提醒发送超时/结果未知，保留防重占位",
                            release_cash=is_red_market,
                        )
                    else:
                        # 明确失败或重试中：释放占位以便按规则重试或交由其他路径
                        update_opportunity_delivery(
                            wl_sig_id,
                            status="failed",
                            delivery_status="failed",
                            reject_reason=f"手动星标到价提醒未送达({em_res})，释放占位",
                            release_cash=True,
                        )
                except Exception:
                    pass
            elif near_pct > 0 and buy_plan < price <= buy_plan * (1.0 + near_pct):
                msg = f"价格接近：{name}({c})接近计划买价 {buy_plan:.2f} 元（阈值≤{near_pct*100:.1f}%），现价 {price:.2f} 元。{red_note}"
                _emit(c, name, entity, "buy_near", f"{buy_plan:.2f}", "buy_near", f"{red_tag}接近计划买价", msg, price)

        # C. P0-4 (v1.10.4): Independent V1 5-day-low research watchlist state machine!
        # Runs in its OWN loop over focus_items so legacy buy_plan<=0 / old void / high_open / morning_guard /
        # after_buy_cutoff / old dedup `continue` statements can NEVER prematurely silence research observations.
        # Still enforces its own quote freshness, non-demo daily history, lunch-break guard, and async non-blocking push.
        is_lunch_now = (11 * 60 + 30) < mins_now < (13 * 60)
        if not is_lunch_now and mkt.get("level") != "unconfirmed":
            v1r_watch_all = bool((settings.get("schedule") or {}).get("v1_research_signal_watch", False))
            for w in focus_items:
                if not (w.get("strategy_id") == "v1_5d_low_research" or v1r_watch_all):
                    continue
                c = w["code"]
                name = w["name"]
                q = quotes.get(c)
                q_ok, _ = is_quote_fresh_for_live(q, now_bj=now_dt, require_afternoon_fresh=True)
                if not q_ok:
                    continue
                try:
                    from . import market_data as _md, minute_archive as _ma, v1_research_chain as _v1r
                    ab_raw = _md.load_stock_bars_for_ab_research(
                        c, limit=160, now_bj=now_dt, allow_remote_refresh=False, enqueue_async_backfill=True
                    )
                    if ab_raw.get("is_demo"):
                        continue
                    d_bars = ab_raw.get("bars") if ab_raw.get("basis_provenance_verified") else ab_raw.get("trend_bars")
                    if not d_bars or len(d_bars) < 23:
                        continue
                    _m1 = _ma.get_bars(c, today_str)
                    r_star = _v1r.process_and_dispatch_v1_research_signal(
                        c, name, d_bars, _m1, q,
                        source="watchlist",
                        market_level=str(mkt.get("level") or "unknown"),
                        market_light=str(mkt.get("light") or ""),
                        hard_stop=float(w.get("hard_stop_price") or 0) or None,
                        target_price=float(w.get("target_price") or 0) or None,
                        now_bj=now_dt,
                        dispatch_fn=None,  # Async per-channel pool -> NEVER blocks holding patrol!
                    )
                    if r_star.get("dispatched"):
                        new_alerts.append({
                            "code": c, "name": name,
                            "title": r_star.get("title", ""),
                            "message": r_star.get("message", ""),
                            "strategy_id": _v1r.V1_5D_RESEARCH_ID,
                        })
                except Exception as exc:
                    event("star", "FAILED", c, at=now_dt, correlation=f"{type(exc).__name__}: {exc}"[:120])

        if state_dirty:
            _save_delivery_state(today_str)

        dur_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        prev_ts = globals().get("_LAST_PATROL_TS")
        cur_ts = now_dt.timestamp()
        interval_sec = round(cur_ts - prev_ts, 2) if (prev_ts is not None and cur_ts >= prev_ts) else None
        globals()["_LAST_PATROL_TS"] = cur_ts

        MONITOR_STATE["snapshots"] = quotes
        MONITOR_STATE["last_check_at"] = now_dt.strftime("%H:%M:%S")
        MONITOR_STATE["last_check_stamp"] = now_dt.isoformat()
        if not force:
            MONITOR_STATE["last_auto_patrol_stamp"] = now_dt.isoformat()
        MONITOR_STATE["last_duration_ms"] = dur_ms
        MONITOR_STATE["checked_count"] = len(codes)
        MONITOR_STATE["quote_warnings"] = quote_warnings
        MONITOR_STATE["holding_protection_degraded"] = holding_degraded
        MONITOR_STATE["holding_quote_fail_streak"] = streak_map
        win_tag = "尾盘确认窗口" if is_tail_window else "盘中防洗盘模式(软止损静默)"
        warn_suffix = f"，{len(quote_warnings)} 只行情异常已跳过" if quote_warnings else ""
        MONITOR_STATE["last_summary"] = f"已巡检 {len(codes)} 只标的（{win_tag}{warn_suffix}），本次新增预警 {len(new_alerts)} 条"

        try:
            from backend import intraday_scanner as _isc
            sc_running = bool(_isc.SCANNER_STATE.get("running", False))
            sc_enabled = bool(settings.get("discovery", {}).get("enabled", True))
        except Exception:
            sc_running = False
            sc_enabled = False
        try:
            record_monitor_patrol(
                now_bj=now_dt,
                duration_ms=dur_ms,
                interval_sec=interval_sec,
                checked_count=len(codes),
                holding_degraded=holding_degraded,
                scanner_running=sc_running,
                scanner_enabled=sc_enabled,
                quote_warning_count=len(quote_warnings),
                new_alert_count=len(new_alerts),
            )
        except Exception:
            pass

        return {**MONITOR_STATE, "new_alerts": new_alerts}


_launch_lock=threading.Lock()

def start_monitor():
    with _launch_lock:
        return _start_monitor()

def _start_monitor():
    global _MONITOR_THREAD
    if _MONITOR_THREAD and _MONITOR_THREAD.is_alive():
        return dict(MONITOR_STATE)
    MONITOR_STATE["generation"]=MONITOR_STATE.get("generation",0)+1
    _STOP_EVENT.clear()
    MONITOR_STATE["running"] = True
    MONITOR_STATE.pop("last_auto_patrol_stamp", None)

    def _loop():
        while not _STOP_EVENT.is_set():
            started=time.monotonic()
            MONITOR_STATE["heartbeat"]=now_beijing().isoformat(timespec="seconds")
            poll_sec=30
            try:
                poll_sec = max(15, int(get_settings().get("schedule", {}).get("intraday_poll_seconds", 30)))
                evaluate_intraday_once(force=False)
                retry_dropped_notifications()
            except Exception as exc:
                MONITOR_STATE["last_summary"] = f"巡检异常: {type(exc).__name__}"
                MONITOR_STATE["holding_protection_degraded"]=True
                event("holding","FAILED", correlation=str(exc)[:120])
            delay=max(1,poll_sec-time.monotonic()+started)
            MONITOR_STATE["next_at"]=(now_beijing()+dt.timedelta(seconds=delay)).isoformat(timespec="seconds")
            _STOP_EVENT.wait(delay)
        MONITOR_STATE["running"] = False

    _MONITOR_THREAD = threading.Thread(target=_loop, daemon=True)
    _MONITOR_THREAD.start()
    return dict(MONITOR_STATE)


def auto_start_if_enabled() -> dict:
    if get_settings().get("schedule", {}).get("auto_start_monitor", True):
        return start_monitor()
    return dict(MONITOR_STATE)


def stop_monitor() -> dict:
    _STOP_EVENT.set()
    MONITOR_STATE["running"] = False
    MONITOR_STATE["last_summary"] = "已暂停自动巡检"
    return dict(MONITOR_STATE)


def get_monitor_state() -> dict:
    now = now_beijing()
    session = get_market_session_info(now)
    alive = bool(_MONITOR_THREAD and _MONITOR_THREAD.is_alive())
    age = None
    try:
        age = (now - dt.datetime.fromisoformat(MONITOR_STATE["last_auto_patrol_stamp"])).total_seconds()
        if age < 0:
            age = None
    except (ValueError, KeyError, TypeError):
        pass
    if not MONITOR_STATE.get("running") or not alive:
        health = "paused"
    elif not session["is_open"]:
        health = "idle_closed"
    elif MONITOR_STATE.get("holding_protection_degraded") or MONITOR_STATE.get("quote_warnings"):
        health = "degraded"
    elif age is None or age > 120:
        health = "waiting"
    else:
        health = "healthy"
    star_cnt = MONITOR_STATE.get("star_count")
    hold_cnt = MONITOR_STATE.get("holding_count")
    if star_cnt is None or hold_cnt is None:
        try:
            if star_cnt is None:
                star_cnt = sum(1 for w in list_watchlist() if w.get("status") == "focus")
            if hold_cnt is None:
                hold_cnt = len(list_trades("open", "real"))
        except Exception:
            star_cnt = int(star_cnt or 0)
            hold_cnt = int(hold_cnt or 0)
    return dict(
        MONITOR_STATE,
        star_count=int(star_cnt),
        holding_count=int(hold_cnt),
        thread_alive=alive,
        patrol_health=health,
        last_auto_patrol_age_sec=age,
        session=session,
        phone_confirmed=False,
        notification_queue=get_notification_queue_status(),
    )
