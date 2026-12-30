"""
Read-only analytics behind the dashboard's "Custom strategies" tab: the index
chart (candles, VWAP, volume), experimental visual-only cues, entry/exit
markers, and the side-panel market metrics.

Notes on the numbers:
- Indices carry no traded volume, so VWAP and the high-volume signal use the
  nearest index future's volume. VWAP is the index typical price weighted by
  that volume, reset each session.
- Greeks are Black-Scholes estimates (pricing.py). Each leg's implied
  volatility is solved from its last traded price, falling back to India VIX
  when that is impossible. They are not exchange-published values.
"""
import datetime
import math
import statistics
import threading
import time

import config
import custom_strategies
import regime_classifier
import risk_settings
from data_feed import (
    get_lot_size, get_nearest_expiry, get_nearest_future, get_option_chain,
)
from pricing import bs_greeks, implied_volatility

INTERVAL_MINUTES = {"minute": 1, "3minute": 3, "5minute": 5, "15minute": 15}
IST_OFFSET_SECONDS = 19800  # chart times are shifted so the axis reads in IST
HISTORY_DAYS = 6            # enough calendar days to include the previous session
MIN_VOLUME_HISTORY = 5

# "EXCHANGE:SYMBOL" -> {"instrument_token", "prev_close"}, learned from REST quotes
# so later refreshes can read the monitor's WebSocket prices instead.
_quote_meta = {}
_candle_cache = {}  # (token, interval) -> (monotonic fetch time, candles)
_daily_signal_cache = {}  # (index token, VIX token) -> (fetch time, histories)
_signal_intraday_cache = {}  # index token -> (fetch time, 15-minute candles)
_signal_cache = {}  # (underlying, regime source, interval) -> (time, signal)
_active_signal_cues = {}  # underlying -> last visual cue, not a tracked trade
_cache_lock = threading.Lock()
SIGNAL_CACHE_SECONDS = 10
SIGNAL_INTRADAY_CACHE_SECONDS = 30
DAILY_SIGNAL_CACHE_SECONDS = 3600


def fetch_candles(kite, token, interval, now):
    start = now - datetime.timedelta(days=HISTORY_DAYS)
    return kite.historical_data(
        token, start.replace(tzinfo=None), now.replace(tzinfo=None), interval,
    )


def fetch_candles_cached(kite, token, interval, now):
    """Candle history only changes when a bar closes, so a refresh every few
    seconds reuses the last fetch instead of calling the REST API each time."""
    key = (token, interval)
    with _cache_lock:
        cached = _candle_cache.get(key)
        if cached and time.monotonic() - cached[0] < config.CUSTOM_CANDLE_CACHE_SECONDS:
            return cached[1]
    candles = fetch_candles(kite, token, interval, now)
    with _cache_lock:
        _candle_cache[key] = (time.monotonic(), candles)
    return candles


def apply_live_price(candles, price, interval_minutes, now_ts):
    """Fold the live price into a still-forming last candle (cached history
    can lag it by a few seconds). Returns a new list; the input is untouched."""
    if not candles or price is None:
        return candles
    last = candles[-1]
    start = last["date"].timestamp()
    if not start <= now_ts < start + interval_minutes * 60:
        return candles
    updated = dict(last)
    updated["close"] = price
    updated["high"] = max(last["high"], price)
    updated["low"] = min(last["low"], price)
    return candles[:-1] + [updated]


def get_prices(kite, monitor, keys):
    """Last prices for "EXCHANGE:SYMBOL" keys. Streams from the position
    monitor's WebSocket when it has them and falls back to one batched REST
    quote for the rest (first sight of a key, or the socket is down)."""
    prices = {}
    missing = []
    for key in keys:
        token = (_quote_meta.get(key) or {}).get("instrument_token")
        price = monitor.get_watched_price(token) if monitor and token else None
        if price is None:
            missing.append(key)
        else:
            prices[key] = price
    if missing:
        quotes = kite.quote(missing)
        for key in missing:
            quote = quotes.get(key)
            if not quote:
                continue
            token = quote.get("instrument_token")
            _quote_meta[key] = {
                "instrument_token": token,
                "prev_close": (quote.get("ohlc") or {}).get("close"),
            }
            prices[key] = quote["last_price"]
            if monitor and token:
                monitor.watch_tokens([token])
                monitor.seed_watched_price(token, quote["last_price"])
    return prices


