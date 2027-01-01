import datetime
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import config
import custom_analytics
import custom_runs
import custom_strategies
import dashboard
import regime_classifier
from custom_strategies import CustomRunError
from pricing import bs_greeks, bs_price, implied_volatility
from risk_manager import RiskManager
from ws_monitor import PositionMonitor

IST = config.MARKET_TIMEZONE


def chain(expiry=datetime.date(2026, 1, 29)):
    rows = []
    for strike in range(24800, 25301, 50):
        for kind in ("CE", "PE"):
            rows.append({
                "strike": strike, "instrument_type": kind, "expiry": expiry,
                "tradingsymbol": f"NIFTY{strike}{kind}",
            })
    return rows


class BuildIronButterflyTests(unittest.TestCase):
    def test_body_at_atm_with_wings_and_wings_bought_first(self):
        plan = custom_strategies.build_iron_butterfly(25012, chain(), 65, wing_points=200)
        self.assertEqual(
            [(leg["side"], leg["symbol"]) for leg in plan["legs"]],
            [("BUY", "NIFTY25200CE"), ("BUY", "NIFTY24800PE"),
             ("SELL", "NIFTY25000CE"), ("SELL", "NIFTY25000PE")],
        )
        self.assertEqual(plan["details"]["atm_strike"], 25000)
        self.assertEqual(plan["details"]["call_wing_points"], 200)
        self.assertEqual(plan["details"]["put_wing_points"], 200)
        self.assertEqual({leg["qty"] for leg in plan["legs"]}, {65})

    def test_default_wing_is_about_one_percent_of_spot(self):
        plan = custom_strategies.build_iron_butterfly(25000, chain(), 65)
        self.assertEqual(plan["details"]["call_wing_points"], 250)

    def test_rejects_chain_without_room_for_wings(self):
        edge = [row for row in chain() if row["strike"] == 25300]
        with self.assertRaises(CustomRunError):
            custom_strategies.build_iron_butterfly(25300, edge, 65)


class CreditSpreadTests(unittest.TestCase):
    def test_bull_put_spread_sells_otm_put_and_buys_lower_put_first(self):
        plan = custom_strategies.build_bull_put_spread(25030, chain(), 65, wing_points=100)
        self.assertEqual(
            [(leg["side"], leg["symbol"]) for leg in plan["legs"]],
            [("BUY", "NIFTY24800PE"), ("SELL", "NIFTY24900PE")],
        )
        details = plan["details"]
        self.assertEqual((details["atm_strike"], details["put_wing_points"], details["call_wing_points"]), (24900, 100, 0))
        self.assertEqual(details["bias"], "bullish")

    def test_bear_call_spread_sells_otm_call_and_buys_higher_call_first(self):
        plan = custom_strategies.build_bear_call_spread(25030, chain(), 65, wing_points=100)
        self.assertEqual(
            [(leg["side"], leg["symbol"]) for leg in plan["legs"]],
            [("BUY", "NIFTY25250CE"), ("SELL", "NIFTY25150CE")],
        )
        self.assertEqual(plan["details"]["call_wing_points"], 100)
        self.assertEqual(plan["details"]["put_wing_points"], 0)

    def test_spread_without_room_beyond_short_strike_is_rejected(self):
        edge = [row for row in chain() if row["strike"] >= 25000]
        with self.assertRaises(CustomRunError):
            custom_strategies.build_bull_put_spread(25000, [r for r in edge if r["strike"] == 25000], 65)

    def test_all_strategies_are_listed_for_the_dropdown(self):
        ids = [s["id"] for s in custom_strategies.strategy_catalog()]
        self.assertEqual(ids, ["iron_butterfly", "bull_put_spread", "bear_call_spread", "bear_put_spread", "bull_call_spread", "dynamic_straddle"])

    def test_levels_only_show_the_sides_a_structure_has(self):
        base = {"atm_strike": 25000, "entry_credit_per_unit": 40}
        butterfly = custom_analytics.run_levels({**base, "call_wing_points": 250, "put_wing_points": 250})
        bull = custom_analytics.run_levels({**base, "call_wing_points": 0, "put_wing_points": 100})
        bear = custom_analytics.run_levels({**base, "call_wing_points": 100, "put_wing_points": 0})
        self.assertEqual(len(butterfly), 5)
        self.assertEqual([(l["label"], l["price"]) for l in bull if l["kind"] != "body"],
                         [("Long put wing", 24900), ("Lower break-even", 24960)])
        self.assertEqual([(l["label"], l["price"]) for l in bear if l["kind"] != "body"],
                         [("Long call wing", 25100), ("Upper break-even", 25040)])


