"""
Custom strategies launched manually from the dashboard's "Custom strategies"
tab. They are deliberately separate from the regime-driven strategies in
strategies.py and never go through the trade-economics screen.

Every run MUST have a stop-loss: request values default from config.py,
are bounded, and the stricter of the rupee stop, the %-of-credit stop, the
global STOP_LOSS_PCT and the structure's defined maximum loss is the one the
position monitor enforces on every tick (see ws_monitor._check_strategy).

Registered strategy:

    iron_butterfly - sell 1 ATM call + 1 ATM put (the body, collecting
    premium) and buy 1 OTM call above and 1 OTM put below the short strike
    (the wings, capping the loss).

    bull_put_spread - bullish credit spread: sell 1 OTM put and buy 1 further
    OTM put below it. Profits if the index stays above the short put.

    bear_call_spread - bearish credit spread: sell 1 OTM call and buy 1
    further OTM call above it. Profits if the index stays below the short call.

    bear_put_spread / bull_call_spread - net-debit directional spreads: buy a
    near-ATM option and sell a further OTM one. The debit paid is the max loss.

    dynamic_straddle - managed intraday NIFTY/SENSEX strategy: sell the ATM
    straddle during the configured entry window with a 30% SL per leg, then
    adjust at hourly checkpoints.
    SENSEX point bands scale by the entry-time spot ratio to NIFTY. It runs its
    own per-leg stops (see straddle_adjust.py), so the %/rupee stop inputs and
    the wing width do not apply; a run-level backstop is still enforced.
"""
import datetime
import json
import logging
import math
import threading
import time
import uuid

import config
import custom_runs
import risk_settings
import straddle_adjust
from alerts import send_alert
from data_feed import (
    get_india_vix, get_lot_size, get_nearest_expiry, get_option_chain,
    get_spot_price,
)
from order_execution import execute_legs


class CustomRunError(Exception):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _strike_map(option_chain):
    strike_map = {}
    for inst in option_chain:
        strike_map.setdefault(inst["strike"], {})[inst["instrument_type"]] = inst["tradingsymbol"]
    return strike_map


def _nearest(strikes, target):
    return min(strikes, key=lambda strike: abs(strike - target))


def build_iron_butterfly(spot, option_chain, qty, wing_points=None):
    """Short ATM straddle plus a long OTM call above and long OTM put below.

    Wings are bought first so the position is never naked while it is being
    built. Returns {"legs": [...], "details": {...}} or raises CustomRunError
    when the chain cannot support the structure."""
    strike_map = _strike_map(option_chain)
    both_sides = sorted(s for s, sides in strike_map.items() if "CE" in sides and "PE" in sides)
    if not both_sides:
        raise CustomRunError("No strike with both a call and a put is listed.")

    atm = _nearest(both_sides, spot)
    wing = wing_points if wing_points else spot * config.CUSTOM_IRON_FLY_WING_WIDTH_PCT
    call_candidates = [s for s, sides in strike_map.items() if "CE" in sides and s > atm]
    put_candidates = [s for s, sides in strike_map.items() if "PE" in sides and s < atm]
    if not call_candidates or not put_candidates:
        raise CustomRunError("No listed strikes above and below the ATM strike for the wings.")

    long_call = _nearest(call_candidates, atm + wing)
    long_put = _nearest(put_candidates, atm - wing)
    expiry = option_chain[0].get("expiry") if option_chain else None

    rows = [
        ("BUY", long_call, "CE"),
        ("BUY", long_put, "PE"),
        ("SELL", atm, "CE"),
        ("SELL", atm, "PE"),
    ]
    return {
        "legs": [
            {"symbol": strike_map[strike][kind], "side": side, "qty": qty}
            for side, strike, kind in rows
        ],
        "details": {
            "atm_strike": atm,
            "call_wing_points": long_call - atm,
            "put_wing_points": atm - long_put,
            "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else expiry,
            "legs": [
                {"symbol": strike_map[strike][kind], "side": side, "strike": strike, "option_type": kind}
                for side, strike, kind in rows
            ],
        },
    }


