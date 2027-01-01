"""
Dynamic straddle -> strangle adjustment strategy (custom strategy
"dynamic_straddle"), intraday on NIFTY or SENSEX weekly options.

Life cycle (the state machine in ``state["phase"]``):

    STRADDLE   both initial ATM legs (short CE + short PE) are open
    SINGLE_LEG one initial leg was stopped out; the survivor's SL is at cost
    SHIFTED    at least one shifted leg has been sold (strangle / ladder)
    DONE       halted, flat, or squared off at the EOD time

Rules (all tunables live in config.py as DYN_STRADDLE_*):

* Entry: short the ATM CE and PE; every leg carries a hard SL at
  entry * (1 + SL%). The SL is watched in software on every price tick (Kite
  does not accept SL-M orders on options) and exits at market.
* When a leg's SL hits it is closed, the surviving initial leg's SL moves to
  its entry price (cost-to-cost) and NOTHING is sold on the stopped side until
  enough hourly checkpoints have passed (anti-whipsaw).
* At each checkpoint: legs whose premium decayed >= 40% get their SL moved to
  cost; after a stop-out the checkpoint classifies the trend and may shift:

    CE stopped (bullish)   stall   -> shift 1: close the surviving PE and sell
                                      a closer PE; shift 2 (a later eligible
                                      checkpoint): sell a safe OTM CE
                           runaway -> roll the PE up, never sell a CE
    PE stopped (bearish)   stall   -> roll the CE down and sell a wider OTM PE
                           runaway -> roll the CE down, never sell a PE

  ``shift_count`` counts shifted legs sold. At most DYN_STRADDLE_MAX_SHIFTS.
  A stop-out of a shifted leg once the shifts are used up closes everything
  and halts the strategy for the day.
* 14:15 gamma protection: legs at or below the gamma LTP are closed, the rest
  get SL = LTP + buffer. 15:15: square off everything.

Interpretations of ambiguous points in the brief (change them in config.py):
* "Wait at least one hour after an SL" = DYN_STRADDLE_MIN_CHECKPOINTS_AFTER_SL
  whole checkpoints must pass after the stop before the next one may shift.
* "Previous checkpoint high/low" = the highest/lowest spot between the
  checkpoint before it and that checkpoint (5-minute candles).
* "Momentum flattening" = the last few 5-minute candles moved and ranged less
  than DYN_STRADDLE_FLAT_* percent of spot.
* Bearish "stall" is spot at/above the previous checkpoint low less the stall
  band; the runaway thresholds mirror the bullish ones.
* SENSEX shift bands scale by the entry SENSEX/NIFTY spot ratio, and the
  strike interval is derived from the live option chain.
* A rolled leg is only moved when the new strike is closer to spot.

The rule layer (everything above ``StraddleEngine``) is pure: it works on the
state dict and plain numbers, so it is testable without a broker.
"""
import datetime
import logging
import threading
import time

import config
import custom_analytics
import custom_runs
from alerts import send_alert
from data_feed import get_nearest_future
from order_execution import execute_legs
from pricing import bs_greeks, implied_volatility

TICK = 0.05
LOG_LIMIT = 200
STRATEGY_ID = "dynamic_straddle"


# --------------------------------------------------------------------------
# Pure rule layer
# --------------------------------------------------------------------------

def round_tick(price):
    return round(round(price / TICK) * TICK, 2)


def label_of(clock_time):
    return clock_time.strftime("%H:%M")


def strike_step_for(strikes):
    ordered = sorted(set(strikes))
    gaps = [right - left for left, right in zip(ordered, ordered[1:]) if right > left]
    return min(gaps, default=config.DYN_STRADDLE_STRIKE_STEP)


def entry_window_error(now):
    """None when a manual entry is allowed at `now`, else the reason."""
    clock = now.time()
    if clock < config.DYN_STRADDLE_ENTRY_TIME:
        return f"The dynamic straddle enters from {label_of(config.DYN_STRADDLE_ENTRY_TIME)} IST."
    if clock > config.DYN_STRADDLE_LATEST_ENTRY:
        return (
            f"Too late to enter: the dynamic straddle must start by "
            f"{label_of(config.DYN_STRADDLE_LATEST_ENTRY)} IST so its checkpoints still apply."
        )
    return None


def atm_strike(spot, strikes, step=None):
    step = step or strike_step_for(strikes)
    target = round(spot / step) * step
    return min(strikes, key=lambda strike: abs(strike - target))


def new_state(entry_ts, entry_spot):
    return {
        "phase": "STRADDLE",
        "shift_count": 0,
        "reentry_count": 0,
        "reentry_pending": False,
        "reentry_attempted": False,
        "realized_pnl": 0.0,
        "stopped_side": None,
        "last_stop_ts": None,
        "halted": False,
        "halt_reason": None,
        "finished": False,
        "ce_sold": False,
        "pe_sold": False,
        "legs": [],
        "checkpoints": [{
            "label": "entry", "ts": entry_ts, "spot": entry_spot,
            "high": entry_spot, "low": entry_spot, "vwap": None, "decision": "entry",
        }],
        "done_checkpoints": [],
        "events": [],
        "log": [],
    }


def log_line(state, ts, message):
    logging.info("[dynamic_straddle] %s", message)
    state["log"].append({"ts": ts, "msg": message})
    del state["log"][:-LOG_LIMIT]