def _session_date(candle):
    return candle["date"].astimezone(config.MARKET_TIMEZONE).date()


def build_chart_series(index_candles, volume_candles, interval_minutes, now_ts):
    """Candles for the latest session with per-session VWAP and a
    high-volume flag. volume_candles may be empty (no volume source)."""
    if not index_candles:
        return []
    volume_by_ts = {int(c["date"].timestamp()): c.get("volume") or 0 for c in volume_candles}
    series_volumes = []
    rows = []
    cumulative_pv = cumulative_volume = 0.0
    current_session = None
    for candle in index_candles:
        session = _session_date(candle)
        if session != current_session:
            current_session = session
            cumulative_pv = cumulative_volume = 0.0
        ts = int(candle["date"].timestamp())
        volume = volume_by_ts.get(ts, 0)
        typical = (candle["high"] + candle["low"] + candle["close"]) / 3
        cumulative_pv += typical * volume
        cumulative_volume += volume
        history = series_volumes[-config.CUSTOM_HIGH_VOLUME_LOOKBACK:]
        ratio = None
        if len(history) >= MIN_VOLUME_HISTORY:
            average = statistics.fmean(history)
            ratio = volume / average if average > 0 else None
        series_volumes.append(volume)
        rows.append({
            "session": session,
            "ts": ts,
            "time": ts + IST_OFFSET_SECONDS,
            "open": candle["open"], "high": candle["high"],
            "low": candle["low"], "close": candle["close"],
            "volume": volume,
            "vwap": cumulative_pv / cumulative_volume if cumulative_volume > 0 else None,
            "volume_ratio": ratio,
            "high_volume": ratio is not None and ratio >= config.CUSTOM_HIGH_VOLUME_MULTIPLE,
            "partial": ts + interval_minutes * 60 > now_ts,
        })
    latest = rows[-1]["session"]
    return [
        {k: v for k, v in row.items() if k != "session"}
        for row in rows if row["session"] == latest
    ]


def volume_signal(series):
    """High-volume read on the latest candle; a still-forming candle is only
    used when it is already high, otherwise the last completed one is."""
    if not series:
        return {"available": False}
    candle = series[-1]
    if candle["partial"] and not candle["high_volume"] and len(series) > 1:
        candle = series[-2]
    if candle["volume_ratio"] is None:
        return {"available": False}
    return {
        "available": True,
        "high": candle["high_volume"],
        "ratio": candle["volume_ratio"],
        "volume": candle["volume"],
        "threshold": config.CUSTOM_HIGH_VOLUME_MULTIPLE,
        "candle_time": candle["time"],
    }


def vwap_signal(series, spot):
    vwap = next((c["vwap"] for c in reversed(series) if c["vwap"] is not None), None)
    if vwap is None or not spot:
        return {"available": False}
    return {
        "available": True,
        "value": vwap,
        "distance_pct": (spot - vwap) / vwap * 100,
        "side": "above" if spot >= vwap else "below",
    }


def _expiry_datetime(expiry):
    if isinstance(expiry, str):
        expiry = datetime.date.fromisoformat(expiry)
    return datetime.datetime.combine(
        expiry, datetime.time(15, 30), tzinfo=config.MARKET_TIMEZONE,
    )


def years_to_expiry(expiry, now):
    seconds = (_expiry_datetime(expiry) - now).total_seconds()
    return max(seconds, 0) / (365 * 24 * 3600)


def position_greeks(legs, prices, spot, expiry, vix, now):
    """Net and per-leg greeks. legs: [{symbol, side, strike, option_type}];
    prices: {symbol: last_price}. Values are for the whole position:
    delta in index units (INR per point), gamma in delta per point, theta in
    INR per calendar day, vega in INR per volatility point."""
    t = years_to_expiry(expiry, now)
    fallback_vol = (vix or 15) / 100
    net = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    rows = []
    for leg in legs:
        price = prices.get(leg["symbol"])
        vol = implied_volatility(price, spot, leg["strike"], t, leg["option_type"])
        source = "implied" if vol else "vix"
        greeks = bs_greeks(spot, leg["strike"], t, vol or fallback_vol, leg["option_type"])
        sign = 1 if leg["side"] == "BUY" else -1
        scaled = {name: sign * leg["qty"] * value for name, value in greeks.items()}
        for name, value in scaled.items():
            net[name] += value
        rows.append({
            "symbol": leg["symbol"], "side": leg["side"], "strike": leg["strike"],
            "option_type": leg["option_type"], "price": price,
            "iv_pct": (vol or fallback_vol) * 100, "iv_source": source, **scaled,
        })
    return {"net": net, "legs": rows}