def _build_credit_spread(spot, option_chain, qty, wing_points, option_type):
    """Shared builder for the two vertical credit spreads. The short strike
    sits CUSTOM_SPREAD_SHORT_OTM_PCT of spot out of the money and the long
    strike one wing further out. The long leg is listed first so the position
    is never naked while it is being built."""
    strike_map = _strike_map(option_chain)
    strikes = sorted(s for s, sides in strike_map.items() if option_type in sides)
    if not strikes:
        raise CustomRunError(f"No {option_type} strikes are listed.")

    bullish = option_type == "PE"
    direction = -1 if bullish else 1
    short = _nearest(strikes, spot + direction * spot * config.CUSTOM_SPREAD_SHORT_OTM_PCT)
    wing = wing_points if wing_points else spot * config.CUSTOM_SPREAD_WING_WIDTH_PCT
    beyond = [s for s in strikes if (s < short if bullish else s > short)]
    if not beyond:
        raise CustomRunError("No listed strike beyond the short strike for the protective leg.")
    long = _nearest(beyond, short + direction * wing)
    expiry = option_chain[0].get("expiry") if option_chain else None

    rows = [("BUY", long), ("SELL", short)]
    width = abs(long - short)
    return {
        "legs": [
            {"symbol": strike_map[strike][option_type], "side": side, "qty": qty}
            for side, strike in rows
        ],
        "details": {
            "atm_strike": short,
            "call_wing_points": 0 if bullish else width,
            "put_wing_points": width if bullish else 0,
            "bias": "bullish" if bullish else "bearish",
            "strikes_label": f"{long} / {short}",
            "wings_label": f"{'-' if bullish else '+'}{width:g}",
            "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else expiry,
            "legs": [
                {"symbol": strike_map[strike][option_type], "side": side,
                 "strike": strike, "option_type": option_type}
                for side, strike in rows
            ],
        },
    }


def build_bull_put_spread(spot, option_chain, qty, wing_points=None):
    """Sell an OTM put, buy a further OTM put. Credit spread, bullish."""
    return _build_credit_spread(spot, option_chain, qty, wing_points, "PE")


def build_bear_call_spread(spot, option_chain, qty, wing_points=None):
    """Sell an OTM call, buy a further OTM call. Credit spread, bearish."""
    return _build_credit_spread(spot, option_chain, qty, wing_points, "CE")


def _build_debit_spread(spot, option_chain, qty, wing_points, option_type):
    """Buy a strike at (about) the money and sell a further OTM strike of the
    same type. A net-debit, defined-risk spread: the most you can lose is the
    debit paid. The long leg is listed first so the position is never naked
    while it is built."""
    is_call = option_type == "CE"
    strike_map = _strike_map(option_chain)
    strikes = sorted(s for s, sides in strike_map.items() if option_type in sides)
    if not strikes:
        raise CustomRunError(f"No {option_type} strikes are listed.")

    pct = config.CUSTOM_DEBIT_SPREAD_LONG_OTM_PCT
    long = _nearest(strikes, spot * (1 + pct if is_call else 1 - pct))
    wing = wing_points if wing_points else spot * config.CUSTOM_DEBIT_SPREAD_WING_WIDTH_PCT
    further = [s for s in strikes if (s > long if is_call else s < long)]
    if not further:
        side = "above" if is_call else "below"
        raise CustomRunError(f"No listed {'call' if is_call else 'put'} strike {side} the long strike for the short leg.")
    short = _nearest(further, long + wing if is_call else long - wing)
    expiry = option_chain[0].get("expiry") if option_chain else None

    rows = [("BUY", long), ("SELL", short)]
    width = abs(short - long)
    return {
        "legs": [
            {"symbol": strike_map[strike][option_type], "side": side, "qty": qty}
            for side, strike in rows
        ],
        "details": {
            "atm_strike": long,
            "call_wing_points": width if is_call else 0,
            "put_wing_points": 0 if is_call else width,
            "bias": "bullish" if is_call else "bearish",
            "net_premium": "debit",
            "strikes_label": f"{long} / {short}",
            "wings_label": f"{'+' if is_call else '-'}{width:g}",
            "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else expiry,
            "legs": [
                {"symbol": strike_map[strike][option_type], "side": side,
                 "strike": strike, "option_type": option_type}
                for side, strike in rows
            ],
        },
    }


def build_bear_put_spread(spot, option_chain, qty, wing_points=None):
    """Buy a near-ATM put, sell a further OTM put. Debit spread, bearish."""
    return _build_debit_spread(spot, option_chain, qty, wing_points, "PE")


