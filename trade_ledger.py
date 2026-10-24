"""
Structured, append-only record of every order the bot has attempted - the
file to open when you want to see "what did the bot actually do today"
without wading through the general application log.

This is deliberately separate from Zerodha's own tradebook (Kite app's
Orders tab, or Console > Reports > Tradebook at console.zerodha.com): that's
the broker's ground truth for what actually filled, and is what you should
trust for anything P&L-related. This ledger additionally captures paper-mode
trades and orders the bot attempted but that failed or got unwound, which
Zerodha's own records won't show since they never reached the exchange.
"""
import csv
import os
import datetime
import threading

LEDGER_FILE = "trades.csv"
FIELDS = [
    "timestamp", "mode", "underlying", "regime",
    "symbol", "side", "qty", "status", "order_id_or_error",
    "price", "pnl",
]

# The monitor thread and the main strategy loop can both log a trade at
# nearly the same moment - this keeps two concurrent writes from interleaving
# into a corrupted CSV row.
_lock = threading.Lock()
_migration_checked = False  # only worth checking once per process, not on every log_trade() call


def _migrate_if_needed(path):
    """If trades.csv already exists from before a schema change (e.g. the
    price/pnl columns being added), its header stays whatever it was when
    the file was first created - log_trade() only ever writes a header on a
    brand new file. Left alone, new rows would silently gain extra
    unlabeled columns while the header stays stale. This rewrites the file
    in place with the current header, preserving every existing row (older
    rows just get blank values for any column that's new)."""
    if not os.path.exists(path):
        return

    with open(path, newline="") as f:
        reader = csv.reader(f)
        try:
            existing_header = next(reader)
        except StopIteration:
            return  # empty file - nothing to migrate

    if existing_header == FIELDS:
        return  # already current

    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))

    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, restval="")
        writer.writeheader()
        writer.writerows(rows)


def log_trade(mode, underlying, regime, leg, result, price=None, pnl=None):
    """price and pnl are optional: entries generally don't know a fill price
    up front (a live market order's exact fill isn't known synchronously,
    and paper entries are priced separately in ws_monitor.py's monitoring
    cache, not here). Exits DO know both - see _square_off() in
    ws_monitor.py and position_monitor.py, which pass the real exit price
    and the realized P&L that triggered the exit. Blank on a row just means
    "not known at log time", not "zero.\""""
    global _migration_checked
    with _lock:
        if not _migration_checked:
            _migrate_if_needed(LEDGER_FILE)
            _migration_checked = True

        is_new = not os.path.exists(LEDGER_FILE)
        with open(LEDGER_FILE, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            if is_new:
                writer.writeheader()
            writer.writerow({
                "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                "mode": mode,
                "underlying": underlying,
                "regime": regime,
                "symbol": leg["symbol"],
                "side": leg["side"],
                "qty": leg["qty"],
                "status": result["status"],
                "order_id_or_error": result.get("order_id") or result.get("error", ""),
                "price": round(price, 2) if price is not None else "",
                "pnl": round(pnl, 2) if pnl is not None else "",
            })
