import unittest
from unittest.mock import patch

import config
import strategies


ATM_CHAIN = [
    {"strike": 25000, "instrument_type": "CE", "tradingsymbol": "NIFTY25000CE"},
    {"strike": 25000, "instrument_type": "PE", "tradingsymbol": "NIFTY25000PE"},
]


class FakeKite:
    def __init__(self, quotes=None, quote_error=None):
        self.quotes = quotes or {}
        self.quote_error = quote_error
        self.quote_calls = []

    def quote(self, symbols):
        self.quote_calls.append(list(symbols))
        if self.quote_error:
            raise self.quote_error
        return {symbol: self.quotes.get(symbol, {}) for symbol in symbols}


def ask_quote(ask=None, last_price=None):
    quote = {}
    if last_price is not None:
        quote["last_price"] = last_price
    if ask is not None:
        quote["depth"] = {"sell": [{"price": ask}]}
    return quote


class VolatilePremiumCheckTests(unittest.TestCase):
    def build(self, kite):
        with patch.object(strategies, "get_spot_price", return_value=25000):
            return strategies.volatile(kite, "NIFTY", ATM_CHAIN, 65)

    def test_allows_straddle_at_or_below_cap(self):
        # 400 + 350 = 750, which is exactly 3% of 25000.
        kite = FakeKite({
            "NFO:NIFTY25000CE": ask_quote(ask=400),
            "NFO:NIFTY25000PE": ask_quote(ask=350),
        })

        legs = self.build(kite)

        self.assertEqual(
            legs,
            [
                {"symbol": "NIFTY25000CE", "side": "BUY", "qty": 65},
                {"symbol": "NIFTY25000PE", "side": "BUY", "qty": 65},
            ],
        )

    def test_skips_when_combined_ask_exceeds_cap(self):
        kite = FakeKite({
            "NFO:NIFTY25000CE": ask_quote(ask=400),
            "NFO:NIFTY25000PE": ask_quote(ask=400),
        })

        self.assertEqual(self.build(kite), [])

    def test_uses_last_price_when_ask_is_missing(self):
        kite = FakeKite({
            "NFO:NIFTY25000CE": ask_quote(last_price=400),
            "NFO:NIFTY25000PE": ask_quote(last_price=400),
        })

        self.assertEqual(self.build(kite), [])

    def test_skips_when_quotes_fail(self):
        kite = FakeKite(quote_error=RuntimeError("quote down"))

        self.assertEqual(self.build(kite), [])

    def test_skips_when_a_leg_has_no_price(self):
        kite = FakeKite({
            "NFO:NIFTY25000CE": ask_quote(ask=400),
            "NFO:NIFTY25000PE": {},
        })

        self.assertEqual(self.build(kite), [])

    def test_cap_matches_config(self):
        self.assertEqual(config.MAX_STRADDLE_PREMIUM_PCT, 0.03)


def spread_chain(spot=25000, step=50, wings=20):
    chain = []
    for offset in range(-wings, wings + 1):
        strike = spot + offset * step
        chain.append({
            "strike": strike,
            "instrument_type": "CE",
            "tradingsymbol": f"NIFTY{strike}CE",
        })
        chain.append({
            "strike": strike,
            "instrument_type": "PE",
            "tradingsymbol": f"NIFTY{strike}PE",
        })
    return chain


class DebitSpreadTests(unittest.TestCase):
    def test_bull_call_buys_atm_call_and_sells_higher_call(self):
        with patch.object(strategies, "get_spot_price", return_value=25000):
            legs = strategies.bull_call(object(), "NIFTY", spread_chain(), 65)

        self.assertEqual(
            legs,
            [
                {"symbol": "NIFTY25000CE", "side": "BUY", "qty": 65},
                {"symbol": "NIFTY25250CE", "side": "SELL", "qty": 65},
            ],
        )

    def test_bear_put_buys_atm_put_and_sells_lower_put(self):
        with patch.object(strategies, "get_spot_price", return_value=25000):
            legs = strategies.bear_put(object(), "NIFTY", spread_chain(), 65)

        self.assertEqual(
            legs,
            [
                {"symbol": "NIFTY25000PE", "side": "BUY", "qty": 65},
                {"symbol": "NIFTY24750PE", "side": "SELL", "qty": 65},
            ],
        )

    def test_debit_spreads_are_in_strategy_map(self):
        self.assertIs(strategies.STRATEGY_MAP["bull_call"], strategies.bull_call)
        self.assertIs(strategies.STRATEGY_MAP["bear_put"], strategies.bear_put)

    def test_collapsed_wing_is_rejected(self):
        tiny = [
            {"strike": 25000, "instrument_type": "CE", "tradingsymbol": "NIFTY25000CE"},
            {"strike": 25000, "instrument_type": "PE", "tradingsymbol": "NIFTY25000PE"},
        ]
        with patch.object(strategies, "get_spot_price", return_value=25000):
            self.assertEqual(strategies.bull_call(object(), "NIFTY", tiny, 65), [])
            self.assertEqual(strategies.bear_put(object(), "NIFTY", tiny, 65), [])


if __name__ == "__main__":
    unittest.main()
