"""开放式 AI 引擎：原生支持 OpenAI 兼容接口（GPT / DeepSeek / 通义千问 / Kimi 等）与 Google Gemini 原生 API
未配置 API Key 时，自动生成高质量的结构化提示词，支持一键复制到网页版 GPT/Gemini 免费使用。
"""
import json
import urllib.error
import urllib.request

from backend.db import get_settings, list_trades
from backend.market_data import fetch_recent_announcements
from backend.net import detect_ai_route_group, smart_post_json
from backend.strategies import get_market_thermometer, get_stock_detail


def _call_openai_compat(base_url: str, api_key: str, model: str, system_prompt: str, user_prompt: str) -> str:
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.3,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    data = smart_post_json(
        url,
        payload,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=45.0,
        route_group=detect_ai_route_group(url),
        idempotent=True,
    )
    if "choices" not in data:
        err_msg = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else str(data)[:240]
        raise RuntimeError(err_msg or "AI 未返回有效回复")
    return data["choices"][0]["message"]["content"].strip()


def _call_gemini_native(api_key: str, model: str, system_prompt: str, user_prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.3},
    }
    data = smart_post_json(
        url,
        payload,
        timeout=45.0,
        route_group="overseas",
        idempotent=True,
    )
    if "error" in data and isinstance(data["error"], dict):
        raise RuntimeError(data["error"].get("message") or str(data["error"])[:240])
    cands = data.get("candidates") or []
    if not cands:
        return "Gemini 未返回文本内容。"
    parts = cands[0].get("content", {}).get("parts", [])
    return "\n".join(p.get("text", "") for p in parts).strip()


def invoke_ai(user_prompt: str, override_system: str | None = None) -> dict:
    ai_cfg = get_settings().get("ai", {})
    provider = ai_cfg.get("provider", "openai_compat")
    system_prompt = override_system or ai_cfg.get(
        "system_persona",
        "你是一位严谨、克制的 A 股风控官与交易复盘教练，语言简洁直白，绝不盲目喊多。",
    )

    if provider == "gemini":
        key = (ai_cfg.get("gemini_api_key") or "").strip()
        model = (ai_cfg.get("gemini_model") or "gemini-2.5-flash").strip()
        if not key:
            return {
                "mode": "prompt_only",
                "provider": "gemini",
                "model": model,
                "prompt": user_prompt,
                "answer": "你尚未填写 Gemini API Key。可以直接复制下方整理好的专业提示词，粘贴到网页版 Gemini / ChatGPT 免费使用；或在「设置与 AI」中填入 Key 开启一键直连。",
            }
        try:
            ans = _call_gemini_native(key, model, system_prompt, user_prompt)
            return {"mode": "live", "provider": "gemini", "model": model, "prompt": user_prompt, "answer": ans}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
            return {"mode": "error", "provider": "gemini", "model": model, "prompt": user_prompt, "answer": f"Gemini 接口调用失败 (HTTP {e.code})：{err_body}"}
        except Exception as e:
            return {"mode": "error", "provider": "gemini", "model": model, "prompt": user_prompt, "answer": f"Gemini 接口连接失败：{e}"}
    else:
        key = (ai_cfg.get("api_key") or "").strip()
        base_url = (ai_cfg.get("base_url") or "https://api.openai.com/v1").strip()
        model = (ai_cfg.get("model") or "gpt-4o-mini").strip()
        if not key:
            return {
                "mode": "prompt_only",
                "provider": "openai_compat",
                "model": model,
                "prompt": user_prompt,
                "answer": "你尚未填写 OpenAI / DeepSeek / 通义千问 API Key。可以直接复制下方整理好的专业提示词，粘贴到网页版 ChatGPT / Gemini 免费使用；或在「设置与 AI」中填入 Key 开启一键直连。",
            }
        try:
            ans = _call_openai_compat(base_url, key, model, system_prompt, user_prompt)
            return {"mode": "live", "provider": "openai_compat", "model": model, "prompt": user_prompt, "answer": ans}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
            return {"mode": "error", "provider": "openai_compat", "model": model, "prompt": user_prompt, "answer": f"AI 接口调用失败 (HTTP {e.code})：{err_body}"}
        except Exception as e:
            return {"mode": "error", "provider": "openai_compat", "model": model, "prompt": user_prompt, "answer": f"AI 接口连接失败：{e}"}