def build_bull_call_spread(spot, option_chain, qty, wing_points=None):
    """Buy a near-ATM call, sell a further OTM call. Debit spread, bullish."""
    return _build_debit_spread(spot, option_chain, qty, wing_points, "CE")


def build_dynamic_straddle(spot, option_chain, qty, wing_points=None):
    """Short ATM straddle (no wings); the adjustments happen later, in
    straddle_adjust.StraddleEngine. The ATM strike is spot rounded to the
    configured step, snapped to a listed strike with both a call and a put."""
    strike_map = _strike_map(option_chain)
    both_sides = sorted(s for s, sides in strike_map.items() if "CE" in sides and "PE" in sides)
    if not both_sides:
        raise CustomRunError("No strike with both a call and a put is listed.")
    atm = straddle_adjust.atm_strike(spot, both_sides)
    expiry = option_chain[0].get("expiry") if option_chain else None
    rows = [("SELL", atm, "CE"), ("SELL", atm, "PE")]
    return {
        "legs": [
            {"symbol": strike_map[strike][kind], "side": side, "qty": qty}
            for side, strike, kind in rows
        ],
        "details": {
            "atm_strike": atm,
            "call_wing_points": 0,
            "put_wing_points": 0,
            "managed": "dynamic_straddle",
            "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else expiry,
            "legs": [
                {"symbol": strike_map[strike][kind], "side": side, "strike": strike, "option_type": kind}
                for side, strike, kind in rows
            ],
        },
    }


CUSTOM_STRATEGIES = {
    "iron_butterfly": {
        "label": "Iron butterfly (sell ATM call + put, buy OTM wings)",
        "description": (
            "Sell 1 ATM call and 1 ATM put for premium; buy 1 OTM call above "
            "and 1 OTM put below the short strike to cap the loss."
        ),
        "builder": build_iron_butterfly,
    },
    "bull_put_spread": {
        "label": "Bull put spread (sell OTM put, buy further OTM put)",
        "description": (
            "Bullish credit spread: sell 1 OTM put and buy 1 further OTM put "
            "to cap the loss. Profits if the index stays above the short put."
        ),
        "builder": build_bull_put_spread,
    },
    "bear_call_spread": {
        "label": "Bear call spread (sell OTM call, buy further OTM call)",
        "description": (
            "Bearish credit spread: sell 1 OTM call and buy 1 further OTM call "
            "to cap the loss. Profits if the index stays below the short call."
        ),
        "builder": build_bear_call_spread,
    },
    "bear_put_spread": {
        "label": "Bear put spread (buy ATM put, sell further OTM put) - debit",
        "description": (
            "Bearish debit spread: buy 1 near-ATM put and sell 1 further OTM put. "
            "You pay a net debit, which is also the most you can lose. Profits if "
            "the index falls below the long put by more than the debit."
        ),
        "builder": build_bear_put_spread,
    },
    "bull_call_spread": {
        "label": "Bull call spread (buy ATM call, sell further OTM call) - debit",
        "description": (
            "Bullish debit spread: buy 1 near-ATM call and sell 1 further OTM call. "
            "You pay a net debit, which is also the most you can lose. Profits if "
            "the index rises above the long call by more than the debit."
        ),
        "builder": build_bull_call_spread,
    },
    "dynamic_straddle": {
        "label": "Dynamic straddle-to-strangle (NIFTY/SENSEX, 09:20-14:00 entry, hourly adjustments)",
        "managed": True,
        "description": (
            "Intraday NIFTY or SENSEX: sell the ATM call + put from 09:20 to 14:00, "
            "30% hard SL per "
            "leg. A stopped leg trails the survivor to cost, then at the "
            "10:15-14:15 checkpoints the survivor is re-centred and a wider "
            "leg is added (max 2 shifts). Gamma protection at 14:15, mandatory "
            "square-off at 15:15. Per-leg stops are managed by the bot; the "
            "stop % / rupee / width inputs do not apply. SENSEX shift distances "
            "scale by the entry-time SENSEX/NIFTY spot ratio. If both original "
            "legs stop before any shift, one fresh ATM straddle may be opened "
            "at a later checkpoint only after the market is flat, within the "
            "prior checkpoint range (when available), near VWAP, and below the "
            "original run loss limit."
        ),
        "builder": build_dynamic_straddle,
    },
}


