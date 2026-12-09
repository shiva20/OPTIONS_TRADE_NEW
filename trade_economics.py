"""Conservative pre-entry cost screen, not a forecast of strategy returns."""
import datetime
import math
from dataclasses import dataclass

import config


class CostEstimateError(ValueError):
    """A proposed trade cannot be priced safely."""


@dataclass(frozen=True)
class TradeEconomics:
    gross_target: float
    charges: float
    execution_allowance: float
    minimum_net: float

    @property
    def net_target(self):
        return round(self.gross_target - self.charges - self.execution_allowance, 2)

    @property
    def allowed(self):
        return self.net_target > 0 and self.net_target >= self.minimum_net


def _number(value, label, *, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CostEstimateError(f"{label} is missing or not numeric")
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        raise CostEstimateError(f"{label} must be finite and {'non-negative' if allow_zero else 'positive'}")
    return value


def _check_freshness(quotes):
    now = datetime.datetime.now(config.MARKET_TIMEZONE)
    for symbol, quote in quotes.items():
        timestamp = quote.get("timestamp")
        if not isinstance(timestamp, datetime.datetime):
            raise CostEstimateError(f"{symbol}: quote timestamp unavailable")
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=config.MARKET_TIMEZONE)
        age = (now - timestamp).total_seconds()
        if age < -5 or age > config.MAX_ENTRY_QUOTE_AGE_SECONDS:
            raise CostEstimateError(f"{symbol}: quote timestamp is stale or invalid (age {age:.1f}s)")


def _maximum_profit(legs, instruments, net_credit):
    strikes = [0]
    for leg in legs:
        instrument = instruments.get(leg["symbol"], {})
        strike = _number(instrument.get("strike"), f"{leg['symbol']} strike")
        if instrument.get("instrument_type") not in ("CE", "PE"):
            raise CostEstimateError(f"{leg['symbol']}: option type unavailable")
        strikes.append(strike)

    # A portfolio of vanilla options is linear between strike prices.
    call_slope = sum(
        leg["qty"] * (1 if leg["side"] == "BUY" else -1)
        for leg in legs if instruments[leg["symbol"]]["instrument_type"] == "CE"
    )
    if call_slope > 0:
        return math.inf

    def profit(spot):
        total = net_credit
        for leg in legs:
            instrument = instruments[leg["symbol"]]
            intrinsic = (
                max(0, spot - instrument["strike"])
                if instrument["instrument_type"] == "CE"
                else max(0, instrument["strike"] - spot)
            )
            total += intrinsic * leg["qty"] * (1 if leg["side"] == "BUY" else -1)
        return total

    return max(profit(spot) for spot in strikes)


