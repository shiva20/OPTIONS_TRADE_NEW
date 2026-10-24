"""
Backtester for the regime classifier and the four strategies.

READ THIS FIRST: Kite Connect does not provide historical price data for
expired option contracts - confirmed directly by Zerodha's own team on
their developer forum ("We don't provide data for expired options
instruments... Expired options data is not available."). There is
therefore no way to backtest against REAL historical option prices through
this API. A real backtest needs a paid, exchange-registered data vendor -
Zerodha's own suggestion, not a workaround this file invents.

Given that constraint, this file does two different things with two very
different confidence levels:

1. Backtests the regime classifier for REAL, using actual historical Nifty/
   Bank Nifty and India VIX data. No data gap here - this part is a
   legitimate historical test of "what regime would this have called."

2. ESTIMATES strategy P&L using Black-Scholes (pricing.py) fed by
   historical spot price and India VIX as a volatility proxy, instead of
   real option premiums. Treat these P&L numbers as a rough sanity check on
   whether the strategy logic and regime alignment make sense - NOT as a
   reliable estimate of real returns.

It deliberately reuses the REAL strike-selection functions from
strategies.py (via a synthetic option chain + a stand-in for `kite`) rather
than reimplementing that logic here, so the backtest tests exactly what the
live bot would do, with no risk of the two drifting out of sync.

Known simplifications on top of the Black-Scholes approximation itself:
- No volatility skew - Nifty OTM puts trade at meaningfully higher IV than
  equidistant OTM calls in reality; this model prices both sides equally.
- No intraday stop-loss/take-profit exits - each position is held to a
  fixed horizon and settled at intrinsic value, unlike the live bot, which
  can and does exit early.
- Entries are spaced every ENTRY_INTERVAL_TRADING_DAYS as an approximation
  of the weekly expiry cycle, not actual NSE expiry dates or the holiday
  calendar.
- Uses TODAY's lot size for the whole lookback period, even though it
  changed historically (e.g. Nifty was 75 before Jan 2026).
- No brokerage, STT, or other transaction costs.
"""
import datetime
import config
from data_feed import get_instrument_token, get_lot_size
from regime_classifier import regime_details, select_directional_strategy
from strategies import STRATEGY_MAP
from pricing import bs_price

ENTRY_INTERVAL_TRADING_DAYS = 5  # ~1 week, approximating the weekly expiry cycle
HOLDING_PERIOD_TRADING_DAYS = 5  # held until the next entry point, approximating expiry
MIN_LOOKBACK_FOR_INDICATORS = 60  # enough history for MA50/ADX(14) before the first call
STRIKE_INTERVAL = {"NIFTY": 50, "BANKNIFTY": 100}  # typical listed strike spacing


class _SyntheticKite:
    """Stands in for the real `kite` object so the REAL strategy functions
    from strategies.py can run unmodified against historical data - only
    .quote() is needed, since that's all get_spot_price() calls."""

    def __init__(self, spot):
        self._spot = spot

    def quote(self, symbols):
        return {symbols[0]: {"last_price": self._spot}}


def _build_synthetic_chain(underlying, spot, expiry_label):
    """A strike grid around spot standing in for a real option_chain - no
    real premiums here, just strikes and tradingsymbols. Leg pricing
    happens separately via Black-Scholes in _price_legs()."""
    interval = STRIKE_INTERVAL[underlying]
    center = round(spot / interval) * interval
    chain = []
    symbol_lookup = {}
    for i in range(-40, 41):  # wide enough for any realistic OTM wing
        strike = center + i * interval
        for opt_type in ("CE", "PE"):
            symbol = f"{underlying}{expiry_label}{strike}{opt_type}"
            chain.append({"strike": strike, "instrument_type": opt_type, "tradingsymbol": symbol})
            symbol_lookup[symbol] = (strike, opt_type)
    return chain, symbol_lookup


def _price_legs(legs, symbol_lookup, spot, time_to_expiry_years, iv):
    priced = []
    for leg in legs:
        strike, opt_type = symbol_lookup[leg["symbol"]]
        premium = bs_price(spot, strike, time_to_expiry_years, iv, opt_type)
        priced.append({**leg, "strike": strike, "option_type": opt_type, "entry_premium": premium})
    return priced


def _settle_legs(priced_legs, expiry_spot):
    """Payoff at expiry, settled at intrinsic value - matches how NSE index
    options actually settle (European-style, cash-settled)."""
    total_pnl = 0.0
    for leg in priced_legs:
        if leg["option_type"] == "CE":
            intrinsic = max(0.0, expiry_spot - leg["strike"])
        else:
            intrinsic = max(0.0, leg["strike"] - expiry_spot)

        if leg["side"] == "SELL":
            pnl = (leg["entry_premium"] - intrinsic) * leg["qty"]
        else:
            pnl = (intrinsic - leg["entry_premium"]) * leg["qty"]
        total_pnl += pnl
    return total_pnl


