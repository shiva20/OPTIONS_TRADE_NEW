"""
One function per regime. Each returns a list of order legs, e.g.:

    [{"symbol": "NIFTY24JUL23500PE", "side": "SELL", "qty": 65},
     {"symbol": "NIFTY24JUL23400PE", "side": "BUY",  "qty": 65}]

or [] if no valid setup is found for the current option chain (e.g. spreads
too wide, insufficient premium, no liquid strikes at the target delta).

Strategy functions: bullish() (bull put credit), bull_call() (bull call
debit), bearish() (bear call credit), bear_put() (bear put debit),
neutral() (iron condor), and volatile() (long straddle). Directional debit
vs credit is chosen in regime_classifier.select_directional_strategy().
None are backtested yet - see README for what's still needed before any of
this touches real money. Liquidity and margin checks happen centrally in
risk_manager.py after a strategy returns legs, so these functions only
need to decide WHICH strikes, not whether they're tradeable.
"""
import config
from data_feed import get_spot_price


def _nearest_strike(strikes, target):
    """The chain only has discrete listed strikes - find the closest one to
    an arbitrary target price rather than assuming a exact match exists."""
    return min(strikes, key=lambda s: abs(s - target))


def _build_strike_map(option_chain):
    """{strike: {"CE": tradingsymbol, "PE": tradingsymbol}} for fast lookup."""
    strike_map = {}
    for inst in option_chain:
        strike_map.setdefault(inst["strike"], {})[inst["instrument_type"]] = inst["tradingsymbol"]
    return strike_map


def bullish(kite, underlying, option_chain, lot_size):
    """Bull put spread (credit): sell an OTM put, buy a further OTM put for
    defined risk. Profits if the underlying stays flat or rises.

    Same strike-selection approach as neutral()'s put side - spot-distance
    based rather than delta-based, for the same reason (Kite's REST API
    doesn't return Greeks directly). See neutral() for the fuller rationale.
    """
    if not option_chain:
        return []

    strike_map = _build_strike_map(option_chain)
    strikes = sorted(strike_map.keys())
    if len(strikes) < 2:
        return []  # not enough listed strikes to build a 2-leg spread

    spot = get_spot_price(kite, underlying)

    short_put_strike = _nearest_strike(strikes, spot * (1 - config.BULL_PUT_SHORT_STRIKE_OTM_PCT))
    wing_points = spot * config.BULL_PUT_WING_WIDTH_PCT
    long_put_strike = _nearest_strike(strikes, short_put_strike - wing_points)

    # Same collapse check as neutral(): if strike spacing is coarser than
    # the configured wing width, snapping can land the long strike on top
    # of the short strike - not a defined-risk spread anymore.
    if long_put_strike >= short_put_strike:
        return []

    try:
        return [
            {"symbol": strike_map[short_put_strike]["PE"], "side": "SELL", "qty": lot_size},
            {"symbol": strike_map[long_put_strike]["PE"], "side": "BUY", "qty": lot_size},
        ]
    except KeyError:
        return []  # one of the two target strikes has no PE listing


def bearish(kite, underlying, option_chain, lot_size):
    """Bear call spread (credit): sell an OTM call, buy a further OTM call.
    Profits if the underlying stays flat or falls. Mirror of bullish() on
    the call side - see that function and neutral() for the strike-selection
    rationale.
    """
    if not option_chain:
        return []

    strike_map = _build_strike_map(option_chain)
    strikes = sorted(strike_map.keys())
    if len(strikes) < 2:
        return []  # not enough listed strikes to build a 2-leg spread

    spot = get_spot_price(kite, underlying)

    short_call_strike = _nearest_strike(strikes, spot * (1 + config.BEAR_CALL_SHORT_STRIKE_OTM_PCT))
    wing_points = spot * config.BEAR_CALL_WING_WIDTH_PCT
    long_call_strike = _nearest_strike(strikes, short_call_strike + wing_points)

    if long_call_strike <= short_call_strike:
        return []

    try:
        return [
            {"symbol": strike_map[short_call_strike]["CE"], "side": "SELL", "qty": lot_size},
            {"symbol": strike_map[long_call_strike]["CE"], "side": "BUY", "qty": lot_size},
        ]
    except KeyError:
        return []  # one of the two target strikes has no CE listing