def add_event(state, ts, kind, text):
    state["events"].append({"ts": ts, "kind": kind, "text": text})


def open_legs(state, side=None):
    return [
        leg for leg in state["legs"]
        if leg["status"] == "OPEN" and (side is None or leg["side"] == side)
    ]


def update_phase(state):
    if state["halted"] or state["finished"]:
        state["phase"] = "DONE"
    elif state.get("reentry_pending"):
        state["phase"] = "REENTRY_WAIT"
    elif any(leg["role"] == "shifted" for leg in state["legs"]):
        state["phase"] = "SHIFTED"
    elif len([leg for leg in open_legs(state) if leg["role"] == "initial"]) == 2:
        state["phase"] = "STRADDLE"
    else:
        state["phase"] = "SINGLE_LEG"
    return state["phase"]


def add_leg(state, side, strike, symbol, token, qty, entry_price, role, ts):
    leg = {
        "id": f"L{len(state['legs']) + 1}",
        "side": side, "strike": strike, "symbol": symbol, "token": token,
        "qty": qty, "role": role,
        "entry_price": entry_price,
        "sl_price": round_tick(entry_price * (1 + config.DYN_STRADDLE_SL_PCT / 100)),
        "sl_kind": "initial",
        "status": "OPEN", "opened_ts": ts,
        "closed_ts": None, "exit_price": None, "exit_reason": None, "pnl": None,
        "shift_no": state["shift_count"] if role == "shifted" else None,
    }
    state["legs"].append(leg)
    add_event(state, ts, "leg-open", f"SELL {side} {strike} @ {entry_price:g}")
    update_phase(state)
    return leg


def trail_stop(leg, new_sl, kind):
    """Stops only ever tighten."""
    new_sl = round_tick(new_sl)
    if new_sl >= leg["sl_price"]:
        return False
    leg["sl_price"] = new_sl
    leg["sl_kind"] = kind
    return True


def record_leg_exit(state, leg, exit_price, pnl, reason, ts):
    leg.update(
        status="CLOSED", closed_ts=ts, exit_price=exit_price, exit_reason=reason, pnl=pnl,
    )
    if pnl is not None:
        state["realized_pnl"] = state.get("realized_pnl", 0.0) + pnl
    add_event(state, ts, "leg-close", f"{reason.upper()} {leg['side']} {leg['strike']} @ {exit_price if exit_price is not None else '?'}")
    update_phase(state)


def should_arm_reentry(state):
    """Re-enter once only after the original, unshifted straddle stopped out."""
    initial = [leg for leg in state["legs"] if leg["role"] == "initial"]
    return (
        not state["halted"]
        and not state["reentry_count"]
        and not state["reentry_attempted"]
        and not state["shift_count"]
        and len(initial) == 2
        and all(
            leg["status"] == "CLOSED"
            and leg["exit_reason"] == "stop-loss"
            and leg["pnl"] is not None
            for leg in initial
        )
        and not open_legs(state)
    )


def reentry_stability(state, snap):
    """Require a calm 15-minute window and containment in the last full range."""
    previous = state["checkpoints"][-1]
    spot = snap["spot"]
    if previous["label"] != "entry" and previous["high"] > previous["low"]:
        if (
            not previous["low"] <= spot <= previous["high"]
            or snap["low"] < previous["low"]
            or snap["high"] > previous["high"]
        ):
            return False, "price left the previous checkpoint range"
    if not snap["flat"]:
        return False, "last 15 minutes are not flat"
    vwap = snap.get("vwap")
    if vwap is None:
        return False, "VWAP is unavailable"
    vwap_distance_pct = abs(spot - vwap) / previous["spot"] * 100
    if vwap_distance_pct >= config.DYN_STRADDLE_RUNAWAY_PCT:
        return False, "spot is too far from VWAP"
    change_pct = abs((spot - previous["spot"]) / previous["spot"] * 100)
    breakout = (
        change_pct >= config.DYN_STRADDLE_RUNAWAY_PCT
        and (
            (spot > vwap and spot > previous["high"])
            or (spot < vwap and spot < previous["low"])
        )
    )
    if breakout:
        return False, "spot is making a VWAP-confirmed runaway move"
    return True, "market stabilized"


def find_stop_hits(state, prices):
    return [
        leg for leg in open_legs(state)
        if prices.get(leg["id"]) is not None and prices[leg["id"]] >= leg["sl_price"]
    ]


def apply_stop_hit(state, leg, exit_price, pnl, ts):
    """Book an SL exit and apply its consequences. Returns "halt" when the
    strategy must close everything and stop for the day."""
    record_leg_exit(state, leg, exit_price, pnl, "stop-loss", ts)
    state["last_stop_ts"] = ts
    if leg["role"] == "initial":
        if state["stopped_side"] is None:
            state["stopped_side"] = leg["side"]
        for survivor in open_legs(state):
            if survivor["role"] == "initial":
                trail_stop(survivor, survivor["entry_price"], "cost")
                log_line(state, ts, f"{survivor['side']} {survivor['strike']} SL trailed to cost {survivor['sl_price']:g}")
    log_line(state, ts, f"Stop-loss hit on {leg['side']} {leg['strike']} ({leg['role']}) at {exit_price}")
    if leg["role"] == "shifted" and state["shift_count"] >= config.DYN_STRADDLE_MAX_SHIFTS:
        state["halted"] = True
        state["halt_reason"] = "shifted leg stopped out with no shifts left"
        update_phase(state)
        log_line(state, ts, "Halting for the day: " + state["halt_reason"])
        return "halt"
    return None


