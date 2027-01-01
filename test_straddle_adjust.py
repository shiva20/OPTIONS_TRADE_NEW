import datetime
import threading
import unittest
from unittest.mock import Mock, patch

import config
import custom_strategies
import straddle_adjust as sa
from ws_monitor import PositionMonitor

IST = config.MARKET_TIMEZONE
DAY = datetime.date(2026, 1, 20)


def at(hour, minute, second=0):
    return datetime.datetime.combine(DAY, datetime.time(hour, minute, second), tzinfo=IST)


def make_state(ce_price=100.0, pe_price=100.0, spot=25000.0):
    state = sa.new_state(at(9, 20).timestamp(), spot)
    sa.add_leg(state, "CE", 25000, "NIFTY25000CE", 1, 75, ce_price, "initial", at(9, 20).timestamp())
    sa.add_leg(state, "PE", 25000, "NIFTY25000PE", 2, 75, pe_price, "initial", at(9, 20).timestamp())
    return state


def add_checkpoint(state, label, when, spot, high=None, low=None):
    state["checkpoints"].append({
        "label": label, "ts": when.timestamp(), "spot": spot,
        "high": high if high is not None else spot, "low": low if low is not None else spot,
        "vwap": None, "decision": "",
    })


def snap(when, spot, vwap, prices, flat=False):
    return {"ts": when.timestamp(), "spot": spot, "vwap": vwap, "flat": flat, "prices": prices}


def stop_leg(state, side, when, price=130.0):
    leg = next(l for l in sa.open_legs(state, side))
    return sa.apply_stop_hit(state, leg, price, -2250.0, when.timestamp())


def kinds(actions):
    return [(a["type"], a.get("side"), a.get("band")) for a in actions if a["type"] in ("roll", "open")]


class StopRuleTests(unittest.TestCase):
    def test_leg_sl_is_30_percent_above_entry(self):
        state = make_state(ce_price=150.0)
        self.assertEqual(state["legs"][0]["sl_price"], 195.0)

    def test_stop_exits_leg_and_trails_survivor_to_cost(self):
        state = make_state(ce_price=100.0, pe_price=80.0)
        self.assertEqual([l["side"] for l in sa.find_stop_hits(state, {"L1": 130.0, "L2": 70.0})], ["CE"])
        self.assertIsNone(stop_leg(state, "CE", at(9, 40)))
        pe = state["legs"][1]
        self.assertEqual(pe["sl_price"], 80.0)
        self.assertEqual(pe["sl_kind"], "cost")
        self.assertEqual(state["stopped_side"], "CE")
        self.assertEqual(state["phase"], "SINGLE_LEG")

    def test_put_stop_trails_call_survivor_to_cost(self):
        state = make_state(ce_price=80.0, pe_price=100.0)
        hits = sa.find_stop_hits(state, {"L1": 70.0, "L2": 130.0})
        self.assertEqual([leg["side"] for leg in hits], ["PE"])
        self.assertIsNone(stop_leg(state, "PE", at(9, 40)))
        ce = state["legs"][0]
        self.assertEqual(ce["sl_price"], 80.0)
        self.assertEqual(ce["sl_kind"], "cost")
        self.assertEqual(state["stopped_side"], "PE")
        self.assertEqual(state["phase"], "SINGLE_LEG")

    def test_stops_never_loosen(self):
        leg = make_state()["legs"][0]
        self.assertFalse(sa.trail_stop(leg, 200.0, "cost"))
        self.assertEqual(leg["sl_price"], 130.0)

    def test_shifted_leg_stop_halts_only_when_shifts_are_used_up(self):
        for used, expected in ((1, None), (2, "halt")):
            state = make_state()
            stop_leg(state, "CE", at(9, 40))
            state["shift_count"] = used
            leg = sa.add_leg(state, "PE", 24950, "NIFTY24950PE", 3, 75, 60.0, "shifted", at(11, 15).timestamp())
            self.assertEqual(sa.apply_stop_hit(state, leg, 80.0, -1500.0, at(11, 30).timestamp()), expected)
            self.assertEqual(state["halted"], expected == "halt")

    def test_entry_window(self):
        self.assertIsNotNone(sa.entry_window_error(at(9, 10)))
        self.assertIsNone(sa.entry_window_error(at(9, 20)))
        self.assertIsNone(sa.entry_window_error(at(10, 30)))
        self.assertIsNone(sa.entry_window_error(at(14, 0)))
        self.assertIsNotNone(sa.entry_window_error(at(14, 1)))

    def test_atm_rounds_to_the_50_grid(self):
        self.assertEqual(sa.atm_strike(25024.0, [24950, 25000, 25050]), 25000)
        self.assertEqual(sa.atm_strike(25026.0, [24950, 25000, 25050]), 25050)

    def test_atm_uses_sensex_listed_strike_spacing(self):
        self.assertEqual(sa.strike_step_for([80000, 80100, 80200]), 100)
        self.assertEqual(sa.atm_strike(80151.0, [80000, 80100, 80200]), 80200)

    def test_sensex_shift_band_scales_by_spot_ratio(self):
        self.assertEqual(
            sa.scale_point_band((50, 100, 0.375), 3.2),
            (160.0, 320.0, 0.375),
        )