def run_backtest(kite, underlying, lookback_days=None):
    """Runs the regime classifier + real strategy strike-selection against
    historical data, with Black-Scholes-approximated P&L. Returns a list of
    per-period results. See the module docstring for what this does and
    doesn't capture before trusting the numbers."""
    lookback_days = lookback_days or config.BACKTEST_LOOKBACK_DAYS

    index_symbol = "NIFTY 50" if underlying == "NIFTY" else "NIFTY BANK"
    index_token = get_instrument_token(kite, "NSE", index_symbol)
    vix_token = get_instrument_token(kite, "NSE", "INDIA VIX")
    lot_size = get_lot_size(kite, underlying)  # today's lot size - see module docstring

    to_date = datetime.date.today()
    from_date = to_date - datetime.timedelta(days=int(lookback_days * 1.6))  # pad for weekends/holidays

    index_candles = kite.historical_data(index_token, from_date, to_date, "day")
    vix_candles = kite.historical_data(vix_token, from_date, to_date, "day")
    vix_by_date = {c["date"]: c["close"] for c in vix_candles}

    results = []
    i = MIN_LOOKBACK_FOR_INDICATORS
    while i + HOLDING_PERIOD_TRADING_DAYS < len(index_candles):
        window = index_candles[: i + 1]  # only data up to "today" - no lookahead
        entry_date = index_candles[i]["date"]
        entry_spot = index_candles[i]["close"]
        expiry_spot = index_candles[i + HOLDING_PERIOD_TRADING_DAYS]["close"]

        vix_history = [vix_by_date[c["date"]] for c in window if c["date"] in vix_by_date]
        current_vix = vix_by_date.get(entry_date)
        if current_vix is None or len(vix_history) < 20:
            i += ENTRY_INTERVAL_TRADING_DAYS
            continue
        vix_percentile = (sum(1 for v in vix_history if v <= current_vix) / len(vix_history)) * 100

        details = regime_details(window, vix_percentile)
        regime = details["regime"]
        strategy = select_directional_strategy(
            regime, details["adx"], details["vix_percentile"]
        )

        expiry_label = entry_date.strftime("%y%b").upper()
        chain, symbol_lookup = _build_synthetic_chain(underlying, entry_spot, expiry_label)
        legs = STRATEGY_MAP[strategy](
            _SyntheticKite(entry_spot), underlying, chain, lot_size
        )

        if legs:
            time_to_expiry_years = HOLDING_PERIOD_TRADING_DAYS / 252
            iv = current_vix / 100
            priced_legs = _price_legs(legs, symbol_lookup, entry_spot, time_to_expiry_years, iv)
            pnl = _settle_legs(priced_legs, expiry_spot)
        else:
            pnl = None  # strategy declined to trade this period

        results.append({
            "entry_date": entry_date, "regime": regime, "strategy": strategy,
            "entry_spot": entry_spot, "expiry_spot": expiry_spot, "pnl": pnl,
        })

        i += ENTRY_INTERVAL_TRADING_DAYS

    return results


def summarize(results):
    traded = [r for r in results if r["pnl"] is not None]
    regime_counts = {}
    for r in results:
        regime_counts[r["regime"]] = regime_counts.get(r["regime"], 0) + 1

    summary = {
        "total_periods": len(results),
        "periods_traded": len(traded),
        "periods_skipped": len(results) - len(traded),
        "regime_distribution": regime_counts,
    }
    if traded:
        pnls = [r["pnl"] for r in traded]
        summary["total_pnl_estimate"] = round(sum(pnls), 2)
        summary["win_rate_pct"] = round((sum(1 for p in pnls if p > 0) / len(pnls)) * 100, 1)
        summary["avg_pnl_per_period"] = round(sum(pnls) / len(pnls), 2)
        summary["best_period"] = round(max(pnls), 2)
        summary["worst_period"] = round(min(pnls), 2)
    return summary


if __name__ == "__main__":
    from auth import get_kite_session

    print("Backtest results are Black-Scholes ESTIMATES, not real historical")
    print("option prices - see this file's module docstring before trusting them.\n")

    kite = get_kite_session()
    for underlying in config.UNDERLYINGS:
        print(f"=== {underlying} ===")
        results = run_backtest(kite, underlying)
        for key, value in summarize(results).items():
            print(f"  {key}: {value}")
        print()
