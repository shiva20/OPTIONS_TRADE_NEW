"""
Lightweight alerting so risk events don't depend on someone watching a
console. Uses Telegram (free, a few minutes to set up via @BotFather) - set
TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID as environment variables. Falls back
to console + log output only if not configured, so this is safe to leave
unconfigured while you're testing.
"""
import logging
import threading
from collections import deque
from datetime import datetime
import requests
import config

_dashboard_alert_lock = threading.Lock()
_dashboard_alerts = deque(maxlen=200)
_dashboard_alert_id = 0


def publish_dashboard_alert(message, action=None, symbol=None):
    """Queue a structured alert for the local dashboard without placing orders."""
    global _dashboard_alert_id
    with _dashboard_alert_lock:
        _dashboard_alert_id += 1
        alert = {
            "id": _dashboard_alert_id,
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "message": message,
            "action": action,
            "symbol": symbol,
        }
        _dashboard_alerts.append(alert)
        return alert


def dashboard_alerts_after(alert_id=0):
    with _dashboard_alert_lock:
        alerts = [alert for alert in _dashboard_alerts if alert["id"] > alert_id]
        latest_id = _dashboard_alerts[-1]["id"] if _dashboard_alerts else 0
    return {"alerts": alerts, "latest_id": latest_id}


def send_alert(message):
    logging.warning(f"ALERT: {message}")
    print(f"ALERT: {message}")

    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return  # alerting not configured - console/log only

    try:
        url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(
            url,
            data={"chat_id": config.TELEGRAM_CHAT_ID, "text": message},
            timeout=5,
        )
    except Exception as e:
        logging.error(f"Failed to send Telegram alert: {e}")