class CheckpointRuleTests(unittest.TestCase):
    def test_both_legs_open_trail_on_40_percent_decay_otherwise_hold(self):
        state = make_state()
        actions, _ = sa.plan_checkpoint(state, datetime.time(10, 15), snap(at(10, 15), 25000, 25000, {"L1": 58.0, "L2": 70.0}))
        self.assertEqual(actions, [{"type": "trail", "leg": "L1", "sl": 100.0, "kind": "cost"}])
        actions, notes = sa.plan_checkpoint(state, datetime.time(10, 15), snap(at(10, 15), 25000, 25000, {"L1": 90.0, "L2": 95.0}))
        self.assertEqual(actions, [])
        self.assertIn("hold", notes[0])

    def test_no_shift_until_a_checkpoint_has_passed_after_the_stop(self):
        state = make_state()
        stop_leg(state, "CE", at(9, 40))
        actions, notes = sa.plan_checkpoint(state, datetime.time(10, 15), snap(at(10, 15), 25030, 25000, {"L2": 90.0}, flat=True))
        self.assertEqual(kinds(actions), [])
        self.assertIn("waiting", notes[0])
        add_checkpoint(state, "10:15", at(10, 15), 25030)
        actions, _ = sa.plan_checkpoint(state, datetime.time(11, 15), snap(at(11, 15), 25040, 25000, {"L2": 90.0}, flat=True))
        self.assertEqual(kinds(actions), [("roll", "PE", config.DYN_STRADDLE_BULL_STALL_PUT)])

    def state_after_stop(self, side, spot, high, low):
        state = make_state()
        stop_leg(state, side, at(9, 40))
        add_checkpoint(state, "10:15", at(10, 15), spot, high=high, low=low)
        return state

    def test_bull_stall_is_shift_1_roll_then_shift_2_sells_the_safe_call(self):
        state = self.state_after_stop("CE", 25000, 25040, 24950)
        actions, _ = sa.plan_checkpoint(state, datetime.time(11, 15), snap(at(11, 15), 25030, 25000, {"L2": 90.0}, flat=True))
        self.assertEqual(kinds(actions), [("roll", "PE", config.DYN_STRADDLE_BULL_STALL_PUT)])
        # After shift 1 the old PE is gone and a shifted PE is open.
        state["legs"][1].update(status="CLOSED")
        state["shift_count"] = 1
        sa.add_leg(state, "PE", 24950, "NIFTY24950PE", 3, 75, 60.0, "shifted", at(11, 15).timestamp())
        add_checkpoint(state, "11:15", at(11, 15), 25030, high=25040, low=25000)
        actions, _ = sa.plan_checkpoint(state, datetime.time(12, 15), snap(at(12, 15), 25035, 25000, {"L3": 50.0}, flat=True))
        self.assertEqual(kinds(actions), [("open", "CE", config.DYN_STRADDLE_BULL_STALL_CALL)])
        state["ce_sold"] = True
        actions, _ = sa.plan_checkpoint(state, datetime.time(13, 15), snap(at(13, 15), 25035, 25000, {"L3": 50.0}, flat=True))
        self.assertEqual(kinds(actions), [])

    def test_bull_runaway_rolls_the_put_up_and_sells_no_call(self):
        state = self.state_after_stop("CE", 25000, 25040, 24950)
        actions, notes = sa.plan_checkpoint(state, datetime.time(11, 15), snap(at(11, 15), 25100, 25040, {"L2": 40.0}))
        self.assertEqual(kinds(actions), [("roll", "PE", config.DYN_STRADDLE_BULL_RUNAWAY_PUT)])
        self.assertIn("runaway", notes[0])

    def test_bull_trend_neither_stalling_nor_running_away_holds(self):
        state = self.state_after_stop("CE", 25000, 25040, 24950)
        actions, _ = sa.plan_checkpoint(state, datetime.time(11, 15), snap(at(11, 15), 25070, 25040, {"L2": 60.0}, flat=False))
        self.assertEqual(kinds(actions), [])

    def test_bear_stall_rolls_the_call_down_and_sells_a_wider_put(self):
        state = self.state_after_stop("PE", 25000, 25040, 24950)
        actions, _ = sa.plan_checkpoint(state, datetime.time(11, 15), snap(at(11, 15), 24980, 25000, {"L1": 90.0}))
        self.assertEqual(kinds(actions), [
            ("roll", "CE", config.DYN_STRADDLE_BEAR_STALL_CALL),
            ("open", "PE", config.DYN_STRADDLE_BEAR_STALL_PUT),
        ])

    def test_bear_runaway_rolls_the_call_down_and_sells_no_put(self):
        state = self.state_after_stop("PE", 25000, 25040, 24950)
        actions, _ = sa.plan_checkpoint(state, datetime.time(11, 15), snap(at(11, 15), 24880, 24950, {"L1": 150.0}))
        self.assertEqual(kinds(actions), [("roll", "CE", config.DYN_STRADDLE_BEAR_RUNAWAY_CALL)])

    def test_no_shift_once_the_budget_is_spent(self):
        state = self.state_after_stop("CE", 25000, 25040, 24950)
        state["shift_count"] = config.DYN_STRADDLE_MAX_SHIFTS
        actions, notes = sa.plan_checkpoint(state, datetime.time(11, 15), snap(at(11, 15), 25100, 25040, {"L2": 40.0}))
        self.assertEqual(kinds(actions), [])
        self.assertIn("no shifts left", notes[0])

    def test_shifted_legs_trail_on_decay_only_at_12_15_and_13_15(self):
        state = make_state()
        stop_leg(state, "CE", at(9, 40))
        state["shift_count"] = 2
        sa.add_leg(state, "PE", 24950, "NIFTY24950PE", 3, 75, 100.0, "shifted", at(11, 15).timestamp())
        state["legs"][1].update(status="CLOSED")
        prices = {"L3": 55.0}
        self.assertEqual(sa.plan_checkpoint(state, datetime.time(11, 15), snap(at(11, 15), 25000, 25000, prices))[0], [])
        actions, _ = sa.plan_checkpoint(state, datetime.time(12, 15), snap(at(12, 15), 25000, 25000, prices))
        self.assertEqual(actions, [{"type": "trail", "leg": "L3", "sl": 100.0, "kind": "cost"}])

