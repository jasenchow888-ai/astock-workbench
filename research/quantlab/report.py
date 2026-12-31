"""Generate a local, read-only research dashboard from completed aggregate results."""

import argparse
from html import escape
import json
from pathlib import Path

TARGET_NAMES = {
    "open_1d": "下一交易日开盘",
    "close_1d": "下一交易日收盘",
    "close_3d": "第三个交易日收盘",
    "high_1d": "下一交易日最高",
    "low_1d": "下一交易日最低",
}
MODEL_NAMES = {
    "persistence": "收盘价不变基准",
    "momentum": "短期动量",
    "mean_reversion": "均值回归",
    "ridge": "岭回归",
    "knn": "近邻模型",
    "median_trees": "分位数树",
}
GROUP_NAMES = {
    "near_low_rising_ma_low_volume": "近五日低点＋均线上升＋缩量",
    "near_low_rising_ma_other_volume": "近五日低点＋均线上升＋其余量能",
    "near_low_no_rising_ma": "近五日低点＋均线未上升",
    "outside_near_low": "不在五日低点上方 2% 内",
}

CSS = """
:root{color-scheme:light;font:16px/1.6 system-ui,sans-serif;color:#14243a;background:#edf2f7}
body{max-width:1180px;margin:32px auto;padding:0 20px}
header,section,details{background:#fff;border:1px solid #d5deeb;border-radius:12px;padding:20px;margin:18px 0}
h1,h2,h3{line-height:1.3;margin:0 0 12px}
h1{font-size:clamp(26px,4vw,36px)} h2{font-size:22px} h3{margin-top:24px}
p{margin:8px 0} a{color:#1454a0} summary{cursor:pointer;font-weight:650}
nav{display:flex;flex-wrap:wrap;gap:14px}.scroll{overflow:auto}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;white-space:nowrap}
td,th{padding:9px 12px;border-bottom:1px solid #e0e7f0;text-align:right}
td:first-child,th:first-child{text-align:left} thead{background:#f1f5fa}
.note{border-left:4px solid #94600f;padding:8px 12px;background:#fff8e9}
"""


def fmt(value, kind="number"):
    if value is None:
        return "—"
    if kind == "percent":
        return f"{value:.2%}"
    return f"{value:,.0f}" if isinstance(value, int) else f"{value:.4f}"


def table(head, rows):
    columns = "".join(f"<th scope='col'>{escape(str(value))}</th>" for value in head)
    content = "".join(
        "<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>"
        for row in rows
    )
    return f"<div class='scroll'><table><thead><tr>{columns}</tr></thead><tbody>{content}</tbody></table></div>"


def metric_row(title, metrics):
    if not metrics.get("predictions"):
        return [title, 0] + ["—"] * 9
    return [
        title,
        fmt(metrics["predictions"]),
        fmt(metrics["valid_days"]),
        fmt(metrics["mae_yuan"]),
        fmt(metrics["rmse_yuan"]),
        fmt(metrics["skill"], "percent"),
        fmt(metrics["interval_coverage"], "percent"),
        fmt(metrics["mean_width_yuan"]),
        fmt(metrics["interval_score_yuan"]),
        fmt(metrics["predictable_fraction"], "percent"),
        fmt(metrics["brier_three_class"]),
    ]


METRIC_HEADERS = (
    "模型 / 目标",
    "预测数",
    "交易日",
    "MAE 元",
    "RMSE 元",
    "较基准改善",
    "区间命中",
    "宽度 元",
    "区间评分",
    "可评估覆盖",
    "Brier",
)


