"""盘中实时盯盘监控与多渠道提醒（桌面/应用内弹窗 + QQ邮箱推微信 + 飞书 + 钉钉）"""
import base64
import datetime as dt
import hashlib
import hmac
import json
import smtplib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.mime.text import MIMEText

from backend.db import add_alert, get_meta, get_settings, list_trades, list_watchlist, set_meta
from backend.market_data import fetch_intraday_series, fetch_realtime_quotes, load_stock_bars
from backend.net import smart_post_json
from backend.strategies import get_market_session_info, get_market_thermometer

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


def _can_emit(code: str, level_key: str) -> bool:
    """防刷屏冷却：同一只股票同一个价位触发后进入冷却（30 分钟 或 当日仅提醒 1 次）"""
    today_str = dt.date.today().strftime("%Y-%m-%d")
    full_key = f"{today_str}:{code}:{level_key}"
    mode = str(get_settings().get("notify", {}).get("cooldown_mode") or "30m").strip().lower()
    now = time.time()
    prev = _RECENT_ALERT_KEYS.get(full_key, 0.0)
    if prev > 0:
        if mode == "daily":
            return False
        if now - prev < 1800.0:  # 默认 30 分钟冷却
            return False
    _RECENT_ALERT_KEYS[full_key] = now
    if len(_RECENT_ALERT_KEYS) > 500:
        for k in list(_RECENT_ALERT_KEYS.keys()):
            if not k.startswith(today_str + ":"):
                _RECENT_ALERT_KEYS.pop(k, None)
    return True


def _post_json_smart(url: str, payload: dict) -> tuple[dict, str]:
    """智能发送 Webhook JSON：通过全软件统一双通路引擎（直连优先 -> 不通自动切换系统代理）"""
    return smart_post_json(url, payload, timeout=6.0, route_group="domestic", return_route=True)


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
    return f"飞书返回失败(code={code})：{msg}"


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
    return f"钉钉返回失败(errcode={errcode})：{errmsg}"


def dispatch_external_notification(
    title: str,
    body: str,
    return_detail: bool = False,
    only_channel: str | None = None,
):
    cfg = get_settings().get("notify", {})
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
            errors.append("飞书已开启，但尚未填写 Webhook 地址")
        else:
            try:
                payload = _build_feishu_payload(title, body, secret=feishu_secret, keyword=feishu_keyword)
                resp, route = _post_json_smart(feishu, payload)
                ok_feishu = (resp.get("code") == 0) or (resp.get("StatusCode") == 0)
                if ok_feishu:
                    sent.append(f"飞书({route})")
                    details.append({"channel": "feishu", "ok": True, "route": route, "message": f"发送成功（{route}）"})
                else:
                    err_txt = _explain_feishu_error(resp)
                    errors.append(err_txt)
                    details.append({"channel": "feishu", "ok": False, "route": route, "message": err_txt})
            except Exception as e:
                err_txt = f"飞书网络发送失败：{e}"
                errors.append(err_txt)
                details.append({"channel": "feishu", "ok": False, "route": "", "message": err_txt})

    # 2. DingTalk (钉钉)
    ding_enabled = bool(cfg.get("dingtalk_enabled")) if only_channel in (None, "all") else want_ding
    ding = (cfg.get("dingtalk_webhook") or "").strip()
    ding_secret = (cfg.get("dingtalk_secret") or "").strip()
    ding_keyword = (cfg.get("dingtalk_keyword") or "").strip()
    if want_ding and ding_enabled:
        if not ding:
            errors.append("钉钉已开启，但尚未填写 Webhook 地址")
        else:
            try:
                url, payload = _build_dingtalk_request(ding, title, body, secret=ding_secret, keyword=ding_keyword)
                resp, route = _post_json_smart(url, payload)
                if resp.get("errcode") == 0:
                    sent.append(f"钉钉({route})")
                    details.append({"channel": "dingtalk", "ok": True, "route": route, "message": f"发送成功（{route}）"})
                else:
                    err_txt = _explain_dingtalk_error(resp)
                    errors.append(err_txt)
                    details.append({"channel": "dingtalk", "ok": False, "route": route, "message": err_txt})
            except Exception as e:
                err_txt = f"钉钉网络发送失败：{e}"
                errors.append(err_txt)
                details.append({"channel": "dingtalk", "ok": False, "route": "", "message": err_txt})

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
            details.append({"channel": "email", "ok": False, "route": "", "message": err_txt})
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
                    sent.append("QQ邮箱")
                    details.append({"channel": "email", "ok": True, "route": f"SMTP:{p}", "message": f"发送成功（SMTP {p}）"})
                    ok_email = True
                    break
                except Exception as e:
                    last_err = e
            if not ok_email and last_err is not None:
                err_txt = f"邮箱发送失败：{last_err}"
                errors.append(err_txt)
                details.append({"channel": "email", "ok": False, "route": "", "message": err_txt})

    if return_detail:
        return {"ok": len(sent) > 0 and len(errors) == 0, "partial_ok": len(sent) > 0, "channels": sent, "errors": errors, "details": details}
    return sent


