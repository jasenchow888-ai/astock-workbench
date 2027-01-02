"""Research models with a shared causal minute-price input."""

import math
from statistics import fmean

from .model_config import ROLLING_CONFIG


def _returns(closes):
    return [math.log(price / previous) for previous, price in zip(closes, closes[1:])]


def price_persistence(closes, horizon):
    return 0.0


def momentum_reversion(closes, horizon):
    returns = _returns(closes)
    if len(returns) < 15:
        return None
    momentum = fmean(returns[-5:])
    displacement = math.log(closes[-1] / fmean(closes[-15:]))
    params = ROLLING_CONFIG["momentum_reversion"]
    damped_horizon = sum(params["decay"] ** i for i in range(horizon))
    estimate = damped_horizon * (
        params["momentum_weight"] * momentum - params["reversion_weight"] * displacement
    )
    return max(-params["return_cap"], min(params["return_cap"], estimate))


def local_trend(closes, horizon):
    """Two-state Kalman filter of log price and log return per minute."""
    if len(closes) < 16:
        return None
    measurements = [math.log(p / closes[0]) for p in closes]
    cfg = ROLLING_CONFIG["local_trend"]
    q_level, q_slope, observation_noise = (
        cfg[k] for k in ("q_level", "q_slope", "observation_noise")
    )
    level = slope = 0.0
    p00, p01, p11 = observation_noise, 0.0, observation_noise
    for observed in measurements[1:]:
        level += slope
        p00, p01, p11 = p00 + 2 * p01 + p11 + q_level, p01 + p11, p11 + q_slope
        innovation_var = p00 + observation_noise
        gain_level, gain_slope = p00 / innovation_var, p01 / innovation_var
        innovation = observed - level
        level += gain_level * innovation
        slope += gain_slope * innovation
        p00, p01, p11 = (
            (1 - gain_level) * p00,
            (1 - gain_level) * p01,
            p11 - gain_slope * p01,
        )
    estimate = horizon * slope
    return max(-cfg["return_cap"], min(cfg["return_cap"], estimate))


MODELS = {
    "ewma_log_return": price_persistence,
    "momentum_reversion": momentum_reversion,
    "kalman_local_trend": local_trend,
}
LABELS = {
    "ewma_log_return": "现价基准＋EWMA",
    "momentum_reversion": "动量与均值回归",
    "kalman_local_trend": "卡尔曼局部趋势",
}
DESCRIPTIONS = {
    "ewma_log_return": "价格中心保持基准，估算近期波动。",
    "momentum_reversion": "研究动量及回归近期均值。",
    "kalman_local_trend": "研究过滤噪声后的局部趋势。",
}
MODEL_ORDER = ("ewma_log_return", "momentum_reversion", "kalman_local_trend")