def render(development, final=None):
    if final and any(
        development[k] != final[k]
        for k in ("archive_sha256", "code_sha256", "manifest_sha256")
    ):
        raise ValueError(
            "development and final results come from different research runs"
        )
    data = development["coverage"]
    available = len(data["eligible_codes"])
    expected = data["calendar_sessions"] * available
    observed = sum(
        row["positive_volume"] for row in data["coverage_by_symbol"].values()
    )
    sections = [
        "<header><h1>量化研究中心</h1><p>五年日线样本 · v1.10.0</p>"
        "<p class='note'>研究结果仅覆盖已登记样本。分钟数据未纳入；本页不发布交易信号或个股概率。</p>"
        "<nav><a href='#coverage'>数据覆盖</a><a href='#final'>独立终测</a>"
        "<a href='#models'>开发期模型对照</a><a href='#events'>低点回踩研究</a>"
        "<a href='development.json' download>导出开发结果</a>"
        + ("<a href='final.json' download>导出终测结果</a>" if final else "")
        + "</nav></header>",
        "<section id='coverage'><h2>数据覆盖</h2>"
        f"<p>{escape(data['calendar_first'])} 至 {escape(data['calendar_last'])} · "
        f"{fmt(data['archive_bars'])} 根入库日线 · {available}/{data['registered_codes']} 个编号通过基准日筛选 · "
        f"{fmt(observed)} 根有效研究股票日线 · 样本覆盖 {fmt(observed / expected, 'percent')}</p>"
        "<p>覆盖率以参考指数交易日期和纳入股票为分母。数据源缺失、休市与停牌需结合外部资料核对。</p>"
        + table(
            ("来源", "证券及指数", "日线", "最早", "最新"),
            [
                (r["source"], r["symbols"], fmt(r["rows"]), r["first"], r["last"])
                for r in data["archive_by_source"]
            ],
        )
        + "</section>",
    ]
    if final:
        date_range = " 至 ".join(final["fold"]["test"])
        terminal_rows = []
        accuracy_rows = []
        for target, result in final["targets"].items():
            for model, metrics in result["metrics"].items():
                title = f"{TARGET_NAMES[target]} · {MODEL_NAMES[model]}"
                terminal_rows.append(metric_row(title, metrics))
                if metrics.get("predictions"):
                    accuracy_rows.append(
                        [
                            title,
                            *(
                                fmt(rate, "percent")
                                for rate in metrics["hit_yuan"].values()
                            ),
                            fmt(metrics["direction_accuracy"], "percent"),
                            fmt(metrics["balanced_direction_accuracy"], "percent"),
                        ]
                    )
        sections.append(
            f"<section id='final'><h2>独立终测</h2><p>{escape(date_range)}</p>"
            "<p>开发阶段按同一天、同一批股票公平比较，终测只检验提前选定的模型和收盘价不变基准。"
            "区间在校准段以目标覆盖 80% 构建。</p>"
            + table(METRIC_HEADERS, terminal_rows)
            + "<h3>价格误差在指定范围内的比例</h3>"
            + table(
                (
                    "模型 / 目标",
                    "≤ ¥0.30",
                    "≤ ¥0.15",
                    "≤ ¥0.10",
                    "≤ ¥0.05",
                    "≤ ¥0.03",
                    "≤ ¥0.01",
                    "方向准确率",
                    "平衡准确率",
                ),
                accuracy_rows,
            )
            + "</section>"
        )
    else:
        sections.append(
            "<section id='final'><h2>独立终测</h2><p>尚未解封。</p></section>"
        )
    sections.append("<section id='models'><h2>开发期模型对照</h2>")
    for target, result in development["targets"].items():
        rows = [metric_row(MODEL_NAMES[m], v) for m, v in result["development"].items()]
        details = [
            (
                " 至 ".join(row["dates"]["test"]),
                MODEL_NAMES[row["model"]],
                fmt(row["metrics"]["mae_yuan"]),
                fmt(row["metrics"]["mean_width_yuan"]),
                fmt(row["metrics"]["direction_accuracy"], "percent"),
            )
            for row in result["trials"]
            if "model" in row
        ]
        sections.append(
            f"<h3>{TARGET_NAMES[target]}</h3>"
            + table(METRIC_HEADERS, rows)
            + "<details><summary>各窗口成绩</summary>"
            + table(
                ("测试窗口", "模型", "MAE 元", "区间宽度 元", "方向准确率"), details
            )
            + "</details>"
        )
    sections.append("</section>")
    if final:
        event_rows = [
            (
                row["days_ahead"],
                GROUP_NAMES[row["group"]],
                fmt(row["valid"]),
                row["independent_dates"],
                fmt(row["touch_plus_1pct"], "percent"),
                fmt(row["touch_plus_2pct"], "percent"),
                fmt(row["p10_adverse_excursion"], "percent"),
            )
            for row in final["event_study"]["holdout"]
        ]
        sections.append(
            "<section id='events'><h2>五日低点回踩 · 独立期</h2>"
            "<p>以信号日收盘为参考，统计其后窗口内日线最高触达比例与最低价波动。"
            "结果包含未触达样本。日线无法确认日内先后顺序、可成交数量或成交费用。</p>"
            + table(
                (
                    "未来交易日数",
                    "分组",
                    "有效样本",
                    "信号日",
                    "触及 +1%",
                    "触及 +2%",
                    "下行波动 P10",
                ),
                event_rows,
            )
            + "</section>"
        )
    return (
        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>量化研究中心</title><style>{CSS}</style><main>{''.join(sections)}</main></html>"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    args = parser.parse_args()

    def read(name):
        return json.loads((args.results / name).read_text(encoding="utf-8"))

    final = read("final.json") if (args.results / "final.json").exists() else None
    (args.results / "index.html").write_text(
        render(read("development.json"), final), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
