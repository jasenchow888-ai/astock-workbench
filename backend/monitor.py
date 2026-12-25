"""盘中实时盯盘监控与多渠道提醒（桌面/应用内弹窗 + QQ邮箱推微信 + 飞书 + 钉钉）"""
import datetime as dt
import json
import smtplib
import threading
import time
import urllib.request
from email.mime.text import MIMEText

from backend.db import add_alert, get_settings, list_trades, list_watchlist
from backend.market_data import fetch_intraday_series, fetch_realtime_quotes
from backend.strategies import get_market_session_info

MONITOR_STATE = {
    "running": False,
    "last_check_at": "",
    "checked_count": 0,
    "last_summary": "盘中监控尚未启动",
    "snapshots": {},
}
_STOP_EVENT = threading.Event()
_MONITOR_THREAD: threading.Thread | None = None
_RECENT_ALERT_KEYS: dict[str, float] = {}


def _can_emit(key: str, cooldown_sec: int = 900) -> bool:
    now = time.time()
    prev = _RECENT_ALERT_KEYS.get(key, 0)
    if now - prev < cooldown_sec:
        return False
    _RECENT_ALERT_KEYS[key] = now
    return True


def dispatch_external_notification(title: str, body: str, return_detail: bool = False):
    cfg = get_settings().get("notify", {})
    sent = []
    errors = []
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # 1. Feishu
    feishu = (cfg.get("feishu_webhook") or "").strip()
    if feishu:
        try:
            req = urllib.request.Request(
                feishu,
                data=json.dumps({"msg_type": "text", "content": {"text": f"{title}\n{body}"}}).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            with opener.open(req, timeout=10):
                sent.append("飞书")
        except Exception as e:
            errors.append(f"飞书发送失败：{e}")

    # 2. DingTalk
    ding = (cfg.get("dingtalk_webhook") or "").strip()
    if ding:
        try:
            req = urllib.request.Request(
                ding,
                data=json.dumps({"msg_type": "text", "text": {"content": f"【A股工作台】{title}\n{body}"}}).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            with opener.open(req, timeout=10):
                sent.append("钉钉")
        except Exception as e:
            errors.append(f"钉钉发送失败：{e}")

    # 3. Email (QQ邮箱免费推微信：自动兼容 SSL 465 与 STARTTLS 587 双端口，并自动去除授权码空格)
    ecfg = cfg.get("email", {})
    sender = (ecfg.get("sender") or "").strip()
    auth_code = (ecfg.get("auth_code") or "").replace(" ", "").strip()
    receiver = (ecfg.get("receiver") or "").strip()
    if ecfg.get("enabled") and sender and auth_code and receiver:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = f"【A股工作台】{title}"
        msg["From"] = sender
        msg["To"] = receiver
        host = (ecfg.get("smtp_host") or "smtp.qq.com").strip()
        port = int(ecfg.get("smtp_port") or 465)
        methods = [("starttls", 587), ("ssl", 465)] if port == 587 else [("ssl", port), ("starttls", 587)]
        last_err = None
        ok_email = False
        for mode, p in methods:
            try:
                if mode == "ssl":
                    with smtplib.SMTP_SSL(host, p, timeout=12) as s:
                        s.login(sender, auth_code)
                        s.sendmail(sender, [receiver], msg.as_string())
                else:
                    with smtplib.SMTP(host, p, timeout=12) as s:
                        s.ehlo()
                        s.starttls()
                        s.ehlo()
                        s.login(sender, auth_code)
                        s.sendmail(sender, [receiver], msg.as_string())
                sent.append("邮箱")
                ok_email = True
                break
            except Exception as e:
                last_err = e
        if not ok_email and last_err is not None:
            errors.append(f"邮箱发送失败：{last_err}")
    elif ecfg.get("enabled"):
        errors.append("请补全发件邮箱、16位授权码和收件邮箱")

    if return_detail:
        return {"ok": len(sent) > 0, "channels": sent, "errors": errors}
    return sent


def evaluate_intraday_once(force: bool = False) -> dict:
    """扫描重点盯盘池与实盘持仓，判定企稳信号与“卖出四问”预警"""
    session = get_market_session_info()
    if not force and not session["is_open"]:
        MONITOR_STATE["last_summary"] = f"{session['status']}，已跳过盘中轮询"
        return dict(MONITOR_STATE)

    wl = list_watchlist()
    focus_items = [w for w in wl if w["status"] in ("focus", "holding")]
    open_trades = list_trades("open", account_type="real")
    codes = list(dict.fromkeys([w["code"] for w in focus_items] + [t["code"] for t in open_trades]))

    if not codes:
        MONITOR_STATE["last_check_at"] = dt.datetime.now().strftime("%H:%M:%S")
        MONITOR_STATE["checked_count"] = 0
        MONITOR_STATE["last_summary"] = "当前暂无星标盯盘或持仓标的"
        return dict(MONITOR_STATE)

    quotes = fetch_realtime_quotes(codes)
    new_alerts = []

    # A. 持仓卖出四问 + 临近止盈/止损提前预警检查
    today = dt.date.today()
    now_t = dt.datetime.now()
    now_mins = now_t.hour * 60 + now_t.minute
    near_pct = float(get_settings().get("schedule", {}).get("near_alert_pct", 1.0)) / 100.0

    for t in open_trades:
        c = t["code"]
        q = quotes.get(c)
        if not q:
            continue
        price = q["price"]
        try:
            hold_days = (today - dt.date.fromisoformat(t["buy_date"])).days
        except Exception:
            hold_days = 0

        if t["hard_stop"] > 0 and price <= t["hard_stop"]:
            key = f"hard_{t['id']}"
            if _can_emit(key):
                msg = f"【已破硬止损】{t['name']}({c}) 现价 {price:.2f} 跌破硬止损 {t['hard_stop']:.2f}，请严格按纪律止损！"
                al = add_alert(c, t["name"], "stop_loss", "触及盘中硬止损", msg, price)
                dispatch_external_notification(al["title"], msg)
                new_alerts.append(al)
        elif t["soft_stop"] > 0 and price <= t["soft_stop"]:
            is_tail = 14 * 60 + 40 <= now_mins <= 14 * 60 + 55
            key = f"soft_tail_{t['id']}" if is_tail else f"soft_{t['id']}"
            if _can_emit(key):
                title = "14:45 尾盘软止损确认" if is_tail else "进入软止损观察区"
                msg = (
                    f"{t['name']}({c}) 现价 {price:.2f} 低于软止损位 {t['soft_stop']:.2f}。"
                    + ("当前已近尾盘，请确认是否执行软止损！" if is_tail else "注意观察能否收回，14:45 尾盘确认。")
                )
                al = add_alert(c, t["name"], "stop_loss", title, msg, price)
                dispatch_external_notification(al["title"], msg)
                new_alerts.append(al)
        elif t["soft_stop"] > 0 and near_pct > 0 and price <= t["soft_stop"] * (1.0 + near_pct):
            dist_pct = (price / t["soft_stop"] - 1.0) * 100.0
            key = f"near_soft_{t['id']}"
            if _can_emit(key, cooldown_sec=1800):
                msg = f"【临近止损预警】{t['name']}({c}) 现价 {price:.2f}，距离软止损位 {t['soft_stop']:.2f} 仅剩 {dist_pct:.2f}%，请提前做好风控准备！"
                al = add_alert(c, t["name"], "stop_loss", "临近止损位提前预警", msg, price)
                dispatch_external_notification(al["title"], msg)
                new_alerts.append(al)
        elif t["target_price"] > 0 and price >= t["target_price"]:
            key = f"tp_{t['id']}"
            if _can_emit(key):
                msg = f"【达到止盈目标】{t['name']}({c}) 现价 {price:.2f} 已达目标位 {t['target_price']:.2f}，可分批兑现或上移移动止盈线。"
                al = add_alert(c, t["name"], "take_profit", "达到止盈目标位", msg, price)
                dispatch_external_notification(al["title"], msg)
                new_alerts.append(al)
        elif t["target_price"] > 0 and near_pct > 0 and price >= t["target_price"] * (1.0 - near_pct):
            dist_pct = (1.0 - price / t["target_price"]) * 100.0
            key = f"near_tp_{t['id']}"
            if _can_emit(key, cooldown_sec=1800):
                msg = f"【临近止盈预警】{t['name']}({c}) 现价 {price:.2f}，距离止盈目标 {t['target_price']:.2f} 仅差 {dist_pct:.2f}%，可准备分批止盈或上移止损！"
                al = add_alert(c, t["name"], "take_profit", "临近止盈目标提前预警", msg, price)
                dispatch_external_notification(al["title"], msg)
                new_alerts.append(al)
        elif t["planned_hold_days"] > 0 and hold_days >= t["planned_hold_days"]:
            key = f"days_{t['id']}"
            if _can_emit(key, cooldown_sec=7200):
                msg = f"【周期提醒】{t['name']}({c}) 已持有 {hold_days} 天（计划 {t['planned_hold_days']} 天），建议检查「卖出四问」。"
                al = add_alert(c, t["name"], "info", "超出计划持有周期", msg, price)
                dispatch_external_notification(al["title"], msg)
                new_alerts.append(al)

    # B. 星标观察池分时企稳检测（4要素：价格不破低 + 站稳黄线 + 外盘主动买盘）
    for w in focus_items:
        if w["status"] != "focus":
            continue
        c = w["code"]
        q = quotes.get(c)
        if not q:
            continue
        price = q["price"]
        vwap = q["vwap"]
        outer_ratio = q["outer_vol"] / max(q["outer_vol"] + q["inner_vol"], 1)
        above_vwap = price >= vwap and vwap > 0
        above_support = (w["support_price"] <= 0) or (price >= w["support_price"] * 0.995)
        not_chasing = -3.5 <= q["chg_pct"] <= 3.2

        stabilized = False
        if above_vwap and above_support and not_chasing and outer_ratio >= 0.51:
            intra = fetch_intraday_series(c)
            pts = intra.get("points", [])
            if len(pts) >= 20:
                day_low = min(p["price"] for p in pts)
                recent15 = pts[-15:]
                no_new_low_15m = min(p["price"] for p in recent15) > day_low
                hold_vwap_3m = all(p["price"] >= p["vwap"] * 0.999 for p in pts[-3:])
                if no_new_low_15m and hold_vwap_3m:
                    stabilized = True

        q["stabilized"] = stabilized
        q["above_vwap"] = above_vwap
        q["outer_ratio_pct"] = round(outer_ratio * 100.0, 1)

        if stabilized:
            key = f"stab_{c}"
            if _can_emit(key, cooldown_sec=1800):
                msg = (
                    f"{w['name']}({c}) 现价 {price:.2f}（{q['chg_pct']:+.2f}%），"
                    f"15分钟未破低点、站稳分时黄线 {vwap:.2f}、外盘占比 {q['outer_ratio_pct']}%。请结合盘口与盈亏比确认！"
                )
                al = add_alert(c, w["name"], "stabilize", "分时企稳信号触发", msg, price)
                dispatch_external_notification(al["title"], msg)
                new_alerts.append(al)

    MONITOR_STATE["snapshots"] = quotes
    MONITOR_STATE["last_check_at"] = dt.datetime.now().strftime("%H:%M:%S")
    MONITOR_STATE["checked_count"] = len(codes)
    MONITOR_STATE["last_summary"] = f"已巡检 {len(codes)} 只标的，本次新增预警 {len(new_alerts)} 条"
    return {**MONITOR_STATE, "new_alerts": new_alerts}


def start_monitor() -> dict:
    global _MONITOR_THREAD
    if MONITOR_STATE["running"]:
        return dict(MONITOR_STATE)
    _STOP_EVENT.clear()
    MONITOR_STATE["running"] = True

    def _loop():
        while not _STOP_EVENT.is_set():
            try:
                evaluate_intraday_once(force=False)
            except Exception as e:
                MONITOR_STATE["last_summary"] = f"巡检异常：{e}"
            poll_sec = max(15, int(get_settings().get("schedule", {}).get("intraday_poll_seconds", 30)))
            _STOP_EVENT.wait(poll_sec)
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
    return dict(MONITOR_STATE)