def _wait_signal(reason, cache_key=None):
    signal = {"status": "wait", "label": "WAIT", "reason": reason}
    if cache_key:
        with _cache_lock:
            _signal_cache[cache_key] = (time.monotonic(), signal)
    return signal


def _monitor_signal(active, reason, cache_key):
    signal = {
        **active,
        "status": "active",
        "label": f"HOLD {active['label']} — IF ENTERED",
        "reason": reason,
    }
    with _cache_lock:
        _signal_cache[cache_key] = (time.monotonic(), signal)
    return signal


def _unassessed_signal(active, reason, cache_key):
    if active:
        return _monitor_signal(
            active,
            f"{reason} Exit conditions cannot be assessed until data returns.",
            cache_key,
        )
    return _wait_signal(reason, cache_key)


def _exit_signal(underlying, active, reason, candle_ts, cache_key):
    signal = {
        **active,
        "status": "exit",
        "label": "EXIT IF ENTERED",
        "reason": reason,
        "candle_ts": candle_ts,
    }
    with _cache_lock:
        _active_signal_cues.pop(underlying, None)
        _signal_cache[cache_key] = (time.monotonic(), signal)
    return signal


def _daily_signal_history(kite, index_token, vix_token, now):
    key = (index_token, vix_token)
    with _cache_lock:
        cached = _daily_signal_cache.get(key)
        if cached and time.monotonic() - cached[0] < DAILY_SIGNAL_CACHE_SECONDS:
            return cached[1]

    start = now.date() - datetime.timedelta(
        days=config.VIX_PERCENTILE_LOOKBACK_DAYS
    )
    end = now.date()
    history = (
        kite.historical_data(index_token, start, end, "day"),
        kite.historical_data(vix_token, start, end, "day"),
    )
    with _cache_lock:
        _daily_signal_cache[key] = (time.monotonic(), history)
    return history


def _signal_intraday_history(kite, index_token, now):
    with _cache_lock:
        cached = _signal_intraday_cache.get(index_token)
        if cached and time.monotonic() - cached[0] < SIGNAL_INTRADAY_CACHE_SECONDS:
            return cached[1]

    start = now - datetime.timedelta(days=30)
    candles = kite.historical_data(
        index_token, start.replace(tzinfo=None), now.replace(tzinfo=None),
        "15minute",
    )
    with _cache_lock:
        _signal_intraday_cache[index_token] = (time.monotonic(), candles)
    return candles


def _greeks_match_signal(strategy, direction, greeks):
    values = [greeks.get(name) for name in ("delta", "gamma", "theta", "vega")]
    if any(value is None or not math.isfinite(value) for value in values):
        return False
    if (direction == "bullish" and greeks["delta"] <= 0) or (
        direction == "bearish" and greeks["delta"] >= 0
    ):
        return False
    if strategy in ("bull_call", "bear_put"):
        return greeks["gamma"] > 0 and greeks["theta"] < 0 and greeks["vega"] > 0
    return greeks["gamma"] < 0 and greeks["theta"] > 0 and greeks["vega"] < 0


def _quote_is_fresh(quote, now):
    timestamp = quote.get("timestamp")
    if not isinstance(timestamp, datetime.datetime):
        return False
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=config.MARKET_TIMEZONE)
    age = (now.astimezone(config.MARKET_TIMEZONE) -
           timestamp.astimezone(config.MARKET_TIMEZONE)).total_seconds()
    return -5 <= age <= config.MAX_ENTRY_QUOTE_AGE_SECONDS


def _signal_option_mid_price(quote, lot_size):
    depth = quote.get("depth")
    if not isinstance(depth, dict):
        return None
    buy = depth.get("buy") or []
    sell = depth.get("sell") or []
    if not buy or not sell:
        return None
    bid = buy[0].get("price")
    ask = sell[0].get("price")
    bid_qty = buy[0].get("quantity")
    ask_qty = sell[0].get("quantity")
    values = (bid, ask, bid_qty, ask_qty)
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value)
        for value in values
    ):
        return None
    if bid <= 0 or ask < bid or ask_qty < lot_size or bid_qty < lot_size:
        return None
    if (ask - bid) / ask * 100 > config.MAX_BID_ASK_SPREAD_PCT:
        return None
    return (bid + ask) / 2


