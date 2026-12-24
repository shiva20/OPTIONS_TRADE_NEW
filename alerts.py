"""
Lightweight alerting so risk events don't depend on someone watching a
console. Uses Telegram (free, a few minutes to set up via @BotFather) - set
TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID as environment variables. Falls back
to console + log output only if not configured, so this is safe to leave
unconfigured while you're testing.
"""
import logging
import requests
import config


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
