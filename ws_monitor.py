"""
Real-time position monitoring via Kite's WebSocket ticker (KiteTicker) - the
fast path that replaces REST polling for stop-loss/take-profit checks.
Reacts on every incoming tick instead of waiting for a poll interval, and
doesn't touch Kite's REST rate limits at all once connected.

Design:

- The WebSocket is a PRICE FEED ONLY. It never invents position state.
  refresh_positions() is the one place that reads the broker's actual
  positions (via REST) and updates the local cache + subscriptions - called
  on connect, right after this bot opens or closes a position (see main.py),
  and on a slow periodic timer as a safety net for anything else (a missed
  message, a manual square-off from the Kite app, assignment).

- Every tick recomputes aggregate P&L across every leg in the strategy.
  Stops and targets close the whole spread/condor/straddle, with short legs
  submitted first, rather than independently removing a protective hedge.

- If the WebSocket drops and can't reconnect, real-time protection is gone
  until it's back. The periodic safety timer refreshes broker positions and
  evaluates the same strategy-level P&L from REST prices, so a socket outage
  means slower protection, not zero protection. (Live mode only.)

- In paper mode, there is nothing on the broker to read via REST at all -
  a paper "fill" never reaches Zerodha. register_strategy_fill() registers
  the simulated strategy directly into the same grouped cache and tick
  handler used for live positions, using real quotes for entry prices. This means paper mode gets
  genuine tick-by-tick stop-loss/take-profit checking against live prices,
  not just simulated entries - but it also means paper mode has no REST
  fallback if the WebSocket drops, since there's no broker-side state to
  fall back to. That's an accepted gap for a simulation mode; it would not
  be accepted for live trading, which is why live mode keeps the REST
  safety net described above.
"""
import threading
import logging
import json
import time
import datetime
import uuid
import config
import risk_settings
from kiteconnect import KiteTicker
from alerts import publish_dashboard_alert, send_alert
import order_execution
from order_execution import place_order_leg
from paper_fill import round_trip_charges
from trade_ledger import log_trade
from position_monitor import get_live_positions

POSITIONS_SNAPSHOT_FILE = "positions_snapshot.json"
_SNAPSHOT_WRITE_MIN_INTERVAL = 1.0  # throttle tick-triggered writes to at most once/second


def _option_exchange(underlying, exchange=None):
    return exchange or config.UNDERLYINGS.get(underlying, {}).get("option_exchange", "NFO")


def write_empty_positions_snapshot(reason="no active position monitor"):
    """Replace stale positions left by an earlier process."""
    try:
        with open(POSITIONS_SNAPSHOT_FILE, "w") as f:
            json.dump({
                "mode": config.MODE,
                "updated_at": datetime.datetime.now(
                    config.MARKET_TIMEZONE
                ).isoformat(timespec="seconds"),
                "positions": [],
                "reason": reason,
            }, f)
    except Exception as e:
        logging.error(f"Failed to reset positions snapshot: {e}")