<<<<<<< HEAD
=======
    def test_gamma_protection_closes_cheap_legs_and_tightens_the_rest(self):
        state = make_state()
        actions, _ = sa.plan_checkpoint(state, datetime.time(14, 15), snap(at(14, 15), 25000, 25000, {"L1": 21.0, "L2": 60.0}))
        self.assertIn({"type": "close", "leg": "L1", "reason": "gamma-exit"}, actions)
        self.assertIn({"type": "trail", "leg": "L2", "sl": 72.0, "kind": "gamma"}, [a for a in actions if a["type"] == "trail" and a["kind"] == "gamma"])

    def test_reentry_stability_requires_flat_market_inside_previous_range(self):
        state = make_state()
        add_checkpoint(state, "10:15", at(10, 15), 25000, high=25100, low=24900)
        stable = {
            "spot": 25020, "vwap": 25000, "flat": True,
            "high": 25050, "low": 24950,
        }
        self.assertEqual(sa.reentry_stability(state, stable), (True, "market stabilized"))
        outside = {**stable, "high": 25120}
        self.assertFalse(sa.reentry_stability(state, outside)[0])
        not_flat = {**stable, "flat": False}
        self.assertFalse(sa.reentry_stability(state, not_flat)[0])

    def test_first_reentry_checkpoint_uses_flatness_and_vwap_without_prior_range(self):
        state = make_state()
        stable = {
            "spot": 25000, "vwap": 25000, "flat": True,
            "high": 25010, "low": 24990,
        }
        self.assertEqual(
            sa.reentry_stability(state, stable),
            (True, "market stabilized"),
        )

>>>>>>> origin/dev_branch

class StrikePickingTests(unittest.TestCase):
    def candidates(self):
        return [{"strike": s, "price": p} for s, p in
                ((24950, 70.0), (24900, 55.0), (24850, 42.0), (24800, 32.0), (24750, 24.0), (24700, 18.0))]

    def test_target_delta_picks_the_closest_strike_in_the_band(self):
        best, delta = sa.pick_strike("PE", 25000, self.candidates(), (50, 100, 0.375), 0.01, 14)
        self.assertIn(best["strike"], (24950, 24900))
        self.assertTrue(0.2 < delta < 0.6)

    def test_fixed_distance_band_picks_that_strike(self):
        best, _ = sa.pick_strike("PE", 25000, self.candidates(), (100, 100, None), 0.01, 14)
        self.assertEqual(best["strike"], 24900)

    def test_calls_must_be_above_spot_and_puts_below(self):
        calls = [{"strike": 24950, "price": 80.0}, {"strike": 25150, "price": 30.0}]
        best, _ = sa.pick_strike("CE", 25000, calls, (150, 200, None), 0.01, 14)
        self.assertEqual(best["strike"], 25150)
        self.assertEqual(sa.pick_strike("PE", 25000, [{"strike": 25100, "price": 5.0}], (50, 100, None), 0.01, 14), (None, None))