def momentum_is_flat(candles, spot):
    """Last N candles moved and ranged little, relative to spot."""
    n = config.DYN_STRADDLE_FLAT_CANDLES
    recent = candles[-n:]
    if len(recent) < n or not spot:
        return False
    net = abs(recent[-1]["close"] - recent[0]["open"]) / spot * 100
    span = (max(c["high"] for c in recent) - min(c["low"] for c in recent)) / spot * 100
    return net <= config.DYN_STRADDLE_FLAT_MOMENTUM_PCT and span <= config.DYN_STRADDLE_FLAT_RANGE_PCT


def classify_trend(stopped_side, spot, prev, vwap, flat):
    """"runaway", "stall" or "none" relative to the previous checkpoint."""
    change = (spot - prev["spot"]) / prev["spot"] * 100
    band = config.DYN_STRADDLE_STALL_BAND_PCT / 100
    if stopped_side == "CE":
        if change >= config.DYN_STRADDLE_RUNAWAY_PCT and vwap is not None \
                and spot > vwap and spot > prev["high"]:
            return "runaway"
        if spot < prev["high"] * (1 + band) and flat:
            return "stall"
    else:
        if change <= -config.DYN_STRADDLE_RUNAWAY_PCT and vwap is not None \
                and spot < vwap and spot < prev["low"]:
            return "runaway"
        if spot >= prev["low"] * (1 - band):
            return "stall"
    return "none"


def _roll(leg, band, why):
    return {"type": "roll", "leg": leg["id"], "side": leg["side"], "band": band, "why": why}


def _sell(side, band, flag, why):
    return {"type": "open", "side": side, "band": band, "flag": flag, "why": why}


def _plan_shifts(state, snap):
    """Shift actions for this checkpoint plus notes explaining the decision."""
    ts = snap["ts"]
    if state["shift_count"] >= config.DYN_STRADDLE_MAX_SHIFTS:
        return [], ["no shifts left today"]
    waited = sum(1 for cp in state["checkpoints"] if cp["ts"] > state["last_stop_ts"])
    needed = config.DYN_STRADDLE_MIN_CHECKPOINTS_AFTER_SL
    if waited < needed:
        return [], [f"{state['stopped_side']} stopped: waiting ({waited}/{needed} checkpoint(s) since the stop)"]

    prev = state["checkpoints"][-1]
    side = state["stopped_side"]
    case = classify_trend(side, snap["spot"], prev, snap["vwap"], snap["flat"])
    notes = [f"trend after {side} stop: {case} (spot {snap['spot']:.1f}, vwap {snap['vwap'] if snap['vwap'] is None else round(snap['vwap'], 1)}, prev high {prev['high']:.1f}, prev low {prev['low']:.1f}, flat={snap['flat']})"]
    pes, ces = open_legs(state, "PE"), open_legs(state, "CE")
    actions = []

    if side == "CE":
        if case == "runaway" and pes:
            actions.append(_roll(pes[0], config.DYN_STRADDLE_BULL_RUNAWAY_PUT, "runaway up: roll PE up, no CE sold"))
        elif case == "stall":
            initial_pes = [leg for leg in pes if leg["role"] == "initial"]
            if initial_pes:
                actions.append(_roll(initial_pes[0], config.DYN_STRADDLE_BULL_STALL_PUT, "stall after CE stop: shift 1, re-centre PE"))
            elif pes and not ces and not state["ce_sold"]:
                actions.append(_sell("CE", config.DYN_STRADDLE_BULL_STALL_CALL, "ce_sold", "stall after CE stop: shift 2, sell safe OTM CE"))
    else:
        if case == "runaway" and ces:
            actions.append(_roll(ces[0], config.DYN_STRADDLE_BEAR_RUNAWAY_CALL, "runaway down: roll CE down, no PE sold"))
        elif case == "stall":
            if ces:
                actions.append(_roll(ces[0], config.DYN_STRADDLE_BEAR_STALL_CALL, "support holds: roll CE down"))
            if ces and not pes and not state["pe_sold"]:
                actions.append(_sell("PE", config.DYN_STRADDLE_BEAR_STALL_PUT, "pe_sold", "support holds: sell wider OTM PE"))
    if not actions:
        notes.append("no shift")
    return actions, notes


