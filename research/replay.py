"""Replay time-stamped, precomputed strategy decisions against later executable L1 quotes.
Run as python -m research.replay INPUT.json. No broker or market network access.
"""

import argparse
from collections import Counter
from datetime import datetime
import json
import statistics


def simulate(events, cfg, fee, trading, *, slippage_ticks=1):
    cash = initial = round(cfg["total_asset"] * 100)
    holdings = {}
    marks = {}
    rejected = Counter()
    pnl = []
    fees = turnover = 0
    peak = initial
    drawdown = exposure_sum = 0
    max_streak = streak = 0
    last = None
    ids = set()
    for e in events:
        at = datetime.fromisoformat(e["quote_time"])
        day = str(at.date())
        decision = datetime.fromisoformat(e["decision_time"])
        if last is not None and at < last:
            raise ValueError("回放须按实际观察时刻排序")
        if decision >= at or datetime.fromisoformat(e["features_as_of"]) > decision:
            raise ValueError("输入含未来信息或使用已发生报价成交")
        last = at
        if e["id"] in ids:
            raise ValueError("重复事件")
        ids.add(e["id"])
        code = e["code"]
        side = e["side"]
        if side not in ("buy", "sell"):
            raise ValueError("方向无效")
        q = e["qty"]
        bid, ask = e["bid_ticks"], e["ask_ticks"]
        if (
            not trading(day)
            or not e["verified"]
            or e["suspended"]
            or e["limit_locked"]
            or not (0 < bid <= ask)
        ):
            rejected["交易状态或盘口未确认"] += 1
            continue
        marks[code] = bid
        if q <= 0 or type(q) is not int or q % 100 or e["displayed_qty"] < q:
            rejected["盘口深度或手数"] += 1
            continue
        lots = holdings.setdefault(code, [])
        price = ask + slippage_ticks if side == "buy" else bid - slippage_ticks
        if price <= 0:
            raise ValueError("滑点后价格无效")
        gross = q * price
        cost = fee(gross, side == "sell", cfg)
        if side == "buy":
            nav = cash + sum(
                sum(x[1] for x in v) * marks[k] for k, v in holdings.items()
            )
            stop = e["hard_ticks"]
            target = e["target_ticks"]
            risk = gross + cost - (q * stop - fee(q * stop, True, cfg))
            reward = q * target - fee(q * target, True, cfg) - gross - cost
            if not (
                e["final_pass"]
                and 0 < stop < price <= e["max_ticks"] < target
                and 0 < risk <= round(cfg["max_risk_yuan"] * 100)
                and reward >= risk * cfg["min_rr"]
                and gross + cost <= cash
                and gross + nav - cash <= nav * cfg["max_total_pos_pct"] / 100
                and gross + bid * sum(x[1] for x in lots)
                <= nav * cfg["max_single_pos_pct"] / 100
            ):
                rejected["风控或资金"] += 1
                continue
            lots.append([day, q, gross + cost])
            cash -= gross + cost
        else:
            if q > sum(n for d, n, c in lots if d < day):
                rejected["T+1或持仓不足"] += 1
                continue
            left = q
            basis = 0
            for lot in lots:
                if lot[0] >= day or not left:
                    break
                used = min(left, lot[1])
                part = lot[2] * used // lot[1]
                basis += part
                lot[1] -= used
                lot[2] -= part
                left -= used
            lots[:] = [lot for lot in lots if lot[1]]
            cash += gross - cost
            pnl.append(gross - cost - basis)
            streak = streak + 1 if pnl[-1] < 0 else 0
            max_streak = max(max_streak, streak)
        turnover += gross
        fees += cost
        mv = sum(sum(x[1] for x in v) * marks[k] for k, v in holdings.items())
        nav = cash + mv
        peak = max(peak, nav)
        drawdown = max(drawdown, (peak - nav) / peak)
        exposure_sum += mv / nav
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p < 0]
    count = len(ids) - sum(rejected.values())
    return dict(
        closed_sales=len(pnl),
        net_realized=sum(pnl) / 100,
        mean_net=statistics.mean(pnl) / 100 if pnl else None,
        mean_win=statistics.mean(wins) / 100 if wins else None,
        mean_loss=statistics.mean(losses) / 100 if losses else None,
        win_rate=len(wins) / len(pnl) if pnl else None,
        profit_factor=sum(wins) / -sum(losses) if losses else None,
        max_consecutive_losses=max_streak,
        fees=fees / 100,
        turnover_over_initial=turnover / initial,
        execution_sample_max_drawdown=drawdown,
        mean_execution_exposure=exposure_sum / count if count else None,
        rejected=dict(rejected),
        cash=cash / 100,
        remaining={k: sum(x[1] for x in v) for k, v in holdings.items() if v},
    )


if __name__ == "__main__":
    from pathlib import Path
    import os, tempfile

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    data = json.loads(args.path.read_text("utf-8"))
    with tempfile.TemporaryDirectory() as td:
        Path(td, ".isolated").touch()
        os.environ["ASTOCK_TEST_ROOT"] = td
        from backend.ledger import fee, trading

        print(
            json.dumps(
                simulate(
                    data["events"],
                    data["config"],
                    fee,
                    trading,
                    slippage_ticks=data["slippage_ticks"],
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