def estimate_trade_economics(kite, legs, option_chain, settings):
    """Screen the existing gross target against round-trip trading friction.

    Charges come from Kite's virtual contract note, not a hardcoded tax table.
    Future exit prices and execution cannot be known; the exit charge request
    inflates every leg's turnover by the target percentage as an allowance.
    """
    if not legs:
        raise CostEstimateError("no option legs")
    symbols = [leg["symbol"] for leg in legs]
    if len(set(symbols)) != len(symbols):
        raise CostEstimateError("duplicate option legs")
    keys = [f"{leg.get('exchange', 'NFO')}:{leg['symbol']}" for leg in legs]
    quotes = kite.quote(keys)
    if not isinstance(quotes, dict) or set(keys) - quotes.keys():
        raise CostEstimateError("quotes missing for one or more legs")
    quotes = {key: quotes[key] for key in keys}
    if any(not isinstance(quote, dict) for quote in quotes.values()):
        raise CostEstimateError("invalid quote response")
    _check_freshness(quotes)

    target_fraction = settings["TAKE_PROFIT_PCT"] / 100
    slippage_fraction = settings["ESTIMATED_SLIPPAGE_PCT"] / 100
    min_slippage = settings["MIN_SLIPPAGE_POINTS"]
    net_credit = executable_credit = execution_allowance = 0
    requests = []
    for index, leg in enumerate(legs):
        symbol, side, qty = leg["symbol"], leg["side"], leg["qty"]
        if side not in ("BUY", "SELL"):
            raise CostEstimateError(f"{symbol}: invalid side")
        _number(qty, f"{symbol} quantity")
        if int(qty) != qty:
            raise CostEstimateError(f"{symbol}: non-integer quantity")
        quote = quotes[f"{leg.get('exchange', 'NFO')}:{symbol}"]
        ltp = _number(quote.get("last_price"), f"{symbol} last price")
        depth = quote.get("depth")
        if not isinstance(depth, dict):
            raise CostEstimateError(f"{symbol}: order book unavailable")
        buy, sell = depth.get("buy") or [], depth.get("sell") or []
        if (
            not isinstance(buy, list) or not isinstance(sell, list)
            or not buy or not sell
            or not isinstance(buy[0], dict) or not isinstance(sell[0], dict)
        ):
            raise CostEstimateError(f"{symbol}: two-sided order book unavailable")
        bid = _number(buy[0].get("price"), f"{symbol} bid")
        ask = _number(sell[0].get("price"), f"{symbol} ask")
        if bid > ask:
            raise CostEstimateError(f"{symbol}: crossed order book")
        if (ask - bid) / ask * 100 > settings["MAX_BID_ASK_SPREAD_PCT"]:
            raise CostEstimateError(f"{symbol}: bid-ask spread exceeds configured limit")
        if any(
            _number(level.get("quantity"), f"{symbol} depth quantity") < qty
            for level in (buy[0], sell[0])
        ):
            raise CostEstimateError(
                f"{symbol}: insufficient best bid/ask quantity for {qty} "
                f"(bid {bid} x {buy[0].get('quantity')}, "
                f"ask {ask} x {sell[0].get('quantity')})"
            )

        slippage = max(ask * slippage_fraction, min_slippage)
        buy_price, sell_price = ask + slippage, bid - slippage
        if sell_price <= 0:
            raise CostEstimateError(f"{symbol}: premium too small for slippage allowance")
        sign = 1 if side == "SELL" else -1
        entry_price = sell_price if side == "SELL" else buy_price
        net_credit += sign * ltp * qty
        executable_credit += sign * entry_price * qty
        # Relative to LTP marks, reserve both adverse crossings and additional
        # per-side slippage. Out-of-book LTPs get a larger, not smaller, reserve.
        execution_allowance += qty * (
            max(0, buy_price - ltp) + max(0, ltp - sell_price)
        )

        turnover_price = max(ltp, buy_price)
        for phase, order_side, price in (
            ("entry", side, turnover_price),
            ("exit", "BUY" if side == "SELL" else "SELL",
             turnover_price * (1 + target_fraction)),
        ):
            requests.append({
                "order_id": f"cost-{index}-{phase}",
                "exchange": leg.get("exchange", "NFO"),
                "tradingsymbol": symbol,
                "transaction_type": order_side,
                "variety": "regular",
                "product": "NRML",
                "order_type": "MARKET",
                "quantity": qty,
                "average_price": price,
            })

    if net_credit * executable_credit <= 0:
        raise CostEstimateError("zero net premium or entry credit/debit reverses after execution costs")
    # Paper uses LTP entry marks; real fills may have a smaller premium basis.
    # Never increase the assumed target merely because execution is expensive.
    gross_target = min(abs(net_credit), abs(executable_credit)) * target_fraction
    instruments = {instrument["tradingsymbol"]: instrument for instrument in option_chain}
    max_profit = _maximum_profit(legs, instruments, net_credit)
    if gross_target > max_profit + 1e-8:
        raise CostEstimateError(
            f"gross target INR {gross_target:.2f} exceeds strategy payoff cap INR {max_profit:.2f}"
        )
    executable_max_profit = _maximum_profit(legs, instruments, executable_credit)
    if abs(executable_credit) * target_fraction > executable_max_profit + 1e-8:
        raise CostEstimateError("estimated entry fills make the take-profit target exceed the payoff cap")

    response = kite.get_virtual_contract_note(requests)
    if not isinstance(response, list) or len(response) != len(requests):
        raise CostEstimateError("incomplete round-trip charge estimate")
    charges = 0
    for request, order in zip(requests, response):
        if not isinstance(order, dict) or any(
            order.get(field) != request[field]
            for field in ("exchange", "tradingsymbol", "transaction_type", "quantity")
        ):
            raise CostEstimateError("charge estimate does not match proposed round-trip orders")
        breakdown = order.get("charges")
        if not isinstance(breakdown, dict):
            raise CostEstimateError("charge breakdown unavailable")
        charges += _number(
            breakdown.get("total"),
            f"{request['tradingsymbol']} {request['transaction_type']} charges",
        )
    _check_freshness(quotes)
    return TradeEconomics(
        gross_target=math.floor(gross_target * 100 + 1e-8) / 100,
        charges=math.ceil(charges * 100 - 1e-8) / 100,
        execution_allowance=math.ceil(execution_allowance * 100 - 1e-8) / 100,
        minimum_net=settings["MIN_NET_TARGET_PROFIT_RUPEES"],
    )