class SummaryTests(unittest.TestCase):
    def test_summary_totals_points_and_rupees(self):
        state = make_state()
        stop_leg(state, "CE", at(9, 40), price=130.0)
        pe = state["legs"][1]
        sa.record_leg_exit(state, pe, 60.0, 3000.0, "eod-square-off", at(15, 15).timestamp())
        digest = sa.build_summary(state)
        self.assertAlmostEqual(digest["net_points"], -30.0 + 40.0)
        self.assertAlmostEqual(digest["net_pnl_inr"], -2250.0 + 3000.0)
        self.assertEqual([row["reason"] for row in digest["legs"]], ["stop-loss", "eod-square-off"])
        self.assertEqual(digest["legs"][0]["exited"], "09:40:00")


class FakeMonitor:
    def __init__(self):
        self.legs = {
            1: {"symbol": "NIFTY25000CE", "quantity": -75, "entry_price": 100.0, "last_price": 100.0},
            2: {"symbol": "NIFTY25000PE", "quantity": -75, "entry_price": 100.0, "last_price": 100.0},
        }
        self.exiting = False
        self.exits = []
        self.reentry_waiting = False
        self.risk_manager = Mock()
        self.risk_manager.kill_switch_active.return_value = False

    def get_strategy_legs(self, strategy_id):
        return {"exiting": self.exiting, "legs": {t: dict(v) for t, v in self.legs.items()}}

    def close_strategy_leg(self, strategy_id, token, tag="leg-exit"):
        leg = self.legs.pop(token)
        return {"status": "closed", "exit_price": leg["last_price"],
                "pnl": (leg["entry_price"] - leg["last_price"]) * 75}

    def add_strategy_legs(self, strategy_id, legs, results):
        out = {}
        for leg, result in zip(legs, results):
            entry_price = result.get("average_price") or 60.0
            self.legs[leg["instrument_token"]] = {
                "symbol": leg["symbol"], "quantity": -leg["qty"],
                "entry_price": entry_price, "last_price": entry_price,
            }
            out[leg["instrument_token"]] = entry_price
        return out

    def exit_strategy(self, strategy_id, reason):
        self.exits.append(reason)
        self.legs.clear()

    def set_strategy_reentry_waiting(self, strategy_id, waiting):
        self.reentry_waiting = waiting
        return True


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.monitor = FakeMonitor()
        self.state = make_state()
        patcher = patch("straddle_adjust.custom_runs.update_run")
        patcher.start()
        self.addCleanup(patcher.stop)
        alert = patch("straddle_adjust.send_alert")
        alert.start()
        self.addCleanup(alert.stop)
        self.engine = sa.StraddleEngine(
            Mock(), self.monitor, "run1", "NIFTY", "paper", 75, 75,
            datetime.date(2026, 1, 22), [], self.state, run_stop_loss_rupees=5000,
        )

    def test_sl_hit_exits_that_leg_and_trails_the_other(self):
        self.monitor.legs[1]["last_price"] = 131.0
        self.assertTrue(self.engine.step(at(9, 41)))
        self.assertNotIn(1, self.monitor.legs)
        self.assertEqual(self.state["legs"][0]["status"], "CLOSED")
        self.assertEqual(self.state["legs"][1]["sl_price"], 100.0)
        self.assertEqual(self.state["phase"], "SINGLE_LEG")

    def test_price_inside_the_stop_changes_nothing(self):
        self.monitor.legs[1]["last_price"] = 129.9
        self.engine.step(at(9, 41))
        self.assertEqual(len(self.monitor.legs), 2)

    def test_sensex_choose_scales_bands_and_uses_listed_step(self):
        self.engine.underlying = "SENSEX"
        self.engine.index_key = "BSE:SENSEX"
        self.engine.point_scale = 3.2
        self.engine.strike_step = 100
        with (
            patch(
                "straddle_adjust.custom_analytics.get_prices",
                side_effect=[
                    {"BSE:SENSEX": 80000},
                    {"NSE:INDIA VIX": 15},
                ],
            ),
            patch("straddle_adjust.custom_analytics.years_to_expiry", return_value=0.01),
            patch.object(self.engine, "_candidates", return_value=[]) as candidates,
            patch("straddle_adjust.pick_strike", return_value=(None, None)) as choose,
        ):
            self.engine._choose("PE", (50, 100, 0.375), {}, at(12, 15))

        scaled_band = (160.0, 320.0, 0.375)
        candidates.assert_called_once_with("PE", 80000, scaled_band)
        choose.assert_called_once_with(
            "PE", 80000, [], scaled_band, 0.01, 15, step=100
        )

    def test_eod_squares_everything_off(self):
        self.assertTrue(self.engine.step(at(15, 14, 59)))
        self.assertEqual(self.monitor.exits, [])
        self.assertFalse(self.engine.step(at(15, 15)))
        self.assertEqual(self.monitor.exits, ["eod-square-off"])
        self.assertTrue(self.state["finished"])
        self.assertEqual(self.state["phase"], "DONE")

    def test_halt_closes_everything(self):
        stop_leg(self.state, "CE", at(9, 40))
        self.monitor.legs.pop(1)
        self.state["shift_count"] = 2
        sa.add_leg(self.state, "PE", 24950, "NIFTY24950PE", 3, 75, 60.0, "shifted", at(11, 15).timestamp())
        self.monitor.legs[3] = {"symbol": "NIFTY24950PE", "quantity": -75, "entry_price": 60.0, "last_price": 79.0}
        self.assertFalse(self.engine.step(at(11, 40)))
        self.assertTrue(self.state["halted"])
        self.assertTrue(self.monitor.exits[0].startswith("halt"))

    def test_checkpoint_rolls_the_survivor_and_counts_the_shift(self):
        stop_leg(self.state, "CE", at(9, 40))
        self.monitor.legs.pop(1)
        self.monitor.legs[2]["last_price"] = 90.0
        add_checkpoint(self.state, "10:15", at(10, 15), 25120, high=25140, low=25080)
        self.state["done_checkpoints"].append("10:15")
        market = {"ts": at(11, 15).timestamp(), "spot": 25130.0, "vwap": 25050.0,
                  "high": 25140.0, "low": 25100.0, "flat": True}
        picked = ({"strike": 25050, "symbol": "NIFTY25050PE", "token": 3, "price": 60.0}, 0.38)
        with patch.object(self.engine, "_market_snapshot", return_value=market), \
                patch.object(self.engine, "_choose", return_value=picked), \
                patch("straddle_adjust.execute_legs", return_value=[{"status": "paper", "average_price": 60.0}]):
            self.engine.step(at(11, 15, 5))
        self.assertEqual(self.state["shift_count"], 1)
        self.assertEqual(self.state["phase"], "SHIFTED")
        self.assertEqual(self.state["legs"][1]["status"], "CLOSED")
        self.assertEqual(self.state["legs"][1]["exit_reason"], "shift-close")
        shifted = self.state["legs"][-1]
        self.assertEqual((shifted["strike"], shifted["role"], shifted["sl_price"]), (25050, "shifted", 78.0))
        self.assertIn("11:15", self.state["done_checkpoints"])

    def test_failed_sale_after_the_roll_does_not_count_a_shift(self):
        stop_leg(self.state, "CE", at(9, 40))
        self.monitor.legs.pop(1)
        self.monitor.legs[2]["last_price"] = 90.0
        add_checkpoint(self.state, "10:15", at(10, 15), 25120, high=25140, low=25080)
        self.state["done_checkpoints"].append("10:15")
        market = {"ts": at(11, 15).timestamp(), "spot": 25130.0, "vwap": 25050.0,
                  "high": 25140.0, "low": 25100.0, "flat": True}
        picked = ({"strike": 25050, "symbol": "NIFTY25050PE", "token": 3, "price": 60.0}, 0.38)
        with patch.object(self.engine, "_market_snapshot", return_value=market), \
                patch.object(self.engine, "_choose", return_value=picked), \
                patch("straddle_adjust.execute_legs", return_value=[{"status": "failed"}]):
            self.engine.step(at(11, 15, 5))
        self.assertEqual(self.state["shift_count"], 0)

    def test_run_ends_when_no_legs_are_left(self):
        self.monitor.legs.clear()
        self.assertFalse(self.engine.step(at(10, 0)))
        self.assertTrue(self.state["finished"])

    def test_both_original_stopouts_wait_for_reentry_instead_of_ending(self):
        self.monitor.legs[1]["last_price"] = 131.0
        self.monitor.legs[2]["last_price"] = 131.0
        self.assertTrue(self.engine.step(at(9, 41)))
        self.assertEqual(self.state["reentry_pending"], True)
        self.assertEqual(self.state["finished"], False)
        self.assertEqual(self.monitor.reentry_waiting, True)
        self.assertEqual(self.monitor.exits, [])

    def test_stable_checkpoint_enters_one_fresh_atm_pair(self):
        stop_leg(self.state, "CE", at(9, 40))
        stop_leg(self.state, "PE", at(9, 41))
        self.monitor.legs.clear()
        self.state.update(reentry_pending=True, reentry_after_ts=at(9, 41).timestamp())
        add_checkpoint(self.state, "10:15", at(10, 15), 25000, high=25100, low=24900)
        self.engine.instruments = {
            (25000, "CE"): {"strike": 25000, "instrument_type": "CE", "tradingsymbol": "NIFTY25000CE", "instrument_token": 3},
            (25000, "PE"): {"strike": 25000, "instrument_type": "PE", "tradingsymbol": "NIFTY25000PE", "instrument_token": 4},
        }
        self.engine.strike_step = 50
        market = {
            "ts": at(11, 15).timestamp(), "spot": 25000, "vwap": 25000,
            "high": 25050, "low": 24950, "flat": True,
        }
        with (
            patch.object(self.engine, "_market_snapshot", return_value=market),
            patch("straddle_adjust.execute_legs", return_value=[
                {"status": "paper", "average_price": 60},
                {"status": "paper", "average_price": 55},
            ]) as execute,
        ):
            self.engine._checkpoint(at(11, 15), at(11, 15).timestamp(), datetime.time(11, 15))

        self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.state["reentry_count"], 1)
        self.assertFalse(self.state["reentry_pending"])
        self.assertEqual(self.state["reentry_credit_rupees"], 8625)
        self.assertEqual([leg["status"] for leg in sa.open_legs(self.state)], ["OPEN", "OPEN"])
        self.assertFalse(self.monitor.reentry_waiting)
        self.monitor.legs[3]["last_price"] = 131.0
        self.monitor.legs[4]["last_price"] = 131.0
        self.assertFalse(self.engine.step(at(12, 0)))
        self.assertEqual(self.state["reentry_count"], 1)
        self.assertEqual(self.monitor.exits, ["all legs closed"])

    def test_reentry_is_blocked_when_original_run_loss_limit_is_used(self):
        stop_leg(self.state, "CE", at(9, 40))
        stop_leg(self.state, "PE", at(9, 41))
        self.monitor.legs.clear()
        self.state.update(
            reentry_pending=True, reentry_after_ts=at(9, 41).timestamp(),
            realized_pnl=-5000,
        )
        add_checkpoint(self.state, "10:15", at(10, 15), 25000, high=25100, low=24900)
        self.engine.instruments = {
            (25000, "CE"): {"strike": 25000, "instrument_type": "CE", "tradingsymbol": "NIFTY25000CE", "instrument_token": 3},
            (25000, "PE"): {"strike": 25000, "instrument_type": "PE", "tradingsymbol": "NIFTY25000PE", "instrument_token": 4},
        }
        market = {
            "ts": at(11, 15).timestamp(), "spot": 25000, "vwap": 25000,
            "high": 25050, "low": 24950, "flat": True,
        }
        with (
            patch.object(self.engine, "_market_snapshot", return_value=market),
            patch("straddle_adjust.execute_legs") as execute,
        ):
            self.engine._checkpoint(at(11, 15), at(11, 15).timestamp(), datetime.time(11, 15))

        execute.assert_not_called()
        self.assertEqual(self.state["reentry_count"], 0)
        self.assertTrue(self.state["finished"])
        self.assertEqual(self.monitor.exits, ["re-entry-cancelled"])

    def test_reentry_is_never_opened_at_the_gamma_checkpoint(self):
        self.monitor.legs.clear()
        self.state.update(reentry_pending=True, reentry_after_ts=at(9, 41).timestamp())
        with patch.object(self.engine, "_market_snapshot") as market:
            self.engine._checkpoint(
                at(14, 15), at(14, 15).timestamp(), datetime.time(14, 15),
            )
        market.assert_not_called()
        self.assertTrue(self.state["finished"])
        self.assertEqual(self.monitor.exits, ["re-entry-window-ended"])

    def test_delayed_checkpoint_cannot_reenter_after_latest_entry_time(self):
        self.monitor.legs.clear()
        self.state.update(reentry_pending=True, reentry_after_ts=at(9, 41).timestamp())
        with patch.object(self.engine, "_market_snapshot") as market:
            self.engine._checkpoint(
                at(14, 5), at(14, 5).timestamp(), datetime.time(13, 15),
            )
        market.assert_not_called()
        self.assertTrue(self.state["finished"])
        self.assertEqual(self.monitor.exits, ["re-entry-window-ended"])