def _calc_holding_trail_metrics(
    code: str, buy_date: str, live_price: float, high_today: float, today_str: str
) -> tuple[float, float]:
    """用本地历史 K 线 + 当日实时价计算 (实时MA5, 买入至今最高价)，用于 +6% 启动后的尾盘破 MA5 移动止盈"""
    max_high = max(float(high_today or 0.0), float(live_price or 0.0))
    try:
        bars, _ = load_stock_bars(code, limit=45)
        if not bars:
            return 0.0, max_high
        hist_before_today = [b for b in bars if str(b.get("date", "")) < today_str]
        if buy_date:
            for b in hist_before_today:
                if str(b.get("date", "")) >= buy_date:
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


def _check_market_light_transition(fire_fn) -> None:
    """监测大盘红绿灯切换（如红/黄转绿、绿转红），第一时间推送提醒"""
    try:
        mkt = get_market_thermometer()
        cur_level = str(mkt.get("level") or "")
        if cur_level not in ("green", "yellow", "red"):
            return
        prev_level = str(get_meta("last_market_light", "") or "")
        if not prev_level:
            set_meta("last_market_light", cur_level)
            return
        if cur_level != prev_level:
            set_meta("last_market_light", cur_level)
            label_map = {"green": "绿灯", "yellow": "黄灯", "red": "红灯"}
            prev_lbl = label_map.get(prev_level, prev_level)
            cur_lbl = label_map.get(cur_level, cur_level)
            if cur_level == "green":
                title = f"大盘由{prev_lbl}转绿灯"
                msg = f"上证指数 {mkt['close']:.2f} 已重新站上20日线({mkt['ma20']:.2f})，大盘转绿灯！今晚可正常复盘选股准备开仓。"
            elif cur_level == "red":
                title = f"大盘由{prev_lbl}转红灯防守"
                msg = f"上证指数 {mkt['close']:.2f} 已跌破20日线({mkt['ma20']:.2f})与60日线({mkt['ma60']:.2f})，暂停实盘新开仓，优先管好现有持仓。"
            else:
                title = f"大盘由{prev_lbl}转黄灯震荡"
                msg = f"上证指数 {mkt['close']:.2f} 位于60日线上方但低于20日线({mkt['ma20']:.2f})，控制仓位与出手频率。"
            fire_fn("000001", "上证指数", f"mkt_switch_{cur_level}", "info", title, msg, float(mkt["close"]))
    except Exception:
        pass


