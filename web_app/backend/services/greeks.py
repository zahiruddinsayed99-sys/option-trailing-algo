"""Zero-dependency Black-Scholes pricer, IV solver, Greeks, and IV Percentile."""

from __future__ import annotations

import math
from typing import Literal, Sequence

from web_app.backend.config import RISK_FREE_RATE
from web_app.backend.schemas import OptionGreeksInfo

_SQRT_2 = math.sqrt(2.0)
_SQRT_2PI = math.sqrt(2.0 * math.pi)
_DEFAULT_TRADING_HOURS_PER_DAY = 6.25


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def _valid_positive(*vals: float | None) -> bool:
    return all(v is not None and math.isfinite(v) and v > 0.0 for v in vals)


def bs_price(
    spot: float,
    strike: float,
    dte: float,
    iv: float,
    side: Literal["CE", "PE"],
    rate: float = RISK_FREE_RATE,
) -> float | None:
    """Compute Black-Scholes European option price. Returns None on invalid inputs."""
    if side not in ("CE", "PE") or not _valid_positive(spot, strike, dte, iv):
        return None
    if not math.isfinite(rate):
        return None

    t_years = dte / 365.0
    sqrt_t = math.sqrt(t_years)
    vol_sqrt_t = iv * sqrt_t
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    disc = math.exp(-rate * t_years)

    if side == "CE":
        return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def solve_implied_volatility(
    option_price: float,
    spot: float,
    strike: float,
    dte: float,
    side: Literal["CE", "PE"],
    rate: float = RISK_FREE_RATE,
    tol: float = 1e-6,
    max_iter: int = 60,
) -> float | None:
    """Solve Black-Scholes implied volatility using safeguarded Newton-Raphson + bisection."""
    if side not in ("CE", "PE") or not _valid_positive(option_price, spot, strike, dte):
        return None
    if not math.isfinite(rate):
        return None

    t_years = dte / 365.0
    sqrt_t = math.sqrt(t_years)
    disc_strike = strike * math.exp(-rate * t_years)

    if side == "CE":
        intrinsic = max(0.0, spot - disc_strike)
        upper_bound = spot
    else:
        intrinsic = max(0.0, disc_strike - spot)
        upper_bound = disc_strike

    if option_price <= intrinsic + 1e-9 or option_price >= upper_bound:
        return None

    low_vol = 1e-4
    high_vol = 5.0
    low_price = bs_price(spot, strike, dte, low_vol, side, rate)
    high_price = bs_price(spot, strike, dte, high_vol, side, rate)
    if low_price is None or high_price is None:
        return None
    if option_price < low_price or option_price > high_price:
        return None

    sigma = 0.25
    for _ in range(max_iter):
        price = bs_price(spot, strike, dte, sigma, side, rate)
        if price is None:
            return None
        diff = price - option_price
        if abs(diff) < tol:
            return sigma

        if diff < 0.0:
            low_vol = sigma
        else:
            high_vol = sigma

        d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
        raw_vega = spot * _norm_pdf(d1) * sqrt_t

        if raw_vega > 1e-8:
            cand = sigma - diff / raw_vega
            sigma = cand if (low_vol < cand < high_vol) else 0.5 * (low_vol + high_vol)
        else:
            sigma = 0.5 * (low_vol + high_vol)

        if (high_vol - low_vol) < 1e-7:
            return 0.5 * (low_vol + high_vol)

    return 0.5 * (low_vol + high_vol)


def compute_option_greeks(
    option_price: float | None,
    spot: float,
    strike: float,
    dte: float,
    side: Literal["CE", "PE"],
    rate: float = RISK_FREE_RATE,
    iv_override: float | None = None,
    trading_hours_per_day: float = _DEFAULT_TRADING_HOURS_PER_DAY,
) -> OptionGreeksInfo:
    """Compute option IV and Greeks (delta, gamma, theta_per_day, theta_per_hour, vega)."""
    if side not in ("CE", "PE") or not _valid_positive(spot, strike, dte):
        return OptionGreeksInfo()
    if not math.isfinite(rate) or not _valid_positive(trading_hours_per_day):
        return OptionGreeksInfo()

    if iv_override is not None and _valid_positive(iv_override):
        iv = float(iv_override)
    elif option_price is not None and _valid_positive(option_price):
        iv = solve_implied_volatility(option_price, spot, strike, dte, side, rate=rate)
    else:
        return OptionGreeksInfo()

    if iv is None or iv <= 0.0:
        return OptionGreeksInfo()

    t_years = dte / 365.0
    sqrt_t = math.sqrt(t_years)
    vol_sqrt_t = iv * sqrt_t
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t

    pdf_d1 = _norm_pdf(d1)
    disc = math.exp(-rate * t_years)

    if side == "CE":
        delta = _norm_cdf(d1)
        annual_theta = -(spot * pdf_d1 * iv) / (2.0 * sqrt_t) - rate * strike * disc * _norm_cdf(d2)
    else:
        delta = _norm_cdf(d1) - 1.0
        annual_theta = -(spot * pdf_d1 * iv) / (2.0 * sqrt_t) + rate * strike * disc * _norm_cdf(-d2)

    gamma = pdf_d1 / (spot * vol_sqrt_t)
    vega = (spot * pdf_d1 * sqrt_t) / 100.0
    theta_per_day = annual_theta / 365.0
    theta_per_hour = theta_per_day / trading_hours_per_day

    return OptionGreeksInfo(
        delta=round(delta, 6),
        gamma=round(gamma, 6),
        theta_per_day=round(theta_per_day, 6),
        theta_per_hour=round(theta_per_hour, 6),
        vega=round(vega, 6),
        iv=round(iv, 6),
    )


def compute_ivp(
    current_iv: float | None,
    historical_ivs: Sequence[float],
    min_history: int = 5,
) -> float | None:
    """Return 0-100 IV percentile rank vs historical_ivs, or None if insufficient history."""
    if current_iv is None or not math.isfinite(current_iv) or current_iv <= 0.0:
        return None

    valid_hist = [float(v) for v in historical_ivs if v is not None and math.isfinite(v) and v > 0.0]
    if len(valid_hist) < min_history:
        return None

    count_le = sum(1 for v in valid_hist if v <= current_iv)
    pct = (count_le / len(valid_hist)) * 100.0
    return round(min(100.0, max(0.0, pct)), 2)
