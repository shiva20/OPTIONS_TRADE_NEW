import unittest
from unittest.mock import MagicMock, patch

import order_execution
from paper_fill import round_trip_charges, simulate_market_fill


def kite_with(buy, sell):
    kite = MagicMock()
    kite.quote.return_value = {
        "NFO:X": {"depth": {
            "buy": [{"price": p, "quantity": q} for p, q in buy],
            "sell": [{"price": p, "quantity": q} for p, q in sell],
        }}
    }
    return kite


class PaperFillTests(unittest.TestCase):
    leg = {"symbol": "X", "side": "BUY", "qty": 60}

    def test_buy_walks_ask_levels(self):
        result = simulate_market_fill(kite_with([(99, 50)], [(100, 40), (102, 40)]), self.leg)
        self.assertEqual(result["status"], "paper")
        self.assertEqual(result["average_price"], 100.67)

    def test_sell_uses_bids_and_partial_when_book_is_thin(self):
        result = simulate_market_fill(
            kite_with([(99, 30)], [(100, 40)]), {**self.leg, "side": "SELL"}
        )
        self.assertEqual((result["status"], result["filled_quantity"]), ("partial", 30))

    def test_no_book_means_no_fill(self):
        kite = MagicMock()
        kite.quote.side_effect = RuntimeError("down")
        self.assertEqual(simulate_market_fill(kite, self.leg)["status"], "error")

    def test_place_order_leg_paper_uses_book_not_ltp(self):
        with patch.object(order_execution.config, "MODE", "paper"):
            result = order_execution.place_order_leg(kite_with([], [(100, 60)]), self.leg)
        self.assertEqual(result["average_price"], 100)

    def test_round_trip_charges_sum_both_orders(self):
        kite = MagicMock()
        kite.get_virtual_contract_note.return_value = [
            {"charges": {"total": 10}}, {"charges": {"total": 12.5}},
        ]
        self.assertEqual(round_trip_charges(kite, "X", "NFO", True, 60, 100, 110), 22.5)


class ResampleTests(unittest.TestCase):
    def test_45_minute_bars_are_session_anchored_and_complete_only(self):
        import datetime
        import config
        from regime_classifier import resample_intraday_candles
        tz = config.MARKET_TIMEZONE
        start = datetime.datetime(2026, 11, 30, 9, 15, tzinfo=tz)
        candles = [
            {"date": start + datetime.timedelta(minutes=15 * i), "open": i,
             "high": i + 1, "low": i - 1, "close": i + 0.5}
            for i in range(7)
        ]
        now = start + datetime.timedelta(minutes=105)
        bars = resample_intraday_candles(candles, 45, now=now)
        self.assertEqual(len(bars), 2)
        self.assertEqual((bars[0]["open"], bars[0]["close"], bars[0]["high"]), (0, 2.5, 3))
        self.assertEqual(bars[1]["open"], 3)


if __name__ == "__main__":
    unittest.main()