def _experimental_signal(kite, underlying, spot, vix, now, open_run):
    source = risk_settings.get("ENTRY_REGIME_SOURCE")
    intraday_minutes = int(risk_settings.get("INTRADAY_REGIME_MINUTES"))
    cache_key = (underlying, source, intraday_minutes)
    with _cache_lock:
        active = _active_signal_cues.get(underlying)

    if open_run and not active:
        return _wait_signal("An open strategy is already running.")

    if spot is None or vix is None:
        return _unassessed_signal(
            active, "Live index or India VIX quote is unavailable.", cache_key,
        )
    meta = config.UNDERLYINGS[underlying]
    index_symbol = f"{meta['index_exchange']}:{meta['index_symbol']}"
    index_token = (_quote_meta.get(index_symbol) or {}).get("instrument_token")
    vix_token = (_quote_meta.get("NSE:INDIA VIX") or {}).get("instrument_token")
    if not index_token or not vix_token:
        return _unassessed_signal(
            active, "Instrument history is unavailable.", cache_key,
        )

    with _cache_lock:
        cached = _signal_cache.get(cache_key)
        if cached:
            cache_seconds = (
                60 if cached[1]["status"] == "exit" else SIGNAL_CACHE_SECONDS
            )
            if time.monotonic() - cached[0] < cache_seconds:
                return cached[1]

    try:
        index_daily, vix_daily = _daily_signal_history(
            kite, index_token, vix_token, now,
        )
    except Exception as error:
        return _unassessed_signal(
            active, f"Daily history unavailable: {error}", cache_key,
        )
    vix_closes = [
        float(candle["close"])
        for candle in vix_daily
        if _session_date(candle) < now.astimezone(config.MARKET_TIMEZONE).date()
        and candle.get("close") is not None
    ]
    if len(vix_closes) < 100:
        return _unassessed_signal(
            active, "Not enough India VIX history to rank volatility.", cache_key,
        )
    vix_percentile = sum(close <= vix for close in vix_closes) / len(vix_closes) * 100
    if vix_percentile >= config.IV_RANK_HIGH:
        if active:
            return _exit_signal(
                underlying,
                active,
                "Volatility entered the high-VIX regime; the original directional setup is invalidated.",
                None,
                cache_key,
            )
        return _wait_signal(
            "High VIX: the live entry logic uses its volatile-strategy gate, not a directional cue.",
            cache_key,
        )

    daily_regime = None
    daily_details = None
    if source in ("daily", "both"):
        daily_details = regime_classifier.completed_daily_regime_details(
            index_daily, vix_percentile, now=now,
        )
        if daily_details["completed_candles"] < 50:
            return _unassessed_signal(
                active, daily_details["reason"], cache_key,
            )
        daily_regime = daily_details["regime"]

    intraday_regime = None
    intraday_adx = None
    intraday_completed = []
    if source in ("15minute", "both"):
        try:
            intraday_candles = _signal_intraday_history(kite, index_token, now)
        except Exception as error:
            return _unassessed_signal(
                active, f"Intraday history unavailable: {error}", cache_key,
            )
        intraday_completed = regime_classifier.resample_intraday_candles(
            intraday_candles, intraday_minutes, now=now,
        )
        if len(intraday_completed) < 52:
            return _unassessed_signal(
                active,
                "Not enough completed intraday candles to assess the regime.",
                cache_key,
            )
        intraday_regime = regime_classifier.classify_15minute_confirmation(
            intraday_candles, now=now, minutes=intraday_minutes,
        )
        if source == "15minute" and intraday_regime is not None:
            intraday_adx = regime_classifier.compute_adx(intraday_completed)

    direction = regime_classifier.resolve_entry_regime(
        daily_regime, intraday_regime, source,
    )
    regime_candle_ts = (
        int(intraday_completed[-1]["date"].timestamp())
        if intraday_completed else None
    )
    if active and direction != active["direction"]:
        current = direction or "unconfirmed or conflicting"
        return _exit_signal(
            underlying,
            active,
            f"The enabled completed-candle regime is now {current}; the original {active['direction']} setup is invalidated.",
            regime_candle_ts,
            cache_key,
        )
    if direction is None:
        return _wait_signal(
            "Enabled completed-candle regimes are unavailable or not aligned.",
            cache_key,
        )
    if direction == "neutral":
        return _wait_signal(
            "Neutral conditions do not produce a directional cue.", cache_key,
        )
    if active:
        return _monitor_signal(
            active,
            f"The {direction} regime still confirms the original cue. Exit if the enabled regime no longer confirms {direction}.",
            cache_key,
        )

    adx = daily_details["adx"] if source in ("daily", "both") else intraday_adx
    if adx is None or not math.isfinite(float(adx)):
        return _wait_signal("The selected regime's ADX is unavailable.", cache_key)
    strategy = regime_classifier.select_directional_strategy(
        direction, float(adx), vix_percentile,
    )
    spread_builders = {
        "bullish": ("bull_put_spread", custom_strategies.build_bull_put_spread),
        "bull_call": ("bull_call_spread", custom_strategies.build_bull_call_spread),
        "bearish": ("bear_call_spread", custom_strategies.build_bear_call_spread),
        "bear_put": ("bear_put_spread", custom_strategies.build_bear_put_spread),
    }
    if strategy not in spread_builders:
        return _wait_signal(
            "No defined-risk directional spread matches this regime.", cache_key,
        )

    strategy_name, build_spread = spread_builders[strategy]
    expiry = get_nearest_expiry(kite, underlying)
    chain = get_option_chain(kite, underlying, expiry)
    lot_size = get_lot_size(kite, underlying)
    plan = build_spread(spot, chain, lot_size)
    legs = [{**leg, "qty": lot_size} for leg in plan["details"]["legs"]]
    quote_keys = [
        f"{meta['option_exchange']}:{leg['symbol']}" for leg in legs
    ]
    quotes = kite.quote(quote_keys)
    prices = {}
    for leg, key in zip(legs, quote_keys):
        quote = quotes.get(key)
        if not quote or not _quote_is_fresh(quote, now):
            return _wait_signal(
                "A candidate option quote is missing or stale.", cache_key,
            )
        mid_price = _signal_option_mid_price(quote, lot_size)
        if mid_price is None:
            return _wait_signal(
                "A candidate option has no liquid two-sided market.", cache_key,
            )
        prices[leg["symbol"]] = mid_price
    greeks = position_greeks(legs, prices, spot, expiry, vix, now)
    if any(leg["iv_source"] != "implied" for leg in greeks["legs"]):
        return _wait_signal(
            "Candidate option prices do not support reliable implied volatility.",
            cache_key,
        )
    if not _greeks_match_signal(strategy, direction, greeks["net"]):
        return _wait_signal(
            "Candidate spread Greeks do not match the intended risk profile.", cache_key,
        )

    action = {
        "bullish": "SELL PE spread",
        "bull_call": "BUY CE spread",
        "bearish": "SELL CE spread",
        "bear_put": "BUY PE spread",
    }[strategy]
    regime_basis = {
        "daily": "Daily",
        "15minute": f"{intraday_minutes}-minute",
        "both": f"Daily and {intraday_minutes}-minute",
    }[source]
    signal = {
        "status": "signal",
        "label": action,
        "entry_label": action,
        "direction": direction,
        "strategy": strategy_name,
        "strikes": plan["details"]["strikes_label"],
        "expiry": plan["details"]["expiry"],
        "adx": float(adx),
        "vix_percentile": vix_percentile,
        "greeks": greeks["net"],
        "candle_ts": regime_candle_ts,
        "entry_candle_ts": regime_candle_ts,
        "reason": (
            f"{regime_basis} regime confirms {direction}; "
            "current option midpoint-derived IV and Greek signs agree."
        ),
    }
    with _cache_lock:
        _active_signal_cues[underlying] = signal
        _signal_cache[cache_key] = (time.monotonic(), signal)
    return signal