class BearPutSpreadTests(unittest.TestCase):
    def test_buys_atm_put_and_sells_the_further_otm_put(self):
        plan = custom_strategies.build_bear_put_spread(25030, chain(), 75)
        self.assertEqual([(leg["side"], leg["symbol"]) for leg in plan["legs"]],
                         [("BUY", "NIFTY25050PE"), ("SELL", "NIFTY24800PE")])
        details = plan["details"]
        self.assertEqual(details["net_premium"], "debit")
        self.assertEqual((details["atm_strike"], details["put_wing_points"], details["call_wing_points"]), (25050, 250, 0))

    def test_explicit_width_is_respected(self):
        plan = custom_strategies.build_bear_put_spread(25030, chain(), 75, 100)
        self.assertEqual(plan["details"]["strikes_label"], "25050 / 24950")

    def test_debit_is_the_max_loss_and_the_strictest_stop_applies(self):
        with patch("custom_strategies.risk_settings.get", return_value=80):
            plan = custom_strategies.plan_debit_stop_loss(40, 100, 10, 100, 5000)
            self.assertEqual((plan["max_loss_rupees"], plan["credit_rupees"]), (400, -400))
            self.assertEqual((plan["stop_loss_rupees"], plan["stop_basis"]), (320, "global stop-loss"))
            tight = custom_strategies.plan_debit_stop_loss(40, 100, 10, 25, 5000)
            self.assertEqual((tight["stop_loss_rupees"], tight["stop_basis"]), (100, "% of debit stop"))

    def test_credit_or_unprofitable_debit_is_refused(self):
        for debit in (-5, 0, 100, 120):
            with self.subTest(debit=debit), self.assertRaises(CustomRunError):
                custom_strategies.plan_debit_stop_loss(debit, 100, 10, 50, 1000)

    def test_chart_levels_use_the_debit_for_the_break_even(self):
        run = {"atm_strike": 25050, "put_wing_points": 250, "call_wing_points": 0,
               "net_premium": "debit", "entry_credit_per_unit": -60}
        levels = {level["label"]: level["price"] for level in custom_analytics.run_levels(run)}
        self.assertEqual(levels, {"Long strike": 25050, "Short strike": 24800, "Break-even": 24990})


class EntryCashflowTests(unittest.TestCase):
    def test_credit_uses_signed_actual_fill_prices(self):
        legs = [
            {"symbol": "LONG", "side": "BUY", "qty": 50},
            {"symbol": "SHORT", "side": "SELL", "qty": 50},
        ]
        results = [
            {"average_price": 20},
            {"average_price": 70},
        ]
        self.assertEqual(
            custom_strategies.calculate_entry_cashflow(legs, results, {}),
            (50.0, 2500.0, "fills"),
        )

    def test_debit_is_negative_and_missing_fill_uses_quote(self):
        legs = [
            {"symbol": "LONG", "side": "BUY", "qty": 25},
            {"symbol": "SHORT", "side": "SELL", "qty": 25},
        ]
        results = [
            {"average_price": 80},
            {"average_price": None},
        ]
        self.assertEqual(
            custom_strategies.calculate_entry_cashflow(
                legs, results, {"SHORT": 30},
            ),
            (-50.0, -1250.0, "quote estimate"),
        )

    def test_rejects_mismatched_leg_quantities(self):
        legs = [
            {"symbol": "LONG", "side": "BUY", "qty": 25},
            {"symbol": "SHORT", "side": "SELL", "qty": 50},
        ]
        with self.assertRaises(CustomRunError):
            custom_strategies.calculate_entry_cashflow(
                legs, [{"average_price": 80}, {"average_price": 30}], {},
            )


class BullCallSpreadTests(unittest.TestCase):
    def test_buys_atm_call_and_sells_the_further_otm_call(self):
        plan = custom_strategies.build_bull_call_spread(25030, chain(), 75)
        self.assertEqual([(leg["side"], leg["symbol"]) for leg in plan["legs"]],
                         [("BUY", "NIFTY25050CE"), ("SELL", "NIFTY25300CE")])
        details = plan["details"]
        self.assertEqual(details["net_premium"], "debit")
        self.assertEqual((details["atm_strike"], details["call_wing_points"], details["put_wing_points"]), (25050, 250, 0))

    def test_explicit_width_is_respected(self):
        plan = custom_strategies.build_bull_call_spread(25030, chain(), 75, 100)
        self.assertEqual(plan["details"]["strikes_label"], "25050 / 25150")

    def test_chart_levels_put_the_break_even_above_the_long_strike(self):
        run = {"atm_strike": 25050, "call_wing_points": 250, "put_wing_points": 0,
               "net_premium": "debit", "entry_credit_per_unit": -60}
        levels = {level["label"]: level["price"] for level in custom_analytics.run_levels(run)}
        self.assertEqual(levels, {"Long strike": 25050, "Short strike": 25300, "Break-even": 25110})