def bull_call(kite, underlying, option_chain, lot_size):
    """Bull call spread (debit): buy a near-ATM call, sell a further OTM
    call. Defined-risk long; profits only if the underlying rises enough
    to cover the net premium paid.
    """
    if not option_chain:
        return []

    strike_map = _build_strike_map(option_chain)
    strikes = sorted(strike_map.keys())
    if len(strikes) < 2:
        return []

    spot = get_spot_price(kite, underlying)
    long_call_strike = _nearest_strike(
        strikes, spot * (1 + config.BULL_CALL_LONG_STRIKE_OTM_PCT)
    )
    wing_points = spot * config.BULL_CALL_WING_WIDTH_PCT
    short_call_strike = _nearest_strike(strikes, long_call_strike + wing_points)

    if short_call_strike <= long_call_strike:
        return []

    try:
        return [
            {"symbol": strike_map[long_call_strike]["CE"], "side": "BUY", "qty": lot_size},
            {"symbol": strike_map[short_call_strike]["CE"], "side": "SELL", "qty": lot_size},
        ]
    except KeyError:
        return []


def bear_put(kite, underlying, option_chain, lot_size):
    """Bear put spread (debit): buy a near-ATM put, sell a further OTM put.
    Defined-risk long; profits only if the underlying falls enough to cover
    the net premium paid. Mirror of bull_call() on the put side.
    """
    if not option_chain:
        return []

    strike_map = _build_strike_map(option_chain)
    strikes = sorted(strike_map.keys())
    if len(strikes) < 2:
        return []

    spot = get_spot_price(kite, underlying)
    long_put_strike = _nearest_strike(
        strikes, spot * (1 - config.BEAR_PUT_LONG_STRIKE_OTM_PCT)
    )
    wing_points = spot * config.BEAR_PUT_WING_WIDTH_PCT
    short_put_strike = _nearest_strike(strikes, long_put_strike - wing_points)

    if short_put_strike >= long_put_strike:
        return []

    try:
        return [
            {"symbol": strike_map[long_put_strike]["PE"], "side": "BUY", "qty": lot_size},
            {"symbol": strike_map[short_put_strike]["PE"], "side": "SELL", "qty": lot_size},
        ]
    except KeyError:
        return []


def neutral(kite, underlying, option_chain, lot_size):
    """Iron condor: sell an OTM put spread + an OTM call spread. Profits if
    the underlying stays within a range through expiry.

    Strike selection is spot-distance based (% of spot), not delta-based -
    Kite's REST API doesn't return option Greeks directly, and computing
    them would mean pricing every strike with Black-Scholes using each
    strike's own IV. Distance-based selection is simpler, transparent, and
    the standard starting point - but it's blind to how IV differs strike to
    strike, which delta-based selection captures automatically. Worth
    revisiting once this is backtested and the difference actually matters.
    """
    if not option_chain:
        return []

    strike_map = _build_strike_map(option_chain)
    strikes = sorted(strike_map.keys())
    if len(strikes) < 4:
        return []  # not enough listed strikes to build a 4-leg structure

    spot = get_spot_price(kite, underlying)

    short_put_strike = _nearest_strike(strikes, spot * (1 - config.IRON_CONDOR_SHORT_STRIKE_OTM_PCT))
    short_call_strike = _nearest_strike(strikes, spot * (1 + config.IRON_CONDOR_SHORT_STRIKE_OTM_PCT))

    wing_points = spot * config.IRON_CONDOR_WING_WIDTH_PCT
    long_put_strike = _nearest_strike(strikes, short_put_strike - wing_points)
    long_call_strike = _nearest_strike(strikes, short_call_strike + wing_points)

    # Sanity check: if strike spacing is coarser than the configured wing
    # width, snapping to the nearest strike can collapse a wing onto its
    # short strike - that's not a defined-risk iron condor anymore, so bail.
    if long_put_strike >= short_put_strike or long_call_strike <= short_call_strike:
        return []

    try:
        return [
            {"symbol": strike_map[short_put_strike]["PE"], "side": "SELL", "qty": lot_size},
            {"symbol": strike_map[long_put_strike]["PE"], "side": "BUY", "qty": lot_size},
            {"symbol": strike_map[short_call_strike]["CE"], "side": "SELL", "qty": lot_size},
            {"symbol": strike_map[long_call_strike]["CE"], "side": "BUY", "qty": lot_size},
        ]
    except KeyError:
        return []  # one of the four target strikes is missing a CE or PE listing