def _adjustment_markers(run, snap):
    """Markers for shifted legs still open in a managed run."""
    state = run.get("state") or {}
    start = run.get("entry_ts") or 0
    markers = []
    for leg in state.get("legs", []):
        if leg.get("status") != "OPEN" or leg.get("role") != "shifted":
            continue
        opened_ts = leg.get("opened_ts")
        if opened_ts is None or opened_ts <= start + 1:
            continue
        time_ = snap(opened_ts)
        if time_ is not None:
            markers.append({
                "time": time_, "kind": "adjust", "run_id": run["id"],
                "text": f"SELL {leg['side']} {leg['strike']}",
            })
    return markers


def open_leg_rows(run):
    """The legs currently held, as greek/level inputs: [{symbol, side, strike,
    option_type, qty}]. Managed runs change their legs over the day, so they
    come from the engine's state; other runs hold their original legs."""
    if run.get("managed"):
        return [
            {"symbol": leg["symbol"], "side": "SELL", "strike": leg["strike"],
             "option_type": leg["side"], "qty": leg["qty"]}
            for leg in (run.get("state") or {}).get("legs", [])
            if leg["status"] == "OPEN"
        ]
    return [{**leg, "qty": run["qty"]} for leg in run["legs"]]


def build_markers(series, runs, underlying):
    """Show markers only for running strategies and their currently open legs."""
    if not series:
        return []
    first, last = series[0]["ts"], series[-1]["ts"]
    interval = series[1]["ts"] - series[0]["ts"] if len(series) > 1 else 300

    def snap(ts):
        if ts < first or ts > last + interval:
            return None
        candle = None
        for item in series:
            if item["ts"] <= ts:
                candle = item
            else:
                break
        return candle["time"] if candle else None

    markers = []
    for run in runs:
        if run.get("underlying") != underlying or run.get("status") != "open":
            continue
        if run.get("managed"):
            markers.extend(_adjustment_markers(run, snap))
        entry_time = snap(run["entry_ts"]) if run.get("entry_ts") else None
        if entry_time is not None:
            markers.append({
                "time": entry_time, "kind": "entry", "run_id": run["id"],
                "text": f"ENTRY {run.get('spot_at_entry', 0):.0f}",
            })
    return sorted(markers, key=lambda marker: marker["time"])


