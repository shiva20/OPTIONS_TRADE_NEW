"""
Market data helpers: India VIX, index quotes, historical candles, and live
instrument/lot-size/option-chain lookups (never hardcode lot sizes or
strikes - NSE revises contract specs periodically).
"""
import datetime
import logging
import config

# The NFO instrument dump is large (tens of thousands of rows) and doesn't
# change intraday, so it's cached rather than re-fetched on every call -
# without this, a single loop cycle checking lot size + expiry + option
# chain for one underlying would download and parse the whole dump 3 times.
_instrument_cache = {"data": None, "fetched_at": None}
OPTION_EXCHANGES = ("NFO", "BFO")
_CACHE_TTL_SECONDS = 3600  # instrument master is stable intraday - hourly refresh is plenty

# Resolved instrument tokens (NIFTY 50, INDIA VIX, etc.) - looked up once
# from the live instrument dump rather than hardcoded, then cached for the
# life of the process since tokens are effectively permanent. A hardcoded
# token risks silently being wrong if it's ever copied from a stale source.
_token_cache = {}


def _get_nfo_instruments(kite):
    now = datetime.datetime.now()
    stale = (
        _instrument_cache["data"] is None
        or (now - _instrument_cache["fetched_at"]).total_seconds() > _CACHE_TTL_SECONDS
    )
    if stale:
        _instrument_cache["data"] = [
            inst for exchange in OPTION_EXCHANGES
            for inst in kite.instruments(exchange)
        ]
        _instrument_cache["fetched_at"] = now
    return _instrument_cache["data"]


def get_instrument_token(kite, exchange, tradingsymbol):
    """Looks up an instrument's token dynamically and caches the result -
    e.g. get_instrument_token(kite, "NSE", "NIFTY 50") or "INDIA VIX"."""
    key = (exchange, tradingsymbol)
    if key not in _token_cache:
        for inst in kite.instruments(exchange):
            if inst["tradingsymbol"] == tradingsymbol:
                _token_cache[key] = inst["instrument_token"]
                break
        else:
            raise ValueError(f"Could not find instrument token for {exchange}:{tradingsymbol}")
    return _token_cache[key]


def get_india_vix(kite):
    quote = kite.quote(["NSE:INDIA VIX"])
    return quote["NSE:INDIA VIX"]["last_price"]


def get_vix_percentile(kite):
    """Where the CURRENT India VIX level ranks against its own trailing
    history (0-100). The regime classifier uses this rather than a fixed
    VIX level, because what counts as "high" drifts over months/years -
    VIX around 13 might be elevated in a calm stretch and unremarkable in a
    choppier one. Falls back to a neutral 50 if history isn't available
    (e.g. a brand new instrument or a data outage) rather than raising and
    halting the bot over what's meant to be a secondary signal.
    """
    try:
        token = get_instrument_token(kite, "NSE", "INDIA VIX")
        history = get_historical(kite, token, interval="day", days=config.VIX_PERCENTILE_LOOKBACK_DAYS)
        closes = [candle["close"] for candle in history]
        if not closes:
            return 50
        current_vix = get_india_vix(kite)
        below_or_equal = sum(1 for c in closes if c <= current_vix)
        return (below_or_equal / len(closes)) * 100
    except Exception as e:
        logging.error(f"VIX percentile calculation failed, using neutral fallback: {e}")
        return 50  # neutral fallback - see docstring


def get_spot_price(kite, underlying):
    """Live LTP of the underlying INDEX itself (not a derivative) - the
    reference point strike-selection logic measures OTM distance from."""
    meta = config.UNDERLYINGS.get(underlying)
    if not meta:
        raise ValueError(f"No spot symbol mapped for {underlying}")
    symbol = f"{meta['index_exchange']}:{meta['index_symbol']}"
    return kite.quote([symbol])[symbol]["last_price"]


def get_historical(kite, instrument_token, interval="day", days=100):
    to_date = datetime.date.today()
    from_date = to_date - datetime.timedelta(days=days)
    return kite.historical_data(instrument_token, from_date, to_date, interval)


def get_lot_size(kite, underlying_symbol):
    """Pull the CURRENT lot size from Kite's live instrument dump rather than
    trusting a hardcoded value - this is the single most common source of
    order-rejection bugs when NSE revises contract specs."""
    segment = config.UNDERLYINGS[underlying_symbol]["option_segment"]
    for inst in _get_nfo_instruments(kite):
        if inst["name"] == underlying_symbol and inst["segment"] == segment:
            return inst["lot_size"]
    raise ValueError(f"Could not find lot size for {underlying_symbol}")


def get_nearest_expiry(kite, underlying_symbol):
    """Returns the nearest upcoming options expiry for this underlying.
    Works for Nifty (weekly) and any underlying without
    hardcoding either cadence - it just reads whatever expiries actually
    exist in the live instrument dump, so it keeps working if the exchange
    changes the expiry structure again."""
    today = datetime.date.today()
    segment = config.UNDERLYINGS[underlying_symbol]["option_segment"]
    expiries = sorted({
        inst["expiry"] for inst in _get_nfo_instruments(kite)
        if inst["name"] == underlying_symbol
        and inst["segment"] == segment
        and inst["expiry"] >= today
    })
    if not expiries:
        raise ValueError(f"No upcoming expiries found for {underlying_symbol}")
    return expiries[0]


def get_option_chain(kite, underlying_symbol, expiry_date):
    """Returns the NFO instrument rows for one underlying + expiry, which
    strategy functions filter by strike/type to build order legs."""
    segment = config.UNDERLYINGS[underlying_symbol]["option_segment"]
    return [
        inst for inst in _get_nfo_instruments(kite)
        if inst["name"] == underlying_symbol
        and inst["segment"] == segment
        and inst["expiry"] == expiry_date
    ]


def get_nearest_future(kite, underlying_symbol):
    """Nearest-expiry index future, or None. Indices carry no traded volume,
    so the future supplies the volume behind VWAP and high-volume signals."""
    today = datetime.date.today()
    futures = [
        inst for inst in _get_nfo_instruments(kite)
        if inst["name"] == underlying_symbol
        and inst.get("instrument_type") == "FUT"
        and inst["expiry"] >= today
    ]
    return min(futures, key=lambda inst: inst["expiry"]) if futures else None
