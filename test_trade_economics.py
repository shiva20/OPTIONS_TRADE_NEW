import copy
import datetime
import unittest
from unittest.mock import Mock, patch

from kiteconnect.exceptions import NetworkException
from requests.exceptions import ConnectionError

import config
from risk_manager import RiskManager
from trade_economics import CostEstimateError, estimate_trade_economics


def quote(price):
    return {
        "timestamp": datetime.datetime.now(config.MARKET_TIMEZONE),
        "last_price": price,
        "depth": {
            "buy": [{"price": price - 0.05, "quantity": 1000}],
            "sell": [{"price": price + 0.05, "quantity": 1000}],
        },
    }


def broker_charges(orders):
    return [
        {
            **order,
            "charges": {
                "brokerage": 20,
                "total": 25,
            },
        }
        for order in orders
    ]


class TradeEconomicsTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "TAKE_PROFIT_PCT": 30,
            "ESTIMATED_SLIPPAGE_PCT": 0.5,
            "MIN_SLIPPAGE_POINTS": 0.05,
            "MAX_BID_ASK_SPREAD_PCT": 6,
            "MIN_NET_TARGET_PROFIT_RUPEES": 200,
        }
        self.legs = [
            {"symbol": "SHORT-PE", "side": "SELL", "qty": 65},
            {"symbol": "HEDGE-PE", "side": "BUY", "qty": 65},
        ]
        self.chain = [
            {"tradingsymbol": "SHORT-PE", "strike": 25000, "instrument_type": "PE"},
            {"tradingsymbol": "HEDGE-PE", "strike": 24750, "instrument_type": "PE"},
        ]
        self.kite = Mock()
        self.kite.quote.return_value = {
            "NFO:SHORT-PE": quote(120),
            "NFO:HEDGE-PE": quote(60),
        }
        self.kite.get_virtual_contract_note.side_effect = broker_charges

    def estimate(self):
        return estimate_trade_economics(
            self.kite, self.legs, self.chain, self.settings,
        )

    def test_round_trip_includes_all_orders_and_full_broker_totals(self):
        estimate = self.estimate()

        self.assertTrue(estimate.allowed)
        self.assertEqual(estimate.charges, 100)  # 4 full charges, not just 4 brokerages
        self.assertAlmostEqual(estimate.execution_allowance, 130.07)
        self.assertAlmostEqual(estimate.gross_target, 1150.49)
        self.kite.quote.assert_called_once_with(["NFO:SHORT-PE", "NFO:HEDGE-PE"])
        requests = self.kite.get_virtual_contract_note.call_args.args[0]
        self.assertEqual(
            [(r["tradingsymbol"], r["transaction_type"], r["quantity"]) for r in requests],
            [("SHORT-PE", "SELL", 65), ("SHORT-PE", "BUY", 65),
             ("HEDGE-PE", "BUY", 65), ("HEDGE-PE", "SELL", 65)],
        )
        self.assertEqual(len({r["order_id"] for r in requests}), 4)
        self.assertGreater(requests[1]["average_price"], requests[0]["average_price"])
        self.kite.place_order.assert_not_called()

    def test_tiny_credit_is_rejected_even_when_gross_target_is_positive(self):
        self.kite.quote.return_value = {
            "NFO:SHORT-PE": quote(10),
            "NFO:HEDGE-PE": quote(9),
        }
        estimate = self.estimate()

        self.assertGreater(estimate.gross_target, 0)
        self.assertLess(estimate.net_target, 0)
        self.assertFalse(estimate.allowed)

    def test_exact_minimum_net_target_boundary_and_positive_requirement(self):
        estimate = self.estimate()
        self.settings["MIN_NET_TARGET_PROFIT_RUPEES"] = estimate.net_target
        self.assertTrue(self.estimate().allowed)
        self.settings["MIN_NET_TARGET_PROFIT_RUPEES"] += 0.01
        self.assertFalse(self.estimate().allowed)
        self.settings["MIN_NET_TARGET_PROFIT_RUPEES"] = 0
        self.kite.get_virtual_contract_note.side_effect = lambda orders: [
            {**order, "charges": {"total": 1000}} for order in orders
        ]
        self.assertFalse(self.estimate().allowed)

    def test_slippage_can_turn_a_pass_into_a_skip(self):
        estimate = self.estimate()
        self.settings["MIN_NET_TARGET_PROFIT_RUPEES"] = 800
        self.assertTrue(estimate.net_target > 800)
        self.settings["ESTIMATED_SLIPPAGE_PCT"] = 2
        self.assertFalse(self.estimate().allowed)

    def test_four_leg_condor_counts_eight_orders_not_four(self):
        self.legs += [
            {"symbol": "SHORT-CE", "side": "SELL", "qty": 65},
            {"symbol": "HEDGE-CE", "side": "BUY", "qty": 65},
        ]
        self.chain += [
            {"tradingsymbol": "SHORT-CE", "strike": 25500, "instrument_type": "CE"},
            {"tradingsymbol": "HEDGE-CE", "strike": 25750, "instrument_type": "CE"},
        ]
        self.kite.quote.return_value.update({
            "NFO:SHORT-CE": quote(120),
            "NFO:HEDGE-CE": quote(60),
        })
        estimate = self.estimate()
        self.assertTrue(estimate.allowed)
        self.assertEqual(estimate.charges, 200)
        self.assertEqual(len(self.kite.get_virtual_contract_note.call_args.args[0]), 8)

    def test_debit_spread_and_straddle_use_total_net_debit(self):
        self.legs[0]["side"], self.legs[1]["side"] = "BUY", "SELL"
        debit = self.estimate()
        self.assertTrue(debit.allowed)
        self.assertEqual(debit.gross_target, 1170)

        self.legs[1]["side"] = "BUY"
        self.chain[0]["instrument_type"] = "CE"
        self.chain[1]["strike"] = 25000
        self.settings["TAKE_PROFIT_PCT"] = 5
        straddle = self.estimate()
        self.assertTrue(straddle.allowed)
        self.assertEqual(straddle.gross_target, 585)

    def test_unreachable_profit_target_is_not_treated_as_an_opportunity(self):
        self.settings["TAKE_PROFIT_PCT"] = 110
        with self.assertRaisesRegex(CostEstimateError, "payoff cap"):
            self.estimate()
        self.kite.get_virtual_contract_note.assert_not_called()

    def test_zero_premium_and_credit_erased_by_spread_are_rejected(self):
        for hedge_price in (120, 119.95):
            with self.subTest(hedge_price=hedge_price):
                self.kite.quote.return_value["NFO:HEDGE-PE"] = quote(hedge_price)
                with self.assertRaisesRegex(CostEstimateError, "zero net premium|reverses"):
                    self.estimate()

    def test_missing_stale_or_invalid_market_data_never_falls_back_to_ltp(self):
        original = self.kite.quote.return_value
        changes = [
            {},
            {"last_price": None},
            {"last_price": float("nan")},
            {"timestamp": None},
            {"timestamp": datetime.datetime.now(config.MARKET_TIMEZONE)
             - datetime.timedelta(seconds=60)},
            {"depth": {}},
            {"depth": {"buy": [], "sell": []}},
            {"depth": {"buy": [{"price": 0, "quantity": 1000}],
                       "sell": [{"price": 120, "quantity": 1000}]}},
            {"depth": {"buy": [{"price": 121, "quantity": 1000}],
                       "sell": [{"price": 120, "quantity": 1000}]}},
            {"depth": {"buy": [{"price": 100, "quantity": 1000}],
                       "sell": [{"price": 120, "quantity": 1000}]}},
            {"depth": {"buy": [{"price": 119.95, "quantity": 64}],
                       "sell": [{"price": 120.05, "quantity": 1000}]}},
        ]
        for change in changes:
            with self.subTest(change=change):
                self.kite.quote.return_value = copy.deepcopy(original)
                if change:
                    self.kite.quote.return_value["NFO:SHORT-PE"].update(change)
                else:
                    self.kite.quote.return_value.pop("NFO:SHORT-PE")
                with self.assertRaises(CostEstimateError):
                    self.estimate()
        self.kite.get_virtual_contract_note.assert_not_called()

    def test_incomplete_or_invalid_charge_estimates_reject_entry(self):
        for mutate in (
            lambda orders: [],
            lambda orders: [{**o, "charges": {}} for o in orders],
            lambda orders: [{**o, "charges": {"total": 0}} for o in orders],
            lambda orders: [{**o, "charges": {"total": float("nan")}} for o in orders],
            lambda orders: [{**o, "quantity": 1} for o in broker_charges(orders)],
        ):
            with self.subTest(mutate=mutate):
                self.kite.get_virtual_contract_note.side_effect = mutate
                with self.assertRaises(CostEstimateError):
                    self.estimate()

    def test_quotes_expiring_during_charge_estimation_are_rejected(self):
        def delayed_charges(orders):
            for value in self.kite.quote.return_value.values():
                value["timestamp"] -= datetime.timedelta(seconds=60)
            return broker_charges(orders)

        self.kite.get_virtual_contract_note.side_effect = delayed_charges
        with self.assertRaisesRegex(CostEstimateError, "stale"):
            self.estimate()

    def test_risk_gate_fails_closed_and_logs_connection_and_broker_errors(self):
        risk = RiskManager()
        for stage, error in (
            ("quote", ConnectionError("offline")),
            ("get_virtual_contract_note", NetworkException("charges unavailable")),
        ):
            with (
                self.subTest(error=type(error).__name__),
                patch("risk_manager.risk_settings.current", return_value=self.settings),
                self.assertLogs(level="WARNING") as logs,
            ):
                self.kite.quote.side_effect = None
                self.kite.get_virtual_contract_note.side_effect = broker_charges
                getattr(self.kite, stage).side_effect = error
                self.assertFalse(risk.check_trade_economics(self.kite, self.legs, self.chain, "NIFTY"))
                self.assertIn("entry skipped", logs.output[0])

    def test_risk_gate_logs_cost_breakdown_for_allowed_and_rejected_trades(self):
        risk = RiskManager()
        for minimum, allowed in ((200, True), (2000, False)):
            self.settings["MIN_NET_TARGET_PROFIT_RUPEES"] = minimum
            with (
                self.subTest(minimum=minimum),
                patch("risk_manager.risk_settings.current", return_value=self.settings),
                self.assertLogs(level="INFO") as logs,
            ):
                self.assertEqual(
                    risk.check_trade_economics(self.kite, self.legs, self.chain, "NIFTY"),
                    allowed,
                )
                self.assertIn("round-trip charges=INR 100.00", logs.output[0])
                self.assertIn("net target=INR", logs.output[0])
                self.assertIn("entry allowed" if allowed else "entry skipped", logs.output[0])


if __name__ == "__main__":
    unittest.main()