def run_levels(run):
    """Horizontal chart levels for an open run: short strike, protective
    strikes and the approximate expiry break-evens (short strike +/- entry
    credit). Only the sides a structure actually has are drawn."""
    if not run:
        return []
    if run.get("managed"):
        return [
            {
                "price": leg["strike"], "kind": "body" if leg["role"] == "initial" else "wing",
                "label": f"Short {leg['side']} {leg['strike']} (SL {leg['sl_price']:g})",
            }
            for leg in (run.get("state") or {}).get("legs", []) if leg["status"] == "OPEN"
        ]
    atm = run["atm_strike"]
    credit = run.get("entry_credit_per_unit") or 0
    call_wing = run.get("call_wing_points") or 0
    put_wing = run.get("put_wing_points") or 0
    if run.get("net_premium") == "debit":
        # Debit spread: atm_strike is the long strike; credit is negative.
        if call_wing:
            short, breakeven = atm + call_wing, atm - credit
        else:
            short, breakeven = atm - put_wing, atm + credit
        return [
            {"price": atm, "label": "Long strike", "kind": "body"},
            {"price": short, "label": "Short strike", "kind": "wing"},
            {"price": breakeven, "label": "Break-even", "kind": "breakeven"},
        ]
    levels = [{"price": atm, "label": "Short strike", "kind": "body"}]
    if call_wing:
        levels.append({"price": atm + call_wing, "label": "Long call wing", "kind": "wing"})
    if put_wing:
        levels.append({"price": atm - put_wing, "label": "Long put wing", "kind": "wing"})
    if call_wing:
        levels.append({"price": atm + credit, "label": "Upper break-even", "kind": "breakeven"})
    if put_wing:
        levels.append({"price": atm - credit, "label": "Lower break-even", "kind": "breakeven"})
    return levels


