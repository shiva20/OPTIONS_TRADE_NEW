"""
Pre-trade safety layer. Every order must pass through here before it reaches
order_execution.py.

This file handles PRE-TRADE checks - should this order go out at all. Once a
position is live, ongoing stop-loss/take-profit monitoring is handled by
ws_monitor.py instead - the two are separate because they run on different
triggers (an order attempt vs. every price tick).
"""
import datetime
import threading
import logging
from requests.exceptions import RequestException
from kiteconnect.exceptions import KiteException
import config
import risk_settings
from alerts import send_alert
from trade_economics import CostEstimateError, estimate_trade_economics


class RiskManager:
    def __init__(self, starting_capital=None):
        self.daily_pnl = 0
        self.open_positions = 0
        self.starting_capital = starting_capital or config.STARTING_CAPITAL
        # Guards open_positions/daily_pnl, which are now written from both
        # the main strategy loop AND the position-monitor thread.
        self.lock = threading.Lock()
        self.peak_equity = self.starting_capital
        self.per_underlying_lots = {}
        self.last_entry_time = None

    # --- kill switches / circuit breakers ---

    def kill_switch_active(self):
        """Create an empty file named KILL_SWITCH in the working directory
        (e.g. from a Telegram bot command) to force-stop trading instantly."""
        return risk_settings.kill_switch_active()

    def vix_spike_halt(self, current_vix, opening_vix):
        """A sudden intraday VIX spike is exactly when a regime call made an
        hour ago can no longer be trusted - halt new entries rather than
        keep following a now-stale classification."""
        if not opening_vix:
            return False
        spike_pct = (current_vix - opening_vix) / opening_vix * 100
        if spike_pct >= risk_settings.get("VIX_SPIKE_HALT_PCT"):
            send_alert(f"India VIX spiked {spike_pct:.1f}% intraday - halting new entries.")
            return True
        return False

    def past_entry_cutoff(self):
        now = datetime.datetime.now(config.MARKET_TIMEZONE).time()
        return now >= risk_settings.get_no_new_entry_after()

    def _drawdown_pct(self):
        current_equity = self.starting_capital + self.daily_pnl
        self.peak_equity = max(self.peak_equity, current_equity)
        if self.peak_equity == 0:
            return 0
        return (self.peak_equity - current_equity) / self.peak_equity * 100

    def entry_cooldown_seconds_remaining(self, now=None):
        try:
            min_interval = risk_settings.get("MIN_ENTRY_INTERVAL_MINUTES")
        except Exception:
            min_interval = 0
        if not min_interval:
            return 0
        with self.lock:
            last_entry = self.last_entry_time
        if last_entry is None:
            return 0
        now = now or datetime.datetime.now(config.MARKET_TIMEZONE)
        if now.tzinfo is None:
            now = now.replace(tzinfo=config.MARKET_TIMEZONE)
        if last_entry.tzinfo is None:
            last_entry = last_entry.replace(tzinfo=config.MARKET_TIMEZONE)
        elapsed = (now - last_entry).total_seconds()
        remaining = (min_interval * 60) - elapsed
        return max(0, int(remaining))

    def refusal_reason(self, current_vix=None, opening_vix=None, now=None):
        """Human-readable reason can_trade() would refuse, or None. Mirrors
        can_trade() without alerts so the UI can say what is blocking."""
        if self.kill_switch_active():
            return "the kill switch is active"
        with self.lock:
            daily_pnl = self.daily_pnl
            open_positions = self.open_positions
        drawdown_pct = self._drawdown_pct()
        max_daily_loss = risk_settings.get("MAX_DAILY_LOSS_RUPEES")
        max_drawdown = risk_settings.get("MAX_DRAWDOWN_PCT")
        max_open = risk_settings.get("MAX_OPEN_POSITIONS")
        if daily_pnl <= -max_daily_loss:
            return f"daily loss limit reached (P&L {daily_pnl:.0f}, limit -{max_daily_loss})"
        if drawdown_pct >= max_drawdown:
            return f"max drawdown {max_drawdown}% breached ({drawdown_pct:.1f}%)"
        numeric = isinstance(open_positions, (int, float))
        if numeric and open_positions >= max_open:
            return f"open-position limit reached ({open_positions} open, max {max_open})"
        try:
            require_flat = risk_settings.get("REQUIRE_FLAT_BEFORE_ENTRY")
        except Exception:
            require_flat = "yes"
        if require_flat == "yes" and numeric and open_positions > 0:
            return (f"{open_positions} position(s) still open and 'require flat before "
                    "entry' is on - exit them or turn that setting off")
        remaining = self.entry_cooldown_seconds_remaining(now=now)
        if remaining > 0:
            return (f"entry cooldown: {remaining // 60 + 1} min left "
                    "(MIN_ENTRY_INTERVAL_MINUTES)")
        if self.past_entry_cutoff():
            return f"past the no-new-entries time ({risk_settings.get('NO_NEW_ENTRY_AFTER')})"
        if current_vix is not None and self.vix_spike_halt(current_vix, opening_vix):
            return "India VIX has spiked intraday"
        return None

    # --- master gate - call before evaluating any new trade ---

    def can_trade(self, current_vix=None, opening_vix=None, now=None):
        if self.kill_switch_active():
            print("KILL SWITCH active - refusing to trade.")
            return False
        with self.lock:
            daily_pnl = self.daily_pnl
            drawdown_pct = self._drawdown_pct()
            open_positions = self.open_positions
        max_daily_loss = risk_settings.get("MAX_DAILY_LOSS_RUPEES")
        max_drawdown = risk_settings.get("MAX_DRAWDOWN_PCT")
        max_open_positions = risk_settings.get("MAX_OPEN_POSITIONS")
        try:
            require_flat = risk_settings.get("REQUIRE_FLAT_BEFORE_ENTRY")
        except Exception:
            require_flat = "yes"
        if daily_pnl <= -max_daily_loss:
            send_alert("Daily loss limit hit - refusing to trade for the rest of today.")
            return False
        if drawdown_pct >= max_drawdown:
            send_alert(f"Max drawdown ({max_drawdown}%) breached from peak equity - halting.")
            return False
        if isinstance(open_positions, (int, float)) and open_positions >= max_open_positions:
            return False
        if (
            require_flat == "yes"
            and isinstance(open_positions, (int, float))
            and open_positions > 0
        ):
            return False
        if self.entry_cooldown_seconds_remaining(now=now) > 0:
            return False
        if self.past_entry_cutoff():
            return False
        if current_vix is not None and self.vix_spike_halt(current_vix, opening_vix):
            return False
        return True

    # --- pre-trade order validation ---

    def validate_order_legs(self, legs, lot_size, underlying):
        if not legs:
            return False

        max_lots_per_trade = risk_settings.get("MAX_LOTS_PER_TRADE")
        for leg in legs:
            if leg["qty"] > max_lots_per_trade * lot_size:
                print(f"Leg {leg} exceeds max lots per trade - rejected.")
                return False

        with self.lock:
            current_lots = self.per_underlying_lots.get(underlying, 0)
        # A one-lot spread is still one strategy lot even though it has
        # multiple legs. Summing every leg would count a one-lot iron condor
        # as four lots and make the configured cap meaningless.
        new_lots = max(leg["qty"] for leg in legs) / lot_size
        if current_lots + new_lots > risk_settings.get("MAX_LOTS_PER_UNDERLYING"):
            print(f"{underlying} exposure cap reached - rejected.")
            return False

        return True

    def check_liquidity(self, kite, symbol):
        """Reject illiquid strikes with a bid-ask spread too wide to exit
        cleanly later - a common way credit spreads turn into losers even
        when the underlying's direction call was right."""
        quote = kite.quote([f"NFO:{symbol}"])[f"NFO:{symbol}"]
        buy_depth = quote["depth"]["buy"]
        sell_depth = quote["depth"]["sell"]
        if not buy_depth or not sell_depth:
            return False
        bid, ask = buy_depth[0]["price"], sell_depth[0]["price"]
        if ask == 0:
            return False
        spread_pct = (ask - bid) / ask * 100
        return spread_pct <= risk_settings.get("MAX_BID_ASK_SPREAD_PCT")

    def check_day_direction(self, kite, underlying, strategy):
        """Block directional strategies that fight today's price action.

        Bullish strategies require spot to be at or above both yesterday's
        close and today's open. Bearish strategies require spot to be at or
        below both. Non-directional strategies (iron condor, straddle) pass.
        """
        try:
            enabled = risk_settings.get("ENABLE_DAY_DIRECTION_FILTER")
        except Exception:
            enabled = "yes"
        if enabled != "yes":
            return True
        if strategy not in ("bullish", "bull_call", "bearish", "bear_put"):
            return True

        meta = config.UNDERLYINGS.get(underlying)
        if not meta:
            return True
        symbol = f"{meta['index_exchange']}:{meta['index_symbol']}"
        try:
            quotes = kite.quote([symbol])
            quote = quotes.get(symbol, {})
        except Exception as e:
            logging.warning("%s: spot quote unavailable for day direction check; skipping: %s", underlying, e)
            return False

        ltp = quote.get("last_price")
        ohlc = quote.get("ohlc", {})
        prev_close = ohlc.get("close")
        today_open = ohlc.get("open")

        if ltp is None or prev_close is None or today_open is None:
            logging.warning("%s: incomplete spot OHLC quote for day direction check; skipping.", underlying)
            return False

        if strategy in ("bullish", "bull_call"):
            if ltp < prev_close:
                logging.info(
                    "%s: %s rejected by day direction: spot %.2f < yesterday's close %.2f (down %.2f%%).",
                    underlying, strategy, ltp, prev_close, (ltp - prev_close) / prev_close * 100,
                )
                return False
            if ltp < today_open:
                logging.info(
                    "%s: %s rejected by day direction: spot %.2f < today's open %.2f (down %.2f%% from open).",
                    underlying, strategy, ltp, today_open, (ltp - today_open) / today_open * 100,
                )
                return False
        elif strategy in ("bearish", "bear_put"):
            if ltp > prev_close:
                logging.info(
                    "%s: %s rejected by day direction: spot %.2f > yesterday's close %.2f (up +%.2f%%).",
                    underlying, strategy, ltp, prev_close, (ltp - prev_close) / prev_close * 100,
                )
                return False
            if ltp > today_open:
                logging.info(
                    "%s: %s rejected by day direction: spot %.2f > today's open %.2f (up +%.2f%% from open).",
                    underlying, strategy, ltp, today_open, (ltp - today_open) / today_open * 100,
                )
                return False

        logging.info(
            "%s: %s day direction approved (spot=%.2f, prev_close=%.2f, open=%.2f).",
            underlying, strategy, ltp, prev_close, today_open,
        )
        return True

    def check_trade_economics(self, kite, legs, option_chain, underlying):
        try:
            estimate = estimate_trade_economics(
                kite, legs, option_chain, risk_settings.current(),
            )
        except (CostEstimateError, RequestException, KiteException) as error:
            logging.warning(
                "%s: trade economics unavailable; entry skipped: %s", underlying, error,
            )
            return False
        message = (
            f"{underlying}: trade economics gross target=INR {estimate.gross_target:.2f}, "
            f"round-trip charges=INR {estimate.charges:.2f}, "
            f"spread/slippage=INR {estimate.execution_allowance:.2f}, "
            f"net target=INR {estimate.net_target:.2f}, "
            f"minimum=INR {estimate.minimum_net:.2f}; "
            + ("entry allowed." if estimate.allowed else "entry skipped.")
        )
        logging.info(message)
        return estimate.allowed

    def check_margin(self, kite, legs):
        """Confirms you actually have the margin for the FULL multi-leg
        trade before sending any of it - the alternative is finding out
        mid-execution, after the first leg has already filled."""
        try:
            available = kite.margins()["equity"]["available"]["live_balance"]
            order_params = [
                {
                    "exchange": leg.get("exchange", "NFO"),
                    "tradingsymbol": leg["symbol"],
                    "transaction_type": leg["side"],
                    "variety": "regular",
                    "product": "NRML",
                    "order_type": "MARKET",
                    "quantity": leg["qty"],
                }
                for leg in legs
            ]
            required = sum(m["total"] for m in kite.order_margins(order_params))
        except Exception as e:
            print(f"Margin check failed - refusing to trade rather than guess: {e}")
            return False
        return available >= required

    # --- bookkeeping ---

    def register_fill(self, underlying, legs, lot_size, entry_time=None):
        with self.lock:
            self.open_positions += 1
            lots = max(leg["qty"] for leg in legs) / lot_size
            self.per_underlying_lots[underlying] = self.per_underlying_lots.get(underlying, 0) + lots
            self.last_entry_time = entry_time or datetime.datetime.now(config.MARKET_TIMEZONE)

    def register_close(self, underlying, lots):
        with self.lock:
            self.open_positions = max(0, self.open_positions - 1)
            remaining = max(0, self.per_underlying_lots.get(underlying, 0) - lots)
            if remaining:
                self.per_underlying_lots[underlying] = remaining
            else:
                self.per_underlying_lots.pop(underlying, None)

    def update_pnl(self, realized_pnl_delta):
        with self.lock:
            self.daily_pnl += realized_pnl_delta
