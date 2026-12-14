"""
Read-only analytics behind the dashboard's "Custom strategies" tab: the index
chart (candles, VWAP, volume), entry/exit markers, and the metrics shown in
the side panel - theta, gamma, delta, India VIX, VWAP and high volume.

Notes on the numbers:
- Indices carry no traded volume, so VWAP and the high-volume signal use the
  nearest index future's volume. VWAP is the index typical price weighted by
  that volume, reset each session.
- Greeks are Black-Scholes estimates (pricing.py). Each leg's implied
  volatility is solved from its last traded price, falling back to India VIX
  when that is impossible. They are not exchange-published values.
"""
import datetime
import statistics
import threading
import time

import config
from data_feed import get_lot_size, get_nearest_expiry, get_nearest_future, get_option_chain
from pricing import bs_greeks, implied_volatility

INTERVAL_MINUTES = {"minute": 1, "3minute": 3, "5minute": 5, "15minute": 15}
IST_OFFSET_SECONDS = 19800  # chart times are shifted so the axis reads in IST
HISTORY_DAYS = 6            # enough calendar days to include the previous session
MIN_VOLUME_HISTORY = 5

# "EXCHANGE:SYMBOL" -> {"instrument_token", "prev_close"}, learned from REST quotes
# so later refreshes can read the monitor's WebSocket prices instead.
_quote_meta = {}
_candle_cache = {}  # (token, interval) -> (monotonic fetch time, candles)
_cache_lock = threading.Lock()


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


def _adjustment_markers(run, snap):
    """Markers for a managed run's legs opened or closed after entry (shifts,
    stop-outs, gamma exits). The run's own entry/exit markers cover the rest."""
    state = run.get("state") or {}
    start = run.get("entry_ts") or 0
    end = run.get("exit_ts") or float("inf")
    markers = []
    for event in state.get("events", []):
        if event["kind"] not in ("leg-open", "leg-close"):
            continue
        if event["ts"] <= start + 1 or event["ts"] >= end - 1:
            continue
        time_ = snap(event["ts"])
        if time_ is not None:
            markers.append({
                "time": time_, "kind": "adjust", "run_id": run["id"], "text": event["text"],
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
    """Entry/exit markers snapped to the candle containing each event, for
    runs on the charted session."""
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
        if run.get("underlying") != underlying:
            continue
        markers.extend(_adjustment_markers(run, snap))
        entry_time = snap(run["entry_ts"]) if run.get("entry_ts") else None
        if entry_time is not None:
            markers.append({
                "time": entry_time, "kind": "entry", "run_id": run["id"],
                "text": f"ENTRY {run.get('spot_at_entry', 0):.0f}",
            })
        exit_time = snap(run["exit_ts"]) if run.get("exit_ts") else None
        if exit_time is not None:
            pnl = run.get("realized_pnl")
            pnl_text = "" if pnl is None else f" {pnl:+,.0f}"
            markers.append({
                "time": exit_time, "kind": "exit", "run_id": run["id"],
                "pnl": pnl, "text": f"EXIT{pnl_text} ({run.get('exit_reason') or 'closed'})",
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
        "volume_source": None,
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

    view["greeks"] = {"available": False}
    if greek_legs and spot:
        try:
            prices = leg_prices
            computed = position_greeks(greek_legs, prices, spot, greek_expiry, vix, now)
            view["greeks"] = {"available": True, "source": source, "expiry": greek_expiry, **computed}
        except Exception as error:
            errors.append(f"Greeks unavailable: {error}")
    return view