def plan_checkpoint(state, checkpoint_time, snap):
    """Everything to do at one hourly checkpoint, as (actions, notes).

    snap: {"ts", "spot", "vwap", "flat", "prices": {leg_id: ltp}}.
    Actions: trail {leg, sl, kind}, close {leg, reason}, roll {leg, side,
    band, why} and open {side, band, flag, why}."""
    notes, actions, touched = [], [], set()
    prices = snap["prices"]
    decay = config.DYN_STRADDLE_DECAY_TRAIL_PCT / 100

    shifts, shift_notes = [], []
    if state["stopped_side"] and not state["halted"]:
        shifts, shift_notes = _plan_shifts(state, snap)
    notes.extend(shift_notes)
    touched.update(action["leg"] for action in shifts if action["type"] == "roll")

    shifted_trail_here = checkpoint_time in config.DYN_STRADDLE_SHIFTED_TRAIL_CHECKPOINTS
    for leg in open_legs(state):
        price = prices.get(leg["id"])
        if leg["id"] in touched or leg["sl_kind"] == "cost" or price is None:
            continue
        if (leg["role"] == "initial" or shifted_trail_here) and price <= leg["entry_price"] * (1 - decay):
            actions.append({"type": "trail", "leg": leg["id"], "sl": leg["entry_price"], "kind": "cost"})
            notes.append(f"{leg['side']} {leg['strike']} decayed {config.DYN_STRADDLE_DECAY_TRAIL_PCT}%: SL to cost")
    actions.extend(shifts)

    if checkpoint_time == config.DYN_STRADDLE_GAMMA_CHECKPOINT:
        for leg in open_legs(state):
            price = prices.get(leg["id"])
            if leg["id"] in touched or price is None:
                continue
            if price <= config.DYN_STRADDLE_GAMMA_EXIT_LTP:
                actions.append({"type": "close", "leg": leg["id"], "reason": "gamma-exit"})
                notes.append(f"{leg['side']} {leg['strike']} at {price:g}: gamma exit")
            else:
                buffered = round_tick(price + config.DYN_STRADDLE_GAMMA_SL_BUFFER)
                if buffered < leg["sl_price"]:
                    actions.append({"type": "trail", "leg": leg["id"], "sl": buffered, "kind": "gamma"})
                    notes.append(f"{leg['side']} {leg['strike']} at {price:g}: SL tightened to {buffered:g}")
    if not notes:
        notes.append("hold: no change")
    return actions, notes


def pick_strike(side, spot, candidates, band, years, vix, step=None):
    """Choose the shifted-leg strike. candidates: [{strike, price, ...}].
    Strikes inside the band (plus half a step either side) compete; with a
    target delta the closest delta wins, otherwise the strike nearest the
    band's middle. Returns (candidate, |delta|) or (None, None)."""
    step = step or config.DYN_STRADDLE_STRIKE_STEP
    low, high, target = band
    middle = (low + high) / 2

    def distance(candidate):
        return abs(spot - candidate["strike"])

    otm = [
        c for c in candidates
        if c.get("price") and c["price"] > 0
        and (c["strike"] < spot if side == "PE" else c["strike"] > spot)
    ]
    if not otm:
        return None, None
    window = [c for c in otm if low - step / 2 <= distance(c) <= high + step / 2]
    pool = window or [min(otm, key=lambda c: abs(distance(c) - middle))]

    def delta_of(candidate):
        vol = implied_volatility(candidate["price"], spot, candidate["strike"], years, side) or (vix or 15) / 100
        return abs(bs_greeks(spot, candidate["strike"], years, vol, side)["delta"])

    if target is None:
        best = min(pool, key=lambda c: abs(distance(c) - middle))
        return best, delta_of(best)
    scored = [(abs(delta_of(c) - target), abs(distance(c) - middle), c) for c in pool]
    _, _, best = min(scored, key=lambda item: item[:2])
    return best, delta_of(best)


def scale_point_band(band, point_scale):
    low, high, target_delta = band
    return low * point_scale, high * point_scale, target_delta


def build_summary(state, net_pnl_inr=None):
    """Daily summary: per-leg entry/exit, points and INR, shifts and net."""
    def stamp(ts):
        if not ts:
            return None
        return datetime.datetime.fromtimestamp(ts, config.MARKET_TIMEZONE).strftime("%H:%M:%S")

    rows = []
    gross = 0.0
    points = 0.0
    for leg in state["legs"]:
        pts = None
        if leg["exit_price"] is not None:
            pts = leg["entry_price"] - leg["exit_price"]
            points += pts
        inr = leg["pnl"] if leg["pnl"] is not None else (pts * leg["qty"] if pts is not None else None)
        gross += inr or 0.0
        rows.append({
            "leg": f"{leg['side']} {leg['strike']}", "role": leg["role"], "shift_no": leg["shift_no"],
            "entered": stamp(leg["opened_ts"]), "exited": stamp(leg["closed_ts"]),
            "entry": leg["entry_price"], "exit": leg["exit_price"],
            "points": pts, "pnl_inr": inr, "reason": leg["exit_reason"],
        })
    return {
        "legs": rows,
        "shifts": state["shift_count"],
        "reentries": state.get("reentry_count", 0),
        "halted": state["halted"],
        "net_points": points,
        "net_pnl_inr": net_pnl_inr if net_pnl_inr is not None else gross,
    }


# --------------------------------------------------------------------------
# Engine: drives the rules against live prices and the position monitor
# --------------------------------------------------------------------------

_engines = {}
_engines_lock = threading.Lock()