def strategy_catalog():
    return [
        {
            "id": strategy_id, "label": meta["label"],
            "description": meta["description"], "managed": bool(meta.get("managed")),
        }
        for strategy_id, meta in CUSTOM_STRATEGIES.items()
    ]


def _finite_number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CustomRunError(f"{name} must be a number.")
    if not math.isfinite(value):
        raise CustomRunError(f"{name} must be a finite number.")
    return float(value)


def validate_request(payload):
    """Clean a run request. Stop-loss values are never optional: omitted
    values fall back to config defaults, and zero/negative values are
    rejected rather than treated as 'no stop'."""
    strategy = payload.get("strategy")
    if strategy not in CUSTOM_STRATEGIES:
        raise CustomRunError(f"Unknown custom strategy: {strategy}", 404)
    underlying = payload.get("underlying")
    if underlying not in config.UNDERLYINGS:
        raise CustomRunError(f"Unknown underlying: {underlying}", 404)

    lots = payload.get("lots", risk_settings.get("LOTS_PER_STRATEGY"))
    if isinstance(lots, bool) or not isinstance(lots, int) or lots < 1:
        raise CustomRunError("Lots must be a whole number of at least 1.")

    wing_points = payload.get("wing_points")
    if wing_points in (None, ""):
        wing_points = None
    else:
        wing_points = _finite_number(wing_points, "Wing width")
        if wing_points <= 0:
            raise CustomRunError("Wing width must be greater than zero.")

    stop_pct = payload.get("stop_loss_pct")
    stop_pct = config.CUSTOM_STOP_LOSS_PCT_OF_CREDIT if stop_pct in (None, "") else _finite_number(stop_pct, "Stop-loss %")
    if not 0 < stop_pct <= config.CUSTOM_STOP_LOSS_MAX_PCT_OF_CREDIT:
        raise CustomRunError(
            f"Stop-loss % of credit must be above 0 and at most {config.CUSTOM_STOP_LOSS_MAX_PCT_OF_CREDIT}."
        )
    stop_rupees = payload.get("stop_loss_rupees")
    stop_rupees = config.CUSTOM_STOP_LOSS_RUPEES if stop_rupees in (None, "") else _finite_number(stop_rupees, "Stop-loss rupees")
    if not 0 < stop_rupees <= config.CUSTOM_STOP_LOSS_MAX_RUPEES:
        raise CustomRunError(
            f"Stop-loss rupees must be above 0 and at most {config.CUSTOM_STOP_LOSS_MAX_RUPEES}."
        )

    mode = payload.get("mode") or config.CUSTOM_DEFAULT_MODE
    if mode not in ("paper", "live"):
        raise CustomRunError("Mode must be 'paper' or 'live'.")
    if mode == "live" and payload.get("confirm_live") is not True:
        raise CustomRunError("Live runs place real orders and must be confirmed explicitly.", 400)

    return {
        "strategy": strategy, "underlying": underlying, "lots": lots,
        "wing_points": wing_points, "mode": mode,
        "stop_loss_pct": stop_pct, "stop_loss_rupees": stop_rupees,
    }


def plan_stop_loss(credit_per_unit, max_loss_per_unit, qty, stop_loss_pct, stop_loss_rupees):
    """Pick the strictest loss limit and say which one it is."""
    credit = credit_per_unit * qty
    max_loss = max_loss_per_unit * qty
    if credit <= 0:
        raise CustomRunError("Entry would not collect a net credit - skipped.")
    if max_loss <= 0:
        raise CustomRunError("Quotes imply no risk (credit exceeds wing width) - stale prices, skipped.")
    limits = {
        "rupee stop": stop_loss_rupees,
        "% of credit stop": credit * stop_loss_pct / 100,
        "global stop-loss": credit * risk_settings.get("STOP_LOSS_PCT") / 100,
        "defined max loss": max_loss,
    }
    basis = min(limits, key=limits.get)
    return {
        "credit_rupees": credit,
        "max_loss_rupees": max_loss,
        "stop_loss_rupees": limits[basis],
        "stop_basis": basis,
    }