class StopLossTests(unittest.TestCase):
    def test_defaults_are_filled_so_a_stop_always_exists(self):
        request = custom_strategies.validate_request({"strategy": "iron_butterfly", "underlying": "NIFTY"})
        self.assertEqual(request["stop_loss_pct"], config.CUSTOM_STOP_LOSS_PCT_OF_CREDIT)
        self.assertEqual(request["stop_loss_rupees"], config.CUSTOM_STOP_LOSS_RUPEES)

    def test_zero_negative_or_oversized_stops_are_rejected(self):
        base = {"strategy": "iron_butterfly", "underlying": "NIFTY"}
        for field, value in (
            ("stop_loss_pct", 0), ("stop_loss_rupees", 0), ("stop_loss_rupees", -5),
            ("stop_loss_pct", config.CUSTOM_STOP_LOSS_MAX_PCT_OF_CREDIT + 1),
            ("stop_loss_rupees", config.CUSTOM_STOP_LOSS_MAX_RUPEES + 1),
            ("stop_loss_pct", float("nan")), ("lots", 0),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(CustomRunError):
                    custom_strategies.validate_request({**base, field: value})

    def test_strictest_limit_wins(self):
        with patch("custom_strategies.risk_settings.get", return_value=80):
            tight_rupees = custom_strategies.plan_stop_loss(100, 150, 10, 50, 300)
            self.assertEqual((tight_rupees["stop_loss_rupees"], tight_rupees["stop_basis"]), (300, "rupee stop"))
            tight_pct = custom_strategies.plan_stop_loss(100, 150, 10, 20, 5000)
            self.assertEqual((tight_pct["stop_loss_rupees"], tight_pct["stop_basis"]), (200, "% of credit stop"))
            capped = custom_strategies.plan_stop_loss(100, 5, 10, 100, 5000)
            self.assertEqual((capped["stop_loss_rupees"], capped["stop_basis"]), (50, "defined max loss"))

    def test_no_credit_is_refused(self):
        with self.assertRaises(CustomRunError):
            custom_strategies.plan_stop_loss(-1, 10, 10, 50, 1000)


class MonitorCustomStopTests(unittest.TestCase):
    def setUp(self):
        self.monitor = PositionMonitor.__new__(PositionMonitor)
        self.monitor.lock = threading.Lock()
        self.monitor.risk_manager = RiskManager(starting_capital=100_000)
        self.monitor.positions = {
            1: {"tradingsymbol": "SHORT", "quantity": -10, "buy_value": 0, "sell_value": 1000,
                "last_price": 112, "strategy_id": "run"},
            2: {"tradingsymbol": "LONG", "quantity": 10, "buy_value": 200, "sell_value": 0,
                "last_price": 20, "strategy_id": "run"},
        }
        self.closed = []
        self.monitor.strategies = {"run": {
            "underlying": "NIFTY", "tokens": {1, 2}, "lots": 1,
            "stop_loss_rupees": 100, "stop_loss_pct": 90,
            "on_close": self.closed.append,
        }}
        self.monitor.exits_in_progress = set()
        self.monitor.manual_exit_results = {}
        self.monitor._square_off_strategy = Mock()

    def test_rupee_stop_fires_before_percent_stop(self):
        # Unrealised -120 on an 800 credit basis (-15%): only the rupee stop is hit.
        with patch("ws_monitor.send_alert"), patch("ws_monitor.risk_settings.get", side_effect=lambda k: {"STOP_LOSS_PCT": 80, "TAKE_PROFIT_PCT": 90}[k]):
            self.monitor._check_strategy("run")
        self.monitor._square_off_strategy.assert_called_once_with("run")
        self.assertEqual(self.monitor.strategies["run"]["exit_reason"], "stop-loss")

    def test_no_exit_inside_stop(self):
        self.monitor.strategies["run"]["stop_loss_rupees"] = 500
        with patch("ws_monitor.send_alert"), patch("ws_monitor.risk_settings.get", side_effect=lambda k: {"STOP_LOSS_PCT": 80, "TAKE_PROFIT_PCT": 90}[k]):
            self.monitor._check_strategy("run")
        self.monitor._square_off_strategy.assert_not_called()

    def test_close_callback_reports_reason_and_pnl(self):
        self.monitor._notify_closed("run", {
            "on_close": self.closed.append, "exit_reason": "stop-loss", "realized_pnl": -250.0,
        })
        self.assertEqual(self.closed[0]["strategy_id"], "run")
        self.assertEqual(self.closed[0]["exit_reason"], "stop-loss")
        self.assertEqual(self.closed[0]["realized_pnl"], -250.0)


class RunStoreTests(unittest.TestCase):
    def test_add_update_and_close_persist(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(custom_runs, "RUNS_FILE", os.path.join(tmp, "runs.json")):
                custom_runs.add_run({"id": "a", "status": "open", "entry_ts": 1})
                custom_runs.close_run("a", {"exit_ts": 5, "exit_reason": "stop-loss", "realized_pnl": -10})
                run = custom_runs.list_runs()[0]
                self.assertEqual((run["status"], run["exit_reason"], run["realized_pnl"]), ("closed", "stop-loss", -10))
                self.assertFalse(custom_runs.update_run("missing", status="x"))


class GreeksTests(unittest.TestCase):
    def test_implied_vol_round_trips_and_greeks_have_expected_signs(self):
        price = bs_price(25000, 25000, 0.02, 0.15, "CE")
        self.assertAlmostEqual(implied_volatility(price, 25000, 25000, 0.02, "CE"), 0.15, places=3)
        call = bs_greeks(25000, 25000, 0.02, 0.15, "CE")
        put = bs_greeks(25000, 25000, 0.02, 0.15, "PE")
        self.assertTrue(0 < call["delta"] < 1 and -1 < put["delta"] < 0)
        self.assertGreater(call["gamma"], 0)
        self.assertLess(call["theta"], 0)

    def test_short_iron_butterfly_has_positive_theta_and_near_zero_delta(self):
        now = datetime.datetime(2026, 1, 27, 11, 0, tzinfo=IST)
        legs = [
            {"symbol": "BC", "side": "BUY", "strike": 25200, "option_type": "CE", "qty": 65},
            {"symbol": "BP", "side": "BUY", "strike": 24800, "option_type": "PE", "qty": 65},
            {"symbol": "SC", "side": "SELL", "strike": 25000, "option_type": "CE", "qty": 65},
            {"symbol": "SP", "side": "SELL", "strike": 25000, "option_type": "PE", "qty": 65},
        ]
        t = custom_analytics.years_to_expiry("2026-01-29", now)
        prices = {
            leg["symbol"]: bs_price(25000, leg["strike"], t, 0.14, leg["option_type"])
            for leg in legs
        }
        result = custom_analytics.position_greeks(legs, prices, 25000, "2026-01-29", 14, now)
        self.assertGreater(result["net"]["theta"], 0)
        self.assertLess(result["net"]["gamma"], 0)
        self.assertLess(abs(result["net"]["delta"]), 10)


def candle(minute, close, volume_price=None):
    start = datetime.datetime(2026, 1, 27, 9, 15, tzinfo=IST) + datetime.timedelta(minutes=5 * minute)
    return {"date": start, "open": close, "high": close + 1, "low": close - 1, "close": close}


class ChartSeriesTests(unittest.TestCase):
    def test_vwap_and_high_volume_flag(self):
        index = [candle(i, 25000 + i) for i in range(8)]
        volume = [dict(c, volume=100) for c in index[:7]] + [dict(index[7], volume=500)]
        now_ts = index[-1]["date"].timestamp() + 3600
        series = custom_analytics.build_chart_series(index, volume, 5, now_ts)
        self.assertEqual(len(series), 8)
        self.assertTrue(series[-1]["high_volume"])
        self.assertFalse(series[-2]["high_volume"])
        self.assertTrue(series[0]["low"] <= series[0]["vwap"] <= series[0]["high"])
        self.assertTrue(custom_analytics.volume_signal(series)["high"])
        self.assertEqual(custom_analytics.vwap_signal(series, 25100)["side"], "above")

    def test_without_volume_source_vwap_is_missing(self):
        index = [candle(i, 25000) for i in range(3)]
        series = custom_analytics.build_chart_series(index, [], 5, 0)
        self.assertIsNone(series[0]["vwap"])
        self.assertFalse(custom_analytics.volume_signal(series)["available"])

    def test_markers_show_only_open_runs_and_open_managed_legs(self):
        index = [candle(i, 25000) for i in range(6)]
        series = custom_analytics.build_chart_series(index, [], 5, index[-1]["date"].timestamp() + 600)
        base = index[0]["date"].timestamp()
        runs = [
            {"id": "a", "underlying": "NIFTY", "status": "closed",
             "entry_ts": base + 5 * 60 + 30, "spot_at_entry": 25000,
             "exit_ts": base + 20 * 60, "realized_pnl": -120.0, "exit_reason": "stop-loss"},
            {"id": "b", "underlying": "SENSEX", "status": "open",
             "entry_ts": base + 60, "spot_at_entry": 80000},
            {
                "id": "c", "underlying": "NIFTY", "status": "open", "managed": True,
                "entry_ts": base + 5 * 60 + 30, "spot_at_entry": 25000,
                "state": {"legs": [
                    {"status": "CLOSED", "role": "shifted", "side": "CE", "strike": 25100,
                     "opened_ts": base + 10 * 60},
                    {"status": "OPEN", "role": "initial", "side": "PE", "strike": 25000,
                     "opened_ts": base + 5 * 60 + 30},
                    {"status": "OPEN", "role": "shifted", "side": "PE", "strike": 24900,
                     "opened_ts": base + 20 * 60},
                ]},
            },
        ]
        markers = custom_analytics.build_markers(series, runs, "NIFTY")
        self.assertEqual([m["kind"] for m in markers], ["entry", "adjust"])
        self.assertEqual(markers[0]["time"], series[1]["time"])
        self.assertEqual(markers[1]["time"], series[4]["time"])
        self.assertEqual(markers[1]["text"], "SELL PE 24900")


class ExperimentalSignalTests(unittest.TestCase):
    def test_credit_spread_requires_bearish_gamma_and_positive_theta(self):
        matching = {"delta": 1.0, "gamma": -0.2, "theta": 0.3, "vega": -0.4}
        self.assertTrue(
            custom_analytics._greeks_match_signal("bullish", "bullish", matching)
        )
        self.assertFalse(
            custom_analytics._greeks_match_signal(
                "bullish", "bullish", {**matching, "theta": -0.3}
            )
        )

    def test_debit_spread_requires_directional_delta_and_long_gamma_profile(self):
        matching = {"delta": -1.0, "gamma": 0.2, "theta": -0.3, "vega": 0.4}
        self.assertTrue(
            custom_analytics._greeks_match_signal("bear_put", "bearish", matching)
        )
        self.assertFalse(
            custom_analytics._greeks_match_signal(
                "bear_put", "bearish", {**matching, "delta": 1.0}
            )
        )

    def test_non_finite_greeks_never_pass_signal_gate(self):
        invalid = {"delta": 1.0, "gamma": float("nan"), "theta": 0.3, "vega": -0.4}
        self.assertFalse(
            custom_analytics._greeks_match_signal("bullish", "bullish", invalid)
        )

    def test_candidate_quote_must_be_fresh(self):
        now = datetime.datetime(2026, 10, 6, 11, 0, tzinfo=IST)
        self.assertTrue(custom_analytics._quote_is_fresh(
            {"timestamp": now}, now,
        ))
        self.assertFalse(custom_analytics._quote_is_fresh(
            {"timestamp": now - datetime.timedelta(seconds=30)}, now,
        ))
        self.assertFalse(custom_analytics._quote_is_fresh({}, now))

    def test_candidate_price_uses_liquid_midpoint(self):
        quote = {
            "depth": {
                "buy": [{"price": 99.0, "quantity": 100}],
                "sell": [{"price": 101.0, "quantity": 100}],
            },
        }
        self.assertEqual(custom_analytics._signal_option_mid_price(quote, 75), 100.0)
        quote["depth"]["sell"][0]["price"] = 110
        self.assertIsNone(custom_analytics._signal_option_mid_price(quote, 75))
        quote["depth"]["sell"][0].update(price=101, quantity=10)
        self.assertIsNone(custom_analytics._signal_option_mid_price(quote, 75))

    def test_open_strategy_suppresses_new_entry_cue(self):
        now = datetime.datetime(2026, 10, 6, 11, 0, tzinfo=IST)
        signal = custom_analytics._experimental_signal(
            Mock(), "NIFTY", 25000, 15, now, {"id": "already-running"},
        )
        self.assertEqual(signal["status"], "wait")
        self.assertIn("already running", signal["reason"])

    def test_cue_stays_monitored_until_confirmed_regime_reversal(self):
        now = datetime.datetime(2026, 10, 6, 11, 0, tzinfo=IST)
        expiry = datetime.date(2026, 10, 8)
        index_symbol = "NSE:NIFTY 50"
        vix_history = [
            {"date": now - datetime.timedelta(days=120 - index), "close": 12}
            for index in range(120)
        ]
        completed = [
            {
                "date": now - datetime.timedelta(minutes=15 * (60 - index)),
                "open": 25000, "high": 25010, "low": 24990, "close": 25000,
            }
            for index in range(60)
        ]
        option_chain = [
            {
                "strike": strike,
                "instrument_type": kind,
                "expiry": expiry,
                "tradingsymbol": f"NIFTY{strike}{kind}",
            }
            for strike in range(24000, 26001, 50)
            for kind in ("CE", "PE")
        ]
        kite = Mock()
        kite.quote.side_effect = lambda keys: {
            key: {
                "timestamp": now,
                "depth": {
                    "buy": [{"price": 99.0, "quantity": 1000}],
                    "sell": [{"price": 101.0, "quantity": 1000}],
                },
            }
            for key in keys
        }
        net_greeks = {"delta": 1.0, "gamma": -0.2, "theta": 0.3, "vega": -0.4}
        with (
            patch.dict(custom_analytics._quote_meta, {
                index_symbol: {"instrument_token": 1},
                "NSE:INDIA VIX": {"instrument_token": 2},
            }),
            patch.dict(custom_analytics._signal_cache, {}, clear=True),
            patch.dict(custom_analytics._active_signal_cues, {}, clear=True),
            patch.object(custom_analytics.risk_settings, "get", side_effect={
                "ENTRY_REGIME_SOURCE": "both",
                "INTRADAY_REGIME_MINUTES": "15",
            }.__getitem__),
            patch.object(custom_analytics, "_daily_signal_history",
                         return_value=([], vix_history)),
            patch.object(custom_analytics, "_signal_intraday_history",
                         return_value=[{}]),
            patch.object(regime_classifier, "completed_daily_regime_details",
                         side_effect=[
                             {"regime": "bullish", "adx": 30, "completed_candles": 60},
                             {"regime": "bullish", "adx": 30, "completed_candles": 60},
                             {"regime": "bullish", "adx": 30, "completed_candles": 60},
                             {"regime": "bearish", "adx": 30, "completed_candles": 60},
                         ]),
            patch.object(regime_classifier, "classify_15minute_confirmation",
                         side_effect=["bullish", "bullish", "bearish"]),
            patch.object(regime_classifier, "resample_intraday_candles",
                         side_effect=[completed, completed, [], completed]),
            patch.object(regime_classifier, "compute_adx", return_value=30),
            patch.object(regime_classifier, "select_directional_strategy",
                         return_value="bullish"),
            patch.object(custom_analytics, "get_nearest_expiry", return_value=expiry),
            patch.object(custom_analytics, "get_option_chain", return_value=option_chain),
            patch.object(custom_analytics, "get_lot_size", return_value=65),
            patch.object(custom_analytics, "position_greeks", return_value={
                "net": net_greeks,
                "legs": [{"iv_source": "implied"}, {"iv_source": "implied"}],
            }),
        ):
            signal = custom_analytics._experimental_signal(
                kite, "NIFTY", 25000, 10, now, None,
            )
            custom_analytics._signal_cache.clear()
            hold_signal = custom_analytics._experimental_signal(
                kite, "NIFTY", 25000, 10, now, None,
            )
            custom_analytics._signal_cache.clear()
            monitoring_signal = custom_analytics._experimental_signal(
                kite, "NIFTY", 25000, 10, now, None,
            )
            custom_analytics._signal_cache.clear()
            exit_signal = custom_analytics._experimental_signal(
                kite, "NIFTY", 25000, 10, now, {"id": "already-running"},
            )

        self.assertEqual(signal["status"], "signal")
        self.assertEqual(signal["label"], "SELL PE spread")
        self.assertEqual(signal["strategy"], "bull_put_spread")
        self.assertEqual(hold_signal["status"], "active")
        self.assertIn("still confirms", hold_signal["reason"])
        self.assertEqual(monitoring_signal["status"], "active")
        self.assertIn("cannot be assessed", monitoring_signal["reason"])
        self.assertEqual(exit_signal["status"], "exit")
        self.assertEqual(exit_signal["label"], "EXIT IF ENTERED")


class LivePriceFeedTests(unittest.TestCase):
    def setUp(self):
        custom_analytics._quote_meta.clear()
        custom_analytics._candle_cache.clear()
        self.addCleanup(custom_analytics._quote_meta.clear)
        self.addCleanup(custom_analytics._candle_cache.clear)
        self.monitor = PositionMonitor.__new__(PositionMonitor)
        self.monitor.lock = threading.Lock()
        self.monitor.kws = Mock()
        self.monitor.kws.is_connected.return_value = True
        self.monitor.positions = {}
        self.monitor.strategies = {}
        self.monitor.watched_tokens = set()
        self.monitor.watched_prices = {}

    def test_rest_once_then_socket_prices(self):
        kite = Mock()
        kite.quote.return_value = {"NSE:X": {"instrument_token": 7, "last_price": 100.0, "ohlc": {"close": 90}}}
        first = custom_analytics.get_prices(kite, self.monitor, ["NSE:X"])
        self.assertEqual(first, {"NSE:X": 100.0})
        self.monitor.kws.subscribe.assert_called_once_with([7])

        self.monitor._on_ticks(None, [{"instrument_token": 7, "last_price": 105.5}])
        second = custom_analytics.get_prices(kite, self.monitor, ["NSE:X"])
        self.assertEqual(second, {"NSE:X": 105.5})
        kite.quote.assert_called_once()

    def test_falls_back_to_rest_when_socket_is_down(self):
        kite = Mock()
        kite.quote.return_value = {"NSE:X": {"instrument_token": 7, "last_price": 100.0}}
        custom_analytics.get_prices(kite, self.monitor, ["NSE:X"])
        self.monitor.kws.is_connected.return_value = False
        kite.quote.return_value = {"NSE:X": {"instrument_token": 7, "last_price": 101.0}}
        self.assertEqual(custom_analytics.get_prices(kite, self.monitor, ["NSE:X"]), {"NSE:X": 101.0})
        self.assertEqual(kite.quote.call_count, 2)

    def test_watched_tokens_survive_position_close_unsubscribe(self):
        self.monitor.watch_tokens([7])
        self.assertIn(7, self.monitor.watched_tokens)
        self.assertNotIn(7, getattr(self.monitor, "subscribed_tokens", set()))

    def test_candle_history_is_cached_between_refreshes(self):
        kite = Mock()
        kite.historical_data.return_value = []
        now = datetime.datetime(2026, 1, 5, 10, 0, tzinfo=config.MARKET_TIMEZONE)
        custom_analytics.fetch_candles_cached(kite, 1, "5minute", now)
        custom_analytics.fetch_candles_cached(kite, 1, "5minute", now)
        self.assertEqual(kite.historical_data.call_count, 1)

    def test_live_price_updates_only_the_forming_candle(self):
        start = datetime.datetime(2026, 1, 5, 10, 0, tzinfo=config.MARKET_TIMEZONE)
        candles = [{"date": start, "open": 100, "high": 101, "low": 99, "close": 100.5}]
        forming = custom_analytics.apply_live_price(candles, 103, 5, start.timestamp() + 60)
        self.assertEqual((forming[0]["close"], forming[0]["high"]), (103, 103))
        self.assertEqual(candles[0]["close"], 100.5)
        closed = custom_analytics.apply_live_price(candles, 103, 5, start.timestamp() + 400)
        self.assertEqual(closed[0]["close"], 100.5)


class IndependentModeTests(unittest.TestCase):
    def test_mode_defaults_to_paper_and_live_needs_confirmation(self):
        base = {"strategy": "iron_butterfly", "underlying": "NIFTY"}
        with patch.object(config, "CUSTOM_DEFAULT_MODE", "paper"):
            self.assertEqual(custom_strategies.validate_request(base)["mode"], "paper")
        with self.assertRaises(CustomRunError):
            custom_strategies.validate_request({**base, "mode": "live"})
        with self.assertRaises(CustomRunError):
            custom_strategies.validate_request({**base, "mode": "live", "confirm_live": "yes"})
        with self.assertRaises(CustomRunError):
            custom_strategies.validate_request({**base, "mode": "demo"})
        live = custom_strategies.validate_request({**base, "mode": "live", "confirm_live": True})
        self.assertEqual(live["mode"], "live")

    def test_order_mode_overrides_bot_mode(self):
        from order_execution import place_order_leg
        leg = {"symbol": "NIFTY25000CE", "side": "SELL", "qty": 75}
        kite = Mock()
        with patch.object(config, "MODE", "live"), \
                patch("order_execution.simulate_market_fill", return_value={"status": "paper"}) as sim:
            self.assertEqual(place_order_leg(kite, leg, mode="paper")["status"], "paper")
        sim.assert_called_once()
        kite.place_order.assert_not_called()

        kite = Mock()
        kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 10, "filled_quantity": 75}]
        with patch.object(config, "MODE", "paper"), \
                patch("order_execution.simulate_market_fill") as sim:
            self.assertEqual(place_order_leg(kite, leg, mode="live")["status"], "live")
        sim.assert_not_called()
        kite.place_order.assert_called_once()

    def monitor_with(self, bot_mode):
        monitor = PositionMonitor.__new__(PositionMonitor)
        monitor.lock = threading.Lock()
        monitor.risk_manager = Mock()
        monitor.kws = Mock()
        monitor.kite_rest = Mock()
        monitor.kite_rest.orders.return_value = []
        monitor.watched_tokens = set()
        monitor.subscribed_tokens = {1, 2}
        monitor.exits_in_progress = set()
        monitor.manual_exit_results = {}
        monitor._write_snapshot = Mock()
        monitor._write_broker_reconciliation = Mock()
        monitor._last_reconciliation_issue = None
        monitor.positions = {
            1: {"tradingsymbol": "PAPER", "quantity": -75, "buy_value": 0, "sell_value": 750,
                "last_price": 9, "strategy_id": "paper-run"},
            2: {"tradingsymbol": "REAL", "quantity": -75, "buy_value": 0, "sell_value": 900,
                "last_price": 11, "strategy_id": "live-run"},
        }
        monitor.strategies = {
            "paper-run": {
                "underlying": "NIFTY", "tokens": {1}, "lots": 1, "mode": "paper",
                "expected_quantities": {1: -75}, "expected_symbols": {1: "PAPER"},
            },
            "live-run": {
                "underlying": "NIFTY", "tokens": {2}, "lots": 1, "mode": "live",
                "expected_quantities": {2: -75}, "expected_symbols": {2: "REAL"},
            },
        }
        self.bot_mode = bot_mode
        return monitor

    def test_sync_leaves_paper_runs_alone_when_bot_is_live(self):
        monitor = self.monitor_with("live")
        broker = [{"instrument_token": 2, "tradingsymbol": "REAL", "quantity": -75,
                   "buy_value": 0, "sell_value": 900, "last_price": 10}]
        with (
            patch.object(config, "MODE", "live"),
            patch("ws_monitor.get_live_positions", return_value=broker),
            patch("ws_monitor.risk_settings.automatic_entries_paused", return_value=False),
            patch("ws_monitor.risk_settings.set_automatic_entries_paused"),
        ):
            monitor.refresh_positions()
        self.assertEqual(set(monitor.strategies), {"paper-run", "live-run"})
        self.assertEqual(monitor.positions[1]["tradingsymbol"], "PAPER")
        self.assertEqual(monitor.positions[2]["last_price"], 10)

    def test_sync_checks_only_live_runs_when_bot_is_paper(self):
        monitor = self.monitor_with("paper")
        broker = [
            {"instrument_token": 2, "tradingsymbol": "REAL", "quantity": 0,
             "buy_value": 0, "sell_value": 0, "last_price": 10},
            {"instrument_token": 99, "tradingsymbol": "UNRELATED", "quantity": 50,
             "buy_value": 100, "sell_value": 0, "last_price": 2},
        ]
        with (
            patch.object(config, "MODE", "paper"),
            patch("ws_monitor.get_live_positions", return_value=broker),
            patch("ws_monitor.risk_settings.set_automatic_entries_paused"),
        ):
            monitor.refresh_positions()
        self.assertNotIn("live-run", monitor.strategies)
        self.assertIn("paper-run", monitor.strategies)
        self.assertIn(1, monitor.positions)
        self.assertNotIn(99, monitor.positions)

    def test_no_broker_sync_when_everything_is_paper(self):
        monitor = self.monitor_with("paper")
        monitor.strategies.pop("live-run")
        with patch.object(config, "MODE", "paper"), patch("ws_monitor.get_live_positions") as fetch:
            monitor.refresh_positions()
        fetch.assert_not_called()


