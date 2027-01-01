import datetime
import json
import threading
import time
import unittest
from unittest.mock import Mock, mock_open, patch

import config
import order_execution
import risk_manager
from risk_manager import RiskManager
from ws_monitor import PositionMonitor


class FakeTicker:
    MODE_LTP = "ltp"

    def __init__(self):
        self.unsubscribed = []
        self.subscribed = []
        self.modes = []

    def unsubscribe(self, tokens):
        self.unsubscribed.extend(tokens)

    def subscribe(self, tokens):
        self.subscribed.extend(tokens)

    def set_mode(self, mode, tokens):
        self.modes.append((mode, list(tokens)))


class OrderFillTests(unittest.TestCase):
    def test_live_market_order_requests_automatic_market_protection(self):
        class Kite:
            VARIETY_REGULAR = "regular"
            EXCHANGE_NFO = "NFO"
            TRANSACTION_TYPE_BUY = "BUY"
            TRANSACTION_TYPE_SELL = "SELL"
            ORDER_TYPE_MARKET = "MARKET"
            PRODUCT_NRML = "NRML"

            def place_order(self, **kwargs):
                self.order_params = kwargs
                return "order-0"

            def order_history(self, order_id):
                return [{"status": "COMPLETE", "filled_quantity": 1}]

        kite = Kite()
        leg = {"symbol": "NIFTY-CE", "side": "BUY", "qty": 1}
        with patch.object(config, "MODE", "live"):
            result = order_execution.place_order_leg(kite, leg)

        self.assertEqual(result["status"], "live")
        self.assertEqual(kite.order_params["order_type"], "MARKET")
        self.assertEqual(kite.order_params["market_protection"], -1)

    def test_long_order_tag_is_shortened_before_live_submission(self):
        class Kite:
            VARIETY_REGULAR = "regular"
            TRANSACTION_TYPE_SELL = "SELL"
            TRANSACTION_TYPE_BUY = "BUY"
            ORDER_TYPE_MARKET = "MARKET"
            PRODUCT_NRML = "NRML"

            def place_order(self, **kwargs):
                self.order_params = kwargs
                return "order-1"

            def order_history(self, order_id):
                return [{"status": "COMPLETE", "filled_quantity": 20}]

        kite = Kite()
        with patch.object(config, "MODE", "live"):
            result = order_execution.place_order_leg(
                kite,
                {"symbol": "SENSEX-CE", "side": "SELL", "qty": 20},
                tag="custom:dynamic_straddle",
            )

        self.assertEqual(result["status"], "live")
        self.assertLessEqual(len(kite.order_params["tag"]), 20)
        self.assertEqual(
            kite.order_params["tag"],
            order_execution._kite_order_tag("custom:dynamic_straddle"),
        )

    def test_waits_for_complete_status(self):
        class Kite:
            def __init__(self):
                self.calls = 0

            def order_history(self, order_id):
                self.calls += 1
                status = "OPEN" if self.calls == 1 else "COMPLETE"
                return [{
                    "status": status,
                    "average_price": 42.5,
                    "filled_quantity": 10,
                }]

        with patch.object(order_execution.time, "sleep"):
            result = order_execution._wait_for_fill(Kite(), "order-1")

        self.assertEqual(result["status"], "live")
        self.assertEqual(result["average_price"], 42.5)

    def test_reports_cancelled_partial_fill(self):
        class Kite:
            def order_history(self, order_id):
                return [{
                    "status": "CANCELLED",
                    "status_message": "cancelled",
                    "average_price": 40,
                    "filled_quantity": 3,
                }]

        result = order_execution._wait_for_fill(Kite(), "order-2")

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["filled_quantity"], 3)

    def test_partial_entry_is_unwound_at_filled_quantity(self):
        calls = []

        def place(_kite, leg, tag=None, mode=None):
            self.assertTrue(order_execution.entry_batch_in_flight())
            calls.append(dict(leg))
            if len(calls) == 1:
                return {"status": "partial", "filled_quantity": 3, "error": "cancelled"}
            return {"status": "live"}

        leg = {"symbol": "NIFTY-CE", "side": "SELL", "qty": 10}
        with (
            patch.object(order_execution, "place_order_leg", side_effect=place),
            patch.object(order_execution, "log_trade"),
        ):
            order_execution.execute_legs(object(), [leg], "NIFTY", "bearish")

        self.assertEqual(calls[1], {"symbol": "NIFTY-CE", "side": "BUY", "qty": 3, "exchange": "NFO"})
        self.assertFalse(order_execution.entry_batch_in_flight())


