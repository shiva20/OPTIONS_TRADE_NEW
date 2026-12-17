"""
Main loop. Run during market hours (9:15-15:30 IST) on a server with a
static, whitelisted IP (see README - this is mandatory under current SEBI/
NSE rules regardless of how few orders you place).
"""
import time
import datetime
import json
import logging
import threading
from requests.exceptions import ConnectionError, Timeout

import config
import risk_settings
from auth import get_kite_session
from data_feed import (
    get_india_vix, get_historical, get_lot_size, get_nearest_expiry,
    get_option_chain, get_vix_percentile, get_instrument_token,
)
from regime_classifier import (
    completed_daily_regime_details,
    classify_15minute_confirmation,
    resample_intraday_candles,
    completed_intraday_candles,
    compute_adx,
    resolve_entry_regime,
    select_directional_strategy,
)
from strategies import STRATEGY_MAP
from risk_manager import RiskManager
from order_execution import execute_legs
from ws_monitor import PositionMonitor, write_empty_positions_snapshot
from alerts import send_alert
from summary import send_daily_summary

STATUS_SNAPSHOT_FILE = "bot_status.json"


def market_now():
    return datetime.datetime.now(config.MARKET_TIMEZONE)


def entry_signal(kite, underlying, instrument_token, vix_percentile, now, source):
    """Fetch only enabled timeframes; use their ADX for strategy selection."""
    daily_regime = confirmation = None
    adx = None
    if vix_percentile >= config.IV_RANK_HIGH:
        enabled = risk_settings.get("RUN_VOLATILE_STRATEGY") == "yes"
        label = f"source={source}, volatile strategy={'enabled' if enabled else 'disabled'}"
        logging.info(
            f"{underlying}: {label}, VIX percentile={vix_percentile:.1f}; "
            + ("selected=volatile." if enabled else "volatile, entry skipped.")
        )
        return "volatile" if enabled else None, None, label

    if source in ("daily", "both"):
        daily_details = completed_daily_regime_details(
            get_historical(kite, instrument_token=instrument_token),
            vix_percentile, now=now,
        )
        daily_regime = daily_details["regime"]
        if daily_regime is not None:
            adx = daily_details["adx"]
            logging.info(
                f"{underlying}: daily signal candle={daily_details['candle_date']}, "
                f"close={daily_details['close']:.2f}, "
                f"MA20={daily_details['ma20']:.2f}, MA50={daily_details['ma50']:.2f}, "
                f"ADX={adx:.2f} (threshold={config.ADX_TREND_THRESHOLD}), "
                f"VIX percentile={vix_percentile:.1f}; "
                f"regime={daily_regime} because {daily_details['reason']}."
            )
        else:
            logging.info(f"{underlying}: daily signal unavailable; {daily_details['reason']}.")

    intraday_minutes = int(risk_settings.get("INTRADAY_REGIME_MINUTES"))
    if source in ("15minute", "both"):
        intraday_candles = get_historical(
            kite, instrument_token=instrument_token, interval="15minute", days=30,
        )
        confirmation = classify_15minute_confirmation(
            intraday_candles, now=now, minutes=intraday_minutes
        )
        if source == "15minute" and confirmation is not None:
            adx = compute_adx(resample_intraday_candles(
                intraday_candles, intraday_minutes, now=now
            ))

    regime = resolve_entry_regime(daily_regime, confirmation, source=source)
    daily_label = (daily_regime or "unavailable") if source != "15minute" else "disabled"
    intraday_label = (confirmation or "unconfirmed") if source != "daily" else "disabled"
    label = (
        f"source={source}, daily={daily_label}, "
        f"{intraday_minutes}m={intraday_label}"
    )
    logging.info(
        f"{underlying}: regime calculation {label}; "
        + (f"selected={regime}." if regime else "entry skipped.")
    )
    return regime, adx, label