def _option_buy_price(quote):
    """Price of buying one option: best ask if present, else last traded.

    A buy is paid at the ask when depth exists. last_price is only a
    fallback for empty books. Missing or zero prices mean we cannot tell
    what the straddle costs, so the caller must skip.
    """
    sell_depth = (quote or {}).get("depth", {}).get("sell") or []
    if sell_depth:
        ask = sell_depth[0].get("price") or 0
        if ask > 0:
            return float(ask)
    last = (quote or {}).get("last_price") or 0
    if last > 0:
        return float(last)
    return None


def _straddle_premium_pct(kite, call_symbol, put_symbol, spot, exchange="NFO"):
    """ATM call + put cost as a fraction of spot, or None if unpriced."""
    if not spot or spot <= 0:
        return None
    try:
        quotes = kite.quote([f"{exchange}:{call_symbol}", f"{exchange}:{put_symbol}"])
        call_price = _option_buy_price(quotes.get(f"{exchange}:{call_symbol}"))
        put_price = _option_buy_price(quotes.get(f"{exchange}:{put_symbol}"))
    except Exception as e:
        print(f"Straddle premium check failed - skipping rather than guessing: {e}")
        return None
    if call_price is None or put_price is None:
        print(
            f"Straddle premium unavailable for {call_symbol}/{put_symbol} - skipped."
        )
        return None
    return (call_price + put_price) / spot


def volatile(kite, underlying, option_chain, lot_size):
    """Long straddle: buy the ATM call + ATM put. Profits from a big move in
    either direction - the trade for when a large move looks likely but
    direction is unclear (e.g. an elevated-VIX regime).

    Deliberately a straddle (same strike for both legs) rather than a
    strangle (different, cheaper OTM strikes) - simpler to reason about as
    a first cut. A strangle trades a lower premium outlay for needing a
    bigger move to profit; worth adding as a config-driven variant later.

    Skips the trade when the ATM call + put already cost more than
    MAX_STRADDLE_PREMIUM_PCT of spot. That is a ceiling on overpaying, not
    a full expected-move model.
    """
    if not option_chain:
        return []

    strike_map = _build_strike_map(option_chain)
    strikes = sorted(strike_map.keys())
    if not strikes:
        return []

    spot = get_spot_price(kite, underlying)
    atm_strike = _nearest_strike(strikes, spot)

    try:
        call_symbol = strike_map[atm_strike]["CE"]
        put_symbol = strike_map[atm_strike]["PE"]
    except KeyError:
        return []  # the ATM strike is missing a CE or PE listing

    exchange = option_chain[0].get("exchange", "NFO")
    premium_pct = _straddle_premium_pct(kite, call_symbol, put_symbol, spot, exchange)
    if premium_pct is None:
        return []
    if premium_pct > config.MAX_STRADDLE_PREMIUM_PCT:
        print(
            f"{underlying}: ATM straddle costs {premium_pct:.2%} of spot "
            f"(cap {config.MAX_STRADDLE_PREMIUM_PCT:.2%}) - skipped."
        )
        return []

    return [
        {"symbol": call_symbol, "side": "BUY", "qty": lot_size},
        {"symbol": put_symbol, "side": "BUY", "qty": lot_size},
    ]


STRATEGY_MAP = {
    "bullish": bullish,      # bull put credit
    "bull_call": bull_call,  # bull call debit
    "bearish": bearish,      # bear call credit
    "bear_put": bear_put,    # bear put debit
    "neutral": neutral,
    "volatile": volatile,
}