def test_ai_connection() -> dict:
    return invoke_ai("请用一句话回复：A股工作台 AI 接口连接正常。", override_system="你是连通性测试助手，只回复一句话。")


def ai_risk_check(code: str) -> dict:
    detail = get_stock_detail(code, with_announcements=True)
    ann = detail.get("announcements") or {}
    ann_status = ann.get("status", "error")
    items = ann.get("items") or []
    risk_items = ann.get("risk_items") or [it for it in items if it.get("risk_hits")]
    normal_items = [it for it in items if not it.get("risk_hits")]

    max_normal_in_prompt = 30
    shown_normal = normal_items[:max_normal_in_prompt]
    omitted_normal = max(0, len(normal_items) - len(shown_normal))

    if ann_status == "error":
        ann_lines = f"（公告接口拉取失败：{ann.get('error_msg') or '网络超时'}，严禁视作无风险，请联网人工核查近30天公告与新闻）"
    elif not items:
        if ann_status == "incomplete":
            ann_lines = f"（警告：公告拉取不完整：{ann.get('error_msg') or '分页未完成'}，不可判无风险）"
        else:
            ann_lines = f"（在线完整核查成功：近 {ann.get('days', 30)} 天该股共发布 0 条公告，未发现高危关键词公告）"
    else:
        shown_all = risk_items + shown_normal
        ann_lines = "\n".join(
            f"- [{it['date']}] {it['title']}" + (f" 【命中关键词:{','.join(it['risk_hits'])}】" if it.get("risk_hits") else "")
            for it in shown_all
        )
        if omitted_normal > 0:
            ann_lines += f"\n（注：已全量保留全部 {len(risk_items)} 条风险命中公告，另省略 {omitted_normal} 条较早普通公告标题）"
        if ann_status in ("incomplete", "risk_incomplete"):
            ann_lines += f"\n（⚠ 警告：本次公告窗口未完整拉取——{ann.get('error_msg') or '中途分页失败'}，缺失部分不可视作安全！）"

    f = detail.get("fundamentals", {})
    ind = detail["indicators"]
    t_val = ind.get("turnover")
    turnover_str = f"{t_val}%" if t_val is not None else "未知（暂无真实流通股本数据）"
    amt_val = ind.get("amt20_yi")
    amt_str = f"{amt_val}亿" if amt_val is not None else "未知（原始成交额缺失）"
    ocf_str = f"{f['ocf']}" if f.get("ocf") is not None else "未知"
    if f.get("deduct_verified") and f.get("deduct_yoy") is not None:
        yoy_str = f"{f['deduct_yoy']:+.2f}%（已核验扣非，报告期 {f.get('report_date') or '未知'}）"
    else:
        yoy_str = "未知/未核验（缺少真实扣非同比，启用门槛时不可放行）"
    demo_warn = "\n【⚠ 数据提示】当前个股为离线演示数据，严禁据此做实盘买入决策！" if detail.get("is_demo") else ""

    prompt = (
        f"请帮我做 A 股短线入场前 30 天重大利空排雷：{demo_warn}\n"
        f"标的：{detail['name']}（{detail['code']}，行业：{detail['sector']}）\n"
        f"当前收盘价：{ind['close']}元（涨跌幅 {ind['chg_pct']:+.2f}%），20日真实均额 {amt_str}，真实换手率 {turnover_str}\n"
        f"财务参考：每股经营现金流={ocf_str}，扣非归母净利同比={yoy_str}\n"
        f"近{ann.get('days', 30)}天公告核查状态：{ann_status}（完整={ann.get('complete', False)}，共 {ann.get('total', 0)} 条，命中高危 {ann.get('risk_count', 0)} 条；注：仅标题关键词初筛，未读正文）\n"
        f"近{ann.get('days', 30)}天公告列表：\n{ann_lines}\n\n"
        f"请严格按以下3点简洁回答：\n"
        f"1. 风险结论（无明显雷 / 有中度隐患 / 高危一票否决 / 公告拉取不完整或失败待核查）；\n"
        f"2. 具体核查项（减持、业绩预亏、监管处罚、诉讼、大额解禁、高质押）；\n"
        f"3. 简短操作提醒（不超过2句话）。"
    )
    res = invoke_ai(prompt)
    res["announcements"] = ann
    return res