class ManagedMonitorTests(unittest.TestCase):
    def setUp(self):
        self.monitor = PositionMonitor.__new__(PositionMonitor)
        self.monitor.lock = threading.RLock()
        self.monitor.risk_manager = Mock()
        self.monitor.kws = Mock()
        self.monitor.kite_rest = Mock()
        self.monitor.watched_tokens = set()
        self.monitor.subscribed_tokens = {1, 2}
        self.monitor.exits_in_progress = set()
        self.monitor._write_snapshot = Mock()
        self.monitor.positions = {
            1: {"tradingsymbol": "NIFTY25000CE", "exchange": "NFO", "quantity": -75, "buy_value": 0,
                "sell_value": 7500.0, "last_price": 90.0, "strategy_id": "run"},
            2: {"tradingsymbol": "NIFTY25000PE", "exchange": "NFO", "quantity": -75, "buy_value": 0,
                "sell_value": 7500.0, "last_price": 90.0, "strategy_id": "run"},
        }
        self.monitor.strategies = {"run": {
            "underlying": "NIFTY", "tokens": {1, 2}, "lots": 1, "stop_loss_rupees": 3000.0,
            "stop_loss_pct": None, "on_close": Mock(), "mode": "paper", "managed": True,
        }}
        self.monitor._square_off_strategy = Mock()

    def test_close_leg_books_pnl_and_keeps_the_strategy_registered(self):
        with patch("ws_monitor.place_order_leg", return_value={"status": "paper", "average_price": 90.0}) as place, \
                patch("ws_monitor.round_trip_charges", return_value=10.0), patch("ws_monitor.log_trade"):
            result = self.monitor.close_strategy_leg("run", 1)
        self.assertEqual(result["status"], "closed")
        self.assertAlmostEqual(result["pnl"], (100.0 - 90.0) * 75 - 10.0)
        self.assertEqual(place.call_args.args[1]["side"], "BUY")
        self.assertEqual(place.call_args.kwargs["mode"], "paper")
        self.assertNotIn(1, self.monitor.positions)
        self.assertEqual(self.monitor.strategies["run"]["tokens"], {2})
        self.assertAlmostEqual(self.monitor.strategies["run"]["realized_pnl"], 740.0)
        self.monitor.strategies["run"]["on_close"].assert_not_called()

    def test_failed_leg_close_keeps_the_leg_tracked(self):
        with patch("ws_monitor.place_order_leg", return_value={"status": "failed"}), \
                patch("ws_monitor.log_trade"), patch("ws_monitor.send_alert"):
            result = self.monitor.close_strategy_leg("run", 1)
        self.assertEqual(result["status"], "failed")
        self.assertIn(1, self.monitor.positions)

    def test_add_legs_tracks_the_fill_in_the_strategy(self):
        self.monitor._subscribe_tokens = Mock(return_value=True)
        leg = {"symbol": "NIFTY24950PE", "side": "SELL", "qty": 75, "exchange": "NFO", "instrument_token": 3}
        entries = self.monitor.add_strategy_legs("run", [leg], [{"status": "paper", "average_price": 60.0}])
        self.assertEqual(entries, {3: 60.0})
        self.assertEqual(self.monitor.positions[3]["quantity"], -75)
        self.assertIn(3, self.monitor.strategies["run"]["tokens"])
        snapshot = self.monitor.get_strategy_legs("run")
        self.assertEqual(snapshot["legs"][3]["entry_price"], 60.0)

    def test_managed_strategy_ignores_the_global_percent_stops_but_enforces_the_backstop(self):
        self.monitor.positions[1]["last_price"] = 20.0  # large open profit would trip the % take-profit
        self.monitor.positions[2]["last_price"] = 20.0
        with patch("ws_monitor.risk_settings.get", side_effect=lambda k: {"STOP_LOSS_PCT": 50, "TAKE_PROFIT_PCT": 10}[k]), \
                patch("ws_monitor.send_alert"):
            self.monitor._check_strategy("run")
        self.monitor._square_off_strategy.assert_not_called()
        # Realised losses count toward the run-level backstop.
        self.monitor.positions[1]["last_price"] = 100.0
        self.monitor.positions[2]["last_price"] = 100.0
        self.monitor.strategies["run"]["realized_pnl"] = -3000.0
        with patch("ws_monitor.risk_settings.get", side_effect=lambda k: {"STOP_LOSS_PCT": 50, "TAKE_PROFIT_PCT": 10}[k]), \
                patch("ws_monitor.send_alert"):
            self.monitor._check_strategy("run")
        self.monitor._square_off_strategy.assert_called_once_with("run")