def market_is_open(now=None):
    """Return market-session state in Asia/Kolkata regardless of VPS clock."""
    now = now or market_now()
    if now.tzinfo is None:
        raise ValueError("market_is_open() requires a timezone-aware datetime")
    market_now_value = now.astimezone(config.MARKET_TIMEZONE)
    if market_now_value.weekday() >= 5:
        return False
    market_time = market_now_value.time()
    return datetime.time(9, 15) <= market_time <= datetime.time(15, 30)


def _write_status_snapshot(
    risk, opening_vix, current_vix, regimes, phase="trading"
):
    """Dumps the bot's current high-level state to a small JSON file, so the
    dashboard can show what the trading worker is doing without sharing its
    mutable objects. Best-effort - a failed write here should never interrupt
    the actual trading loop."""
    try:
        with open(STATUS_SNAPSHOT_FILE, "w") as f:
            json.dump({
                "mode": config.MODE,
                "opening_vix": opening_vix,
                "current_vix": current_vix,
                "regimes": regimes,
                "daily_pnl": risk.daily_pnl,
                "open_positions": risk.open_positions,
                "phase": phase,
                "updated_at": market_now().isoformat(timespec="seconds"),
            }, f)
    except Exception:
        pass  # dashboard visibility is a nice-to-have, not worth crashing the bot over


def _automatic_entry_block_reason():
    if risk_settings.automatic_entries_paused():
        return "automatic entries are paused"
    if config.MODE != "live":
        return None
    reconciliation = risk_settings.broker_reconciliation_state()
    if reconciliation.get("status") == "matched":
        return None
    try:
        risk_settings.set_automatic_entries_paused(True)
    except OSError:
        logging.exception("Could not persist automatic-entry pause")
        return "broker state is unverified and the automatic-entry pause could not be saved"
    return reconciliation.get("message") or "broker state is unverified"