def evaluate_intraday_once(force: bool = False) -> dict:
    """V2.1 严格防噪音 + 时间窗防洗盘巡检：
    1) 盘中硬止损 (-7.5%)：全天实时立刻播报（防暴跌黑天鹅）
    2) 尾盘软止损 (-4.5%) 与 +6%后破MA5移盈：仅在尾盘 14:40–14:57 确认播报（防盘中下影线洗盘）
    3) 竞价/开盘高开 > +3%：按方案0自动标为今日放弃，不再播报买点
    4) 接近买点（使用设置中的 near_alert_pct）与到达买点
    5) 大盘红绿灯切换提醒（红/黄转绿、绿转红）
    """
    session = get_market_session_info()
    if not force and not session["is_open"]:
        MONITOR_STATE["last_summary"] = f"{session['status']}，已跳过盘中轮询"
        return dict(MONITOR_STATE)

    settings = get_settings()
    near_pct = max(0.0, float(settings.get("schedule", {}).get("near_alert_pct", 0.5) or 0.5)) / 100.0
    is_tail_window = bool(session.get("is_tail_confirm", False))
    today_str = dt.date.today().strftime("%Y-%m-%d")

    new_alerts = []

    def _fire(code: str, name: str, level_key: str, alert_type: str, title: str, msg: str, price: float):
        if _can_emit(code, level_key):
            al = add_alert(code, name, alert_type, title, msg, price)
            dispatch_external_notification(title, msg)
            new_alerts.append(al)

    # 先检查大盘红绿灯状态切换（即使空仓也能在红转绿第一时间通知）
    _check_market_light_transition(_fire)

    wl = list_watchlist()
    focus_items = [w for w in wl if w["status"] in ("focus", "holding")]
    open_trades = list_trades("open", account_type="real")
    held_codes = {t["code"] for t in open_trades}
    codes = list(dict.fromkeys([w["code"] for w in focus_items] + [t["code"] for t in open_trades]))

    if not codes:
        MONITOR_STATE["last_check_at"] = dt.datetime.now().strftime("%H:%M:%S")
        MONITOR_STATE["checked_count"] = 0
        MONITOR_STATE["last_summary"] = "当前暂无重点盯盘或持仓标的（已同步监测大盘红绿灯）"
        return {**MONITOR_STATE, "new_alerts": new_alerts}

    quotes = fetch_realtime_quotes(codes)

    # A. 实盘持仓股：硬止损全天生效，软止损与破MA5仅尾盘14:40-14:57确认
    for t in open_trades:
        c = t["code"]
        name = t["name"]
        q = quotes.get(c)
        if not q or float(q.get("price") or 0) <= 0:
            continue
        price = float(q["price"])
        high_today = float(q.get("high") or price)
        buy_p = float(t.get("buy_price") or 0)
        buy_date = str(t.get("buy_date") or "")
        soft_stop = float(t.get("soft_stop") or 0)
        hard_stop = float(t.get("hard_stop") or 0)
        target_p = float(t.get("target_price") or 0)
        trail6 = round(buy_p * 1.06, 2) if buy_p > 0 else 0.0
        is_bought_today = buy_date == today_str
        t1_note = "（今日买入受T+1限制，明早开盘处理）" if is_bought_today else ""

        # 1) 盘中硬止损（全天立即提醒）
        if hard_stop > 0 and price <= hard_stop:
            msg = f"注意，{name}已跌破盘中硬止损价 {hard_stop:.2f} 元，现价 {price:.2f} 元。{t1_note}"
            _fire(c, name, f"hard_stop_{t['id']}", "stop_loss", "触及盘中硬止损", msg, price)
        # 2) 尾盘软止损（仅 14:40-14:57 确认，防盘中下影线洗盘；手动巡检给提示但注明未到尾盘）
        elif soft_stop > 0 and price <= soft_stop:
            if is_tail_window:
                msg = f"尾盘确认：{name}仍低于软止损价 {soft_stop:.2f} 元，现价 {price:.2f} 元，按纪律收盘前执行止损。{t1_note}"
                _fire(c, name, f"soft_stop_tail_{t['id']}", "stop_loss", "尾盘确认触及软止损", msg, price)
            elif force:
                msg = f"{name}盘中暂低于软止损 {soft_stop:.2f} 元（现价 {price:.2f} 元），尚未到 14:40 尾盘确认窗口，切勿盘中慌割。"
                _fire(c, name, f"soft_stop_preview_{t['id']}", "info", "盘中进入软止损观察区", msg, price)

        # 3) 止盈提醒：目标止盈 / 买入至今曾达+6%启动尾盘破MA5移动止盈
        if target_p > 0 and price >= target_p:
            msg = f"注意，{name}已到达目标止盈价 {target_p:.2f} 元，现价 {price:.2f} 元。{t1_note}"
            _fire(c, name, f"tp_target_{t['id']}", "take_profit", "触及目标止盈价", msg, price)
        elif trail6 > 0:
            ma5_live, max_high_since_buy = _calc_holding_trail_metrics(c, buy_date, price, high_today, today_str)
            if max_high_since_buy >= trail6:
                if is_tail_window and ma5_live > 0 and price < ma5_live:
                    msg = f"尾盘移动止盈：{name}买入至今最高 {max_high_since_buy:.2f} 元已启动+6%保护，尾盘跌破MA5({ma5_live:.2f}元)，现价 {price:.2f} 元，按纪律止盈。{t1_note}"
                    _fire(c, name, f"tp_ma5_{t['id']}", "take_profit", "尾盘破MA5移动止盈", msg, price)
                elif price >= trail6:
                    msg = f"注意，{name}已到达+6%移动止盈启动价 {trail6:.2f} 元（现价 {price:.2f} 元），后续改按尾盘跌破5日线止盈。"
                    _fire(c, name, f"tp_trail6_{t['id']}", "take_profit", "触及+6%移动止盈", msg, price)

    # B. 重点盯盘池：高开>3%自动作废 + 接近买点/到达买点
    for w in focus_items:
        c = w["code"]
        name = w["name"]
        q = quotes.get(c)
        if not q or float(q.get("price") or 0) <= 0:
            continue
        price = float(q["price"])
        open_p = float(q.get("open") or 0)
        prev_c = float(q.get("prev_close") or 0)
        buy_plan = float(w.get("buy_plan_price") or 0)
        soft_stop = float(w.get("soft_stop_price") or 0)
        hard_stop = float(w.get("hard_stop_price") or 0)
        target_p = float(w.get("target_price") or 0)

        if w["status"] == "focus" and buy_plan > 0:
            open_pct = ((open_p / prev_c - 1.0) * 100.0) if (open_p > 0 and prev_c > 0) else 0.0
            if open_pct > 3.0:
                msg = f"纪律作废：{name}今日高开 +{open_pct:.2f}%（超+3%上限），按方案0放弃追高，今日不再播报买点。"
                _fire(c, name, "high_open_void", "info", "高开超3%·今日放弃", msg, open_p)
            else:
                if price <= buy_plan and (hard_stop <= 0 or price > hard_stop):
                    msg = f"注意，{name}已到达计划买价 {buy_plan:.2f} 元，现价 {price:.2f} 元。"
                    _fire(c, name, "buy_hit", "buy_hit", "到达计划买点", msg, price)
                elif near_pct > 0 and buy_plan < price <= buy_plan * (1.0 + near_pct):
                    msg = f"注意，{name}接近计划买价 {buy_plan:.2f} 元（阈值≤{near_pct*100:.1f}%），现价 {price:.2f} 元。"
                    _fire(c, name, "buy_near", "buy_near", "接近计划买点", msg, price)

        if c not in held_codes and w["status"] == "holding":
            trail6 = round(buy_plan * 1.06, 2) if buy_plan > 0 else 0.0
            if hard_stop > 0 and price <= hard_stop:
                msg = f"注意，{name}已跌破盘中硬止损价 {hard_stop:.2f} 元，现价 {price:.2f} 元。"
                _fire(c, name, "wl_hard_stop", "stop_loss", "触及盘中硬止损", msg, price)
            elif soft_stop > 0 and price <= soft_stop and is_tail_window:
                msg = f"尾盘确认：{name}仍低于软止损价 {soft_stop:.2f} 元，现价 {price:.2f} 元。"
                _fire(c, name, "wl_soft_stop_tail", "stop_loss", "尾盘确认触及软止损", msg, price)
            if target_p > 0 and price >= target_p:
                msg = f"注意，{name}已到达目标止盈价 {target_p:.2f} 元，现价 {price:.2f} 元。"
                _fire(c, name, "wl_tp_target", "take_profit", "触及目标止盈价", msg, price)
            elif trail6 > 0 and price >= trail6:
                msg = f"注意，{name}已到达+6%移动止盈启动价 {trail6:.2f} 元，现价 {price:.2f} 元。"
                _fire(c, name, "wl_tp_trail6", "take_profit", "触及+6%移动止盈", msg, price)

    MONITOR_STATE["snapshots"] = quotes
    MONITOR_STATE["last_check_at"] = dt.datetime.now().strftime("%H:%M:%S")
    MONITOR_STATE["checked_count"] = len(codes)
    win_tag = "尾盘确认窗口" if is_tail_window else "盘中防洗盘模式(软止损静默)"
    MONITOR_STATE["last_summary"] = f"已巡检 {len(codes)} 只标的（{win_tag}），本次新增预警 {len(new_alerts)} 条"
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
