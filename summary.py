"""
End-of-day summary sent to Telegram - the fastest way to check how the day
went without SSHing into the server or opening the CSV ledger yourself.
Call send_daily_summary() once, right before the main loop exits.
"""
import csv
import datetime
from alerts import send_alert
from trade_ledger import LEDGER_FILE


def send_daily_summary(risk_manager):
    today = datetime.date.today().isoformat()
    trades_today = []

    try:
        with open(LEDGER_FILE) as f:
            trades_today = [row for row in csv.DictReader(f) if row["timestamp"].startswith(today)]
    except FileNotFoundError:
        pass

    filled = [t for t in trades_today if t["status"] in ("live", "paper")]
    failed = [t for t in trades_today if t["status"] == "error"]

    summary = (
        f"Daily summary {today}\n"
        f"Orders attempted: {len(trades_today)}\n"
        f"Filled: {len(filled)}\n"
        f"Failed/unwound: {len(failed)}\n"
        f"Daily P&L: {risk_manager.daily_pnl}\n"
        f"Open positions at close: {risk_manager.open_positions}\n"
        f"Reminder: cross-check fills against Kite's own Tradebook, not just this ledger."
    )
    send_alert(summary)
