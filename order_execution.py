"""
Wraps Kite order placement with logging, SEBI-required tagging, and a paper
mode that logs what WOULD have been sent without touching your real account.

Also handles the highest-risk failure mode in multi-leg option strategies:
one leg fills and the next is rejected (bad symbol, insufficient margin,
a rate-limit hit), leaving you holding an unintended naked position instead
of the spread you meant to open. execute_legs() unwinds automatically if
that happens.

Every attempted order - filled, paper, failed, or unwound - is written to
trades.csv via trade_ledger.log_trade(), which is the file to check for a
clean, structured "what did the bot do" view (see README).
"""
import hashlib
import logging
import threading
import time
from logging.handlers import RotatingFileHandler

import config
from alerts import send_alert
from paper_fill import simulate_market_fill
from trade_ledger import log_trade

_entry_batch_lock = threading.Lock()
_entry_batches_in_flight = 0


def entry_batch_in_flight():
    with _entry_batch_lock:
        return _entry_batches_in_flight > 0


def _kite_order_tag(tag):
    tag = str(tag or "algo1")
    if len(tag) <= 20:
        return tag
    digest = hashlib.sha256(tag.encode("utf-8")).hexdigest()[:6]
    return f"{tag[:13]}-{digest}"


handler = RotatingFileHandler("trades.log", maxBytes=5_000_000, backupCount=5)
logging.basicConfig(
    handlers=[handler],
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


def place_order_leg(kite, leg, tag="algo1", mode=None):
    """mode overrides config.MODE for one order ("paper" or "live"), so a
    strategy family can run in a different mode from the rest of the bot."""
    if (mode or config.MODE) == "paper":
        logging.info(f"[PAPER] Simulating market order: {leg}")
        result = simulate_market_fill(kite, leg)
        print(f"[PAPER] {leg} -> {result['status']} @ {result.get('average_price')}")
        return result

    try:
        tag = _kite_order_tag(tag)
        order_id = kite.place_order(
            variety=kite.VARIETY_REGULAR,
            exchange=leg.get("exchange", "NFO"),
            tradingsymbol=leg["symbol"],
            transaction_type=(
                kite.TRANSACTION_TYPE_BUY if leg["side"] == "BUY"
                else kite.TRANSACTION_TYPE_SELL
            ),
            quantity=leg["qty"],
            order_type=kite.ORDER_TYPE_MARKET,
            product=kite.PRODUCT_NRML,
            market_protection=-1,
            tag=tag,  # order tagging is part of SEBI's algo traceability rules
        )
        fill = _wait_for_fill(kite, order_id)
        if fill["status"] != "live":
            logging.error(f"Order did not fill: {order_id} - {leg} - {fill['error']}")
            return fill
        logging.info(
            f"[LIVE] Order filled: {order_id} at {fill.get('average_price')} - {leg}"
        )
        return fill
    except Exception as e:
        logging.error(f"Order failed: {leg} - {e}")
        return {"status": "error", "error": str(e)}


def _wait_for_fill(kite, order_id):
    """Wait until Kite reports a terminal status.

    place_order() returning an ID means only that the broker accepted the
    request, not that the exchange filled it. A leg is safe to build on or
    account for only after its status is COMPLETE.
    """
    deadline = time.monotonic() + config.ORDER_FILL_TIMEOUT_SECONDS
    last_status = "UNKNOWN"
    last_filled_quantity = 0
    last_average_price = None

    while time.monotonic() < deadline:
        try:
            history = kite.order_history(order_id)
        except Exception as e:
            logging.warning(f"Order-status read failed for {order_id}; retrying: {e}")
            time.sleep(config.ORDER_STATUS_POLL_SECONDS)
            continue
        if not history:
            time.sleep(config.ORDER_STATUS_POLL_SECONDS)
            continue

        latest = history[-1]
        last_status = latest.get("status", "UNKNOWN")
        last_filled_quantity = max(
            last_filled_quantity, latest.get("filled_quantity") or 0
        )
        last_average_price = latest.get("average_price") or last_average_price
        if last_status == "COMPLETE":
            return {
                "status": "live",
                "order_id": order_id,
                "average_price": latest.get("average_price"),
                "filled_quantity": latest.get("filled_quantity"),
            }
        if last_status in {"REJECTED", "CANCELLED"}:
            reason = latest.get("status_message") or latest.get("status_message_raw") or last_status
            filled_quantity = latest.get("filled_quantity") or last_filled_quantity
            return {
                "status": "partial" if filled_quantity else "error",
                "order_id": order_id,
                "error": reason,
                "average_price": latest.get("average_price"),
                "filled_quantity": filled_quantity,
            }
        time.sleep(config.ORDER_STATUS_POLL_SECONDS)

    try:
        kite.cancel_order(variety=kite.VARIETY_REGULAR, order_id=order_id)
    except Exception as e:
        logging.error(f"Timed-out order {order_id} could not be cancelled: {e}")

    # Confirm the cancellation rather than returning while the order could
    # still fill at the exchange.
    cancel_deadline = time.monotonic() + config.ORDER_CANCEL_CONFIRM_TIMEOUT_SECONDS
    while time.monotonic() < cancel_deadline:
        try:
            history = kite.order_history(order_id)
        except Exception as e:
            logging.warning(f"Cancellation-status read failed for {order_id}: {e}")
            time.sleep(config.ORDER_STATUS_POLL_SECONDS)
            continue
        if not history:
            time.sleep(config.ORDER_STATUS_POLL_SECONDS)
            continue
        latest = history[-1]
        last_status = latest.get("status", last_status)
        last_filled_quantity = max(
            last_filled_quantity, latest.get("filled_quantity") or 0
        )
        last_average_price = latest.get("average_price") or last_average_price
        if last_status == "COMPLETE":
            return {
                "status": "live",
                "order_id": order_id,
                "average_price": last_average_price,
                "filled_quantity": last_filled_quantity,
            }
        if last_status in {"CANCELLED", "REJECTED"}:
            return {
                "status": "partial" if last_filled_quantity else "error",
                "order_id": order_id,
                "error": f"Order {last_status.lower()} after fill timeout",
                "average_price": last_average_price,
                "filled_quantity": last_filled_quantity,
            }
        time.sleep(config.ORDER_STATUS_POLL_SECONDS)

    if last_filled_quantity:
        return {
            "status": "partial",
            "order_id": order_id,
            "error": "Cancellation could not be confirmed after a partial fill",
            "average_price": last_average_price,
            "filled_quantity": last_filled_quantity,
        }
    send_alert(
        f"CRITICAL: order {order_id} is in an unknown state after fill and "
        "cancellation timeouts. Check Kite immediately."
    )
    return {
        "status": "unknown",
        "order_id": order_id,
        "error": f"Order state unknown after cancellation (last status: {last_status})",
    }


def execute_legs(kite, legs, underlying, regime, tag=None, mode=None):
    """Places every leg of a strategy in sequence, logging each attempt to
    trades.csv. If any leg fails after earlier legs already filled,
    immediately unwinds those filled legs rather than leaving a naked
    position sitting in your account unmonitored by the strategy that was
    supposed to manage it."""
    global _entry_batches_in_flight
    with _entry_batch_lock:
        _entry_batches_in_flight += 1
    try:
        return _execute_legs(kite, legs, underlying, regime, tag, mode)
    finally:
        with _entry_batch_lock:
            _entry_batches_in_flight -= 1


def _execute_legs(kite, legs, underlying, regime, tag=None, mode=None):
    tag = tag or f"{underlying}-{regime}"
    mode = mode or config.MODE
    results = []
    filled_legs = []

    for leg in legs:
        result = place_order_leg(kite, leg, tag, mode=mode)
        log_trade(mode, underlying, regime, leg, result)
        results.append(result)

        if result["status"] in ("live", "paper"):
            filled_legs.append(leg)
        else:
            if result.get("filled_quantity"):
                filled_legs.append({**leg, "qty": result["filled_quantity"]})
            if filled_legs:
                logging.error(
                    f"Leg failed mid-strategy ({leg}) - unwinding "
                    f"{len(filled_legs)} already-filled leg(s)."
                )
                _unwind(kite, filled_legs, underlying, tag, mode)
            break

    return results


def _unwind(kite, filled_legs, underlying, tag, mode):
    # Buy back short legs before selling long hedges.
    for leg in sorted(filled_legs, key=lambda item: item["side"] != "SELL"):
        reverse_side = "SELL" if leg["side"] == "BUY" else "BUY"
        remaining = leg["qty"]
        last_result = None
        for _ in range(config.UNWIND_RETRY_ATTEMPTS):
            reverse_leg = {
                "symbol": leg["symbol"],
                "side": reverse_side,
                "qty": remaining,
                "exchange": leg.get("exchange", "NFO"),
            }
            last_result = place_order_leg(kite, reverse_leg, tag=f"{tag}-unwind", mode=mode)
            log_trade(mode, underlying, "unwind", reverse_leg, last_result)
            if last_result["status"] in ("live", "paper"):
                remaining = 0
                break
            filled = min(remaining, last_result.get("filled_quantity") or 0)
            remaining -= filled
            if (
                remaining == 0
                or last_result["status"] in {"error", "unknown"}
            ):
                break
            time.sleep(config.ORDER_STATUS_POLL_SECONDS)
        if remaining:
            send_alert(
                f"CRITICAL: unwind failed for {reverse_leg['symbol']} "
                f"with {remaining} quantity still open "
                f"({last_result.get('error', last_result['status'])}). "
                "Check Kite immediately."
            )