class LaunchTests(unittest.TestCase):
    def chain(self):
        rows = []
        for strike in range(24800, 25301, 50):
            for kind in ("CE", "PE"):
                rows.append({"strike": strike, "instrument_type": kind, "expiry": datetime.date(2026, 1, 22),
                             "tradingsymbol": f"NIFTY{strike}{kind}"})
        return rows

    def test_builder_sells_the_atm_straddle_with_no_wings(self):
        plan = custom_strategies.build_dynamic_straddle(25024.0, self.chain(), 75)
        self.assertEqual([(l["side"], l["symbol"]) for l in plan["legs"]],
                         [("SELL", "NIFTY25000CE"), ("SELL", "NIFTY25000PE")])
        self.assertEqual(plan["details"]["managed"], "dynamic_straddle")
        self.assertEqual(plan["details"]["call_wing_points"], 0)

    def test_catalog_flags_the_strategy_as_managed(self):
        entry = next(s for s in custom_strategies.strategy_catalog() if s["id"] == "dynamic_straddle")
        self.assertTrue(entry["managed"])

    def test_launch_refuses_after_the_latest_entry_time(self):
        monitor = Mock()
        params = {"strategy": "dynamic_straddle", "underlying": "NIFTY", "lots": 1, "wing_points": None,
                  "mode": "paper", "stop_loss_pct": 50, "stop_loss_rupees": 3000}
        with patch("custom_strategies.datetime") as fake_datetime:
            fake_datetime.datetime.now.return_value = at(14, 1)
            with self.assertRaises(custom_strategies.CustomRunError):
                custom_strategies._launch_locked(Mock(), monitor, params)
        monitor.risk_manager.can_trade.assert_not_called()

    def test_launch_supports_sensex_dynamic_straddle(self):
        params = {"strategy": "dynamic_straddle", "underlying": "SENSEX", "lots": 1, "wing_points": None,
                  "mode": "paper", "stop_loss_pct": 50, "stop_loss_rupees": 3000}
        expiry = datetime.date(2026, 1, 22)
        chain = [
            {"strike": strike, "instrument_type": kind,
             "tradingsymbol": f"SENSEX{strike}{kind}", "instrument_token": token,
             "expiry": expiry}
            for token, (strike, kind) in enumerate(
                ((80000, "CE"), (80000, "PE"), (80100, "CE"), (80100, "PE")), 1
            )
        ]
        kite = Mock()
        kite.quote.return_value = {
            "BFO:SENSEX80000CE": {"last_price": 100},
            "BFO:SENSEX80000PE": {"last_price": 120},
        }
        monitor = Mock()
        monitor.risk_manager.can_trade.return_value = True
        monitor.risk_manager.validate_order_legs.return_value = True
        monitor.has_token_overlap.return_value = False
        monitor.register_strategy_fill.return_value = True
        monitor.get_strategy_legs.return_value = {"legs": {}}

        with (
            patch("custom_strategies.straddle_adjust.entry_window_error", return_value=None),
            patch("custom_strategies.get_india_vix", return_value=15),
            patch("custom_strategies._opening_vix", return_value=15),
            patch("custom_strategies.get_lot_size", return_value=20),
            patch("custom_strategies.get_nearest_expiry", return_value=expiry),
            patch("custom_strategies.get_option_chain", return_value=chain),
            patch("custom_strategies.get_spot_price", side_effect=lambda _kite, name: {
                "SENSEX": 80000, "NIFTY": 25000,
            }[name]),
            patch("custom_strategies.execute_legs", return_value=[
                {"status": "paper", "average_price": 100},
                {"status": "paper", "average_price": 120},
            ]),
            patch("custom_strategies.custom_runs.add_run"),
            patch("custom_strategies.custom_runs.update_run"),
            patch("custom_strategies.custom_runs.list_runs", return_value=[]),
            patch("custom_strategies.straddle_adjust.start_engine") as start_engine,
        ):
            run = custom_strategies._launch_locked(kite, monitor, params)

        self.assertEqual(run["underlying"], "SENSEX")
        self.assertEqual(run["point_scale"], 3.2)
        registered_legs = monitor.register_strategy_fill.call_args.args[1]
        self.assertTrue(all(leg["exchange"] == "BFO" for leg in registered_legs))
        self.assertEqual(start_engine.call_args.kwargs["point_scale"], 3.2)


if __name__ == "__main__":
    unittest.main()
