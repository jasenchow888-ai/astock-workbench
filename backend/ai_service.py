"""开放式 AI 引擎：原生支持 OpenAI 兼容接口（GPT / DeepSeek / 通义千问 / Kimi 等）与 Google Gemini 原生 API
未配置 API Key 时，自动生成高质量的结构化提示词，支持一键复制到网页版 GPT/Gemini 免费使用。
"""
import json
import urllib.error
import urllib.request

from backend.db import get_settings, list_trades
from backend.market_data import fetch_recent_announcements
from backend.strategies import get_market_thermometer, get_stock_detail

# 默认遵循系统代理设置（国内接口按系统分流直连，OpenAI / Gemini 在开启代理时可正常直通）
_OPENER = urllib.request.build_opener()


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
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with _OPENER.open(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        return data["choices"][0]["message"]["content"].strip()


def _call_gemini_native(api_key: str, model: str, system_prompt: str, user_prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.3},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with _OPENER.open(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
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
    if ann_status == "error":
        ann_lines = f"（公告接口拉取失败：{ann.get('error_msg') or '网络超时'}，请联网人工核查近30天公告与新闻）"
    elif not items:
        ann_lines = f"（在线核查成功：近 {ann.get('days', 30)} 天该股共发布 0 条公告，未发现高危关键词公告）"
    else:
        ann_lines = "\n".join(
            f"- [{it['date']}] {it['title']}" + (f" 【命中关键词:{','.join(it['risk_hits'])}】" if it["risk_hits"] else "")
            for it in items
        )

    f = detail.get("fundamentals", {})
    t_val = detail["indicators"].get("turnover")
    turnover_str = f"{t_val}%" if t_val is not None else "未知（暂无真实流通股本数据）"
    ocf_str = f"{f['ocf']}" if f.get("ocf") is not None else "未知"
    yoy_str = f"{f['deduct_yoy']}%" if f.get("deduct_yoy") is not None else "未知"

    prompt = (
        f"请帮我做 A 股短线入场前 30 天重大利空排雷：\n"
        f"标的：{detail['name']}（{detail['code']}，行业：{detail['sector']}）\n"
        f"当前收盘价：{detail['indicators']['close']}元（涨跌幅 {detail['indicators']['chg_pct']:+.2f}%），20日均额 {detail['indicators']['amt20_yi']}亿，真实换手率 {turnover_str}\n"
        f"财务参考：每股经营现金流={ocf_str}，净利/扣非同比={yoy_str}\n"
        f"近30天公告核查状态：{ann_status}（共 {ann.get('total', 0)} 条，命中高危 {ann.get('risk_count', 0)} 条）\n"
        f"近30天公告列表：\n{ann_lines}\n\n"
        f"请严格按以下3点简洁回答：\n"
        f"1. 风险结论（无明显雷 / 有中度隐患 / 高危一票否决 / 公告拉取失败待核查）；\n"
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
    t_str = f"{ind['turnover']}%" if ind.get("turnover") is not None else "未知"
    prompt = (
        f"请扮演严格的 A 股风控官，给我的这笔交易计划挑刺（直接说隐患，不要客气）：\n"
        f"【大盘状态】{market['light']}（上证 {market['close']}，MA20={market['ma20']}，MA60={market['ma60']}）\n"
        f"【股票】{detail['name']}({detail['code']}) | 现价 {ind['close']}元（今日 {ind['chg_pct']:+.2f}%）| 20日波动 {ind['vol20_pct']}% | 换手率 {t_str} | 量比 {ind['v_ratio']} | 距前高 {ind['dist_to_high_pct']}%\n"
        f"【我的计划】\n"
        f"- 计划买入价：{payload.get('buy_price')}元，买入股数：{payload.get('shares')}股\n"
        f"- 软止损价：{payload.get('soft_stop')}元，硬止损价：{payload.get('hard_stop')}元，目标价：{payload.get('target_price')}元\n"
        f"- 扣费后软止损预估净亏：{payload.get('soft_net_loss')}元，目标净赚：{payload.get('target_net_profit')}元，扣费净盈亏比：{payload.get('net_rr')}:1\n"
        f"- 买入理由：{payload.get('buy_reason') or '未填写'}\n\n"
        f"请给出：\n1. 最致命的 2~3 个风险点或漏洞（若大盘红灯必须重点警示）；\n2. 止损/仓位是否容易被正常洗盘打掉；\n3. 明确建议（值得按计划盯盘 / 建议缩小仓位或改止损 / 建议放弃或仅模拟观察）。"
    )
    return invoke_ai(prompt)


def ai_journal_review(account_type: str = "real") -> dict:
    trades = list_trades(account_type=account_type)
    label = "模拟盘测试账本" if account_type == "paper" else "实盘账本"
    closed = [t for t in trades if t["status"] == "closed"]
    opened = [t for t in trades if t["status"] == "open"]
    lines = []
    for t in closed[:30]:
        lines.append(
            f"- [已平仓] {t['name']}({t['code']}) 策略:{t['strategy_name']} 买:{t['buy_date']}@{t['buy_price']} "
            f"卖:{t['sell_date']}@{t['sell_price']} 股数:{t['shares']} 费用:{t['buy_fee']+t['sell_fee']:.1f}元 "
            f"净盈亏:{t['net_pnl']:+.1f}元({t['net_pnl_pct']:+.1f}%) 理由:{t['buy_reason']} 复盘:{t['review_note']}"
        )
    for t in opened[:10]:
        lines.append(
            f"- [持仓中] {t['name']}({t['code']}) 策略:{t['strategy_name']} 买:{t['buy_date']}@{t['buy_price']} "
            f"股数:{t['shares']} 软止损:{t['soft_stop']} 目标:{t['target_price']} 理由:{t['buy_reason']}"
        )
    records_text = "\n".join(lines) if lines else f"（当前{label}暂无交割记录）"
    prompt = (
        f"请作为我的个人 A 股复盘教练，分析我【{label}】近期的交易记录（已平仓 {len(closed)} 笔，持仓中 {len(opened)} 笔）：\n{records_text}\n\n"
        f"请从以下 4 个维度给出犀利、可执行的复盘结论：\n"
        f"1. 胜率、盈亏比与手续费磨损诊断；\n"
        f"2. 哪类打法/入场理由赚到了钱，哪类操作在反复亏钱；\n"
        f"3. 我目前在心态或止损执行上最需要改的一个坏习惯；\n"
        f"4. 下周选股或仓位参数具体应该怎么微调（只给 1~2 条最关键建议）。"
    )
    return invoke_ai(prompt)