class StraddleEngine:
    LOOP_SECONDS = 1.0
    MAX_CHECKPOINT_ATTEMPTS = 10
    CLOSE_FAILURES_BEFORE_EXIT = 3

    def __init__(self, kite, monitor, run_id, underlying, mode, qty, lot_size,
                 expiry, chain, state, point_scale=1.0, run_stop_loss_rupees=None):
        self.kite = kite
        self.monitor = monitor
        self.run_id = run_id
        self.underlying = underlying
        self.mode = mode
        self.qty = qty
        self.lot_size = lot_size
        self.expiry = expiry
        self.state = state
        self.point_scale = point_scale
        self.run_stop_loss_rupees = run_stop_loss_rupees
        self.meta = config.UNDERLYINGS[underlying]
        self.index_key = f"{self.meta['index_exchange']}:{self.meta['index_symbol']}"
        self.exchange = self.meta["option_exchange"]
        self.instruments = {(inst["strike"], inst["instrument_type"]): inst for inst in chain}
        self.strike_step = strike_step_for(inst["strike"] for inst in chain)
        self.lock = threading.RLock()
        self._thread = None
        self._last_prices = {}
        self._rest_checked = 0.0
        self._checkpoint_attempts = {}
        self._close_failures = {}

    # --- lifecycle ---

    def start(self):
        with _engines_lock:
            _engines[self.run_id] = self
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"dyn-straddle-{self.run_id[:8]}",
        )
        self._thread.start()

    def _run(self):
        try:
            while True:
                now = datetime.datetime.now(config.MARKET_TIMEZONE)
                try:
                    if not self.step(now):
                        break
                except Exception:
                    logging.exception("Dynamic straddle step failed for run %s", self.run_id)
                time.sleep(self.LOOP_SECONDS)
        finally:
            with _engines_lock:
                _engines.pop(self.run_id, None)

    def _persist(self):
        update_phase(self.state)
        custom_runs.update_run(self.run_id, state=self.state)

    # --- one pass of the loop ---

    def step(self, now):
        """Returns False once the strategy is finished."""
        with self.lock:
            if self.state["finished"]:
                return False
            ts = now.timestamp()
            snapshot = self.monitor.get_strategy_legs(self.run_id)
            if snapshot is None:
                self._mark_finished(ts, "closed")
                return False
            if snapshot["exiting"]:
                return True

            if now.time() >= config.DYN_STRADDLE_EOD_EXIT:
                log_line(self.state, ts, "EOD exit: squaring off everything")
                self._exit_all(ts, "eod-square-off")
                return False

            prices = self._leg_prices(snapshot, ts)
            changed = False
            for leg in find_stop_hits(self.state, prices):
                changed = True
                if not self._stop_out(leg, prices[leg["id"]], ts):
                    break
                if self.state["halted"]:
                    self._exit_all(ts, "halt: " + self.state["halt_reason"])
                    return False
            if changed:
                self._persist()

            if not open_legs(self.state):
                if not self.state["reentry_pending"]:
                    if should_arm_reentry(self.state):
                        self.state["reentry_pending"] = True
                        self.state["reentry_after_ts"] = ts
                        self.monitor.set_strategy_reentry_waiting(self.run_id, True)
                        log_line(
                            self.state, ts,
                            "Both original legs stopped; waiting for a stable checkpoint "
                            "before the one allowed re-entry.",
                        )
                        send_alert(
                            "Dynamic straddle is flat after both initial stops; waiting "
                            "for a stable checkpoint before its single re-entry."
                        )
                        self._persist()
                    else:
                        log_line(self.state, ts, "All legs are closed: strategy finished")
                        self._exit_all(ts, "all legs closed")
                        return False

            self._run_due_checkpoints(now, ts)
            return not self.state["finished"]

    # --- prices ---

    def _leg_prices(self, snapshot, ts):
        prices, missing = {}, []
        for leg in open_legs(self.state):
            info = snapshot["legs"].get(leg["token"])
            if info is None:
                log_line(self.state, ts, f"{leg['side']} {leg['strike']} is no longer held; marking it closed")
                record_leg_exit(self.state, leg, self._last_prices.get(leg["id"]), None, "closed-at-broker", ts)
                continue
            price = info.get("last_price")
            if price is None:
                missing.append(leg)
            else:
                prices[leg["id"]] = price
                self._last_prices[leg["id"]] = price
        if missing and time.monotonic() - self._rest_checked >= 3:
            self._rest_checked = time.monotonic()
            try:
                keys = {f"{self.exchange}:{leg['symbol']}": leg for leg in missing}
                for key, quote in self.kite.quote(list(keys)).items():
                    prices[keys[key]["id"]] = quote["last_price"]
                    self._last_prices[keys[key]["id"]] = quote["last_price"]
            except Exception as error:
                logging.error("Dynamic straddle REST price fallback failed: %s", error)
        return prices

    # --- exits ---

    def _stop_out(self, leg, price, ts):
        result = self.monitor.close_strategy_leg(self.run_id, leg["token"], tag="dyn-sl")
        if result["status"] != "closed":
            failures = self._close_failures[leg["id"]] = self._close_failures.get(leg["id"], 0) + 1
            send_alert(f"Dynamic straddle: SL exit of {leg['symbol']} failed ({result['status']}), attempt {failures}.")
            if failures >= self.CLOSE_FAILURES_BEFORE_EXIT:
                log_line(self.state, ts, "SL exit kept failing: closing the whole strategy")
                self._exit_all(ts, "leg-exit-failed")
            return False
        exit_price = result.get("exit_price") or price
        outcome = apply_stop_hit(self.state, leg, exit_price, result.get("pnl"), ts)
        send_alert(
            f"Dynamic straddle: SL hit on {leg['side']} {leg['strike']} at {exit_price:g}"
            + (" - HALTED" if outcome == "halt" else "")
        )
        return True

    def _exit_all(self, ts, reason):
        self.monitor.set_strategy_reentry_waiting(self.run_id, False)
        self.monitor.exit_strategy(self.run_id, reason)
        self._mark_finished(ts, reason)

    def _mark_finished(self, ts, reason):
        if self.state["finished"]:
            return
        for leg in open_legs(self.state):
            record_leg_exit(self.state, leg, self._last_prices.get(leg["id"]), None, reason, ts)
        self.state["finished"] = True
        update_phase(self.state)
        self._persist()

    def on_closed(self, summary):
        """Monitor callback once the strategy is fully closed (EOD, manual
        exit, run-level stop or halt): log the daily summary."""
        with self.lock:
            ts = summary.get("exit_ts") or time.time()
            self._mark_finished(ts, summary.get("exit_reason") or "closed")
            digest = build_summary(self.state, summary.get("realized_pnl"))
            self.state["summary"] = digest
            log_line(
                self.state, ts,
                f"Daily summary: {len(digest['legs'])} leg(s), {digest['shifts']} shift(s), "
                f"{digest['reentries']} re-entry(s), "
                f"net {digest['net_points']:+.2f} pts, INR {digest['net_pnl_inr']:+,.2f}",
            )
            for row in digest["legs"]:
                log_line(
                    self.state, ts,
                    f"  {row['leg']} ({row['role']}) in {row['entered']} @ {row['entry']:g}, "
                    f"out {row['exited']} @ {row['exit'] if row['exit'] is not None else '-'} ({row['reason']})",
                )
            self._persist()

    # --- checkpoints ---

    def _run_due_checkpoints(self, now, ts):
        entry_clock = datetime.datetime.fromtimestamp(self.state["checkpoints"][0]["ts"], config.MARKET_TIMEZONE).time()
        due = [
            cp for cp in config.DYN_STRADDLE_CHECKPOINTS
            if entry_clock < cp <= now.time() and label_of(cp) not in self.state["done_checkpoints"]
        ]
        for skipped in due[:-1]:
            self.state["done_checkpoints"].append(label_of(skipped))
            log_line(self.state, ts, f"Checkpoint {label_of(skipped)} skipped (a later one is already due)")
        if not due:
            return
        checkpoint = due[-1]
        label = label_of(checkpoint)
        try:
            self._checkpoint(now, ts, checkpoint)
        except Exception as error:
            attempts = self._checkpoint_attempts[label] = self._checkpoint_attempts.get(label, 0) + 1
            logging.exception("Checkpoint %s failed", label)
            if attempts >= self.MAX_CHECKPOINT_ATTEMPTS:
                self.state["done_checkpoints"].append(label)
                log_line(self.state, ts, f"Checkpoint {label} skipped after {attempts} failed attempts: {error}")
                self._persist()
            else:
                time.sleep(0.5)

    def _market_snapshot(self, now, ts, prev_ts):
        """Spot, VWAP, flatness and the high/low since the previous checkpoint."""
        prices = custom_analytics.get_prices(self.kite, self.monitor, [self.index_key])
        spot = prices[self.index_key]
        token = custom_analytics._quote_meta[self.index_key]["instrument_token"]
        minutes = custom_analytics.INTERVAL_MINUTES["5minute"]
        candles = custom_analytics.apply_live_price(
            custom_analytics.fetch_candles_cached(self.kite, token, "5minute", now), spot, minutes, ts,
        )
        volume_candles = []
        future = get_nearest_future(self.kite, self.underlying)
        if future is not None:
            volume_candles = custom_analytics.fetch_candles_cached(self.kite, future["instrument_token"], "5minute", now)
        series = custom_analytics.build_chart_series(candles, volume_candles, minutes, ts)
        if not series:
            raise RuntimeError("no index candles for today")
        vwap = next((c["vwap"] for c in reversed(series) if c["vwap"] is not None), None)
        if vwap is None:
            vwap = sum((c["high"] + c["low"] + c["close"]) / 3 for c in series) / len(series)
        window = [c for c in series if c["ts"] + minutes * 60 > prev_ts]
        high = max([spot] + [c["high"] for c in window])
        low = min([spot] + [c["low"] for c in window])
        return {
            "ts": ts, "spot": spot, "vwap": vwap, "high": high, "low": low,
            "flat": momentum_is_flat(series, spot),
        }

    def _checkpoint(self, now, ts, checkpoint):
        label = label_of(checkpoint)
        state = self.state
        if state["reentry_pending"] and (
            checkpoint >= config.DYN_STRADDLE_GAMMA_CHECKPOINT
            or now.time() > config.DYN_STRADDLE_LATEST_ENTRY
        ):
            log_line(state, ts, "Re-entry cancelled: too late for a fresh intraday position")
            self._exit_all(ts, "re-entry-window-ended")
            state["done_checkpoints"].append(label)
            self._persist()
            return
        snap = self._market_snapshot(now, ts, state["checkpoints"][-1]["ts"])
        snap["prices"] = dict(self._last_prices)
        if state["reentry_pending"]:
            if state["reentry_attempted"]:
                log_line(state, ts, "Re-entry cancelled after an uncertain order attempt")
                self._exit_all(ts, "re-entry-order-uncertain")
            elif ts <= state.get("reentry_after_ts", 0):
                log_line(state, ts, "Re-entry waiting for a full checkpoint after the stop")
            else:
                stable, reason = reentry_stability(state, snap)
                log_line(state, ts, f"Re-entry check: {reason}")
                if stable:
                    self._enter_reentry(snap, now, ts)
            state["checkpoints"].append({
                "label": label, "ts": ts, "spot": snap["spot"], "high": snap["high"],
                "low": snap["low"], "vwap": snap["vwap"], "decision": "re-entry check",
            })
            state["done_checkpoints"].append(label)
            self._persist()
            return
        actions, notes = plan_checkpoint(state, checkpoint, snap)
        log_line(state, ts, f"Checkpoint {label}: " + "; ".join(notes))
        for action in actions:
            if state["finished"]:
                break
            self._execute(action, snap, now, ts)
        state["checkpoints"].append({
            "label": label, "ts": ts, "spot": snap["spot"], "high": snap["high"],
            "low": snap["low"], "vwap": snap["vwap"], "decision": "; ".join(notes),
        })
        state["done_checkpoints"].append(label)
        self._persist()

    def _enter_reentry(self, snap, now, ts):
        state = self.state
        if self.run_stop_loss_rupees is None:
            self._cancel_reentry(ts, "run loss limit is unavailable")
            return False
        if state.get("realized_pnl") is None or state["realized_pnl"] <= -self.run_stop_loss_rupees:
            self._cancel_reentry(ts, "the run loss limit has been reached")
            return False
        risk = self.monitor.risk_manager
        if risk.kill_switch_active():
            self._cancel_reentry(ts, "kill switch is active")
            return False

        strikes = sorted({
            strike for strike, kind in self.instruments
            if kind in ("CE", "PE")
            and (strike, "CE") in self.instruments
            and (strike, "PE") in self.instruments
        })
        if not strikes:
            self._cancel_reentry(ts, "no matching call/put strikes are available")
            return False
        strike = atm_strike(snap["spot"], strikes, self.strike_step)
        selected = [
            self.instruments[(strike, side)] for side in ("CE", "PE")
        ]
        legs = [
            {
                "symbol": instrument["tradingsymbol"],
                "side": "SELL",
                "qty": self.qty,
                "exchange": self.exchange,
                "instrument_token": instrument["instrument_token"],
            }
            for instrument in selected
        ]
        if self.mode == "live" and not risk.check_margin(self.kite, legs):
            self._cancel_reentry(ts, "insufficient margin")
            return False

        self.state["reentry_attempted"] = True
        results = execute_legs(
            self.kite, legs, self.underlying, f"custom:{STRATEGY_ID}", mode=self.mode,
        )
        if (
            not results or len(results) != len(legs)
            or not all(result.get("status") in ("live", "paper") for result in results)
        ):
            self._cancel_reentry(ts, "fresh straddle order did not fill completely")
            return False
        entries = self.monitor.add_strategy_legs(self.run_id, legs, results)
        if not entries:
            self._cancel_reentry(ts, "filled legs could not be attached to monitoring")
            return False

        prices = [entries[leg["instrument_token"]] for leg in legs]
        for side, instrument, leg in zip(("CE", "PE"), selected, legs):
            new_leg = add_leg(
                state, side, strike, instrument["tradingsymbol"],
                instrument["instrument_token"], self.qty,
                entries[leg["instrument_token"]], "initial", ts,
            )
            self._last_prices[new_leg["id"]] = new_leg["entry_price"]
        state["reentry_count"] = 1
        state["reentry_pending"] = False
        state["stopped_side"] = None
        state["last_stop_ts"] = None
        state["reentry_credit_rupees"] = sum(prices) * self.qty
        self.monitor.set_strategy_reentry_waiting(self.run_id, False)
        log_line(
            state, ts,
            f"Re-entry 1/1: sold fresh ATM {strike:g} straddle "
            f"for {sum(prices):g} premium points; original run loss limit remains "
            f"INR {self.run_stop_loss_rupees:,.2f}.",
        )
        send_alert(
            f"Dynamic straddle re-entered once at ATM {strike:g}; "
            f"cumulative run loss limit INR {self.run_stop_loss_rupees:,.2f}."
        )
        return True

    def _cancel_reentry(self, ts, reason):
        log_line(self.state, ts, f"Re-entry cancelled: {reason}")
        send_alert(f"Dynamic straddle re-entry cancelled: {reason}; no new position opened.")
        self.state["reentry_pending"] = False
        self.monitor.set_strategy_reentry_waiting(self.run_id, False)
        self._exit_all(ts, "re-entry-cancelled")

    def _execute(self, action, snap, now, ts):
        state = self.state
        if action["type"] == "trail":
            leg = next(l for l in state["legs"] if l["id"] == action["leg"])
            if leg["status"] == "OPEN" and trail_stop(leg, action["sl"], action["kind"]):
                log_line(state, ts, f"{leg['side']} {leg['strike']} SL -> {leg['sl_price']:g} ({action['kind']})")
                add_event(state, ts, "trail", f"SL {leg['side']} {leg['strike']} -> {leg['sl_price']:g}")
        elif action["type"] == "close":
            leg = next(l for l in state["legs"] if l["id"] == action["leg"])
            if leg["status"] == "OPEN":
                self._close(leg, action["reason"], ts)
        elif action["type"] == "roll":
            self._roll(action, snap, now, ts)
        elif action["type"] == "open":
            self._open(action, snap, now, ts)

    def _close(self, leg, reason, ts):
        result = self.monitor.close_strategy_leg(self.run_id, leg["token"], tag=f"dyn-{reason}")
        if result["status"] != "closed":
            send_alert(f"Dynamic straddle: {reason} exit of {leg['symbol']} failed ({result['status']}).")
            return False
        record_leg_exit(self.state, leg, result.get("exit_price"), result.get("pnl"), reason, ts)
        log_line(self.state, ts, f"Closed {leg['side']} {leg['strike']} ({reason}) at {result.get('exit_price')}")
        return True

    # --- shifting ---

    def _candidates(self, side, spot, band):
        low, high, _ = band
        step = self.strike_step
        rows = [
            inst for (strike, kind), inst in self.instruments.items()
            if kind == side and low - 2 * step <= abs(spot - strike) <= high + 2 * step
            and (strike < spot if side == "PE" else strike > spot)
        ]
        if not rows:
            return []
        keys = {f"{self.exchange}:{inst['tradingsymbol']}": inst for inst in rows}
        quotes = self.kite.quote(list(keys))
        return [
            {"strike": inst["strike"], "symbol": inst["tradingsymbol"],
             "token": inst["instrument_token"], "price": (quotes.get(key) or {}).get("last_price")}
            for key, inst in keys.items()
        ]

    def _choose(self, side, band, snap, now):
        spot = custom_analytics.get_prices(self.kite, self.monitor, [self.index_key])[self.index_key]
        scaled_band = scale_point_band(band, self.point_scale)
        candidates = self._candidates(side, spot, scaled_band)
        years = custom_analytics.years_to_expiry(self.expiry, now)
        try:
            vix = custom_analytics.get_prices(self.kite, self.monitor, ["NSE:INDIA VIX"]).get("NSE:INDIA VIX")
        except Exception:
            vix = None
        return pick_strike(side, spot, candidates, scaled_band, years, vix, step=self.strike_step)

    def _shift_budget_left(self, ts):
        if self.state["shift_count"] >= config.DYN_STRADDLE_MAX_SHIFTS:
            log_line(self.state, ts, "No shifts left: adjustment skipped")
            return False
        if self.monitor.risk_manager.kill_switch_active():
            log_line(self.state, ts, "Kill switch active: adjustment skipped")
            return False
        return True

    def _roll(self, action, snap, now, ts):
        if not self._shift_budget_left(ts):
            return
        leg = next(l for l in self.state["legs"] if l["id"] == action["leg"])
        if leg["status"] != "OPEN":
            return
        picked, delta = self._choose(action["side"], action["band"], snap, now)
        if picked is None:
            log_line(self.state, ts, f"No usable {action['side']} strike for the roll; kept {leg['strike']}")
            return
        closer = picked["strike"] > leg["strike"] if action["side"] == "PE" else picked["strike"] < leg["strike"]
        if not closer:
            log_line(self.state, ts, f"{leg['side']} {leg['strike']} is already as close as {picked['strike']}; no roll")
            return
        if not self._close(leg, "shift-close", ts):
            return
        self._sell(action["side"], picked, delta, ts, action["why"])

    def _open(self, action, snap, now, ts):
        if not self._shift_budget_left(ts):
            return
        picked, delta = self._choose(action["side"], action["band"], snap, now)
        if picked is None:
            log_line(self.state, ts, f"No usable {action['side']} strike for: {action['why']}")
            return
        if self._sell(action["side"], picked, delta, ts, action["why"]) and action.get("flag"):
            self.state[action["flag"]] = True

    def _sell(self, side, picked, delta, ts, why):
        leg = {
            "symbol": picked["symbol"], "side": "SELL", "qty": self.qty,
            "exchange": self.exchange, "instrument_token": picked["token"],
        }
        if self.mode == "live" and not self.monitor.risk_manager.check_margin(self.kite, [leg]):
            send_alert(f"Dynamic straddle: insufficient margin to sell {picked['symbol']}.")
            return False
        results = execute_legs(self.kite, [leg], self.underlying, f"custom:{STRATEGY_ID}", mode=self.mode)
        if not results or results[0]["status"] not in ("live", "paper"):
            send_alert(f"Dynamic straddle: selling {picked['symbol']} failed; strategy continues without it.")
            return False
        entries = self.monitor.add_strategy_legs(self.run_id, [leg], results)
        if not entries:
            return False
        self.state["shift_count"] += 1
        new_leg = add_leg(
            self.state, side, picked["strike"], picked["symbol"], picked["token"],
            self.qty, entries[picked["token"]], "shifted", ts,
        )
        self._last_prices[new_leg["id"]] = new_leg["entry_price"]
        log_line(
            self.state, ts,
            f"Shift {self.state['shift_count']}: sold {side} {picked['strike']} @ {new_leg['entry_price']:g} "
            f"(|delta| {delta:.2f}, SL {new_leg['sl_price']:g}) - {why}",
        )
        return True


def start_engine(kite, monitor, run_id, underlying, mode, qty, lot_size, expiry, chain, state,
                 point_scale=1.0, run_stop_loss_rupees=None):
    engine = StraddleEngine(
        kite, monitor, run_id, underlying, mode, qty, lot_size, expiry, chain, state,
        point_scale=point_scale, run_stop_loss_rupees=run_stop_loss_rupees,
    )
    engine.start()
    return engine


def notify_closed(run_id, summary):
    """Monitor close callback hook (called from custom_strategies)."""
    with _engines_lock:
        engine = _engines.get(run_id)
    if engine is not None:
        engine.on_closed(summary)