def ai_plan_critique(payload: dict) -> dict:
    code = str(payload.get("code", "")).zfill(6)
    detail = get_stock_detail(code, with_announcements=False)
    ind = detail["indicators"]
    market = get_market_thermometer()
    acct_default = get_settings().get("account", {})

    t_str = f"{ind['turnover']}%" if ind.get("turnover") is not None else "未知"
    vr_str = f"{ind['v_ratio']}" if ind.get("v_ratio") is not None else "未知"
    if ind.get("is_breakout_close"):
        dist_str = f"已突破前{ind.get('hist_days_for_high', 60)}日高点({ind.get('resistance')})，上方无历史前高"
    elif ind.get("dist_to_high_pct") is not None:
        dist_str = f"{ind['dist_to_high_pct']}%（前{ind.get('hist_days_for_high', 60)}日高点 {ind.get('resistance')}元）"
    else:
        dist_str = "未知（历史数据不足）"

    max_risk = payload.get("max_risk_yuan")
    if max_risk is None:
        max_risk = acct_default.get("max_risk_yuan", 80.0)
    min_rr = payload.get("min_rr")
    if min_rr is None:
        min_rr = acct_default.get("min_rr", 1.5)
    hard_loss = payload.get("hard_net_loss")
    soft_loss = payload.get("soft_net_loss")
    exact_rr = payload.get("exact_rr", payload.get("net_rr"))
    soft_rr = payload.get("soft_net_rr")
    rec_shares = payload.get("rec_shares")
    trial_shares = payload.get("trial_shares", payload.get("shares"))
    demo_warn = "\n【⚠ 数据提示】当前为演示行情，严禁用于实盘开仓决策！" if detail.get("is_demo") else ""

    prompt = (
        f"请扮演严格的 A 股风控官，给我的这笔交易计划挑刺（直接说隐患，不要客气）：{demo_warn}\n"
        f"【大盘状态】{market['light']}（{market.get('freshness_label', '')}；上证 {market['close']}，MA20={market['ma20']}，MA60={market['ma60']}）\n"
        f"【股票】{detail['name']}({detail['code']}) | 现价 {ind['close']}元（今日 {ind['chg_pct']:+.2f}%）| 20日波动 {ind['vol20_pct']}% | 换手率 {t_str} | 量比 {vr_str} | 距真实前高 {dist_str}\n"
        f"【本地风控计算结果（全部按硬止损 1-A / 2-B 严格口径）】\n"
        f"- 计划买入价：{payload.get('buy_price')}元，当前试算股数：{trial_shares}股（系统推荐可执行股数：{rec_shares}股）\n"
        f"- 软止损价：{payload.get('soft_stop')}元，硬止损价：{payload.get('hard_stop')}元，目标价：{payload.get('target_price')}元\n"
        f"- 本次单笔计划风险预算上限：{max_risk}元（注：计划亏损估算，遇跳空/跌停实际亏损可能超出）\n"
        f"- 扣费后硬止损净亏：{hard_loss}元（硬止损预算校验：{'通过' if payload.get('risk_ok') else '未通过'}）；软止损净亏（尾盘参考）：{soft_loss}元\n"
        f"- 目标净赚：{payload.get('target_net_profit')}元；按硬止损精确净盈亏比：{exact_rr}:1（门槛 ≥ {min_rr}:1，校验：{'通过' if payload.get('rr_ok') else '未通过'}；软止损参考盈亏比：{soft_rr}:1）\n"
        f"- 系统风控判定：{payload.get('verdict') or '未计算'}\n"
        f"- 买入理由：{payload.get('buy_reason') or '未填写'}\n\n"
        f"请给出：\n1. 最致命的 2~3 个风险点或漏洞（若大盘红灯/未确认、硬止损超预算或盈亏比不达标必须一票否决）；\n2. 止损/仓位是否容易被正常洗盘打掉；\n3. 明确建议（值得按计划盯盘 / 建议缩小仓位或改止损 / 建议放弃或仅模拟观察）。"
    )
    return invoke_ai(prompt)


