import datetime
import unittest
from unittest.mock import patch

import pandas as pd

import config
import regime_classifier


def candles(price, ma20, ma50):
    closes = [ma50] * 30 + [ma20] * 19 + [price]
    return [
        {"high": close + 1, "low": close - 1, "close": close}
        for close in closes
    ]


class RegimeClassifierTests(unittest.TestCase):
    def classify(self, price, ma20, ma50, adx=30, vix_percentile=50):
        frame = pd.DataFrame(candles(price, ma20, ma50))
        with (
            patch.object(regime_classifier, "compute_adx", return_value=adx),
            patch.object(
                regime_classifier.pd,
                "DataFrame",
                return_value=frame,
            ),
        ):
            return regime_classifier.classify_regime(
                frame.to_dict("records"), vix_percentile
            )

    def test_explicit_bullish_alignment(self):
        self.assertEqual(self.classify(120, 110, 100), "bullish")

    def test_explicit_bearish_alignment(self):
        self.assertEqual(self.classify(80, 90, 100), "bearish")

    def test_mixed_alignment_is_neutral(self):
        self.assertEqual(self.classify(105, 95, 100), "neutral")

    def test_weak_trend_is_neutral(self):
        self.assertEqual(self.classify(120, 110, 100, adx=20), "neutral")

    def test_high_vix_overrides_direction(self):
        self.assertEqual(
            self.classify(120, 110, 100, vix_percentile=70),
            "volatile",
        )

    def test_daily_bias_excludes_todays_forming_candle(self):
        now = datetime.datetime(
            2026, 10, 6, 11, 0, tzinfo=config.MARKET_TIMEZONE
        )
        history = [
            {
                "date": now - datetime.timedelta(days=60 - index),
                "high": 101,
                "low": 99,
                "close": 100,
            }
            for index in range(60)
        ]
        history.append({
            "date": now.replace(hour=0, minute=0),
            "high": 1000,
            "low": 1,
            "close": 999,
        })

        with patch.object(
            regime_classifier,
            "regime_details",
            return_value={"regime": "neutral"},
        ) as details:
            result = regime_classifier.classify_completed_daily_regime(
                history, 50, now=now
            )

        self.assertEqual(result, "neutral")
        completed = details.call_args.args[0]
        self.assertEqual(len(completed), 60)
        self.assertNotEqual(completed[-1]["close"], 999)

    def test_daily_regime_details_include_indicators_and_bearish_reason(self):
        history = [
            {
                "high": close + 1,
                "low": close - 1,
                "close": close,
            }
            for close in range(200, 140, -1)
        ]

        with patch.object(regime_classifier, "compute_adx", return_value=30):
            details = regime_classifier.regime_details(history, 50)

        self.assertEqual(details["regime"], "bearish")
        self.assertLess(details["close"], details["ma20"])
        self.assertLess(details["ma20"], details["ma50"])
        self.assertEqual(details["adx"], 30)
        self.assertEqual(
            details["reason"],
            "ADX trend threshold met; close < MA20 < MA50",
        )

    def _intraday_candles(self, closes, end_time):
        start = end_time - datetime.timedelta(minutes=15 * len(closes))
        return [
            {
                "date": start + datetime.timedelta(minutes=15 * index),
                "high": close + 1,
                "low": close - 1,
                "close": close,
            }
            for index, close in enumerate(closes)
        ]

    def test_two_completed_15minute_bars_confirm_bullish(self):
        now = datetime.datetime(
            2026, 10, 6, 11, 0, tzinfo=config.MARKET_TIMEZONE
        )
        candles = self._intraday_candles(
            [100 + index for index in range(60)], now
        )

        self.assertEqual(
            regime_classifier.classify_15minute_confirmation(
                candles, now=now
            ),
            "bullish",
        )

    def test_two_completed_15minute_bars_confirm_bearish(self):
        now = datetime.datetime(
            2026, 10, 6, 11, 0, tzinfo=config.MARKET_TIMEZONE
        )
        candles = self._intraday_candles(
            [200 - index for index in range(60)], now
        )

        self.assertEqual(
            regime_classifier.classify_15minute_confirmation(
                candles, now=now
            ),
            "bearish",
        )

    def test_two_completed_15minute_bars_confirm_neutral(self):
        now = datetime.datetime(
            2026, 10, 6, 11, 0, tzinfo=config.MARKET_TIMEZONE
        )
        closes = [
            100.1 if index % 2 else 99.9
            for index in range(60)
        ]
        candles = self._intraday_candles(closes, now)

        self.assertEqual(
            regime_classifier.classify_15minute_confirmation(
                candles, now=now
            ),
            "neutral",
        )

    def test_incomplete_15minute_bar_is_ignored(self):
        now = datetime.datetime(
            2026, 10, 6, 11, 7, tzinfo=config.MARKET_TIMEZONE
        )
        completed = self._intraday_candles(
            [100 + index for index in range(60)],
            now.replace(minute=0),
        )
        incomplete = {
            "date": now.replace(minute=0),
            "high": 1000,
            "low": 1,
            "close": 1,
        }

        self.assertEqual(
            regime_classifier.classify_15minute_confirmation(
                [*completed, incomplete], now=now
            ),
            "bullish",
        )

    def test_one_conflicting_completed_bar_skips_confirmation(self):
        now = datetime.datetime(
            2026, 10, 6, 11, 0, tzinfo=config.MARKET_TIMEZONE
        )
        closes = [100 + index for index in range(59)] + [80]
        candles = self._intraday_candles(closes, now)

        self.assertIsNone(
            regime_classifier.classify_15minute_confirmation(
                candles, now=now
            )
        )

    def test_opposing_confirmed_directional_signals_skip_entry(self):
        self.assertEqual(
            regime_classifier.resolve_entry_regime("bearish", "bullish"),
            None,
        )
        self.assertEqual(
            regime_classifier.resolve_entry_regime("bullish", "bearish"),
            None,
        )

    def test_unconfirmed_or_other_mismatch_skips(self):
        self.assertIsNone(
            regime_classifier.resolve_entry_regime("bearish", None)
        )
        self.assertIsNone(
            regime_classifier.resolve_entry_regime("bearish", "neutral")
        )
        self.assertIsNone(
            regime_classifier.resolve_entry_regime("neutral", "bullish")
        )

    def test_matching_regimes_keep_their_strategy(self):
        for regime in ("bullish", "bearish", "neutral"):
            with self.subTest(regime=regime):
                self.assertEqual(
                    regime_classifier.resolve_entry_regime(regime, regime),
                    regime,
                )

    def test_single_source_ignores_disabled_signal(self):
        for regime in ("bullish", "bearish", "neutral"):
            for other in (None, "bullish", "bearish", "neutral", "volatile"):
                with self.subTest(regime=regime, other=other):
                    self.assertEqual(
                        regime_classifier.resolve_entry_regime(regime, other, "daily"),
                        regime,
                    )
                    self.assertEqual(
                        regime_classifier.resolve_entry_regime(other, regime, "15minute"),
                        regime,
                    )

    def test_missing_or_volatile_selected_source_skips(self):
        for source in ("daily", "15minute", "both"):
            for signal in (None, "volatile"):
                self.assertIsNone(
                    regime_classifier.resolve_entry_regime(signal, signal, source)
                )

    def test_unknown_source_is_rejected(self):
        with self.assertRaises(ValueError):
            regime_classifier.resolve_entry_regime("bullish", "bullish", "none")

    def test_strong_bullish_low_vix_selects_bull_call(self):
        self.assertEqual(
            regime_classifier.select_directional_strategy("bullish", 35, 40),
            "bull_call",
        )

    def test_weak_bullish_keeps_credit_put_spread(self):
        self.assertEqual(
            regime_classifier.select_directional_strategy("bullish", 30, 40),
            "bullish",
        )

    def test_strong_bullish_high_vix_keeps_credit_put_spread(self):
        self.assertEqual(
            regime_classifier.select_directional_strategy("bullish", 40, 70),
            "bullish",
        )

    def test_strong_bearish_low_vix_selects_bear_put(self):
        self.assertEqual(
            regime_classifier.select_directional_strategy("bearish", 35, 20),
            "bear_put",
        )

    def test_neutral_and_volatile_are_unchanged(self):
        self.assertEqual(
            regime_classifier.select_directional_strategy("neutral", 40, 20),
            "neutral",
        )
        self.assertEqual(
            regime_classifier.select_directional_strategy("volatile", 40, 80),
            "volatile",
        )


if __name__ == "__main__":
    unittest.main()