class DailyPnlStatusTests(unittest.TestCase):
    def status(self, snapshot, monitor):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bot_status.json")
            with open(path, "w") as f:
                json.dump(snapshot, f)
            with patch.object(dashboard, "STATUS_FILE", path), patch.object(dashboard, "_monitor", monitor):
                return dashboard.api_status()

    def test_live_risk_totals_override_stale_snapshot(self):
        risk = RiskManager(starting_capital=100_000)
        risk.update_pnl(-350.5)
        monitor = Mock(risk_manager=risk)
        stale_today = datetime.datetime.now(IST).isoformat(timespec="seconds")
        data = self.status({"daily_pnl": 0, "open_positions": 5, "updated_at": stale_today}, monitor)
        self.assertEqual(data["daily_pnl"], -350.5)
        self.assertEqual(data["open_positions"], 0)

    def test_previous_day_snapshot_is_not_shown_as_todays_pnl(self):
        yesterday = (datetime.datetime.now(IST) - datetime.timedelta(days=1)).isoformat(timespec="seconds")
        data = self.status({"daily_pnl": 1234, "open_positions": 1, "updated_at": yesterday}, None)
        self.assertIsNone(data["daily_pnl"])

    def test_same_day_snapshot_is_kept_without_a_monitor(self):
        today = datetime.datetime.now(IST).isoformat(timespec="seconds")
        data = self.status({"daily_pnl": 42, "open_positions": 0, "updated_at": today}, None)
        self.assertEqual(data["daily_pnl"], 42)