def plan_debit_stop_loss(debit_per_unit, width_per_unit, qty, stop_loss_pct, stop_loss_rupees):
    """Stop planning for a net-debit spread. The debit paid is the defined max
    loss; the strictest of that and the configured stops is used."""
    if debit_per_unit <= 0:
        raise CustomRunError("Entry would not cost a net debit - stale prices, skipped.")
    if debit_per_unit >= width_per_unit:
        raise CustomRunError("Net debit is not below the spread width, so it cannot profit - skipped.")
    debit = debit_per_unit * qty
    limits = {
        "rupee stop": stop_loss_rupees,
        "% of debit stop": debit * stop_loss_pct / 100,
        "global stop-loss": debit * risk_settings.get("STOP_LOSS_PCT") / 100,
        "defined max loss": debit,
    }
    basis = min(limits, key=limits.get)
    return {
        "credit_rupees": -debit,
        "max_loss_rupees": debit,
        "stop_loss_rupees": limits[basis],
        "stop_basis": basis,
    }


def calculate_entry_cashflow(legs, results, quoted_prices):
    """Return signed premium per unit and rupees using fills when available.

    Positive cash flow is a credit collected; negative cash flow is a debit
    paid. Quote prices are used only for results that omit a valid fill price.
    """
    if not legs or len(legs) != len(results):
        raise CustomRunError("Cannot calculate entry cash flow without one result per leg.")
    quantities = {leg.get("qty") for leg in legs}
    if len(quantities) != 1:
        raise CustomRunError("Custom strategy legs must have matching quantities.")
    quantity = next(iter(quantities))
    if not isinstance(quantity, int) or quantity <= 0:
        raise CustomRunError("Custom strategy leg quantity is invalid.")

    cashflow_rupees = 0.0
    used_quote = False
    for leg, result in zip(legs, results):
        price = result.get("average_price")
        if (
            isinstance(price, bool) or not isinstance(price, (int, float))
            or not math.isfinite(price) or price <= 0
        ):
            price = quoted_prices.get(leg["symbol"])
            used_quote = True
        if (
            isinstance(price, bool) or not isinstance(price, (int, float))
            or not math.isfinite(price) or price <= 0
        ):
            raise CustomRunError(f"No valid fill or quote price for {leg['symbol']}.")
        side_sign = 1 if leg["side"] == "SELL" else -1
        cashflow_rupees += side_sign * float(price) * quantity

    source = "quote estimate" if used_quote else "fills"
    return cashflow_rupees / quantity, cashflow_rupees, source


def _opening_vix():
    try:
        with open("bot_status.json") as f:
            return json.load(f).get("opening_vix")
    except (OSError, ValueError):
        return None


def _dynamic_straddle_point_scale(kite, underlying, spot):
    if underlying == "NIFTY":
        return 1.0
    if underlying != "SENSEX":
        raise CustomRunError(f"Dynamic straddle is not configured for {underlying}.")
    try:
        nifty_spot = float(get_spot_price(kite, "NIFTY"))
        spot = float(spot)
    except Exception as error:
        raise CustomRunError(
            f"Cannot scale SENSEX shift distances without the NIFTY spot quote: {error}",
            503,
        ) from error
    if not math.isfinite(nifty_spot) or nifty_spot <= 0 or not math.isfinite(spot) or spot <= 0:
        raise CustomRunError("Cannot scale SENSEX shift distances from invalid spot prices.", 503)
    return spot / nifty_spot


_launch_lock = threading.Lock()


def launch(kite, monitor, request):
    """Validate, risk-check, place and register one custom strategy run.
    Returns the stored run record; raises CustomRunError otherwise."""
    params = validate_request(request)
    if not _launch_lock.acquire(blocking=False):
        raise CustomRunError("Another custom run is being placed. Try again in a moment.", 409)
    try:
        return _launch_locked(kite, monitor, params)
    finally:
        _launch_lock.release()


