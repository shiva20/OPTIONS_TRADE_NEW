"""
Rule-based market regime classifier.

Start here rather than an ML model - it's transparent, debuggable, and you
can see exactly why it called a regime wrong when (not if) it does.
Backtest these thresholds across multiple market cycles before trusting them;
the defaults in config.py are starting points, not tuned values.
"""
import datetime
import pandas as pd
import config


def compute_adx_series(candles, period=14):
    df = pd.DataFrame(candles)
    high, low, close = df["high"], df["low"], df["close"]

    plus_dm = high.diff().clip(lower=0)
    minus_dm = (-low.diff()).clip(lower=0)
    tr = pd.concat(
        [high - low, (high - close.shift()).abs(), (low - close.shift()).abs()],
        axis=1,
    ).max(axis=1)

    atr = tr.rolling(period).mean()
    plus_di = 100 * (plus_dm.rolling(period).mean() / atr)
    minus_di = 100 * (minus_dm.rolling(period).mean() / atr)
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di)
    return dx.rolling(period).mean()


def compute_adx(candles, period=14):
    """Simplified ADX calc for clarity. For production use, swap in a
    maintained library (e.g. the `ta` package) rather than hand-rolling this."""
    return compute_adx_series(candles, period=period).iloc[-1]


def regime_details(candles, vix_percentile):
    """Return the regime and the indicator values/reason behind it."""
    df = pd.DataFrame(candles)
    adx = compute_adx(candles)
    ma20 = df["close"].rolling(20).mean().iloc[-1]
    ma50 = df["close"].rolling(50).mean().iloc[-1]
    price = df["close"].iloc[-1]

    if vix_percentile >= config.IV_RANK_HIGH:
        regime, reason = (
            "volatile",
            f"VIX percentile >= {config.IV_RANK_HIGH}",
        )
    elif adx >= config.ADX_TREND_THRESHOLD:
        if price > ma20 > ma50:
            regime, reason = "bullish", "ADX trend threshold met; close > MA20 > MA50"
        elif price < ma20 < ma50:
            regime, reason = "bearish", "ADX trend threshold met; close < MA20 < MA50"
        else:
            # ADX measures trend strength, not direction. Mixed moving-average
            # alignment is transitional and must not be treated as bearish just
            # because it failed the stricter bullish condition.
            regime, reason = "neutral", "ADX trend threshold met; moving averages not aligned"
    else:
        regime, reason = "neutral", "ADX below trend threshold"

    return {
        "regime": regime,
        "reason": reason,
        "close": float(price),
        "ma20": float(ma20),
        "ma50": float(ma50),
        "adx": float(adx),
        "vix_percentile": float(vix_percentile),
    }


def classify_regime(candles, vix_percentile):
    """Returns one of: 'bullish', 'bearish', 'neutral', 'volatile'."""
    return regime_details(candles, vix_percentile)["regime"]


def _market_timestamp(value):
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        return timestamp.tz_localize(config.MARKET_TIMEZONE)
    return timestamp.tz_convert(config.MARKET_TIMEZONE)


def completed_daily_candles(candles, now=None):
    """Exclude today's still-forming daily candle."""
    now = now or datetime.datetime.now(config.MARKET_TIMEZONE)
    market_date = _market_timestamp(now).date()
    return [
        candle
        for candle in candles
        if _market_timestamp(candle["date"]).date() < market_date
    ]


def completed_intraday_candles(candles, minutes=15, now=None):
    """Keep only bars whose full interval has elapsed."""
    now = _market_timestamp(
        now or datetime.datetime.now(config.MARKET_TIMEZONE)
    )
    interval = pd.Timedelta(minutes=minutes)
    return [
        candle
        for candle in candles
        if _market_timestamp(candle["date"]) + interval <= now
    ]


def classify_completed_daily_regime(candles, vix_percentile, now=None):
    return completed_daily_regime_details(
        candles, vix_percentile, now=now
    )["regime"]


def completed_daily_regime_details(candles, vix_percentile, now=None):
    completed = completed_daily_candles(candles, now=now)
    if len(completed) < 50:
        return {
            "regime": None,
            "reason": f"only {len(completed)} completed daily candles; need 50",
            "completed_candles": len(completed),
        }
    details = regime_details(completed, vix_percentile)
    details["candle_date"] = str(
        _market_timestamp(completed[-1]["date"]).date()
    )
    details["completed_candles"] = len(completed)
    return details


