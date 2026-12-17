import datetime
from contextlib import ExitStack
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import dashboard
import main
import strategies


class FakeThread:
    created = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        FakeThread.created = self

    def start(self):
        self.started = True


class MainEntrypointTests(unittest.TestCase):
    def test_automatic_entry_pause_skips_entries_but_keeps_position_monitor(self):
        with (
            patch.object(main, "RiskManager") as risk_class,
            patch.object(main, "PositionMonitor") as monitor_class,
            patch.object(main, "get_instrument_token", return_value=123),
            patch.object(main, "get_india_vix", return_value=17),
            patch.object(main, "market_is_open", side_effect=[True, False]),
            patch.object(main, "market_now", return_value=datetime.datetime(
                2026, 11, 17, 11, 0, tzinfo=main.config.MARKET_TIMEZONE,
            )),
            patch.object(main.risk_settings, "automatic_entries_paused", return_value=True),
            patch.object(main, "_write_status_snapshot") as status,
            patch.object(main, "send_alert"),
            patch.object(main, "send_daily_summary"),
            patch.object(main.time, "sleep"),
            patch.object(main, "execute_legs") as execute,
        ):
            main.run_trading_day(object(), Mock(access_token="test"))

        risk_class.return_value.can_trade.assert_not_called()
        execute.assert_not_called()
        monitor_class.return_value.start.assert_called_once()
        monitor_class.return_value.stop.assert_called_once()
        self.assertEqual(status.call_args.kwargs["phase"], "automatic-entries-paused")

    def test_automatic_entry_pause_is_rechecked_before_order_placement(self):
        chain = [
            {"tradingsymbol": "SHORT-PE", "instrument_token": 1},
            {"tradingsymbol": "HEDGE-PE", "instrument_token": 2},
        ]
        with (
            patch.object(main.config, "MODE", "paper"),
            patch.object(main.config, "UNDERLYINGS", {
                "NIFTY": {
                    "index_exchange": "NSE", "index_symbol": "NIFTY 50",
                    "option_exchange": "NFO",
                },
            }),
            patch.object(main, "RiskManager") as risk_class,
            patch.object(main, "PositionMonitor") as monitor_class,
            patch.object(main, "get_instrument_token", return_value=123),
            patch.object(main, "get_india_vix", return_value=17),
            patch.object(main, "get_vix_percentile", return_value=50),
            patch.object(main, "get_lot_size", return_value=65),
            patch.object(main, "get_nearest_expiry"),
            patch.object(main, "get_option_chain", return_value=chain),
            patch.object(main, "entry_signal", return_value=("bullish", 30, "test")),
            patch.object(main, "STRATEGY_MAP", {
                "bullish": Mock(return_value=[
                    {"symbol": "SHORT-PE", "side": "SELL", "qty": 65},
                    {"symbol": "HEDGE-PE", "side": "BUY", "qty": 65},
                ]),
            }),
            patch.object(main, "market_is_open", side_effect=[True, False]),
            patch.object(main, "market_now", return_value=datetime.datetime(
                2026, 11, 17, 11, 0, tzinfo=main.config.MARKET_TIMEZONE,
            )),
            patch.object(main, "_automatic_entry_block_reason",
                         side_effect=[None, None, "automatic entries are paused"]),
            patch.object(main.risk_settings, "get", side_effect={
                "ENTRY_REGIME_SOURCE": "15minute", "LOTS_PER_STRATEGY": 1,
            }.__getitem__),
            patch.object(main, "send_alert"),
            patch.object(main, "send_daily_summary"),
            patch.object(main, "_write_status_snapshot"),
            patch.object(main.time, "sleep"),
            patch.object(main, "execute_legs") as execute,
        ):
            risk_class.return_value.can_trade.return_value = True
            risk_class.return_value.check_day_direction.return_value = True
            risk_class.return_value.validate_order_legs.return_value = True
            risk_class.return_value.check_trade_economics.return_value = True
            monitor_class.return_value.has_token_overlap.return_value = False
            monitor_class.return_value.square_off_all.return_value = 0

            main.run_trading_day(object(), Mock(access_token="test"))

        execute.assert_not_called()
        risk_class.return_value.check_trade_economics.assert_called_once()

    def test_scaled_orders_go_through_risk_and_cost_checks_in_paper_and_live(self):
        for mode, economics_ok, final_risk_ok in [
            ("paper", False, True), ("live", False, True),
            ("paper", True, True), ("live", True, True),
            ("paper", True, False),
        ]:
            build_legs = Mock(side_effect=lambda kite, underlying, chain, qty: [
                {"symbol": "SHORT-PE", "side": "SELL", "qty": qty},
                {"symbol": "HEDGE-PE", "side": "BUY", "qty": qty},
            ])
            chain = [
                {"tradingsymbol": "SHORT-PE", "instrument_token": 1},
                {"tradingsymbol": "HEDGE-PE", "instrument_token": 2},
            ]
            with self.subTest(mode=mode, economics_ok=economics_ok, final_risk_ok=final_risk_ok), ExitStack() as stack:
                for context in (
                    patch.object(main.config, "MODE", mode),
                    patch.object(main.config, "UNDERLYINGS", {"NIFTY": {"index_exchange": "NSE", "index_symbol": "NIFTY 50", "option_exchange": "NFO"}}),
                    patch.object(main, "get_instrument_token", return_value=123),
                    patch.object(main, "get_india_vix", return_value=17),
                    patch.object(main, "get_vix_percentile", return_value=50),
                    patch.object(main, "get_lot_size", return_value=65),
                    patch.object(main, "get_nearest_expiry"),
                    patch.object(main, "get_option_chain", return_value=chain),
                    patch.object(main, "entry_signal", return_value=("bullish", 30, "test")),
                    patch.object(main, "STRATEGY_MAP", {"bullish": build_legs}),
                    patch.object(main, "market_is_open", side_effect=[True, False]),
                    patch.object(main, "market_now", return_value=datetime.datetime(
                        2026, 11, 17, 12, 0, tzinfo=main.config.MARKET_TIMEZONE,
                    )),
                    patch.object(main, "_automatic_entry_block_reason", return_value=None),
                    patch.object(main, "send_alert"),
                    patch.object(main, "send_daily_summary"),
                    patch.object(main.time, "sleep"),
                    patch.object(main.logging, "info"),
                    patch.object(main.risk_settings, "get", side_effect={
                        "ENTRY_REGIME_SOURCE": "15minute", "LOTS_PER_STRATEGY": 10,
                    }.__getitem__),
                ):
                    stack.enter_context(context)
                risk_class = stack.enter_context(patch.object(main, "RiskManager"))
                monitor_class = stack.enter_context(patch.object(main, "PositionMonitor"))
                status = stack.enter_context(patch.object(main, "_write_status_snapshot"))
                execute = stack.enter_context(patch.object(
                    main, "execute_legs", return_value=[{"status": mode}] * 2,
                ))
                risk = risk_class.return_value
                risk.can_trade.side_effect = [True, True, final_risk_ok]
                risk.check_trade_economics.return_value = economics_ok
                monitor_class.return_value.has_token_overlap.return_value = False
                monitor_class.return_value.square_off_all.return_value = 0

                main.run_trading_day(object(), Mock(access_token="test"))

                risk.check_trade_economics.assert_called_once()
                legs, broker_lot_size, index = risk.validate_order_legs.call_args.args
                self.assertEqual((broker_lot_size, index), (65, "NIFTY"))
                self.assertEqual([leg["qty"] for leg in legs], [650, 650])
                self.assertEqual(risk.check_trade_economics.call_args.args[1], legs)
                if mode == "live":
                    self.assertEqual(risk.check_margin.call_args.args[1], legs)
                if economics_ok and final_risk_ok:
                    execute.assert_called_once()
                    self.assertEqual(execute.call_args.args[1], legs)
                    registration = monitor_class.return_value.register_strategy_fill
                    self.assertEqual(registration.call_args.args, (
                        "NIFTY", legs, [{"status": mode}] * 2, 65,
                    ))
                    self.assertLess(
                        [c[0] for c in risk.mock_calls].index("check_trade_economics"),
                        len(risk.mock_calls) - 1,
                    )
                else:
                    execute.assert_not_called()
                if not economics_ok:
                    self.assertIn(
                        "economics rejected",
                        status.call_args_list[0].args[3]["NIFTY"],
                    )

    def test_vix_network_failure_recovers_without_losing_monitor_or_square_off(self):
        for error in (main.ConnectionError("DNS unavailable"), main.Timeout("quote timeout")):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(main.config, "MODE", "paper"),
                patch.object(main, "RiskManager") as risk_class,
                patch.object(main, "PositionMonitor") as monitor_class,
                patch.object(main, "get_instrument_token", return_value=123),
                patch.object(main, "get_india_vix", side_effect=[17.57, error, 17.6]) as vix,
                patch.object(main, "market_is_open", side_effect=[True, True, True, False]),
                patch.object(main, "market_now", side_effect=[
                    datetime.datetime(2026, 11, 11, hour, minute, tzinfo=main.config.MARKET_TIMEZONE)
                    for hour, minute in [(14, 55), (14, 56), (15, 15)]
                ]),
                patch.object(main, "_write_status_snapshot") as status,
                patch.object(main, "_automatic_entry_block_reason", return_value=None),
                patch.object(main, "send_alert") as alert,
                patch.object(main, "send_daily_summary"),
                patch.object(main.time, "sleep"),
            ):
                risk_class.return_value.can_trade.return_value = False
                monitor = monitor_class.return_value
                monitor.square_off_all.return_value = 0

                main.run_trading_day(object(), Mock(access_token="test"))

                monitor_class.assert_called_once()
                monitor.start.assert_called_once()
                monitor.stop.assert_called_once()
                self.assertEqual(monitor.square_off_all.call_count, 2)
                self.assertEqual(vix.call_count, 3)
                risk_class.return_value.can_trade.assert_called_once_with(17.6, 17.57)
                self.assertEqual(status.call_args_list[0].kwargs["phase"], "waiting-for-vix")
                messages = [call.args[0] for call in alert.call_args_list]
                self.assertTrue(any("New entries paused" in message for message in messages))
                self.assertTrue(any("VIX quotes restored" in message for message in messages))

    def test_square_off_does_not_require_a_fresh_vix_quote(self):
        with (
            patch.object(main, "RiskManager"),
            patch.object(main, "PositionMonitor") as monitor_class,
            patch.object(main, "get_instrument_token", return_value=123),
            patch.object(main, "get_india_vix", side_effect=[17.57, main.ConnectionError("offline")]) as vix,
            patch.object(main, "market_is_open", side_effect=[True, False]),
            patch.object(main, "market_now", return_value=datetime.datetime(
                2026, 11, 11, 15, 15, tzinfo=main.config.MARKET_TIMEZONE
            )),
            patch.object(main, "_write_status_snapshot"),
            patch.object(main, "send_alert"),
            patch.object(main, "send_daily_summary"),
            patch.object(main.time, "sleep"),
        ):
            monitor_class.return_value.square_off_all.return_value = 0
            main.run_trading_day(object(), Mock(access_token="test"))
            vix.assert_called_once()
            self.assertEqual(monitor_class.return_value.square_off_all.call_count, 2)

    def test_regime_source_fetches_only_enabled_timeframes(self):
        now = datetime.datetime(2026, 11, 6, 11, 0, tzinfo=main.config.MARKET_TIMEZONE)
        details = {
            "regime": "bullish", "adx": 30, "candle_date": "2026-11-05",
            "close": 120, "ma20": 110, "ma50": 100, "reason": "aligned",
        }
        for source, intervals, expected_adx in [
            ("daily", [None], 30),
            ("15minute", ["15minute"], 36),
            ("both", [None, "15minute"], 30),
        ]:
            with (
                self.subTest(source=source),
                patch.object(main, "get_historical", return_value=[]) as history,
                patch.object(main, "completed_daily_regime_details", return_value=details),
                patch.object(main, "classify_15minute_confirmation", return_value="bullish"),
                patch.object(main, "compute_adx", return_value=36),
            ):
                regime, adx, label = main.entry_signal(
                    object(), "NIFTY", 123, 50, now, source,
                )
                self.assertEqual(regime, "bullish")
                self.assertEqual(adx, expected_adx)
                self.assertIn(f"source={source}", label)
                self.assertEqual(
                    [call.kwargs.get("interval") for call in history.call_args_list],
                    intervals,
                )

    def test_high_vix_blocks_every_source(self):
        for source in ("daily", "15minute", "both"):
            with (
                self.subTest(source=source),
                patch.object(main, "get_historical") as history,
                patch.object(main.risk_settings, "get", return_value="no"),
            ):
                result = main.entry_signal(object(), "NIFTY", 123, 70, main.market_now(), source)
                self.assertIsNone(result[0])
                history.assert_not_called()

    def test_volatile_option_allows_straddle_at_threshold_for_every_source(self):
        for source in ("daily", "15minute", "both"):
            for percentile in (70, 90):
                with (
                    self.subTest(source=source, percentile=percentile),
                    patch.object(main, "get_historical") as history,
                    patch.object(main.risk_settings, "get", return_value="yes") as setting,
                ):
                    regime, adx, label = main.entry_signal(
                        object(), "NIFTY", 123, percentile, main.market_now(), source,
                    )
                    self.assertEqual(regime, "volatile")
                    self.assertIn("enabled", label)
                    self.assertEqual(
                        main.select_directional_strategy(regime, adx, percentile),
                        "volatile",
                    )
                    self.assertIs(main.STRATEGY_MAP["volatile"], strategies.volatile)
                    setting.assert_called_once_with("RUN_VOLATILE_STRATEGY")
                    history.assert_not_called()

    def test_volatile_option_does_not_override_lower_vix_regime(self):
        with (
            patch.object(main.risk_settings, "get", side_effect=lambda key: "45" if key == "INTRADAY_REGIME_MINUTES" else "yes") as setting,
            patch.object(main, "get_historical", return_value=[]),
            patch.object(main, "classify_15minute_confirmation", return_value="bearish"),
            patch.object(main, "compute_adx", return_value=30),
        ):
            regime, _, _ = main.entry_signal(
                object(), "NIFTY", 123, 69.9, main.market_now(), "15minute",
            )
        self.assertEqual(regime, "bearish")
        setting.assert_called_once_with("INTRADAY_REGIME_MINUTES")

    def test_entry_signal_skips_missing_or_conflicting_enabled_signals(self):
        for source, daily, intraday in [
            ("daily", None, "bullish"),
            ("15minute", "bullish", None),
            ("both", "bullish", "bearish"),
            ("both", None, "bullish"),
            ("both", "bullish", None),
        ]:
            details = {
                "regime": daily, "reason": "test", "adx": 30,
                "candle_date": "2026-11-05", "close": 120, "ma20": 110, "ma50": 100,
            }
            with (
                self.subTest(source=source, daily=daily, intraday=intraday),
                patch.object(main, "get_historical", return_value=[]),
                patch.object(main, "completed_daily_regime_details", return_value=details),
                patch.object(main, "classify_15minute_confirmation", return_value=intraday),
            ):
                result = main.entry_signal(
                    object(), "NIFTY", 123, 50, main.market_now(), source,
                )
                self.assertIsNone(result[0])

    def test_market_hours_are_evaluated_in_india_time(self):
        utc = ZoneInfo("UTC")

        self.assertTrue(main.market_is_open(
            datetime.datetime(2026, 9, 28, 3, 45, tzinfo=utc),
        ))
        self.assertTrue(main.market_is_open(
            datetime.datetime(2026, 9, 28, 10, 0, tzinfo=utc),
        ))
        self.assertFalse(main.market_is_open(
            datetime.datetime(2026, 9, 28, 3, 44, tzinfo=utc),
        ))
        self.assertFalse(main.market_is_open(
            datetime.datetime(2026, 9, 28, 10, 1, tzinfo=utc),
        ))
        self.assertFalse(main.market_is_open(
            datetime.datetime(2026, 10, 3, 4, 0, tzinfo=utc),
        ))

    def test_market_hours_reject_ambiguous_naive_time(self):
        with self.assertRaises(ValueError):
            main.market_is_open(datetime.datetime(2026, 9, 28, 9, 15))

    def test_intraday_exit_policy_times_are_ordered(self):
        self.assertLess(
            main.config.NO_NEW_ENTRY_AFTER,
            main.config.INTRADAY_SQUARE_OFF_AT,
        )
        self.assertLess(
            main.config.INTRADAY_SQUARE_OFF_AT,
            main.config.INTRADAY_EXIT_DEADLINE,
        )
        self.assertLess(
            main.config.INTRADAY_EXIT_DEADLINE,
            datetime.time(15, 30),
        )

    def test_main_authenticates_starts_worker_and_serves_dashboard(self):
        trading_session = object()
        monitor_session = object()

        with (
            patch.object(
                main,
                "get_kite_session",
                side_effect=[trading_session, monitor_session],
            ) as login,
            patch.object(main.threading, "Thread", FakeThread),
            patch.object(main, "write_empty_positions_snapshot") as reset_snapshot,
            patch.object(dashboard, "set_kite_session") as share_session,
            patch("uvicorn.run") as run_server,
        ):
            main.main()

        self.assertEqual(login.call_count, 2)
        reset_snapshot.assert_called_once_with(
            reason="server restarted; waiting for trading worker"
        )
        share_session.assert_called_once_with(trading_session)
        self.assertTrue(FakeThread.created.started)
        self.assertIs(
            FakeThread.created.kwargs["target"],
            main._trading_service,
        )
        self.assertEqual(
            FakeThread.created.kwargs["args"],
            (trading_session, monitor_session),
        )
        run_server.assert_called_once_with(
            dashboard.app,
            host="127.0.0.1",
            port=main.config.DASHBOARD_PORT,
        )


if __name__ == "__main__":
    unittest.main()