class PositionMonitor:
    def __init__(self, api_key, access_token, kite_rest, risk_manager):
        self.kite_rest = kite_rest          # REST client, used for reconciliation + square-off orders
        self.risk_manager = risk_manager
        self.kws = KiteTicker(api_key, access_token)

        self.lock = threading.Lock()        # guards self.positions / self.subscribed_tokens
        self.positions = {}                 # instrument_token -> {tradingsymbol, quantity, buy_value, sell_value, last_price}
        self.strategies = {}                # strategy_id -> {underlying, tokens, lots}
        self.subscribed_tokens = set()
        # Read-only price feed for the dashboard (custom strategies tab). Kept
        # apart from subscribed_tokens so position reconciliation never
        # unsubscribes a token the dashboard is still watching.
        self.watched_tokens = set()
        self.watched_prices = {}            # instrument_token -> last_price
        self.exits_in_progress = set()       # strategy IDs currently being closed
        self.manual_exit_results = {}
        self._last_reconciliation_issue = None
        self._last_snapshot_write = 0.0

        self._safety_timer = None
        self._stopped = threading.Event()

        self.kws.on_ticks = self._on_ticks
        self.kws.on_connect = self._on_connect
        self.kws.on_close = self._on_close
        self.kws.on_error = self._on_error
        self.kws.on_reconnect = self._on_reconnect
        self.kws.on_noreconnect = self._on_noreconnect

    # --- lifecycle ---

    def start(self):
        # Paper positions are in-memory and cannot survive a process restart.
        # Publish the new process's empty state before ticks/fills arrive so
        # the dashboard never displays an earlier run's positions as current.
        self._write_snapshot()
        self.kws.connect(threaded=True)  # non-blocking - runs the socket on its own thread
        self._schedule_safety_check()
        import dashboard
        dashboard.set_position_monitor(self)

    def stop(self):
        self._stopped.set()
        import dashboard
        dashboard.clear_position_monitor(self)
        if self._safety_timer:
            self._safety_timer.cancel()
        try:
            self.kws.close()
        except Exception:
            pass

    # --- WebSocket callbacks ---

    def _on_connect(self, ws, response):
        logging.info("Position-monitor WebSocket connected.")
        self.refresh_positions()
        # Paper fills can be registered while KiteTicker is still connecting.
        # Their first subscribe() attempt then fails because no WebSocket
        # transport exists yet. Always subscribe every tracked token here so
        # those positions begin receiving ticks as soon as the socket is ready.
        with self.lock:
            tracked_tokens = set(self.positions)
            watched = set(self.watched_tokens)
        self._subscribe_tokens(tracked_tokens)
        self._subscribe_watched(watched)

    def _strategy_mode(self, strategy):
        """Paper or live for one strategy; defaults to the bot-wide MODE."""
        return (strategy or {}).get("mode") or config.MODE

    def _any_live(self):
        with self.lock:
            return config.MODE == "live" or any(
                self._strategy_mode(s) == "live" for s in self.strategies.values()
            )

    def _on_close(self, ws, code, reason):
        logging.warning(f"Position-monitor WebSocket closed: {code} {reason}")

    def _on_error(self, ws, code, reason):
        logging.error(f"Position-monitor WebSocket error: {code} {reason}")

    def _on_reconnect(self, ws, attempts_count):
        fallback_note = "relying on the REST fallback until it's back" if self._any_live() else "no fallback in paper mode - stop-loss/take-profit checks are paused until it's back"
        send_alert(f"Position-monitor WebSocket reconnecting (attempt {attempts_count}) - {fallback_note}.")

    def _on_noreconnect(self, ws):
        if self._any_live():
            send_alert("Position-monitor WebSocket gave up reconnecting. Real-time protection is DOWN - REST fallback only. Check the server.")
        else:
            send_alert("Position-monitor WebSocket gave up reconnecting. Paper-mode stop-loss/take-profit checking is DOWN with no fallback. Check the server.")

    def _on_ticks(self, ws, ticks):
        strategy_ids = set()
        prices_updated = False
        with self.lock:
            for tick in ticks:
                price = tick.get("last_price")
                token = tick.get("instrument_token")
                if price is not None and token in self.watched_tokens:
                    self.watched_prices[token] = price
                pos = self.positions.get(token)
                if price is None or pos is None:
                    continue
                pos["last_price"] = price
                prices_updated = True
                if pos.get("strategy_id"):
                    strategy_ids.add(pos["strategy_id"])
        for strategy_id in strategy_ids:
            self._check_strategy(strategy_id)
        now = time.time()
        if prices_updated and now - self._last_snapshot_write >= _SNAPSHOT_WRITE_MIN_INTERVAL:
            self._write_snapshot()
            self._last_snapshot_write = now

    def _subscribe_tokens(self, tokens):
        tokens = set(tokens)
        if not tokens:
            return True
        try:
            token_list = list(tokens)
            self.kws.subscribe(token_list)
            self.kws.set_mode(self.kws.MODE_LTP, token_list)
        except Exception as e:
            logging.error(f"WebSocket subscribe failed for tokens {sorted(tokens)}: {e}")
            return False
        with self.lock:
            self.subscribed_tokens.update(tokens)
        return True

    def _subscribe_watched(self, tokens):
        tokens = list(tokens)
        if not tokens:
            return True
        try:
            self.kws.subscribe(tokens)
            self.kws.set_mode(self.kws.MODE_LTP, tokens)
        except Exception as e:
            logging.error(f"WebSocket watch subscribe failed for tokens {sorted(tokens)}: {e}")
            return False
        return True

    def watch_tokens(self, tokens):
        """Stream last prices for tokens the dashboard displays (index, VIX,
        option legs) so it need not poll REST quotes. Read-only: these never
        affect positions or stop-loss checks."""
        with self.lock:
            new_tokens = {t for t in tokens if t is not None} - self.watched_tokens
            self.watched_tokens.update(new_tokens)
        if new_tokens:
            self._subscribe_watched(new_tokens)

    def seed_watched_price(self, token, price):
        """Record a REST price for a watched token until its first tick."""
        with self.lock:
            if token in self.watched_tokens and price is not None:
                self.watched_prices.setdefault(token, price)

    def get_watched_price(self, token):
        """Latest streamed price, or None when the socket is down or the
        token has no price yet (callers then fall back to REST)."""
        try:
            connected = self.kws.is_connected()
        except Exception:
            connected = False
        if not connected:
            return None
        with self.lock:
            return self.watched_prices.get(token)

    # --- core logic: the fast path ---

    def _check_tick(self, tick):
        self._on_ticks(None, [tick])

    def _check_strategy(self, strategy_id):
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            exit_pending = strategy and strategy.get("exit_pending")
            requires_sync = strategy and strategy.get("requires_broker_sync")
            exit_due = strategy and time.time() >= strategy.get("next_retry_at", 0)
        if exit_pending:
            if not requires_sync and exit_due:
                self._square_off_strategy(strategy_id)
            return

        self._check_leg_profit_giveback(strategy_id)
        metrics = self._strategy_metrics(strategy_id)
        if metrics is None:
            return
        unrealised, pnl_pct = metrics

        # Read through risk_settings (not config.py) so a change saved from
        # the dashboard applies on the next tick, without restarting the bot.
        stop_loss_pct = risk_settings.get("STOP_LOSS_PCT")
        take_profit_pct = risk_settings.get("TAKE_PROFIT_PCT")

        # Custom strategies carry their own, possibly tighter stops. They can
        # only tighten the global %-stop, never loosen it.
        with self.lock:
            strategy = self.strategies.get(strategy_id) or {}
            custom_stop_rupees = strategy.get("stop_loss_rupees")
            custom_stop_pct = strategy.get("stop_loss_pct")
        if custom_stop_pct is not None:
            stop_loss_pct = min(stop_loss_pct, custom_stop_pct)

        # A managed strategy runs its own per-leg controls. Its run-level
        # rupee backstop is a manual-action alert, not an automatic exit.
        with self.lock:
            managed = bool((self.strategies.get(strategy_id) or {}).get("managed"))
            realized = (self.strategies.get(strategy_id) or {}).get("realized_pnl", 0.0)
        if managed:
            total = unrealised + realized
            if custom_stop_rupees is not None and total <= -custom_stop_rupees:
                with self.lock:
                    strategy = self.strategies.get(strategy_id)
                    should_alert = strategy is not None and not strategy.get("stop_alerted")
                    positions = [
                        (self.positions[token]["tradingsymbol"], self.positions[token]["quantity"])
                        for token in strategy["tokens"]
                        if token in self.positions
                    ] if strategy and should_alert else []
                    if should_alert:
                        strategy["stop_alerted"] = True
                        strategy["manual_action_required"] = True
                if should_alert:
                    message = (
                        f"[WS] Managed strategy run-level stop hit: INR {total:.2f} "
                        f"(limit INR -{custom_stop_rupees:.2f}). No order was placed; "
                        "manual action required."
                    )
                    send_alert(message)
                    for symbol, quantity in positions:
                        action = "BUY TO CLOSE" if quantity < 0 else "SELL TO CLOSE"
                        publish_dashboard_alert(
                            f"{message} {action} {symbol}.",
                            action=action,
                            symbol=symbol,
                        )
            return

        if custom_stop_rupees is not None and unrealised <= -custom_stop_rupees:
            self._set_exit_reason(strategy_id, "stop-loss")
            send_alert(
                f"[WS] Strategy stop-loss hit: INR {unrealised:.2f} "
                f"(limit INR -{custom_stop_rupees:.2f}) - closing all legs."
            )
            self._square_off_strategy(strategy_id)
        elif pnl_pct <= -stop_loss_pct:
            self._set_exit_reason(strategy_id, "stop-loss")
            send_alert(f"[WS] Strategy stop-loss hit: {pnl_pct:.1f}% - closing all legs.")
            self._square_off_strategy(strategy_id)
        elif pnl_pct >= take_profit_pct:
            self._set_exit_reason(strategy_id, "take-profit")
            send_alert(f"[WS] Strategy take-profit hit: {pnl_pct:.1f}% - closing all legs.")
            self._square_off_strategy(strategy_id)

    def _check_leg_profit_giveback(self, strategy_id):
        threshold = config.LEG_PROFIT_GIVEBACK_PCT / 100
        warnings = []
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            if not strategy:
                return
            for token in strategy["tokens"]:
                pos = self.positions.get(token)
                if not pos or pos.get("last_price") is None:
                    continue
                unrealised = (
                    pos["sell_value"] - pos["buy_value"]
                    + pos["quantity"] * pos["last_price"]
                )
                peak_profit = max(pos.get("peak_unrealised_profit", 0), unrealised)
                pos["peak_unrealised_profit"] = peak_profit
                if (
                    peak_profit > 0
                    and unrealised <= peak_profit * (1 - threshold)
                ):
                    pos["profit_decline_warning"] = True
                    if not pos.get("profit_decline_alerted"):
                        pos["profit_decline_alerted"] = True
                        warnings.append((pos["tradingsymbol"], unrealised, peak_profit))
        for symbol, unrealised, peak_profit in warnings:
            giveback_pct = (peak_profit - unrealised) / peak_profit * 100
            send_alert(
                f"[WS] Leg profit declining: {symbol} has given back "
                f"{giveback_pct:.1f}% of its peak unrealised profit "
                f"(now INR {unrealised:.2f}, peak INR {peak_profit:.2f}). "
                "Review this leg; no order was placed."
            )

    def _set_exit_reason(self, strategy_id, reason):
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            if strategy is not None:
                strategy.setdefault("exit_reason", reason)

    def _add_realized(self, strategy_id, pnl):
        if pnl is None:
            return
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            if strategy is not None:
                strategy["realized_pnl"] = strategy.get("realized_pnl", 0.0) + pnl

    def _strategy_metrics(self, strategy_id):
        """Return aggregate (unrealised rupees, P&L %) for one complete
        strategy. Stops and targets must never be evaluated per leg because
        closing a hedge alone can turn a spread into a naked position."""
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            if not strategy:
                return None
            if any(token not in self.positions for token in strategy["tokens"]):
                return None
            positions = [
                dict(self.positions[token])
                for token in strategy["tokens"]
            ]
        if not positions or any(pos.get("last_price") is None for pos in positions):
            return None

        net_entry_value = sum(
            pos["buy_value"] - pos["sell_value"] for pos in positions
        )
        entry_basis = abs(net_entry_value)
        if entry_basis == 0:
            # Zero-cost structures still need protection. Gross premium is
            # a conservative fallback denominator when net premium is zero.
            entry_basis = sum(
                pos["buy_value"] + pos["sell_value"] for pos in positions
            )
        if entry_basis == 0:
            return None
        unrealised = sum(
            (pos["sell_value"] - pos["buy_value"]) + pos["quantity"] * pos["last_price"]
            for pos in positions
        )
        return unrealised, (unrealised / entry_basis) * 100

    def _square_off_strategy(self, strategy_id):
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            if not strategy or strategy_id in self.exits_in_progress:
                return
            missing = strategy["tokens"] - self.positions.keys()
            if missing:
                strategy["exit_pending"] = True
                strategy["requires_broker_sync"] = True
                strategy["requires_operator_check"] = True
            else:
                self.exits_in_progress.add(strategy_id)
                positions = [
                    (token, dict(self.positions[token]))
                    for token in strategy["tokens"]
                ]
                positions.sort(key=lambda item: item[1]["quantity"] >= 0)
                strategy_meta = dict(strategy)
        mode = self._strategy_mode(strategy)
        if missing:
            send_alert(
                f"CRITICAL: strategy {strategy_id} has untracked legs; exit paused. "
                "Check broker positions and orders immediately."
            )
            self._write_snapshot()
            return
        failed_symbols = []
        closed_tokens = []
        requires_broker_sync = False
        short_exit_failed = False
        for token, pos in positions:
            if short_exit_failed and pos["quantity"] > 0:
                failed_symbols.append(pos["tradingsymbol"])
                continue
            side = "SELL" if pos["quantity"] > 0 else "BUY"
            leg = {
                "symbol": pos["tradingsymbol"], "side": side,
                "qty": abs(pos["quantity"]),
                "exchange": _option_exchange(
                    strategy_meta["underlying"], pos.get("exchange")
                ),
            }
            exit_price = pos.get("last_price")
            realized_pnl = None
            if exit_price is not None:
                realized_pnl = (
                    (pos["sell_value"] - pos["buy_value"])
                    + pos["quantity"] * exit_price
                )
            exit_tag = "manualexit" if strategy_meta.get("manual_exit") else "risk-exit-ws"
            result = place_order_leg(self.kite_rest, leg, tag=exit_tag, mode=mode)
            fill_price = result.get("average_price") or exit_price
            requested_qty = abs(pos["quantity"])
            if result["status"] in ("live", "paper"):
                confirmed_qty = requested_qty
            else:
                confirmed_qty = min(
                    requested_qty, result.get("filled_quantity") or 0
                )
            remaining_qty = requested_qty - confirmed_qty

            realized_pnl = None
            if fill_price is not None and confirmed_qty:
                if pos["quantity"] > 0:
                    entry_price = pos["buy_value"] / requested_qty
                    realized_pnl = (fill_price - entry_price) * confirmed_qty
                else:
                    entry_price = pos["sell_value"] / requested_qty
                    realized_pnl = (entry_price - fill_price) * confirmed_qty
            if mode == "paper" and realized_pnl is not None:
                realized_pnl -= round_trip_charges(
                    self.kite_rest, leg["symbol"], leg["exchange"],
                    pos["quantity"] > 0, confirmed_qty, entry_price, fill_price,
                )
            log_trade(
                mode, strategy_meta["underlying"], exit_tag, leg, result,
                price=fill_price, pnl=realized_pnl,
            )
            if remaining_qty:
                if pos["quantity"] < 0:
                    short_exit_failed = True
                if confirmed_qty:
                    remaining_ratio = remaining_qty / requested_qty
                    with self.lock:
                        current_pos = self.positions.get(token)
                        if current_pos:
                            current_pos["quantity"] = (
                                remaining_qty if pos["quantity"] > 0 else -remaining_qty
                            )
                            current_pos["buy_value"] = pos["buy_value"] * remaining_ratio
                            current_pos["sell_value"] = pos["sell_value"] * remaining_ratio
                    if realized_pnl is not None:
                        self._add_realized(strategy_id, realized_pnl)
                        self.risk_manager.update_pnl(realized_pnl)
                failed_symbols.append(pos["tradingsymbol"])
                if (
                    mode == "live"
                    and (
                        result["status"] in {"error", "unknown"}
                        or "Cancellation could not be confirmed" in result.get("error", "")
                    )
                ):
                    requires_broker_sync = True
                continue

            with self.lock:
                self.positions.pop(token, None)
                current = self.strategies.get(strategy_id)
                if current:
                    current["tokens"].discard(token)
            closed_tokens.append(token)
            if realized_pnl is not None:
                self._add_realized(strategy_id, realized_pnl)
                self.risk_manager.update_pnl(realized_pnl)

        if closed_tokens:
            try:
                self.kws.unsubscribe([t for t in closed_tokens if t not in self.watched_tokens])
            except Exception:
                pass
            self.subscribed_tokens.difference_update(closed_tokens)

        fully_closed = False
        closed_strategy = None
        with self.lock:
            current = self.strategies.get(strategy_id)
            if current is not None and not current["tokens"]:
                if current.get("manual_exit"):
                    self.manual_exit_results[strategy_id] = current["underlying"]
                closed_strategy = dict(current)
                del self.strategies[strategy_id]
                fully_closed = True
            elif current is not None and failed_symbols:
                current["exit_pending"] = True
                current["next_retry_at"] = time.time() + config.EXIT_RETRY_SECONDS
                current["requires_broker_sync"] = requires_broker_sync
                if requires_broker_sync and strategy_meta.get("manual_exit"):
                    current["requires_operator_check"] = True
            self.exits_in_progress.discard(strategy_id)

        if fully_closed:
            self.risk_manager.register_close(
                strategy_meta["underlying"], strategy_meta["lots"]
            )
            self._notify_closed(strategy_id, closed_strategy)
        elif failed_symbols:
            send_alert(
                "[WS] Strategy exit incomplete; remaining legs: "
                f"{', '.join(failed_symbols)}. "
                + ("Check broker positions and orders immediately before any retry."
                   if requires_broker_sync else "They remain monitored and will be retried.")
            )

        self._write_snapshot()

    def _notify_closed(self, strategy_id, closed):
        callback = closed.get("on_close") if closed else None
        if callback is None:
            return
        reason = closed.get("exit_reason") or (
            "manual" if closed.get("manual_exit") else "square-off"
        )
        try:
            callback({
                "strategy_id": strategy_id,
                "exit_reason": reason,
                "realized_pnl": closed.get("realized_pnl"),
                "exit_ts": time.time(),
            })
        except Exception:
            logging.exception("Close callback failed for strategy %s", strategy_id)

    def strategy_exit_states(self):
        with self.lock:
            states = {
                strategy_id: {
                    "underlying": strategy["underlying"],
                    "pending": bool(strategy.get("exit_pending") or strategy_id in self.exits_in_progress),
                    "requires_broker_sync": bool(strategy.get("requires_broker_sync")),
                    "requires_operator_check": bool(strategy.get("requires_operator_check")),
                    "closed": False,
                }
                for strategy_id, strategy in self.strategies.items()
            }
            states.update({
                strategy_id: {"underlying": underlying, "closed": True}
                for strategy_id, underlying in self.manual_exit_results.items()
            })
            return states

    def request_manual_exit(self, strategy_id):
        """Queue one whole-strategy exit without overriding existing retry guards."""
        with self.lock:
            if self._stopped.is_set():
                return "unavailable"
            strategy = self.strategies.get(strategy_id)
            if strategy is None:
                return "not_found"
            if strategy.get("exit_pending") or strategy_id in self.exits_in_progress:
                strategy["manual_exit"] = True
                return "pending"
            strategy["exit_pending"] = True
            strategy["manual_exit"] = True
            strategy["next_retry_at"] = 0
        logging.warning("Manual exit requested for strategy %s (%s).", strategy_id, strategy["underlying"])
        try:
            worker = threading.Thread(
                target=self._manual_exit_worker, args=(strategy_id,), daemon=True,
                name=f"manual-exit-{strategy_id[:8]}",
            )
            worker.start()
        except RuntimeError:
            logging.exception("Could not start manual exit worker for %s", strategy_id)
            send_alert(f"CRITICAL: manual exit worker failed for {strategy_id}; exit remains pending. Check positions immediately.")
            return "pending"
        return "accepted"

    def _manual_exit_worker(self, strategy_id):
        try:
            self._square_off_strategy(strategy_id)
        except Exception:
            logging.exception("Manual exit failed unexpectedly for strategy %s", strategy_id)
            with self.lock:
                self.exits_in_progress.discard(strategy_id)
                strategy = self.strategies.get(strategy_id)
                if strategy:
                    strategy["exit_pending"] = True
                    strategy["next_retry_at"] = time.time() + config.EXIT_RETRY_SECONDS
                    is_live = self._strategy_mode(strategy) == "live"
                    strategy["requires_broker_sync"] = is_live
                    strategy["requires_operator_check"] = is_live
            send_alert(f"CRITICAL: manual exit failed for {strategy_id}; check positions and broker orders immediately.")

    def square_off_all(self):
        """Request and retry closure of every strategy opened by this bot.

        Existing per-strategy backoff and broker-reconciliation guards remain
        in force, so a timed-out exit is never blindly duplicated.
        """
        if self._any_live():
            with self.lock:
                needs_sync = any(
                    strategy.get("requires_broker_sync")
                    and self._strategy_mode(strategy) == "live"
                    for strategy in self.strategies.values()
                )
            if needs_sync:
                self.refresh_positions()

        now = time.time()
        with self.lock:
            for strategy in self.strategies.values():
                if not strategy.get("exit_pending"):
                    strategy["exit_pending"] = True
                    strategy["next_retry_at"] = 0
                    if not strategy.get("requires_operator_check"):
                        strategy["requires_broker_sync"] = False
            due_ids = [
                strategy_id
                for strategy_id, strategy in self.strategies.items()
                if not strategy.get("requires_broker_sync")
                and now >= strategy.get("next_retry_at", 0)
            ]

        for strategy_id in due_ids:
            self._square_off_strategy(strategy_id)
        return self.open_strategy_count()

    def open_strategy_count(self):
        with self.lock:
            return len(self.strategies)

    def _write_snapshot(self):
        """Dumps current positions (with live P&L, where known) to a JSON
        file so the dashboard can see them without sharing this worker's
        mutable state. Best-effort: a failed write here should never
        interrupt actual monitoring."""
        with self.lock:
            snapshot = []
            for token, pos in self.positions.items():
                entry_value = pos["buy_value"] - pos["sell_value"]
                ltp = pos.get("last_price")
                unrealised = pnl_pct = None
                peak_profit = pos.get("peak_unrealised_profit", 0)
                profit_giveback_pct = None
                if ltp is not None:
                    unrealised = (pos["sell_value"] - pos["buy_value"]) + pos["quantity"] * ltp
                    if entry_value != 0:
                        pnl_pct = (unrealised / abs(entry_value)) * 100
                    if peak_profit > 0:
                        profit_giveback_pct = max(
                            0, (peak_profit - unrealised) / peak_profit * 100
                        )
                snapshot.append({
                    "instrument_token": token,
                    "strategy_id": pos.get("strategy_id"),
                    "mode": self._strategy_mode(self.strategies.get(pos.get("strategy_id"))),
                    "tradingsymbol": pos["tradingsymbol"],
                    "quantity": pos["quantity"],
                    "buy_value": pos["buy_value"],
                    "sell_value": pos["sell_value"],
                    "last_price": ltp,
                    "unrealised": unrealised,
                    "pnl_pct": pnl_pct,
                    "peak_unrealised_profit": peak_profit,
                    "profit_giveback_pct": profit_giveback_pct,
                    "profit_decline_warning": pos.get("profit_decline_warning", False),
                })

        try:
            with open(POSITIONS_SNAPSHOT_FILE, "w") as f:
                json.dump({
                    "mode": config.MODE,
                    "updated_at": datetime.datetime.now(
                        config.MARKET_TIMEZONE
                    ).isoformat(timespec="seconds"),
                    "positions": snapshot,
                }, f)
        except Exception as e:
            logging.error(f"Failed to write positions snapshot: {e}")

    def register_strategy_fill(self, underlying, legs, results, lot_size,
                               entry_time=None, strategy_id=None,
                               stop_loss_rupees=None, stop_loss_pct=None,
                               on_close=None, mode=None, managed=False):
        """Register all confirmed legs as one strategy-level position.

        The optional keyword arguments are used by custom strategies: a fixed
        strategy id, tighter stop-loss limits, and a callback invoked once the
        strategy is fully closed."""
        strategy_id = strategy_id or uuid.uuid4().hex
        mode = mode or config.MODE
        legs = [
            {**leg, "exchange": _option_exchange(underlying, leg.get("exchange"))}
            for leg in legs
        ]
        registrations = []
        try:
            quotes = self.kite_rest.quote([
                f"{leg['exchange']}:{leg['symbol']}" for leg in legs
            ])
        except Exception as e:
            logging.error("Strategy entry quote batch failed: %s", e)
            quotes = {}
        for leg, result in zip(legs, results):
            token = leg.get("instrument_token")
            quote = None
            try:
                quote_key = f"{leg['exchange']}:{leg['symbol']}"
                quote = quotes[quote_key]
            except Exception as e:
                if token is None or mode == "paper":
                    send_alert(
                        f"CRITICAL: filled leg {leg['symbol']} could not be registered "
                        f"for monitoring: {e}"
                    )
                    if mode == "live":
                        self._unwind_unregistered_strategy(underlying, legs, mode)
                    return False

            token = token or quote["instrument_token"]
            entry_price = result.get("average_price") or (
                quote["last_price"] if quote is not None else None
            )
            if entry_price is None:
                send_alert(
                    f"CRITICAL: no confirmed entry price for {leg['symbol']}; "
                    "strategy was not registered."
                )
                if mode == "live":
                    self._unwind_unregistered_strategy(underlying, legs, mode)
                return False
            last_price = quote["last_price"] if quote is not None else None
            qty = leg["qty"]
            registrations.append((token, leg, entry_price, last_price, qty))

        tokens = {item[0] for item in registrations}
        with self.lock:
            overlap = tokens.intersection(self.positions)
        if overlap:
            send_alert(
                "CRITICAL: newly filled strategy overlaps an existing broker "
                "position and cannot be grouped safely. Check Kite immediately."
            )
            if mode == "live":
                self._unwind_unregistered_strategy(underlying, legs, mode)
            return False

        with self.lock:
            for token, leg, entry_price, last_price, qty in registrations:
                self.positions[token] = {
                    "tradingsymbol": leg["symbol"],
                    "exchange": leg["exchange"],
                    "quantity": qty if leg["side"] == "BUY" else -qty,
                    "buy_value": entry_price * qty if leg["side"] == "BUY" else 0,
                    "sell_value": entry_price * qty if leg["side"] == "SELL" else 0,
                    "last_price": last_price,
                    "strategy_id": strategy_id,
                }
            self.strategies[strategy_id] = {
                "underlying": underlying,
                "tokens": tokens,
                "expected_quantities": {
                    token: qty if leg["side"] == "BUY" else -qty
                    for token, leg, _, _, qty in registrations
                },
                "expected_symbols": {
                    token: leg["symbol"] for token, leg, _, _, _ in registrations
                },
                "lots": max(leg["qty"] for leg in legs) / lot_size,
                "exit_pending": False,
                "next_retry_at": 0,
                "requires_broker_sync": False,
                "stop_loss_rupees": stop_loss_rupees,
                "stop_loss_pct": stop_loss_pct,
                "on_close": on_close,
                "mode": mode,
                "managed": managed,
            }

        # This can legitimately fail if fills are registered before the
        # asynchronous WebSocket connection is ready. _on_connect retries all
        # tracked tokens, so do not claim they are subscribed on failure.
        self._subscribe_tokens(tokens)
        self.risk_manager.register_fill(underlying, legs, lot_size, entry_time=entry_time)

        self._write_snapshot()
        return True

    def _unwind_unregistered_strategy(self, underlying, legs, mode=None):
        """Emergency cleanup when confirmed fills cannot be grouped safely."""
        mode = mode or config.MODE
        for leg in sorted(legs, key=lambda item: item["side"] != "SELL"):
            reverse_leg = {
                "symbol": leg["symbol"],
                "side": "BUY" if leg["side"] == "SELL" else "SELL",
                "qty": leg["qty"],
                "exchange": _option_exchange(underlying, leg.get("exchange")),
            }
            result = place_order_leg(
                self.kite_rest, reverse_leg, tag="registration-unwind", mode=mode
            )
            log_trade(
                mode, underlying, "registration-unwind", reverse_leg, result
            )
            if result["status"] not in ("live", "paper"):
                send_alert(
                    f"CRITICAL: registration unwind failed for {leg['symbol']}. "
                    "Check Kite immediately."
                )

    # --- per-leg control for managed strategies (straddle_adjust.py) ---

    def get_strategy_legs(self, strategy_id):
        """Snapshot for a strategy's engine: its status and, per token, the
        symbol, signed quantity, entry price and last price. None when the
        strategy is gone."""
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            if strategy is None:
                return None
            exiting = bool(
                strategy.get("exit_pending") or strategy_id in self.exits_in_progress
            )
            legs = {}
            for token in strategy["tokens"]:
                pos = self.positions.get(token)
                if not pos or not pos["quantity"]:
                    continue
                quantity = abs(pos["quantity"])
                value = pos["sell_value"] if pos["quantity"] < 0 else pos["buy_value"]
                legs[token] = {
                    "symbol": pos["tradingsymbol"], "quantity": pos["quantity"],
                    "entry_price": value / quantity if quantity else None,
                    "last_price": pos.get("last_price"),
                }
            return {
                "exiting": exiting,
                "legs": legs,
                "manual_action_required": bool(strategy.get("manual_action_required")),
            }

    def close_strategy_leg(self, strategy_id, token, tag="leg-exit"):
        """Close one leg of a managed strategy at market and keep the strategy
        registered (even with no legs left; the engine finishes it). Returns
        {"status": "closed"|"partial"|"failed"|"unavailable", "exit_price",
        "pnl"}; anything but "closed" leaves the leg tracked and open."""
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            if (
                strategy is None or token not in strategy["tokens"]
                or token not in self.positions
                or strategy.get("exit_pending") or strategy.get("requires_broker_sync")
                or strategy_id in self.exits_in_progress
            ):
                return {"status": "unavailable"}
            pos = dict(self.positions[token])
            underlying = strategy["underlying"]
            mode = self._strategy_mode(strategy)
            self.exits_in_progress.add(strategy_id)
        try:
            return self._close_leg_order(strategy_id, token, pos, underlying, mode, tag)
        finally:
            with self.lock:
                self.exits_in_progress.discard(strategy_id)
            self._write_snapshot()

    def _close_leg_order(self, strategy_id, token, pos, underlying, mode, tag):
        requested_qty = abs(pos["quantity"])
        side = "SELL" if pos["quantity"] > 0 else "BUY"
        leg = {
            "symbol": pos["tradingsymbol"], "side": side, "qty": requested_qty,
            "exchange": _option_exchange(underlying, pos.get("exchange")),
        }
        result = place_order_leg(self.kite_rest, leg, tag=tag, mode=mode)
        fill_price = result.get("average_price") or pos.get("last_price")
        if result["status"] in ("live", "paper"):
            confirmed_qty = requested_qty
        else:
            confirmed_qty = min(requested_qty, result.get("filled_quantity") or 0)
        remaining_qty = requested_qty - confirmed_qty

        realized_pnl = None
        entry_price = None
        if fill_price is not None and confirmed_qty:
            if pos["quantity"] > 0:
                entry_price = pos["buy_value"] / requested_qty
                realized_pnl = (fill_price - entry_price) * confirmed_qty
            else:
                entry_price = pos["sell_value"] / requested_qty
                realized_pnl = (entry_price - fill_price) * confirmed_qty
        if mode == "paper" and realized_pnl is not None:
            realized_pnl -= round_trip_charges(
                self.kite_rest, leg["symbol"], leg["exchange"],
                pos["quantity"] > 0, confirmed_qty, entry_price, fill_price,
            )
        log_trade(mode, underlying, tag, leg, result, price=fill_price, pnl=realized_pnl)

        if remaining_qty:
            if confirmed_qty:
                ratio = remaining_qty / requested_qty
                with self.lock:
                    current = self.positions.get(token)
                    if current:
                        current["quantity"] = remaining_qty if pos["quantity"] > 0 else -remaining_qty
                        current["buy_value"] = pos["buy_value"] * ratio
                        current["sell_value"] = pos["sell_value"] * ratio
                    strategy = self.strategies.get(strategy_id)
                    if strategy:
                        strategy.setdefault("expected_quantities", {})[token] = (
                            remaining_qty if pos["quantity"] > 0 else -remaining_qty
                        )
                if realized_pnl is not None:
                    self._add_realized(strategy_id, realized_pnl)
                    self.risk_manager.update_pnl(realized_pnl)
            send_alert(
                f"Leg exit incomplete for {leg['symbol']}: {confirmed_qty} of "
                f"{requested_qty} closed. Check broker positions."
            )
            return {
                "status": "partial" if confirmed_qty else "failed",
                "exit_price": fill_price, "pnl": realized_pnl,
            }

        with self.lock:
            self.positions.pop(token, None)
            current = self.strategies.get(strategy_id)
            if current:
                current["tokens"].discard(token)
                current.setdefault("expected_quantities", {}).pop(token, None)
                current.setdefault("expected_symbols", {}).pop(token, None)
        try:
            if token not in self.watched_tokens:
                self.kws.unsubscribe([token])
        except Exception:
            pass
        self.subscribed_tokens.discard(token)
        if realized_pnl is not None:
            self._add_realized(strategy_id, realized_pnl)
            self.risk_manager.update_pnl(realized_pnl)
        return {"status": "closed", "exit_price": fill_price, "pnl": realized_pnl}

    def add_strategy_legs(self, strategy_id, legs, results):
        """Attach newly filled legs (already placed by the caller) to an open
        managed strategy. Returns {token: entry_price} or None, in which case
        a live fill is unwound so nothing is left untracked."""
        with self.lock:
            strategy = self.strategies.get(strategy_id)
            usable = (
                strategy is not None
                and not strategy.get("exit_pending")
                and strategy_id not in self.exits_in_progress
            )
            underlying = strategy["underlying"] if strategy else None
            mode = self._strategy_mode(strategy) if strategy else config.MODE
            known = set(self.positions)
        entries = {}
        for leg, result in zip(legs, results):
            leg = {
                **leg,
                "exchange": _option_exchange(underlying, leg.get("exchange")),
            }
            token = leg.get("instrument_token")
            price = result.get("average_price")
            if price is None:
                try:
                    key = f"{leg['exchange']}:{leg['symbol']}"
                    price = self.kite_rest.quote([key])[key]["last_price"]
                except Exception:
                    price = None
            if not usable or token is None or token in known or price is None:
                if mode == "live":
                    self._unwind_unregistered_strategy(underlying or leg.get("underlying", ""), legs, mode)
                send_alert(
                    f"CRITICAL: could not attach new leg {leg['symbol']} to strategy "
                    f"{strategy_id}. Check Kite immediately."
                )
                return None
            entries[token] = (leg, price)
        with self.lock:
            for token, (leg, price) in entries.items():
                qty = leg["qty"]
                self.positions[token] = {
                    "tradingsymbol": leg["symbol"],
                    "exchange": leg["exchange"],
                    "quantity": qty if leg["side"] == "BUY" else -qty,
                    "buy_value": price * qty if leg["side"] == "BUY" else 0,
                    "sell_value": price * qty if leg["side"] == "SELL" else 0,
                    "last_price": price,
                    "strategy_id": strategy_id,
                }
                strategy["tokens"].add(token)
                strategy.setdefault("expected_quantities", {})[token] = (
                    qty if leg["side"] == "BUY" else -qty
                )
                strategy.setdefault("expected_symbols", {})[token] = leg["symbol"]
        self._subscribe_tokens(set(entries))
        self._write_snapshot()
        return {token: price for token, (_, price) in entries.items()}

    def exit_strategy(self, strategy_id, reason):
        """Close everything left in a strategy (or finish it when nothing is
        left) with a recorded reason. Runs in the caller's thread."""
        self._set_exit_reason(strategy_id, reason)
        self._square_off_strategy(strategy_id)

    def has_token_overlap(self, legs):
        tokens = {
            leg.get("instrument_token")
            for leg in legs
            if leg.get("instrument_token") is not None
        }
        with self.lock:
            reserved_tokens = set(self.positions)
            for strategy in self.strategies.values():
                reserved_tokens.update(strategy["tokens"])
            return bool(tokens.intersection(reserved_tokens))

    # --- keeping the cache and subscriptions in sync with reality (live mode) ---

    def refresh_positions(self):
        """Pulls current open positions via REST, updates the local cache,
        and adjusts WebSocket subscriptions to match exactly what's open.
        Call this right after opening OR closing a LIVE position for
        near-instant pickup, in addition to the periodic safety-net timer
        below.

        Paper positions never reach Zerodha, so they are excluded from the
        sync and left untouched; wiping them with an empty REST result would
        lose them. A strategy can be paper or live independently of the
        bot-wide MODE (see register_strategy_fill's mode). When the bot is in
        paper mode, only the broker positions of live strategies are synced.
        """
        with self.lock:
            live_tokens = set()
            paper_tokens = set()
            for strategy in self.strategies.values():
                if self._strategy_mode(strategy) == "live":
                    live_tokens.update(strategy["tokens"])
                else:
                    paper_tokens.update(strategy["tokens"])
        if config.MODE == "paper" and not live_tokens:
            self._write_broker_reconciliation({
                "status": "not-applicable",
                "mode": config.MODE,
                "checked_at": datetime.datetime.now(
                    config.MARKET_TIMEZONE
                ).isoformat(timespec="seconds"),
                "message": "Broker reconciliation is available for live trading only.",
                "broker_positions": [],
                "open_orders": [],
                "mismatches": [],
            })
            return

        try:
            net = get_live_positions(self.kite_rest)
        except Exception as e:
            logging.error(f"refresh_positions REST call failed: {e}")
            self._reconcile_broker_state(None, error=str(e))
            return

        with self.lock:
            if self.exits_in_progress:
                # Do not compare snapshots captured midway through a multi-leg exit.
                return
            expected = {}
            for strategy_id, strategy in self.strategies.items():
                if self._strategy_mode(strategy) != "live":
                    continue
                quantities = strategy.get("expected_quantities", {})
                symbols = strategy.get("expected_symbols", {})
                for token in strategy["tokens"]:
                    expected[token] = {
                        "symbol": symbols.get(token, str(token)),
                        "quantity": quantities.get(token, 0),
                        "strategy_id": strategy_id,
                    }
        if not order_execution.entry_batch_in_flight():
            self._reconcile_broker_state(net, expected)

        if config.MODE == "paper":
            net = [pos for pos in net if pos["instrument_token"] in live_tokens]
        else:
            net = [pos for pos in net if pos["instrument_token"] not in paper_tokens]

        externally_changed = []
        closed_strategies = []
        broker_quantity = {
            pos["instrument_token"]: pos["quantity"]
            for pos in net
        }
        with self.lock:
            if self.exits_in_progress:
                # Do not replace local state with a broker snapshot taken
                # midway through a multi-leg exit.
                return
            previous_positions = self.positions
            operator_locked = {
                strategy_id for strategy_id, strategy in self.strategies.items()
                if strategy.get("requires_operator_check")
            }
            token_strategy = {
                token: strategy_id
                for strategy_id, strategy in self.strategies.items()
                for token in strategy["tokens"]
            }
            self.positions = {
                pos["instrument_token"]: {
                    "tradingsymbol": pos["tradingsymbol"],
                    "quantity": pos["quantity"],
                    "buy_value": pos["buy_value"],
                    "sell_value": pos["sell_value"],
                    "last_price": pos.get("last_price"),
                    "strategy_id": previous_positions.get(
                        pos["instrument_token"], {}
                    ).get("strategy_id") or token_strategy.get(pos["instrument_token"]),
                }
                for pos in net if pos["quantity"] != 0
            }
            # A position snapshot cannot prove that an uncertain order has
            # stopped filling. Keep its tracked state until an operator checks.
            paper_strategy_ids = {
                strategy_id for strategy_id, strategy in self.strategies.items()
                if self._strategy_mode(strategy) == "paper"
            }
            for token, pos in previous_positions.items():
                if (
                    pos.get("strategy_id") in operator_locked
                    or pos.get("strategy_id") in paper_strategy_ids
                ):
                    self.positions[token] = pos
            new_tokens = set(self.positions.keys())
            for strategy_id, strategy in list(self.strategies.items()):
                if strategy_id in operator_locked or strategy_id in paper_strategy_ids:
                    continue
                confirmed_closed = {
                    token
                    for token in strategy["tokens"]
                    if token in broker_quantity and broker_quantity[token] == 0
                }
                if confirmed_closed:
                    strategy["tokens"].difference_update(confirmed_closed)
                    for token in confirmed_closed:
                        strategy.setdefault("expected_quantities", {}).pop(token, None)
                        strategy.setdefault("expected_symbols", {}).pop(token, None)
                    externally_changed.append((strategy_id, confirmed_closed))
                    strategy["exit_pending"] = bool(strategy["tokens"])
                    strategy["next_retry_at"] = 0
                strategy["requires_broker_sync"] = False
                if not strategy["tokens"]:
                    if strategy.get("manual_exit"):
                        self.manual_exit_results[strategy_id] = strategy["underlying"]
                    closed_strategies.append((strategy_id, dict(strategy)))
                    del self.strategies[strategy_id]

        to_add = new_tokens - self.subscribed_tokens
        to_remove = self.subscribed_tokens - new_tokens
        try:
            to_unsubscribe = [t for t in to_remove if t not in self.watched_tokens]
            if to_unsubscribe:
                self.kws.unsubscribe(to_unsubscribe)
            if to_add:
                self._subscribe_tokens(to_add)
        except Exception as e:
            logging.error(f"WebSocket subscribe/unsubscribe failed: {e}")
        with self.lock:
            self.subscribed_tokens.intersection_update(new_tokens)

        for strategy_id, tokens in externally_changed:
            send_alert(
                f"Broker reports {len(tokens)} leg(s) of strategy {strategy_id} "
                "already closed; remaining legs will be squared off."
            )
        for strategy_id, strategy in closed_strategies:
            self.risk_manager.register_close(
                strategy["underlying"], strategy["lots"]
            )
            self._notify_closed(strategy_id, {**strategy, "exit_reason": strategy.get("exit_reason") or "closed-at-broker"})

        self._write_snapshot()

    def _write_broker_reconciliation(self, data):
        try:
            with open(config.BROKER_RECONCILIATION_FILE, "w") as f:
                json.dump(data, f)
        except OSError:
            logging.exception("Could not write broker reconciliation snapshot")

    def _reconcile_broker_state(self, broker_positions, expected=None, error=None):
        checked_at = datetime.datetime.now(config.MARKET_TIMEZONE).isoformat(timespec="seconds")
        broker_rows = [
            {
                "symbol": position.get("tradingsymbol"),
                "quantity": position.get("quantity"),
                "instrument_token": position.get("instrument_token"),
            }
            for position in (broker_positions or []) if position.get("quantity")
        ]
        try:
            orders = self.kite_rest.orders()
        except Exception as order_error:
            error = error or f"Could not read broker orders: {order_error}"
            orders = []
        orders = orders or []

        if error:
            result = {
                "status": "unavailable",
                "mode": config.MODE,
                "checked_at": checked_at,
                "message": error,
                "broker_positions": broker_rows,
                "open_orders": [],
                "mismatches": [],
            }
            issue = ("unavailable", error)
        else:
            expected = expected or {}
            actual = {
                position["instrument_token"]: position
                for position in broker_positions
                if position.get("quantity")
            }
            mismatches = []
            for token in sorted(set(expected) | set(actual)):
                bot_leg = expected.get(token)
                broker_leg = actual.get(token)
                expected_qty = bot_leg["quantity"] if bot_leg else 0
                broker_qty = broker_leg["quantity"] if broker_leg else 0
                if expected_qty != broker_qty:
                    mismatches.append({
                        "symbol": (bot_leg or {}).get("symbol")
                        or (broker_leg or {}).get("tradingsymbol", str(token)),
                        "expected_quantity": expected_qty,
                        "broker_quantity": broker_qty,
                        "strategy_id": (bot_leg or {}).get("strategy_id"),
                    })

            terminal = {"COMPLETE", "REJECTED", "CANCELLED"}
            all_orders = [
                {
                    "order_id": order.get("order_id"),
                    "symbol": order.get("tradingsymbol"),
                    "side": order.get("transaction_type"),
                    "quantity": order.get("quantity"),
                    "filled_quantity": order.get("filled_quantity") or 0,
                    "pending_quantity": max(
                        0, (order.get("quantity") or 0) - (order.get("filled_quantity") or 0)
                    ),
                    "status": order.get("status", "UNKNOWN"),
                    "tag": order.get("tag"),
                    "message": order.get("status_message") or order.get("status_message_raw"),
                }
                for order in orders
            ]
            open_orders = [
                order for order in all_orders
                if (order["status"] or "UNKNOWN").upper() not in terminal
            ]
            for order in open_orders:
                mismatches.append({
                    "symbol": order["symbol"] or "Unknown order",
                    "expected_quantity": 0,
                    "broker_quantity": order["filled_quantity"],
                    "order_id": order["order_id"],
                    "status": order["status"],
                    "pending_quantity": order["pending_quantity"],
                })
            incomplete_complete_orders = [
                order for order in all_orders
                if (order["status"] or "").upper() == "COMPLETE"
                and order["filled_quantity"] != order["quantity"]
            ]
            for order in incomplete_complete_orders:
                mismatches.append({
                    "symbol": order["symbol"] or "Unknown order",
                    "expected_quantity": order["quantity"],
                    "broker_quantity": order["filled_quantity"],
                    "order_id": order["order_id"],
                    "status": order["status"],
                    "pending_quantity": order["pending_quantity"],
                })

            result = {
                "status": "mismatch" if mismatches else "matched",
                "mode": config.MODE,
                "checked_at": checked_at,
                "message": (
                    "Broker positions or orders differ from bot tracking."
                    if mismatches else "Broker positions and orders are reconciled."
                ),
                "broker_positions": broker_rows,
                "open_orders": open_orders,
                "recent_orders": all_orders[-20:],
                "mismatches": mismatches,
            }
            issue = (
                "mismatch",
                tuple(
                    (item.get("symbol"), item.get("expected_quantity"),
                     item.get("broker_quantity"), item.get("order_id"),
                     item.get("status"), item.get("pending_quantity"))
                    for item in mismatches
                ),
            ) if mismatches else None

        result["automatic_entries_paused"] = risk_settings.automatic_entries_paused()
        if issue:
            try:
                risk_settings.set_automatic_entries_paused(True)
                result["automatic_entries_paused"] = risk_settings.automatic_entries_paused()
            except OSError as pause_error:
                logging.exception("Could not pause automatic entries after broker mismatch")
                result["automatic_entries_paused"] = False
                result["pause_error"] = str(pause_error)
                send_alert(
                    "CRITICAL: broker reconciliation failed and automatic entries "
                    "could not be paused. Stop the bot and check Kite immediately."
                )
            if issue != self._last_reconciliation_issue:
                send_alert(
                    "CRITICAL: broker state does not match the bot or could not be "
                    "verified. Automatic entries paused; check Kite orders and "
                    "positions before resuming."
                )
        self._last_reconciliation_issue = issue
        self._write_broker_reconciliation(result)

    # --- REST safety net, runs regardless of WebSocket health ---

    def _schedule_safety_check(self):
        if self._stopped.is_set():
            return
        self._safety_timer = threading.Timer(config.POSITION_SYNC_INTERVAL_SECONDS, self._safety_check)
        self._safety_timer.daemon = True
        self._safety_timer.start()

    def _safety_check(self):
        """Retry pending exits in both modes; live mode also checks REST prices."""
        try:
            self.refresh_positions()
            self._write_snapshot()
            with self.lock:
                strategy_ids = list(self.strategies)
            for strategy_id in strategy_ids:
                with self.lock:
                    strategy = self.strategies.get(strategy_id)
                    exit_pending = strategy and strategy.get("exit_pending")
                    requires_sync = strategy and strategy.get("requires_broker_sync")
                    exit_due = (
                        strategy
                        and time.time() >= strategy.get("next_retry_at", 0)
                    )
                if exit_pending:
                    if not requires_sync and exit_due:
                        self._square_off_strategy(strategy_id)
                    continue
                if self._strategy_mode(strategy) != "live" or strategy.get("managed"):
                    continue
                metrics = self._strategy_metrics(strategy_id)
                if metrics is None:
                    continue
                _, pnl_pct = metrics
                if (
                    pnl_pct <= -risk_settings.get("STOP_LOSS_PCT")
                    or pnl_pct >= risk_settings.get("TAKE_PROFIT_PCT")
                ):
                    self._square_off_strategy(strategy_id)
        except Exception as e:
            logging.error(f"Safety-net check failed (will retry): {e}")
        self._schedule_safety_check()