def ai_journal_review(account_type: str = "real") -> dict:
    trades = list_trades(account_type=account_type)
    label = "模拟盘测试账本" if account_type == "paper" else "实盘账本"
    closed = [t for t in trades if t["status"] == "closed"]
    opened = [t for t in trades if t["status"] == "open"]

    # Full-ledger summary stats (NEVER let AI infer full stats from truncated detail rows)
    win_t = [t for t in closed if float(t.get("net_pnl") or 0) > 0]
    lose_t = [t for t in closed if float(t.get("net_pnl") or 0) <= 0]
    win_rate = round((len(win_t) / len(closed)) * 100.0, 1) if closed else 0.0
    avg_win = round(sum(float(t["net_pnl"]) for t in win_t) / len(win_t), 2) if win_t else 0.0
    avg_loss = round(abs(sum(float(t["net_pnl"]) for t in lose_t) / len(lose_t)), 2) if lose_t else 0.0
    realized_rr = round(avg_win / avg_loss, 2) if avg_loss > 0 else 0.0
    total_pnl = round(sum(float(t.get("net_pnl") or 0) for t in closed), 2)
    total_fees = round(sum(float(t.get("buy_fee") or 0) + float(t.get("sell_fee") or 0) for t in closed), 2)

    max_closed_show = 30
    max_open_show = 10
    shown_closed = closed[:max_closed_show]
    shown_open = opened[:max_open_show]

    lines = []
    for t in shown_closed:
        mkt_tag = f" 大盘:{t.get('market_level')}" if t.get("market_level") else ""
        lines.append(
            f"- [已平仓] {t['name']}({t['code']}) 策略:{t['strategy_name']}{mkt_tag} 买:{t['buy_date']}@{t['buy_price']} "
            f"卖:{t['sell_date']}@{t['sell_price']} 股数:{t['shares']} 费用:{t['buy_fee']+t['sell_fee']:.1f}元 "
            f"净盈亏:{t['net_pnl']:+.1f}元({t['net_pnl_pct']:+.1f}%) 理由:{t['buy_reason']} 复盘:{t['review_note']}"
        )
    for t in shown_open:
        lines.append(
            f"- [持仓中] {t['name']}({t['code']}) 策略:{t['strategy_name']} 买:{t['buy_date']}@{t['buy_price']} "
            f"股数:{t['shares']} 软止损:{t['soft_stop']} 硬止损:{t['hard_stop']} 目标:{t['target_price']} 理由:{t['buy_reason']}"
        )

    trunc_note = ""
    if len(closed) > max_closed_show or len(opened) > max_open_show:
        trunc_note = (
            f"\n【样本范围说明】本账本全量共已平仓 {len(closed)} 笔、持仓中 {len(opened)} 笔；"
            f"下方仅展开最近 {len(shown_closed)} 笔已平仓与 {len(shown_open)} 笔持仓明细。"
            f"请严格以上方全量统计口径为准，严禁仅按展开明细推算全量胜率或累计盈亏！"
        )

    summary_block = (
        f"【全量账本统计（{label}，与另一账本严格隔离）】\n"
        f"- 全量笔数：已平仓 {len(closed)} 笔，持仓中 {len(opened)} 笔\n"
        f"- 全量胜率：{win_rate}%（盈 {len(win_t)} 笔 / 亏 {len(lose_t)} 笔）| 均盈 +{avg_win}元 / 均亏 -{avg_loss}元 | 实现盈亏比 {realized_rr}:1\n"
        f"- 全量累计净盈亏：{total_pnl:+.2f}元 | 全量累计手续费磨损：{total_fees:.2f}元"
    )
    records_text = "\n".join(lines) if lines else f"（当前{label}暂无交割记录）"
    prompt = (
        f"请作为我的个人 A 股复盘教练，分析我【{label}】的交易记录：\n"
        f"{summary_block}{trunc_note}\n\n"
        f"【展开明细（已平仓 {len(shown_closed)}/{len(closed)} 笔，持仓中 {len(shown_open)}/{len(opened)} 笔）】\n"
        f"{records_text}\n\n"
        f"请从以下 4 个维度给出犀利、可执行的复盘结论：\n"
        f"1. 胜率、盈亏比与手续费磨损诊断；\n"
        f"2. 哪类打法/入场理由赚到了钱，哪类操作在反复亏钱；\n"
        f"3. 我目前在心态或止损执行上最需要改的一个坏习惯；\n"
        f"4. 下周选股或仓位参数具体应该怎么微调（只给 1~2 条最关键建议）。"
    )
    return invoke_ai(prompt)
