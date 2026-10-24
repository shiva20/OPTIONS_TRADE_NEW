"""
Black-Scholes option pricer - used ONLY by backtest.py to estimate what a
strike should theoretically have been worth. This is NOT real market data.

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