class StrategyRiskTests(unittest.TestCase):
    def setUp(self):
        self.risk = RiskManager(starting_capital=100_000)
        self.monitor = PositionMonitor.__new__(PositionMonitor)
        self.monitor.lock = threading.Lock()
        self.monitor.risk_manager = self.risk
        self.monitor.kite_rest = object()
        self.monitor._last_reconciliation_issue = None
        self.monitor._write_broker_reconciliation = Mock()
        self.monitor.kws = FakeTicker()
        self.monitor.watched_tokens = set()
        self.monitor.watched_prices = {}
        self.monitor.positions = {
            1: {
                "tradingsymbol": "SHORT-CE",
                "quantity": -1,
                "buy_value": 0,
                "sell_value": 100,
                "last_price": 80,
                "strategy_id": "strategy-1",
            },
            2: {
                "tradingsymbol": "LONG-CE",
                "quantity": 1,
                "buy_value": 50,
                "sell_value": 0,
                "last_price": 40,
                "strategy_id": "strategy-1",
            },
        }
        self.monitor.strategies = {
            "strategy-1": {
                "underlying": "NIFTY",
                "tokens": {1, 2},
                "lots": 1,
            }
        }
        self.monitor.subscribed_tokens = {1, 2}
        self.monitor.exits_in_progress = set()
        self.monitor.manual_exit_results = {}
        self.monitor._stopped = threading.Event()
        self.monitor._last_snapshot_write = 0
        self.monitor._write_snapshot = lambda: None
        self.risk.open_positions = 1
        self.risk.per_underlying_lots = {"NIFTY": 1}

    def test_strategy_exit_state_exposes_accumulated_realized_pnl(self):
        self.monitor.strategies["strategy-1"]["realized_pnl"] = 125.5
        self.assertEqual(
            self.monitor.strategy_exit_states()["strategy-1"]["realized_pnl"],
            125.5,
        )

    def test_live_position_refresh_preserves_strategy_waiting_for_reentry(self):
        self.monitor.strategies["strategy-1"].update(tokens=set(), reentry_waiting=True)
        self.monitor.positions.clear()
        self.monitor.subscribed_tokens.clear()
        with (
            patch("ws_monitor.config.MODE", "live"),
            patch("ws_monitor.get_live_positions", return_value=[]),
            patch.object(self.monitor, "_reconcile_broker_state"),
        ):
            self.monitor.refresh_positions()
        self.assertIn("strategy-1", self.monitor.strategies)

    def test_metrics_are_aggregated_across_all_legs(self):
        unrealised, pnl_pct = self.monitor._strategy_metrics("strategy-1")

        self.assertEqual(unrealised, 10)
        self.assertEqual(pnl_pct, 20)

    def test_leg_profit_giveback_warns_once_without_closing_strategy(self):
        alerts = []
        with (
            patch("ws_monitor.send_alert", side_effect=alerts.append),
            patch("ws_monitor.risk_settings.get", return_value=1000),
            patch.object(self.monitor, "_square_off_strategy") as close,
        ):
            self.monitor._on_ticks(None, [{"instrument_token": 1, "last_price": 70}])
            self.monitor._on_ticks(None, [{"instrument_token": 1, "last_price": 80}])
            self.monitor._on_ticks(None, [{"instrument_token": 1, "last_price": 80}])

        self.assertEqual(len(alerts), 1)
        self.assertIn("SHORT-CE", alerts[0])
        self.assertIn("given back", alerts[0])
        self.assertIn("no order was placed", alerts[0])
        self.assertTrue(self.monitor.positions[1]["profit_decline_warning"])
        self.assertEqual(self.monitor.positions[1]["peak_unrealised_profit"], 30)
        close.assert_not_called()

        output = mock_open()
        with patch("builtins.open", output):
            PositionMonitor._write_snapshot(self.monitor)
        snapshot = json.loads("".join(
            call.args[0] for call in output().write.call_args_list
        ))
        warned_leg = next(
            pos for pos in snapshot["positions"]
            if pos["tradingsymbol"] == "SHORT-CE"
        )
        self.assertTrue(warned_leg["profit_decline_warning"])
        self.assertAlmostEqual(warned_leg["profit_giveback_pct"], 100 / 3)

    def test_manual_exit_is_queued_once_and_closes_only_requested_strategy(self):
        self.monitor.positions[3] = {
            "tradingsymbol": "OTHER", "quantity": 1, "buy_value": 20,
            "sell_value": 0, "last_price": 22, "strategy_id": "strategy-2",
        }
        self.monitor.strategies["strategy-2"] = {
            "underlying": "BANKNIFTY", "tokens": {3}, "lots": 1,
        }
        self.risk.open_positions = 2
        self.risk.per_underlying_lots["BANKNIFTY"] = 1
        worker = Mock()
        with patch("ws_monitor.threading.Thread", return_value=worker):
            self.assertEqual(self.monitor.request_manual_exit("strategy-1"), "accepted")
            self.assertEqual(self.monitor.request_manual_exit("strategy-1"), "pending")
            self.assertEqual(self.monitor.request_manual_exit("missing"), "not_found")
        worker.start.assert_called_once()
        self.assertTrue(self.monitor.strategy_exit_states()["strategy-1"]["pending"])
        submitted = []
        with (
            patch("ws_monitor.place_order_leg", side_effect=lambda kite, leg, tag, mode=None: (
                submitted.append((leg["symbol"], tag)) or {"status": "paper"}
            )),
            patch("ws_monitor.log_trade") as ledger,
            patch("ws_monitor.send_alert"),
        ):
            self.monitor._manual_exit_worker("strategy-1")
        self.assertEqual(submitted, [("SHORT-CE", "manualexit"), ("LONG-CE", "manualexit")])
        self.assertEqual(ledger.call_args_list[0].args[2], "manualexit")
        self.assertEqual(set(self.monitor.strategies), {"strategy-2"})
        self.assertEqual(self.risk.open_positions, 1)
        self.assertIn(3, self.monitor.positions)
        self.assertTrue(self.monitor.strategy_exit_states()["strategy-1"]["closed"])

    def test_manual_exit_never_sells_hedge_if_short_exit_fails(self):
        self.monitor.strategies["strategy-1"]["manual_exit"] = True
        with (
            patch("ws_monitor.config.MODE", "live"),
            patch("ws_monitor.place_order_leg", return_value={
                "status": "unknown", "error": "cancellation not confirmed",
            }) as place,
            patch("ws_monitor.log_trade"),
            patch("ws_monitor.send_alert"),
        ):
            self.monitor._square_off_strategy("strategy-1")
        self.assertEqual(place.call_count, 1)
        self.assertEqual(place.call_args.args[1]["symbol"], "SHORT-CE")
        self.assertEqual(set(self.monitor.positions), {1, 2})
        state = self.monitor.strategy_exit_states()["strategy-1"]
        self.assertTrue(state["pending"])
        self.assertTrue(state["requires_broker_sync"])
        self.assertTrue(state["requires_operator_check"])
        self.assertEqual(self.monitor.request_manual_exit("strategy-1"), "pending")

    def test_sensex_exit_uses_bfo_when_position_exchange_is_missing(self):
        self.monitor.strategies["strategy-1"]["underlying"] = "SENSEX"
        submitted = []
        with (
            patch("ws_monitor.place_order_leg", side_effect=lambda _kite, leg, tag, mode=None: (
                submitted.append(dict(leg)) or {"status": "paper"}
            )),
            patch("ws_monitor.log_trade"),
        ):
            self.monitor._square_off_strategy("strategy-1")

        self.assertEqual([leg["exchange"] for leg in submitted], ["BFO", "BFO"])

    def test_paper_manual_exit_retries_without_ticks(self):
        self.monitor.strategies["strategy-1"].update({
            "exit_pending": True, "manual_exit": True, "next_retry_at": 0,
        })
        self.monitor._schedule_safety_check = Mock()
        with (
            patch("ws_monitor.config.MODE", "paper"),
            patch("ws_monitor.place_order_leg", return_value={"status": "paper"}) as place,
            patch("ws_monitor.log_trade"),
        ):
            self.monitor._safety_check()
        self.assertEqual(place.call_count, 2)
        self.assertEqual(self.monitor.open_strategy_count(), 0)

    def test_manual_exit_thread_failure_stays_visible_and_guarded(self):
        self.monitor.strategies["strategy-1"]["exit_pending"] = True
        with (
            patch("ws_monitor.config.MODE", "live"),
            patch.object(self.monitor, "_square_off_strategy", side_effect=RuntimeError("failed")),
            patch("ws_monitor.send_alert") as alert,
        ):
            self.monitor._manual_exit_worker("strategy-1")
        state = self.monitor.strategy_exit_states()["strategy-1"]
        self.assertTrue(state["pending"])
        self.assertTrue(state["requires_operator_check"])
        alert.assert_called_once()

    def test_manual_exit_with_untracked_leg_does_not_close_other_legs(self):
        self.monitor.positions.pop(1)
        with (
            patch("ws_monitor.config.MODE", "live"),
            patch("ws_monitor.place_order_leg") as place,
            patch("ws_monitor.send_alert") as alert,
        ):
            self.monitor._square_off_strategy("strategy-1")
        place.assert_not_called()
        alert.assert_called_once()
        self.assertTrue(self.monitor.strategy_exit_states()["strategy-1"]["requires_operator_check"])

    def test_uncertain_manual_exit_cannot_be_retried_from_position_snapshot(self):
        strategy = self.monitor.strategies["strategy-1"]
        strategy.update({
            "exit_pending": True, "manual_exit": True,
            "requires_broker_sync": True, "requires_operator_check": True,
        })
        self.monitor._schedule_safety_check = Mock()
        with (
            patch("ws_monitor.config.MODE", "live"),
            patch("ws_monitor.get_live_positions", return_value=[
                {"instrument_token": 1, "quantity": 0},
                {"instrument_token": 2, "quantity": 0},
            ]),
            patch("ws_monitor.risk_settings.set_automatic_entries_paused"),
            patch("ws_monitor.place_order_leg") as place,
        ):
            self.monitor._safety_check()
        place.assert_not_called()
        self.assertEqual(set(self.monitor.positions), {1, 2})
        self.assertTrue(self.monitor.strategy_exit_states()["strategy-1"]["requires_operator_check"])

    def test_manual_exit_worker_start_failure_remains_pending(self):
        with (
            patch("ws_monitor.threading.Thread", side_effect=RuntimeError("cannot start")),
            patch("ws_monitor.send_alert") as alert,
        ):
            self.assertEqual(self.monitor.request_manual_exit("strategy-1"), "pending")
        self.assertTrue(self.monitor.strategy_exit_states()["strategy-1"]["pending"])
        alert.assert_called_once()

    def test_stopped_monitor_refuses_manual_exit(self):
        self.monitor._stopped.set()
        self.assertEqual(self.monitor.request_manual_exit("strategy-1"), "unavailable")

    def test_tick_batch_publishes_all_updated_leg_prices_once(self):
        snapshots = []

        def capture_snapshot():
            snapshots.append([pos["last_price"] for pos in self.monitor.positions.values()])

        with (
            patch.object(self.monitor, "_write_snapshot", side_effect=capture_snapshot),
            patch("ws_monitor.time.time", return_value=100),
            patch("ws_monitor.risk_settings.get", return_value=30),
        ):
            self.monitor._on_ticks(None, [
                {"instrument_token": 1, "last_price": 85},
                {"instrument_token": 2, "last_price": 45},
            ])
            self.monitor._on_ticks(None, [
                {"instrument_token": 1, "last_price": 86},
            ])
        self.assertEqual(snapshots, [[85, 45]])

    def test_ticks_publish_prices_even_when_strategy_metrics_are_unavailable(self):
        self.monitor.positions[2]["last_price"] = None
        with patch.object(self.monitor, "_write_snapshot") as publish:
            self.monitor._on_ticks(None, [
                {"instrument_token": 1, "last_price": 85},
            ])
        publish.assert_called_once_with()

    def test_snapshot_calculates_rupee_pnl_even_with_zero_entry_value(self):
        self.monitor.positions[2]["buy_value"] = 0
        output = mock_open()
        with patch("builtins.open", output):
            PositionMonitor._write_snapshot(self.monitor)
        snapshot = json.loads("".join(call.args[0] for call in output().write.call_args_list))
        self.assertEqual(snapshot["positions"][0]["unrealised"], 20)
        self.assertEqual(snapshot["positions"][1]["unrealised"], 40)
        self.assertIsNone(snapshot["positions"][1]["pnl_pct"])

    def test_tick_batch_does_not_stop_on_intermediate_leg_valuation(self):
        self.monitor._last_snapshot_write = 0
        self.monitor.positions[1]["last_price"] = 100
        self.monitor.positions[2]["last_price"] = 50
        with (
            patch("ws_monitor.risk_settings.get", return_value=30),
            patch.object(self.monitor, "_square_off_strategy") as close,
        ):
            self.monitor._on_ticks(None, [
                {"instrument_token": 1, "last_price": 120},
                {"instrument_token": 2, "last_price": 70},
            ])
        close.assert_not_called()
        self.assertEqual(self.monitor._strategy_metrics("strategy-1"), (0, 0))

    def test_tick_batch_still_triggers_genuine_stop(self):
        self.monitor._last_snapshot_write = 0
        with (
            patch("ws_monitor.risk_settings.get", return_value=30),
            patch("ws_monitor.send_alert"),
            patch.object(self.monitor, "_square_off_strategy") as close,
        ):
            self.monitor._on_ticks(None, [
                {"instrument_token": 1, "last_price": 120},
                {"instrument_token": 2, "last_price": 50},
            ])
        close.assert_called_once_with("strategy-1")

    def test_paper_registration_uses_one_quote_batch_and_starts_at_zero_pnl(self):
        self.monitor.positions.clear()
        self.monitor.strategies.clear()
        self.monitor.kite_rest = Mock()
        self.monitor.kite_rest.quote.return_value = {
            "NFO:SHORT-CE": {"instrument_token": 1, "last_price": 100},
            "NFO:LONG-CE": {"instrument_token": 2, "last_price": 50},
        }
        legs = [
            {"symbol": "SHORT-CE", "side": "SELL", "qty": 1},
            {"symbol": "LONG-CE", "side": "BUY", "qty": 1},
        ]
        with patch("ws_monitor.config.MODE", "paper"):
            registered = self.monitor.register_strategy_fill(
                "NIFTY", legs, [{"status": "paper"}] * 2, 1
            )
        self.assertTrue(registered)
        self.monitor.kite_rest.quote.assert_called_once_with(
            ["NFO:SHORT-CE", "NFO:LONG-CE"]
        )
        strategy_id = next(iter(self.monitor.strategies))
        self.assertEqual(self.monitor._strategy_metrics(strategy_id), (0, 0))

    def test_register_sensex_fill_uses_bfo_when_leg_exchange_is_missing(self):
        self.monitor.positions.clear()
        self.monitor.strategies.clear()
        self.monitor.kite_rest = Mock()
        self.monitor.kite_rest.quote.return_value = {
            "BFO:SENSEX-CE": {"instrument_token": 11, "last_price": 100},
        }
        with patch("ws_monitor.config.MODE", "paper"):
            registered = self.monitor.register_strategy_fill(
                "SENSEX",
                [{"symbol": "SENSEX-CE", "side": "SELL", "qty": 1}],
                [{"status": "paper"}],
                1,
            )

        self.assertTrue(registered)
        self.monitor.kite_rest.quote.assert_called_once_with(["BFO:SENSEX-CE"])
        self.assertEqual(self.monitor.positions[11]["exchange"], "BFO")

    def test_websocket_connect_resubscribes_tracked_paper_positions(self):
        self.monitor.refresh_positions = lambda: None
        self.monitor.subscribed_tokens.clear()

        self.monitor._on_connect(None, None)

        self.assertEqual(set(self.monitor.kws.subscribed), {1, 2})
        self.assertEqual(self.monitor.subscribed_tokens, {1, 2})
        self.assertEqual(len(self.monitor.kws.modes), 1)
        self.assertEqual(self.monitor.kws.modes[0][0], "ltp")
        self.assertEqual(set(self.monitor.kws.modes[0][1]), {1, 2})

    def test_monitor_start_replaces_stale_snapshot_before_connecting(self):
        self.monitor.kws.connect = Mock()
        self.monitor._schedule_safety_check = Mock()
        self.monitor._write_snapshot = Mock()

        self.monitor.start()

        self.monitor._write_snapshot.assert_called_once_with()
        self.monitor.kws.connect.assert_called_once_with(threaded=True)

    def test_failed_leg_stays_monitored_and_retries(self):
        submitted = []

        def first_attempt(_kite, leg, tag, mode=None):
            submitted.append(leg["symbol"])
            if leg["symbol"] == "LONG-CE":
                return {"status": "error", "error": "rejected"}
            return {"status": "paper"}

        with (
            patch("ws_monitor.place_order_leg", side_effect=first_attempt),
            patch("ws_monitor.log_trade"),
            patch("ws_monitor.send_alert"),
        ):
            self.monitor._square_off_strategy("strategy-1")

        self.assertEqual(submitted, ["SHORT-CE", "LONG-CE"])
        self.assertNotIn(1, self.monitor.positions)
        self.assertIn(2, self.monitor.positions)
        self.assertEqual(self.risk.open_positions, 1)
        self.assertEqual(self.risk.per_underlying_lots["NIFTY"], 1)

        self.monitor.strategies["strategy-1"]["next_retry_at"] = time.time() + 60
        with (
            patch("ws_monitor.place_order_leg") as place,
            patch("ws_monitor.risk_settings.get", return_value=1),
        ):
            self.monitor._check_tick({"instrument_token": 2, "last_price": 100})
        place.assert_not_called()

        self.monitor.strategies["strategy-1"]["next_retry_at"] = 0
        with (
            patch("ws_monitor.place_order_leg", return_value={"status": "paper"}),
            patch("ws_monitor.log_trade"),
            patch("ws_monitor.send_alert"),
            patch("ws_monitor.risk_settings.get", return_value=50),
        ):
            self.monitor._check_tick({"instrument_token": 2, "last_price": 40})

        self.assertNotIn("strategy-1", self.monitor.strategies)
        self.assertEqual(self.risk.open_positions, 0)
        self.assertNotIn("NIFTY", self.risk.per_underlying_lots)

    def test_intraday_square_off_closes_every_strategy_short_leg_first(self):
        submitted = []

        def close_leg(_kite, leg, tag=None, mode=None):
            submitted.append(leg["symbol"])
            return {"status": "paper"}

        with (
            patch("ws_monitor.place_order_leg", side_effect=close_leg),
            patch("ws_monitor.log_trade"),
            patch("ws_monitor.send_alert"),
        ):
            remaining = self.monitor.square_off_all()

        self.assertEqual(submitted, ["SHORT-CE", "LONG-CE"])
        self.assertEqual(remaining, 0)
        self.assertEqual(self.monitor.open_strategy_count(), 0)
        self.assertEqual(self.risk.open_positions, 0)

    def test_multi_leg_strategy_counts_as_one_lot(self):
        risk = RiskManager(starting_capital=100_000)
        legs = [
            {"symbol": f"LEG-{number}", "side": "BUY", "qty": 65}
            for number in range(4)
        ]

        risk.register_fill("NIFTY", legs, lot_size=65)

        self.assertEqual(risk.open_positions, 1)
        self.assertEqual(risk.per_underlying_lots["NIFTY"], 1)
        self.assertTrue(risk.validate_order_legs(legs, 65, "NIFTY"))
        risk.register_close("NIFTY", 1)
        self.assertEqual(risk.open_positions, 0)
        self.assertNotIn("NIFTY", risk.per_underlying_lots)

    def test_pretrade_checks_use_runtime_risk_settings(self):
        values = {
            "MAX_DAILY_LOSS_RUPEES": 100,
            "MAX_DRAWDOWN_PCT": 50,
            "MAX_OPEN_POSITIONS": 5,
            "MAX_LOTS_PER_TRADE": 1,
            "MAX_LOTS_PER_UNDERLYING": 2,
            "MAX_BID_ASK_SPREAD_PCT": 5,
            "VIX_SPIKE_HALT_PCT": 10,
            "MIN_ENTRY_INTERVAL_MINUTES": 0,
            "REQUIRE_FLAT_BEFORE_ENTRY": "yes",
            "ENABLE_DAY_DIRECTION_FILTER": "yes",
        }
        dynamic_risk = RiskManager(starting_capital=100_000)

        with (
            patch.object(
                risk_manager.risk_settings,
                "get",
                side_effect=lambda key: values[key],
            ),
            patch.object(dynamic_risk, "kill_switch_active", return_value=False),
            patch.object(dynamic_risk, "past_entry_cutoff", return_value=False),
            patch.object(risk_manager, "send_alert"),
        ):
            dynamic_risk.daily_pnl = -101
            self.assertFalse(dynamic_risk.can_trade())

            values["MAX_DAILY_LOSS_RUPEES"] = 200
            self.assertTrue(dynamic_risk.can_trade())

            two_lot_leg = [{"symbol": "TEST", "side": "BUY", "qty": 130}]
            self.assertFalse(dynamic_risk.validate_order_legs(
                two_lot_leg, lot_size=65, underlying="NIFTY",
            ))
            values["MAX_LOTS_PER_TRADE"] = 2
            self.assertTrue(dynamic_risk.validate_order_legs(
                two_lot_leg, lot_size=65, underlying="NIFTY",
            ))

            self.assertTrue(dynamic_risk.vix_spike_halt(111, 100))
            values["VIX_SPIKE_HALT_PCT"] = 20
            self.assertFalse(dynamic_risk.vix_spike_halt(111, 100))

            class Kite:
                def quote(self, symbols):
                    return {
                        symbols[0]: {
                            "depth": {
                                "buy": [{"price": 94}],
                                "sell": [{"price": 100}],
                            }
                        }
                    }

            self.assertFalse(dynamic_risk.check_liquidity(Kite(), "TEST"))
            values["MAX_BID_ASK_SPREAD_PCT"] = 6
            self.assertTrue(dynamic_risk.check_liquidity(Kite(), "TEST"))

    def test_partial_exit_retries_only_remaining_quantity(self):
        self.monitor.positions[1].update({
            "quantity": -10,
            "sell_value": 1000,
            "last_price": 90,
        })
        submitted = []

        def partial_exit(_kite, leg, tag=None, mode=None):
            submitted.append(dict(leg))
            if leg["symbol"] == "SHORT-CE":
                return {
                    "status": "partial",
                    "filled_quantity": 4,
                    "average_price": 90,
                    "error": "cancelled",
                }
            return {"status": "error", "error": "rejected"}

        with (
            patch("ws_monitor.place_order_leg", side_effect=partial_exit),
            patch("ws_monitor.log_trade"),
            patch("ws_monitor.send_alert"),
        ):
            self.monitor._square_off_strategy("strategy-1")

        self.assertEqual(submitted[0]["qty"], 10)
        self.assertEqual(self.monitor.positions[1]["quantity"], -6)
        self.assertEqual(self.monitor.positions[1]["sell_value"], 600)
        self.assertEqual(self.risk.daily_pnl, 40)

        self.monitor.strategies["strategy-1"]["next_retry_at"] = 0
        retried = []

        def complete_exit(_kite, leg, tag=None, mode=None):
            retried.append(dict(leg))
            return {"status": "paper"}

        with (
            patch("ws_monitor.place_order_leg", side_effect=complete_exit),
            patch("ws_monitor.log_trade"),
            patch("ws_monitor.send_alert"),
            patch("ws_monitor.risk_settings.get", return_value=50),
        ):
            self.monitor._check_tick({"instrument_token": 1, "last_price": 90})

        self.assertEqual(retried[0]["qty"], 6)

    def test_broker_closed_leg_forces_remaining_strategy_exit(self):
        broker_positions = [
            {
                "instrument_token": 1,
                "tradingsymbol": "SHORT-CE",
                "quantity": 0,
                "buy_value": 100,
                "sell_value": 100,
                "last_price": 100,
            },
            {
                "instrument_token": 2,
                "tradingsymbol": "LONG-CE",
                "quantity": 1,
                "buy_value": 50,
                "sell_value": 0,
                "last_price": 40,
            },
        ]

        with (
            patch("ws_monitor.config.MODE", "live"),
            patch("ws_monitor.get_live_positions", return_value=broker_positions),
            patch("ws_monitor.order_execution.entry_batch_in_flight", return_value=True),
            patch("ws_monitor.send_alert"),
        ):
            self.monitor.refresh_positions()

        strategy = self.monitor.strategies["strategy-1"]
        self.assertEqual(strategy["tokens"], {2})
        self.assertTrue(strategy["exit_pending"])
        self.assertEqual(strategy["next_retry_at"], 0)


class BrokerReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.monitor = PositionMonitor.__new__(PositionMonitor)
        self.monitor.kite_rest = Mock()
        self.monitor._last_reconciliation_issue = None
        self.monitor._write_broker_reconciliation = Mock()

    def test_position_or_unfilled_order_mismatch_pauses_automatic_entries(self):
        self.monitor.kite_rest.orders.return_value = [{
            "order_id": "order-1",
            "tradingsymbol": "NIFTY-CE",
            "transaction_type": "BUY",
            "quantity": 65,
            "filled_quantity": 20,
            "status": "OPEN",
            "tag": "dyn-sl",
        }]
        with (
            patch("ws_monitor.risk_settings.automatic_entries_paused", side_effect=[False, True]),
            patch("ws_monitor.risk_settings.set_automatic_entries_paused", return_value=True) as pause,
            patch("ws_monitor.send_alert") as alert,
        ):
            self.monitor._reconcile_broker_state(
                [{"instrument_token": 1, "tradingsymbol": "NIFTY-CE", "quantity": -45}],
                {1: {"symbol": "NIFTY-CE", "quantity": -65, "strategy_id": "strategy-1"}},
            )

        result = self.monitor._write_broker_reconciliation.call_args.args[0]
        self.assertEqual(result["status"], "mismatch")
        self.assertTrue(result["automatic_entries_paused"])
        self.assertEqual(len(result["mismatches"]), 2)
        self.assertEqual(result["open_orders"][0]["filled_quantity"], 20)
        pause.assert_called_once_with(True)
        alert.assert_called_once()

    def test_matched_broker_state_does_not_enable_or_pause_entries(self):
        self.monitor.kite_rest.orders.return_value = [{
            "order_id": "order-2",
            "tradingsymbol": "NIFTY-CE",
            "transaction_type": "SELL",
            "quantity": 65,
            "filled_quantity": 65,
            "status": "COMPLETE",
        }]
        with (
            patch("ws_monitor.risk_settings.automatic_entries_paused", return_value=False),
            patch("ws_monitor.risk_settings.set_automatic_entries_paused") as pause,
        ):
            self.monitor._reconcile_broker_state(
                [{"instrument_token": 1, "tradingsymbol": "NIFTY-CE", "quantity": -65}],
                {1: {"symbol": "NIFTY-CE", "quantity": -65, "strategy_id": "strategy-1"}},
            )

        result = self.monitor._write_broker_reconciliation.call_args.args[0]
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["recent_orders"][0]["filled_quantity"], 65)
        pause.assert_not_called()