def resample_intraday_candles(candles, minutes, now=None):
    """Build completed N-minute candles from 15-minute candles, anchored to
    each session's 09:15 open. Buckets never span days and only complete
    buckets are returned."""
    base = 15
    if minutes % base:
        raise ValueError("intraday regime minutes must be a multiple of 15")
    completed = completed_intraday_candles(candles, minutes=base, now=now)
    if minutes == base:
        return completed
    now = _market_timestamp(now or datetime.datetime.now(config.MARKET_TIMEZONE))
    buckets = {}
    for candle in completed:
        stamp = _market_timestamp(candle["date"])
        open_time = stamp.normalize() + pd.Timedelta(hours=9, minutes=15)
        index = int((stamp - open_time) / pd.Timedelta(minutes=minutes))
        buckets.setdefault((stamp.date(), index), []).append(candle)
    size = minutes // base
    result = []
    for group in buckets.values():
        if len(group) < size:
            continue
        end = _market_timestamp(group[-1]["date"]) + pd.Timedelta(minutes=base)
        if end > now:
            continue
        result.append({
            "date": group[0]["date"],
            "open": group[0]["open"],
            "high": max(c["high"] for c in group),
            "low": min(c["low"] for c in group),
            "close": group[-1]["close"],
            "volume": sum(c.get("volume", 0) for c in group),
        })
    return result


def classify_15minute_confirmation(candles, now=None, minutes=15):
    """Return bullish/bearish/neutral only after two completed bars agree.

    Direction requires close/EMA20/EMA50 alignment plus RSI confirmation on
    both latest completed 15-minute candles. Neutral requires low ADX and
    balanced RSI on both bars, reducing iron-condor entries during breakouts.
    """
    completed = resample_intraday_candles(candles, minutes, now=now)
    if len(completed) < 52:
        return None

    df = pd.DataFrame(completed)
    close = df["close"].astype(float)
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()

    delta = close.diff()
    average_gain = delta.clip(lower=0).ewm(
        alpha=1 / 14, adjust=False, min_periods=14
    ).mean()
    average_loss = (-delta.clip(upper=0)).ewm(
        alpha=1 / 14, adjust=False, min_periods=14
    ).mean()
    relative_strength = average_gain / average_loss
    rsi = 100 - (100 / (1 + relative_strength))
    rsi = rsi.mask(average_loss == 0, 100)
    rsi = rsi.mask((average_gain == 0) & (average_loss == 0), 50)

    last_two = pd.DataFrame({
        "close": close,
        "ema20": ema20,
        "ema50": ema50,
        "rsi": rsi,
        "adx": compute_adx_series(completed),
    }).tail(2)

    bullish = (
        (last_two["close"] > last_two["ema20"])
        & (last_two["ema20"] > last_two["ema50"])
        & (last_two["rsi"] > 55)
    ).all()
    if bullish:
        return "bullish"

    bearish = (
        (last_two["close"] < last_two["ema20"])
        & (last_two["ema20"] < last_two["ema50"])
        & (last_two["rsi"] < 45)
    ).all()
    if bearish:
        return "bearish"

    neutral = (
        (last_two["adx"] < 20)
        & (last_two["rsi"] >= 45)
        & (last_two["rsi"] <= 55)
    ).all()
    if neutral:
        return "neutral"
    return None


def resolve_entry_regime(daily_regime, intraday_regime, source="both"):
    """Resolve daily and 15-minute signals to a strategy regime.

    Single-source modes ignore the other signal; both requires agreement.
    """
    if source == "daily":
        selected = daily_regime
    elif source == "15minute":
        selected = intraday_regime
    elif source == "both":
        selected = daily_regime if daily_regime == intraday_regime else None
    else:
        raise ValueError(f"Unknown regime source: {source}")
    return selected if selected in ("bullish", "bearish", "neutral") else None


def _use_debit_spread(adx, vix_percentile):
    """Pay for a move only when trend is strong and options are not rich."""
    return (
        adx >= config.ADX_DEBIT_THRESHOLD
        and vix_percentile < config.IV_RANK_HIGH
    )


def select_directional_strategy(regime, adx, vix_percentile):
    """Map a confirmed regime to a STRATEGY_MAP key.

    Bullish/bearish stay as credit spreads (bull put / bear call) unless
    ADX is at the debit threshold and VIX is not already high, in which
    case the bot pays for continuation (bull call / bear put). Neutral
    and volatile are unchanged.
    """
    if regime == "bullish":
        return "bull_call" if _use_debit_spread(adx, vix_percentile) else "bullish"
    if regime == "bearish":
        return "bear_put" if _use_debit_spread(adx, vix_percentile) else "bearish"
    return regime
