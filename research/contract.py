"""Point-in-time research dataset contract. Missing or unlicensed fields stay unknown."""

REQUIRED = (
    "license",
    "raw_prices",
    "corporate_actions",
    "universe",
    "announcements",
    "minutes",
)
BAR_FIELDS = ("date", "code", "open", "high", "low", "close", "volume", "as_of", "raw")


def validate_dataset(data):
    if not isinstance(data, dict):
        raise ValueError("研究数据集必须是对象")
    missing = [k for k in REQUIRED if k not in data]
    if missing:
        raise ValueError("缺少字段：" + "、".join(missing))
    license_name = data.get("license")
    if license_name not in ("fixture", "authorized"):
        raise ValueError("无权限数据源，拒绝回放")
    if data.get("invented"):
        raise ValueError("禁止使用编造行情")
    prices = data["raw_prices"]
    if not isinstance(prices, list) or not prices:
        raise ValueError("原始价样本为空，标未知")
    for i, bar in enumerate(prices):
        absent = [k for k in BAR_FIELDS if k not in bar]
        if absent:
            raise ValueError(f"原始价第{i}条缺少：" + "、".join(absent))
        if bar.get("raw") is not True:
            raise ValueError("非原始价不得进入正式标签")
        if bar["as_of"] < bar["date"]:
            raise ValueError("原始价 as_of 早于交易日")
    for row in data["universe"]:
        if "code" not in row or "as_of" not in row:
            raise ValueError("历史股票池缺少 code 或 as_of")
    for row in data["corporate_actions"]:
        if row.get("kind") not in ("dividend", "bonus", "split", "none"):
            raise ValueError("公司行动类型未知")
        if row.get("kind") != "none" and not row.get("exchange_reference"):
            raise ValueError("除权样本缺少交易所参考价")
    return dict(
        license=license_name,
        bars=len(prices),
        codes=len({b["code"] for b in prices}),
        days=len({b["date"] for b in prices}),
        corporate_actions=len(data["corporate_actions"]),
        announcements=len(data["announcements"]),
        minutes=len(data["minutes"]),
        fixture=license_name == "fixture",
    )