def run_trading_day(kite, kite_monitor):
    """Run one market session using already-authenticated Kite clients."""
    risk = RiskManager()
    opening_vix = get_india_vix(kite)
    index_tokens = {
        underlying: get_instrument_token(
            kite, meta["index_exchange"], meta["index_symbol"]
        )
        for underlying, meta in config.UNDERLYINGS.items()
    }

    send_alert(f"Bot starting in {config.MODE.upper()} mode. Opening India VIX: {opening_vix}")

    position_monitor = PositionMonitor(
        config.KITE_API_KEY, kite_monitor.access_token, kite_monitor, risk
    )
    position_monitor.start()
    square_off_started = False
    exit_deadline_alerted = False
    current_vix = opening_vix
    vix_feed_failed = False

    while market_is_open():
        now = market_now()

        if now.time() >= config.INTRADAY_SQUARE_OFF_AT:
            if not square_off_started:
                square_off_started = True
                send_alert(
                    "Intraday square-off started. No new entries will be "
                    "placed; all open strategies are being closed."
                )

            remaining = position_monitor.square_off_all()
            _write_status_snapshot(
                risk, opening_vix, current_vix, regimes={},
                phase="square-off" if remaining else "flat",
            )

            if (
                remaining
                and now.time() >= config.INTRADAY_EXIT_DEADLINE
                and not exit_deadline_alerted
            ):
                exit_deadline_alerted = True
                send_alert(
                    f"CRITICAL: {remaining} strategy/strategies remain open "
                    f"after {config.INTRADAY_EXIT_DEADLINE.strftime('%H:%M')} IST. "
                    "Check Kite immediately."
                )
            time.sleep(30)
            continue

        try:
            current_vix = get_india_vix(kite)
        except (ConnectionError, Timeout) as error:
            logging.warning("VIX quote unavailable; pausing entries and retrying: %s", error)
            if not vix_feed_failed:
                send_alert(
                    "VIX quote connection failed. New entries paused; retrying "
                    "in 30 seconds. Position monitor remains running, but "
                    "protection depends on price-feed connectivity."
                )
            vix_feed_failed = True
            _write_status_snapshot(
                risk, opening_vix, current_vix, regimes={},
                phase="waiting-for-vix",
            )
            time.sleep(30)
            continue
        if vix_feed_failed:
            send_alert("VIX quotes restored. Normal entry checks resumed.")
            vix_feed_failed = False

        pause_reason = _automatic_entry_block_reason()
        if pause_reason:
            logging.info("Automatic entries paused (%s); open-position management remains active.", pause_reason)
            _write_status_snapshot(
                risk, opening_vix, current_vix,
                regimes={u: f"automatic entries paused ({pause_reason})" for u in config.UNDERLYINGS},
                phase="automatic-entries-paused",
            )
            time.sleep(30)
            continue

        if not risk.can_trade(current_vix, opening_vix):
            cooldown_rem = getattr(risk, "entry_cooldown_seconds_remaining", lambda **kwargs: 0)(now=now)
            is_cooldown = isinstance(cooldown_rem, (int, float)) and cooldown_rem > 0
            open_pos = getattr(risk, "open_positions", 0)
            is_open = isinstance(open_pos, (int, float)) and open_pos > 0
            if risk_settings.get("REQUIRE_FLAT_BEFORE_ENTRY") == "yes" and is_open:
                reason = "waiting for open strategy to close"
            elif is_cooldown:
                mins = int(cooldown_rem // 60) + (1 if cooldown_rem % 60 else 0)
                reason = f"entry cooldown active ({mins}m remaining)"
            else:
                reason = "risk limit reached"
            regimes = {u: f"entry paused ({reason})" for u in config.UNDERLYINGS}
            _write_status_snapshot(risk, opening_vix, current_vix, regimes=regimes)
            time.sleep(30)
            continue

        vix_percentile = get_vix_percentile(kite)

        regimes = {}
        for underlying, meta in config.UNDERLYINGS.items():
            pause_reason = _automatic_entry_block_reason()
            if pause_reason:
                regimes[underlying] = f"automatic entries paused ({pause_reason})"
                break
            # The previous underlying may have consumed the remaining risk
            # capacity during this same loop cycle.
            if not risk.can_trade(current_vix, opening_vix):
                break

            lot_size = get_lot_size(kite, underlying)
            source = risk_settings.get("ENTRY_REGIME_SOURCE")
            entry_regime, adx, signal_label = entry_signal(
                kite, underlying, index_tokens[underlying], vix_percentile, now, source,
            )
            if entry_regime is None:
                regimes[underlying] = f"{signal_label} (skipped)"
                continue

            strategy = select_directional_strategy(
                entry_regime, adx, vix_percentile,
            )
            lots = risk_settings.get("LOTS_PER_STRATEGY")
            message = (
                f"{underlying}: {signal_label}; "
                f"strategy={strategy}, lot size={lot_size}, lots per leg={lots}."
            )
            logging.info(message)
            print(message)
            regimes[underlying] = f"{strategy} ({signal_label})"

            if not risk.check_day_direction(kite, underlying, strategy):
                regimes[underlying] = f"{strategy} (day direction mismatch; see logs)"
                continue

            expiry = get_nearest_expiry(kite, underlying)
            option_chain = get_option_chain(kite, underlying, expiry)
            legs = STRATEGY_MAP[strategy](
                kite, underlying, option_chain, lot_size * lots
            )
            token_by_symbol = {
                inst["tradingsymbol"]: inst["instrument_token"]
                for inst in option_chain
            }
            for leg in legs:
                leg["instrument_token"] = token_by_symbol[leg["symbol"]]
                leg["exchange"] = meta["option_exchange"]

            if not risk.validate_order_legs(legs, lot_size, underlying):
                continue
            if position_monitor.has_token_overlap(legs):
                send_alert(
                    f"{underlying}: proposed strategy overlaps an already-open "
                    "contract and was skipped to keep strategy P&L separable."
                )
                continue

            if config.MODE == "live":
                if not risk.check_margin(kite, legs):
                    send_alert(f"{underlying}: insufficient margin for proposed trade - skipped.")
                    continue

            if not risk.check_trade_economics(kite, legs, option_chain, underlying):
                regimes[underlying] = f"{strategy} (trade economics rejected; see logs)"
                continue
            if not risk.can_trade(current_vix, opening_vix):
                logging.info("%s: risk gate changed during entry checks; entry skipped.", underlying)
                continue

            pause_reason = _automatic_entry_block_reason()
            if pause_reason:
                logging.info(
                    "%s: automatic entries paused during order checks (%s); entry skipped.",
                    underlying, pause_reason,
                )
                regimes[underlying] = f"automatic entries paused ({pause_reason})"
                continue

            results = execute_legs(kite, legs, underlying, strategy)
            if results and all(r["status"] in ("live", "paper") for r in results):
                registered = position_monitor.register_strategy_fill(
                    underlying, legs, results, lot_size, entry_time=now
                )
                if not registered:
                    send_alert(
                        f"CRITICAL: {underlying} filled strategy could not be "
                        "registered for monitoring. Check Kite immediately."
                    )

        _write_status_snapshot(risk, opening_vix, current_vix, regimes)
        seconds_to_square_off = (
            datetime.datetime.combine(now.date(), config.INTRADAY_SQUARE_OFF_AT,
                                      tzinfo=config.MARKET_TIMEZONE)
            - market_now()
        ).total_seconds()
        time.sleep(max(1, min(300, seconds_to_square_off)))

    remaining = position_monitor.square_off_all()
    if remaining:
        send_alert(
            f"CRITICAL: market session ended with {remaining} strategy/strategies "
            "still open. Check Kite immediately."
        )
    position_monitor.stop()

    send_daily_summary(risk)
    send_alert("Market closed. Trading worker finished; dashboard remains online.")


def _trading_service(initial_kite, initial_kite_monitor):
    """Keep the trading worker available for each market day while the
    dashboard server remains alive."""
    kite = initial_kite
    kite_monitor = initial_kite_monitor
    last_run_date = None

    while True:
        today = market_now().date()
        if market_is_open() and last_run_date != today:
            if kite is None or kite_monitor is None:
                try:
                    kite = get_kite_session()
                    kite_monitor = get_kite_session()
                    import dashboard
                    dashboard.set_kite_session(kite)
                except Exception as e:
                    logging.exception("Kite login failed")
                    send_alert(f"Kite login failed: {e}. Retrying in 60 seconds.")
                    time.sleep(60)
                    continue
            try:
                run_trading_day(kite, kite_monitor)
                last_run_date = today
                # Kite access tokens expire daily. Force validation/login
                # before the next market session rather than reusing them.
                kite = None
                kite_monitor = None
            except Exception as e:
                logging.exception("Trading worker failed")
                # Restarting with empty in-memory risk state could duplicate
                # positions. Keep the dashboard alive, but halt entries for
                # the rest of this session and require operator inspection.
                last_run_date = today
                send_alert(
                    f"Trading worker failed: {e}. Trading is halted for today; "
                    "the dashboard remains online. Check Kite and the logs."
                )
        time.sleep(30)


def main():
    # Login happens before either service starts, so an expired token produces
    # one clear terminal prompt instead of competing prompts from two processes.
    kite = get_kite_session()
    kite_monitor = get_kite_session()
    write_empty_positions_snapshot(reason="server restarted; waiting for trading worker")

    import dashboard
    dashboard.set_kite_session(kite)

    worker = threading.Thread(
        target=_trading_service,
        args=(kite, kite_monitor),
        name="trading-service",
        daemon=True,
    )
    worker.start()

    import uvicorn
    print(f"Dashboard available at http://127.0.0.1:{config.DASHBOARD_PORT}")
    uvicorn.run(
        dashboard.app, host="127.0.0.1", port=config.DASHBOARD_PORT
    )


if __name__ == "__main__":
    main()