def build_view(kite, underlying, interval, open_run, runs, builder, lots, wing_points, now,
               monitor=None):
    """Assemble everything the tab needs. Each section degrades on its own:
    a failure adds a message to `errors` instead of blanking the whole view.
    When the position monitor is passed, live prices stream from its
    WebSocket instead of being polled over REST."""
    meta = config.UNDERLYINGS[underlying]
    errors = []
    view = {
        "available": True, "underlying": underlying, "interval": interval,
        "candles": [], "markers": [], "levels": [], "errors": errors,
        "volume_source": None, "signal": _wait_signal("Waiting for market data."),
    }

    index_symbol = f"{meta['index_exchange']}:{meta['index_symbol']}"
    vix_symbol = "NSE:INDIA VIX"
    spot = vix = vix_prev = None
    greek_legs = None
    greek_expiry = None
    source = None

    try:
        base = get_prices(kite, monitor, [index_symbol, vix_symbol])
        spot = base[index_symbol]
        vix = base.get(vix_symbol)
        vix_prev = (_quote_meta.get(vix_symbol) or {}).get("prev_close")
    except Exception as error:
        errors.append(f"Quotes unavailable: {error}")

    try:
        if open_run:
            greek_legs = open_leg_rows(open_run)
            greek_expiry = open_run["expiry"]
            source = "open position"
        elif spot:
            expiry = get_nearest_expiry(kite, underlying)
            chain = get_option_chain(kite, underlying, expiry)
            qty = get_lot_size(kite, underlying) * lots
            plan = builder(spot, chain, qty, wing_points)
            greek_legs = [{**leg, "qty": qty} for leg in plan["details"]["legs"]]
            greek_expiry = plan["details"]["expiry"]
            source = "preview (not entered)"
    except Exception as error:
        errors.append(f"Greeks unavailable: {error}")

    leg_prices = {}
    if greek_legs:
        try:
            keys = {leg["symbol"]: f"{meta['option_exchange']}:{leg['symbol']}" for leg in greek_legs}
            fetched = get_prices(kite, monitor, list(keys.values()))
            leg_prices = {symbol: fetched.get(key) for symbol, key in keys.items()}
        except Exception as error:
            errors.append(f"Option quotes unavailable: {error}")

    view["spot"] = spot
    view["vix"] = {
        "value": vix, "previous_close": vix_prev,
        "change_pct": (vix - vix_prev) / vix_prev * 100 if vix and vix_prev else None,
    }

    series = []
    try:
        index_token = _quote_meta[index_symbol]["instrument_token"]
        index_candles = apply_live_price(
            fetch_candles_cached(kite, index_token, interval, now),
            spot, INTERVAL_MINUTES[interval], now.timestamp(),
        )
        volume_candles = []
        future = get_nearest_future(kite, underlying)
        if future is not None:
            volume_candles = fetch_candles_cached(kite, future["instrument_token"], interval, now)
            view["volume_source"] = future["tradingsymbol"]
        else:
            errors.append("No index future found: VWAP and volume are unavailable.")
        series = build_chart_series(
            index_candles, volume_candles, INTERVAL_MINUTES[interval], now.timestamp(),
        )
    except Exception as error:
        errors.append(f"Chart data unavailable: {error}")

    view["candles"] = [
        {k: c[k] for k in ("time", "open", "high", "low", "close", "volume", "vwap", "high_volume")}
        for c in series
    ]
    view["markers"] = build_markers(series, runs, underlying)
    view["levels"] = run_levels(open_run)
    view["vwap"] = vwap_signal(series, spot)
    view["high_volume"] = volume_signal(series)
    try:
        signal = _experimental_signal(kite, underlying, spot, vix, now, open_run)
        view["signal"] = signal
        if signal["status"] in ("signal", "active", "exit"):
            marker_ts = (
                signal.get("candle_ts")
                if signal["status"] == "exit"
                else signal.get("entry_candle_ts", signal.get("candle_ts"))
            )
            signal_candle = None
            if marker_ts is not None:
                signal_candle = next(
                    (c for c in reversed(series) if c["ts"] <= marker_ts),
                    None,
                )
                if signal_candle and marker_ts - signal_candle["ts"] > 15 * 60:
                    signal_candle = None
            elif signal["status"] == "exit":
                signal_candle = next(
                    (c for c in reversed(series) if not c["partial"]),
                    None,
                )
            else:
                signal_candle = series[0] if series else None
            if signal_candle:
                view["markers"].append({
                    "kind": "exit" if signal["status"] == "exit" else "signal",
                    "time": signal_candle["time"],
                    "direction": signal["direction"],
                    "text": (
                        signal["label"] if signal["status"] == "exit"
                        else signal.get("entry_label", signal["label"])
                    ),
                })
    except Exception as error:
        view["signal"] = _wait_signal("Signal data unavailable.")
        errors.append(f"Experimental signal unavailable: {error}")

    view["greeks"] = {"available": False}
    if greek_legs and spot:
        try:
            prices = leg_prices
            computed = position_greeks(greek_legs, prices, spot, greek_expiry, vix, now)
            view["greeks"] = {"available": True, "source": source, "expiry": greek_expiry, **computed}
        except Exception as error:
            errors.append(f"Greeks unavailable: {error}")
    return view
