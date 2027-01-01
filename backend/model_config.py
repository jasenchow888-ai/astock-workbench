"""Centralized versioned configuration for v1.9.0 indicators, similarity, trajectory, and verification.

All initial weights, thresholds, verification nodes, and chart color defaults live here
so every forecast snapshot records an immutable config_version + fingerprint.
"""

import hashlib
import json

MODEL_CONFIG_VERSION = "v1.9.4-quant-1"

# Chapter 4 & 5: Rolling intraday forecast & minute archive capacity parameters
ROLLING_CONFIG = {
    "horizons_min": (1, 3, 5, 15, 30),
    "horizons_min_extended": (1, 3, 5, 15, 30, 60),
    "intraday_rolling_horizons": (5, 15, 30, 60),
    "experimental_horizons": (1, 3),
    "ewma_lambda": 0.94,
    "minute_close_buffer_sec": 3,
    "max_cutoff_age_sec": 90,
    "momentum_reversion": {"decay": 0.87, "momentum_weight": 0.65, "reversion_weight": 0.08, "return_cap": 0.025},
    "local_trend": {"q_level": 1e-8, "q_slope": 1e-9, "observation_noise": 5e-7, "return_cap": 0.025},
    "ewma_min_bars": 5,
    "band_z_80": 1.2816,
    "interval_alpha": 0.20,
    "minute_capacity_limit": 25,
    "min_training_days": 30,
    "obs_daily_max_default": 0,  # 0 = 不限制有效观察机会数量
}

# Chapter 2.3: Opportunity alert state escalation hierarchy
ALERT_STAGE_RANKS = {
    "approaching": 10,         # 接近买点
    "pullback_shrink": 20,     # 缩量回踩
    "stabilized": 30,          # 企稳确认
    "entry_ready": 40,         # 个股入场条件满足
    "red_countertrend": 40,    # 红灯逆势机会
    "volume_breakout": 45,     # 放量突破
    "breakout_retest": 50,     # 突破回踩确认
    "add_obs": 60,             # 补仓条件观察
    "t_obs": 60,               # 做T条件观察
    "tp_watch": 70,            # 止盈关注
    "tp_trail": 75,            # 移动止盈
    "soft_stop": 85,           # 软止损预警
    "voided": 90,              # 机会失效（永不被冷却拦截）
    "hard_stop": 95,           # 硬止损预警
    "net_error": 99,           # 行情异常及网络故障
}

# Chapter 3.1: Shenwan Hongyuan A-share chart defaults
CHART_COLORS = {
    "up": "#e53935",              # 阳线 / 涨幅 / 盈利 (红)
    "down": "#16a34a",            # 阴线 / 跌幅 / 亏损 (绿)
    "flat": "#64748b",            # 十字星 / 平盘 (灰)
    "ma5": "#6b7280",             # MA5 (灰)
    "ma10": "#9333ea",            # MA10 (紫)
    "ma20": "#eab308",            # MA20 (黄)
    "ma30": "#1d4ed8",            # MA30 (深蓝)
    "ma60": "#38bdf8",            # MA60 (浅蓝)
    "intraday_price": "#2563eb",  # 分时价格线 (蓝实线)
    "intraday_vwap": "#f59e0b",   # 分时均价线 (黄实线)
    "macd_dif": "#f97316",        # MACD DIF (橙)
    "macd_dea": "#2563eb",        # MACD DEA (蓝)
    "macd_pos": "#e53935",        # MACD 正柱 (红)
    "macd_neg": "#16a34a",        # MACD 负柱 (绿)
    "pred_line": "#6366f1",       # 预测价格 (蓝紫色虚线)
    "pred_band": "rgba(59, 130, 246, 0.14)",  # 预测波动区间 (半透明浅蓝)
    "cost_line": "#0f766e",       # 持仓成本线 (青绿)
    "soft_stop": "#f97316",       # 软止损线 (橙虚线)
    "hard_stop": "#dc2626",       # 硬止损线 (红警示线)
    "target_line": "#7c3aed",     # 止盈目标线 (紫)
}

# Chapter 5: Indicator periods
INDICATOR_CONFIG = {
    "ma_periods": (5, 10, 20, 30, 60),
    "ma_slope_lookback": 5,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "rsi_periods": (6, 12, 14, 24),
    "kdj_n": 9,
    "boll_n": 20,
    "boll_k": 2.0,
    "atr_n": 20,
    "donchian_periods": (10, 20, 55, 60),
}

# Chapter 7.3: Research composite score initial weights (sum = 1.00; NOT probability)
SCORE_WEIGHTS = {
    "market": 0.15,
    "sector": 0.15,
    "trend": 0.20,
    "volume_price": 0.15,
    "levels_rr": 0.15,
    "fundamental_news": 0.10,
    "execution": 0.10,
}

# Chapter 8.3 & 8.4: Historical daily similarity matching parameters
SIMILARITY_CONFIG = {
    "group_weights": {
        "trend_ma": 0.25,
        "volatility": 0.20,
        "volume_turnover": 0.20,
        "candle_clv": 0.15,
        "market": 0.10,
        "sector": 0.10,
    },
    "top_k": 50,
    "min_distinct_days": 10,
    "min_ess": 25.0,
    "bandwidth_h": 1.5,
    "max_distance_threshold": 3.5,
    "min_history_bars": 65,
    "max_per_date": 2,
    "time_decay_half_life_days": 120.0,
}

# Chapter 9.3: Quantile distribution & interval scoring
QUANTILE_CONFIG = {
    "lower": 0.10,
    "median": 0.50,
    "upper": 0.90,
    "alpha": 0.20,  # nominal 80% interval (P10-P90)
}

# Chapter 10 & 11: Price structure & scenario thresholds
STRUCTURE_CONFIG = {
    "cluster_atr_tol": 0.15,
    "high_open_void_pct": 3.0,
    "total_trading_minutes": 240,
}

# Chapter 12: 10 fixed intraday verification nodes
VERIFICATION_NODES = (
    "09:30",
    "09:45",
    "10:15",
    "10:30",
    "11:00",
    "11:30",
    "13:30",
    "14:00",
    "14:45",
    "15:00",
)

# Chapter 12.2: Relative / ATR hit criteria (never fixed 0.03 yuan alone)
HIT_THRESHOLDS = {
    "rel_error_pct": 0.5,
    "atr_error_ratio": 0.25,
}

# Chapter 14.5: T+1 overnight gap stress scenarios
GAP_STRESS_SCENARIOS = (
    ("次日低开 1%", -0.01),
    ("次日低开 3%", -0.03),
    ("次日低开 5%", -0.05),
    ("次日跌停 (-10%)", -0.10),
)


def config_snapshot() -> dict:
    """Return full versioned parameter snapshot + deterministic SHA-256 fingerprint."""
    body = {
        "version": MODEL_CONFIG_VERSION,
        "rolling_config": ROLLING_CONFIG,
        "alert_stage_ranks": ALERT_STAGE_RANKS,
        "chart_colors": CHART_COLORS,
        "indicator_config": INDICATOR_CONFIG,
        "score_weights": SCORE_WEIGHTS,
        "similarity_config": SIMILARITY_CONFIG,
        "quantile_config": QUANTILE_CONFIG,
        "structure_config": STRUCTURE_CONFIG,
        "verification_nodes": list(VERIFICATION_NODES),
        "hit_thresholds": HIT_THRESHOLDS,
        "gap_stress_scenarios": list(GAP_STRESS_SCENARIOS),
    }
    raw = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    body["fingerprint"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return body