class EntryCooldownTests(unittest.TestCase):
    def setUp(self):
        self.tz = config.MARKET_TIMEZONE
        self.entry_time = datetime.datetime(2026, 12, 2, 10, 0, tzinfo=self.tz)
        values = {"MIN_ENTRY_INTERVAL_MINUTES": 60, "REQUIRE_FLAT_BEFORE_ENTRY": "yes"}
        real_get = risk_manager.risk_settings.get
        patcher = patch.object(
            risk_manager.risk_settings, "get",
            side_effect=lambda key: values[key] if key in values else real_get(key),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.risk = RiskManager(starting_capital=100_000)

    def test_entry_sets_last_entry_time_and_enforces_one_hour_cooldown(self):
        legs = [{"symbol": "NIFTY-CE", "side": "BUY", "qty": 65}]
        self.risk.register_fill("NIFTY", legs, lot_size=65, entry_time=self.entry_time)
        self.assertEqual(self.risk.last_entry_time, self.entry_time)

        # Close position at 10:15 AM
        self.risk.register_close("NIFTY", 1)
        self.assertEqual(self.risk.open_positions, 0)

        # At 10:15 AM (15 mins after entry), cooldown is active
        at_10_15 = self.entry_time + datetime.timedelta(minutes=15)
        self.assertEqual(
            self.risk.entry_cooldown_seconds_remaining(now=at_10_15), 45 * 60
        )
        self.assertFalse(self.risk.can_trade(now=at_10_15))

        # At 10:59 AM (59 mins after entry), cooldown still active
        at_10_59 = self.entry_time + datetime.timedelta(minutes=59)
        self.assertEqual(
            self.risk.entry_cooldown_seconds_remaining(now=at_10_59), 60
        )
        self.assertFalse(self.risk.can_trade(now=at_10_59))

        # At 11:00 AM (60 mins after entry), cooldown expired and flat -> can trade
        at_11_00 = self.entry_time + datetime.timedelta(minutes=60)
        self.assertEqual(self.risk.entry_cooldown_seconds_remaining(now=at_11_00), 0)
        self.assertTrue(self.risk.can_trade(now=at_11_00))

    def test_require_flat_blocks_new_trade_even_if_cooldown_elapsed(self):
        legs = [{"symbol": "NIFTY-CE", "side": "BUY", "qty": 65}]
        self.risk.register_fill("NIFTY", legs, lot_size=65, entry_time=self.entry_time)

        # Position is STILL open at 11:15 AM (75 mins after entry)
        at_11_15 = self.entry_time + datetime.timedelta(minutes=75)
        self.assertEqual(self.risk.entry_cooldown_seconds_remaining(now=at_11_15), 0)
        self.assertFalse(self.risk.can_trade(now=at_11_15))

        # Now strategy closes at 11:20 AM -> can trade
        self.risk.register_close("NIFTY", 1)
        at_11_20 = self.entry_time + datetime.timedelta(minutes=80)
        self.assertTrue(self.risk.can_trade(now=at_11_20))

    def test_zero_interval_disables_cooldown(self):
        legs = [{"symbol": "NIFTY-CE", "side": "BUY", "qty": 65}]
        self.risk.register_fill("NIFTY", legs, lot_size=65, entry_time=self.entry_time)
        self.risk.register_close("NIFTY", 1)

        at_10_05 = self.entry_time + datetime.timedelta(minutes=5)
        orig_get = risk_manager.risk_settings.get
        with patch.object(
            risk_manager.risk_settings,
            "get",
            side_effect=lambda k: 0 if k == "MIN_ENTRY_INTERVAL_MINUTES" else orig_get(k),
        ):
            self.assertEqual(self.risk.entry_cooldown_seconds_remaining(now=at_10_05), 0)
            self.assertTrue(self.risk.can_trade(now=at_10_05))


class DayDirectionFilterTests(unittest.TestCase):
    def setUp(self):
        real_get = risk_manager.risk_settings.get
        patcher = patch.object(
            risk_manager.risk_settings, "get",
            side_effect=lambda key: "yes" if key == "ENABLE_DAY_DIRECTION_FILTER" else real_get(key),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.risk = RiskManager(starting_capital=100_000)

    def _mock_kite(self, ltp, prev_close, today_open):
        kite = Mock()
        kite.quote.return_value = {
            "NSE:NIFTY 50": {
                "last_price": ltp,
                "ohlc": {"close": prev_close, "open": today_open},
            }
        }
        return kite

    def test_bullish_strategy_blocked_on_red_day_or_below_open(self):
        # Spot is down from yesterday's close
        kite = self._mock_kite(ltp=24100, prev_close=24150, today_open=24120)
        self.assertFalse(self.risk.check_day_direction(kite, "NIFTY", "bull_call"))
        self.assertFalse(self.risk.check_day_direction(kite, "NIFTY", "bullish"))

        # Spot is up from yesterday's close but below today's open
        kite = self._mock_kite(ltp=24150, prev_close=24100, today_open=24180)
        self.assertFalse(self.risk.check_day_direction(kite, "NIFTY", "bull_call"))

        # Spot is up from both -> approved
        kite = self._mock_kite(ltp=24200, prev_close=24100, today_open=24150)
        self.assertTrue(self.risk.check_day_direction(kite, "NIFTY", "bull_call"))
        self.assertTrue(self.risk.check_day_direction(kite, "NIFTY", "bullish"))

    def test_bearish_strategy_blocked_on_green_day_or_above_open(self):
        # Spot is up from yesterday's close
        kite = self._mock_kite(ltp=24200, prev_close=24150, today_open=24180)
        self.assertFalse(self.risk.check_day_direction(kite, "NIFTY", "bear_put"))
        self.assertFalse(self.risk.check_day_direction(kite, "NIFTY", "bearish"))

        # Spot is down from close but above today's open
        kite = self._mock_kite(ltp=24120, prev_close=24150, today_open=24100)
        self.assertFalse(self.risk.check_day_direction(kite, "NIFTY", "bear_put"))

        # Spot is down from both -> approved
        kite = self._mock_kite(ltp=24080, prev_close=24150, today_open=24100)
        self.assertTrue(self.risk.check_day_direction(kite, "NIFTY", "bear_put"))
        self.assertTrue(self.risk.check_day_direction(kite, "NIFTY", "bearish"))

    def test_non_directional_strategies_always_pass(self):
        kite = self._mock_kite(ltp=24100, prev_close=24150, today_open=24120)
        self.assertTrue(self.risk.check_day_direction(kite, "NIFTY", "neutral"))
        self.assertTrue(self.risk.check_day_direction(kite, "NIFTY", "volatile"))

    def test_filter_disabled_passes_all(self):
        kite = self._mock_kite(ltp=24100, prev_close=24150, today_open=24120)
        with patch.object(
            risk_manager.risk_settings, "get",
            side_effect=lambda k: "no" if k == "ENABLE_DAY_DIRECTION_FILTER" else risk_manager.risk_settings.get(k),
        ):
            self.assertTrue(self.risk.check_day_direction(kite, "NIFTY", "bull_call"))


if __name__ == "__main__":
    unittest.main()
