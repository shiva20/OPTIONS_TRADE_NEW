"""
Black-Scholes option pricer - used by backtest.py to estimate what a
strike should theoretically have been worth, and by the dashboard's custom
strategy view for implied volatility and greeks. This is NOT real market data.

Kite Connect does not provide historical premium data for expired options
contracts (confirmed directly by Zerodha's own team - see backtest.py's
module docstring), so there is no way to backtest against actual historical
prices through this API. This model estimates a theoretical price from the
underlying's historical price and India VIX as a volatility proxy instead.
It will not match what the option actually traded at.
"""
import math
from statistics import NormalDist

_N = NormalDist()


def bs_price(spot, strike, time_to_expiry_years, volatility, option_type, risk_free_rate=0.07):
    """European option price via Black-Scholes.

    spot, strike: index points
    time_to_expiry_years: must be > 0 for the BS formula; at/past expiry,
        falls back to intrinsic value
    volatility: as a decimal (e.g. 0.15 for 15%), typically current India
        VIX / 100 when called from backtest.py
    option_type: "CE" or "PE"
    risk_free_rate: defaults to a rough approximation of India's risk-free
        rate - not pulled live, since it moves slowly enough that this
        barely affects short-dated weekly option pricing either way
    """
    if time_to_expiry_years <= 0:
        if option_type == "CE":
            return max(0.0, spot - strike)
        return max(0.0, strike - spot)

    if volatility <= 0:
        volatility = 0.01  # avoid a division by zero on a degenerate input

    sqrt_t = math.sqrt(time_to_expiry_years)
    d1 = (
        math.log(spot / strike) + (risk_free_rate + 0.5 * volatility ** 2) * time_to_expiry_years
    ) / (volatility * sqrt_t)
    d2 = d1 - volatility * sqrt_t

    if option_type == "CE":
        return spot * _N.cdf(d1) - strike * math.exp(-risk_free_rate * time_to_expiry_years) * _N.cdf(d2)
    else:
        return strike * math.exp(-risk_free_rate * time_to_expiry_years) * _N.cdf(-d2) - spot * _N.cdf(-d1)


def implied_volatility(price, spot, strike, time_to_expiry_years, option_type, risk_free_rate=0.07):
    """Black-Scholes implied volatility (decimal) by bisection, or None when
    the price cannot be matched (non-positive time, price below intrinsic or
    above the no-arbitrage ceiling)."""
    if time_to_expiry_years <= 0 or price is None or price <= 0:
        return None
    low, high = 0.01, 5.0
    if bs_price(spot, strike, time_to_expiry_years, low, option_type, risk_free_rate) > price:
        return None
    if bs_price(spot, strike, time_to_expiry_years, high, option_type, risk_free_rate) < price:
        return None
    for _ in range(80):
        mid = (low + high) / 2
        if bs_price(spot, strike, time_to_expiry_years, mid, option_type, risk_free_rate) < price:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def bs_greeks(spot, strike, time_to_expiry_years, volatility, option_type, risk_free_rate=0.07):
    """Per-unit Black-Scholes greeks: delta, gamma (per index point), theta
    (premium points per calendar day) and vega (premium points per 1 vol
    point). Estimates for monitoring, not exchange-published values."""
    if time_to_expiry_years <= 0 or volatility <= 0:
        intrinsic_delta = 0.0
        if option_type == "CE" and spot > strike:
            intrinsic_delta = 1.0
        elif option_type == "PE" and spot < strike:
            intrinsic_delta = -1.0
        return {"delta": intrinsic_delta, "gamma": 0.0, "theta": 0.0, "vega": 0.0}

    sqrt_t = math.sqrt(time_to_expiry_years)
    d1 = (
        math.log(spot / strike) + (risk_free_rate + 0.5 * volatility ** 2) * time_to_expiry_years
    ) / (volatility * sqrt_t)
    d2 = d1 - volatility * sqrt_t
    pdf_d1 = _N.pdf(d1)
    discount = math.exp(-risk_free_rate * time_to_expiry_years)

    gamma = pdf_d1 / (spot * volatility * sqrt_t)
    vega = spot * pdf_d1 * sqrt_t / 100
    decay = -spot * pdf_d1 * volatility / (2 * sqrt_t)
    if option_type == "CE":
        delta = _N.cdf(d1)
        theta = decay - risk_free_rate * strike * discount * _N.cdf(d2)
    else:
        delta = _N.cdf(d1) - 1
        theta = decay + risk_free_rate * strike * discount * _N.cdf(-d2)
    return {"delta": delta, "gamma": gamma, "theta": theta / 365, "vega": vega}
