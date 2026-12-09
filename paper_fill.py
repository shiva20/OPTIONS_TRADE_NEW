"""Paper-mode execution that mirrors a live market order as closely as the
public data allows: fills walk the real order book (no LTP fills) and
realised P&L is reduced by Kite's own estimated charges."""
import logging


def _levels(depth, side):
    levels = []
    for level in depth.get(side) or []:
        price, quantity = level.get("price"), level.get("quantity")
        if price and quantity and price > 0 and quantity > 0:
            levels.append((float(price), int(quantity)))
    return levels


def simulate_market_fill(kite, leg):
    """Fill a market order against the current book: BUY lifts asks, SELL
    hits bids, level by level. Unfilled quantity mirrors a live partial."""
    exchange = leg.get("exchange", "NFO")
    key = f"{exchange}:{leg['symbol']}"
    try:
        depth = kite.quote([key])[key]["depth"]
        levels = _levels(depth, "sell" if leg["side"] == "BUY" else "buy")
    except Exception as e:
        logging.error("[PAPER] No order book for %s; order not filled: %s", key, e)
        return {"status": "error", "error": f"paper order book unavailable: {e}"}

    remaining, cost = leg["qty"], 0.0
    for price, quantity in levels:
        take = min(remaining, quantity)
        cost += take * price
        remaining -= take
        if not remaining:
            break
    filled = leg["qty"] - remaining
    if not filled:
        return {"status": "error", "error": "paper order book empty", "filled_quantity": 0}

    average = round(cost / filled, 2)
    result = {
        "status": "paper" if not remaining else "partial",
        "average_price": average,
        "filled_quantity": filled,
        "leg": leg,
    }
    if remaining:
        result["error"] = f"paper book only had {filled} of {leg['qty']}"
    logging.info("[PAPER] Simulated %s %s: %s @ %s", leg["side"], leg["symbol"], filled, average)
    return result


def round_trip_charges(kite, leg_symbol, exchange, long_leg, qty, entry_price, exit_price):
    """Kite's virtual-contract-note charges for one entry plus one exit.
    Returns 0 with a warning if the estimate is unavailable."""
    entry_side, exit_side = ("BUY", "SELL") if long_leg else ("SELL", "BUY")
    requests = [
        {
            "order_id": f"paper-{phase}", "exchange": exchange,
            "tradingsymbol": leg_symbol, "transaction_type": side,
            "variety": "regular", "product": "NRML", "order_type": "MARKET",
            "quantity": qty, "average_price": price,
        }
        for phase, side, price in (
            ("entry", entry_side, entry_price), ("exit", exit_side, exit_price),
        )
    ]
    try:
        response = kite.get_virtual_contract_note(requests)
        return sum(float(order["charges"]["total"]) for order in response)
    except Exception as e:
        logging.warning("[PAPER] Charge estimate unavailable for %s: %s", leg_symbol, e)
        return 0.0