class DashboardCustomApiTests(unittest.TestCase):
    def test_run_requires_token_and_active_monitor(self):
        payload = dashboard.CustomRunRequest(strategy="iron_butterfly", underlying="NIFTY")
        self.assertEqual(dashboard.api_custom_run(payload, x_exit_token="bad").status_code, 403)
        with patch.object(dashboard, "_monitor", None):
            response = dashboard.api_custom_run(payload, x_exit_token=dashboard._exit_token)
        self.assertEqual(response.status_code, 503)

    def test_run_maps_rejections_and_success(self):
        payload = dashboard.CustomRunRequest(strategy="iron_butterfly", underlying="NIFTY", stop_loss_rupees=0)
        with patch.object(dashboard, "_monitor", Mock()), patch.object(dashboard, "_kite", Mock()):
            response = dashboard.api_custom_run(payload, x_exit_token=dashboard._exit_token)
            self.assertEqual(response.status_code, 400)
            with patch.object(custom_strategies, "launch", return_value={"id": "r"}) as launch:
                ok = dashboard.api_custom_run(
                    dashboard.CustomRunRequest(strategy="iron_butterfly", underlying="NIFTY"),
                    x_exit_token=dashboard._exit_token,
                )
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(json.loads(ok.body)["run"]["id"], "r")
        self.assertNotIn("lots", launch.call_args.args[2])

    def test_view_rejects_unknown_underlying_and_interval(self):
        with patch.object(dashboard, "_kite", Mock()):
            self.assertEqual(dashboard.api_custom_view("BANKNIFTY").status_code, 404)
            self.assertEqual(dashboard.api_custom_view("NIFTY", interval="7minute").status_code, 400)


if __name__ == "__main__":
    unittest.main()