def _launch_locked(kite, monitor, params):
    risk = monitor.risk_manager
    underlying = params["underlying"]
    meta = config.UNDERLYINGS[underlying]
    managed = bool(CUSTOM_STRATEGIES[params["strategy"]].get("managed"))
    if managed:
        if underlying not in ("NIFTY", "SENSEX"):
            raise CustomRunError("The dynamic straddle is supported for NIFTY and SENSEX only.")
        window_error = straddle_adjust.entry_window_error(datetime.datetime.now(config.MARKET_TIMEZONE))
        if window_error:
            raise CustomRunError(window_error, 409)

    current_vix = get_india_vix(kite)
    if not risk.can_trade(current_vix, _opening_vix()):
        reason = risk.refusal_reason(current_vix, _opening_vix())
        raise CustomRunError(
            "Risk gate refused a new entry: "
            + (reason or "kill switch, loss/drawdown limit, open-position limit, "
               "cooldown, entry cutoff or VIX spike") + ".", 409,
        )

    lot_size = (config.DYN_STRADDLE_LOT_SIZE if managed else None) or get_lot_size(kite, underlying)
    qty = lot_size * params["lots"]
    expiry = get_nearest_expiry(kite, underlying)
    chain = get_option_chain(kite, underlying, expiry)
    spot = get_spot_price(kite, underlying)
    point_scale = _dynamic_straddle_point_scale(kite, underlying, spot) if managed else 1.0
    builder = CUSTOM_STRATEGIES[params["strategy"]]["builder"]
    plan = builder(spot, chain, qty, params["wing_points"])
    legs = plan["legs"]

    tokens = {inst["tradingsymbol"]: inst["instrument_token"] for inst in chain}
    for leg in legs:
        leg["instrument_token"] = tokens[leg["symbol"]]
        leg["exchange"] = meta["option_exchange"]

    if not risk.validate_order_legs(legs, lot_size, underlying):
        raise CustomRunError("Position-size limits rejected this run (max lots per trade or per index).", 409)
    if monitor.has_token_overlap(legs):
        raise CustomRunError("These strikes overlap an already-open position.", 409)
    if params["mode"] == "live" and not risk.check_margin(kite, legs):
        raise CustomRunError("Insufficient margin for this run.", 409)

    exchange = meta["option_exchange"]
    try:
        quotes = kite.quote([f"{exchange}:{leg['symbol']}" for leg in legs])
        prices = {leg["symbol"]: quotes[f"{exchange}:{leg['symbol']}"]["last_price"] for leg in legs}
    except Exception as error:
        raise CustomRunError(f"Option quotes unavailable; nothing was placed: {error}", 503)
    if any(not price or price <= 0 for price in prices.values()):
        raise CustomRunError("A leg has no valid price; nothing was placed.", 503)

    credit_per_unit = sum(
        prices[leg["symbol"]] * (1 if leg["side"] == "SELL" else -1) for leg in legs
    )
    details = plan["details"]
    width = max(details["call_wing_points"], details["put_wing_points"])
    if managed:
        credit = credit_per_unit * qty
        if credit <= 0:
            raise CustomRunError("Entry would not collect a net credit - skipped.")
        stop = {
            "credit_rupees": credit,
            "max_loss_rupees": None,
            "stop_loss_rupees": credit * config.DYN_STRADDLE_RUN_STOP_PCT_OF_CREDIT / 100,
            "stop_basis": "run backstop",
            "stop_summary": f"{config.DYN_STRADDLE_SL_PCT:g}% per leg",
        }
    elif details.get("net_premium") == "debit":
        stop = plan_debit_stop_loss(
            -credit_per_unit, width, qty,
            params["stop_loss_pct"], params["stop_loss_rupees"],
        )
    else:
        stop = plan_stop_loss(
            credit_per_unit, width - credit_per_unit, qty,
            params["stop_loss_pct"], params["stop_loss_rupees"],
        )

    run_id = uuid.uuid4().hex
    tag = f"custom:{params['strategy']}"
    results = execute_legs(kite, legs, underlying, tag, mode=params["mode"])
    if not results or len(results) != len(legs) or not all(r["status"] in ("live", "paper") for r in results):
        raise CustomRunError(
            "Order placement failed; any filled legs were unwound. Check the log and broker.", 502,
        )

    credit_per_unit, credit_rupees, entry_premium_source = calculate_entry_cashflow(
        legs, results, prices,
    )
    stop_loss_basis_source = "quote estimate"
    try:
        if managed and credit_per_unit > 0:
            stop = {
                "credit_rupees": credit_rupees,
                "max_loss_rupees": None,
                "stop_loss_rupees": (
                    credit_rupees * config.DYN_STRADDLE_RUN_STOP_PCT_OF_CREDIT / 100
                ),
                "stop_basis": "run backstop",
                "stop_summary": f"{config.DYN_STRADDLE_SL_PCT:g}% per leg",
            }
            stop_loss_basis_source = entry_premium_source
        elif details.get("net_premium") == "debit" and credit_per_unit < 0:
            stop = plan_debit_stop_loss(
                -credit_per_unit, width, qty,
                params["stop_loss_pct"], params["stop_loss_rupees"],
            )
            stop_loss_basis_source = entry_premium_source
        elif details.get("net_premium") != "debit" and credit_per_unit > 0:
            stop = plan_stop_loss(
                credit_per_unit, width - credit_per_unit, qty,
                params["stop_loss_pct"], params["stop_loss_rupees"],
            )
            stop_loss_basis_source = entry_premium_source
        else:
            logging.warning(
                "Custom strategy %s fills changed the expected premium direction; "
                "retaining the quote-based stop basis.",
                params["strategy"],
            )
    except CustomRunError as error:
        logging.warning(
            "Could not recalculate custom strategy stop from fills; retaining "
            "the quote-based stop basis: %s", error,
        )
    stop["credit_rupees"] = credit_rupees

    run = {
        "id": run_id,
        "strategy": params["strategy"],
        "underlying": underlying,
        "mode": params["mode"],
        "status": "open",
        "entry_ts": time.time(),
        "spot_at_entry": spot,
        "lots": params["lots"],
        "lot_size": lot_size,
        "qty": qty,
        "wing_points": params["wing_points"],
        "entry_credit_per_unit": credit_per_unit,
        "entry_premium_source": entry_premium_source,
        "stop_loss_basis_source": stop_loss_basis_source,
        "stop_loss_input_pct": params["stop_loss_pct"],
        "stop_loss_input_rupees": params["stop_loss_rupees"],
        **stop,
        **details,
    }
    if managed:
        run["point_scale"] = point_scale
        run["stop_loss_input_pct"] = run["stop_loss_input_rupees"] = None
        run["state"] = straddle_adjust.new_state(run["entry_ts"], spot)

    def on_close(summary):
        if managed:
            straddle_adjust.notify_closed(run_id, summary)
        custom_runs.close_run(run_id, summary)

    custom_runs.add_run(run)
    registered = monitor.register_strategy_fill(
        underlying, legs, results, lot_size,
        strategy_id=run_id,
        stop_loss_rupees=stop["stop_loss_rupees"],
        stop_loss_pct=None if managed else params["stop_loss_pct"],
        on_close=on_close,
        mode=params["mode"],
        managed=managed,
        reentry_waiting=managed,
    )
    if not registered:
        custom_runs.update_run(run_id, status="unmonitored")
        send_alert(
            f"CRITICAL: custom {underlying} strategy filled but could not be "
            "registered for stop-loss monitoring. Check Kite immediately."
        )
        raise CustomRunError(
            "Filled but could not be registered for monitoring. Check Kite immediately.", 500,
        )
    if managed:
        _start_straddle_engine(kite, monitor, run, legs, chain, expiry)
        run = next((r for r in custom_runs.list_runs() if r["id"] == run_id), run)
    logging.info("Custom run %s started: %s", run_id, run)
    return run


def _start_straddle_engine(kite, monitor, run, legs, chain, expiry):
    """Record the filled legs in the run's state (entry prices come from the
    position monitor, i.e. the actual fills) and start its adjustment thread."""
    state = run["state"]
    held = (monitor.get_strategy_legs(run["id"]) or {}).get("legs", {})
    detail = {d["symbol"]: d for d in run["legs"]}
    for leg in legs:
        info = held.get(leg["instrument_token"])
        if info is None or not info.get("entry_price"):
            continue
        straddle_adjust.add_leg(
            state, detail[leg["symbol"]]["option_type"], detail[leg["symbol"]]["strike"],
            leg["symbol"], leg["instrument_token"], leg["qty"], info["entry_price"],
            "initial", run["entry_ts"],
        )
    point_scale_note = (
        f" (SENSEX point bands scaled {run['point_scale']:.3f}x vs NIFTY)"
        if run["underlying"] == "SENSEX" else ""
    )
    straddle_adjust.log_line(
        state, run["entry_ts"],
        f"Entered short {run['atm_strike']} straddle{point_scale_note}: "
        + ", ".join(f"{l['side']} @ {l['entry_price']:g} (SL {l['sl_price']:g})" for l in state["legs"]),
    )
    custom_runs.update_run(run["id"], state=state)
    straddle_adjust.start_engine(
        kite, monitor, run["id"], run["underlying"], run["mode"], run["qty"],
        run["lot_size"], expiry, chain, state,
        point_scale=run.get("point_scale", 1.0),
        run_stop_loss_rupees=run["stop_loss_rupees"],
    )
