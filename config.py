"""
Central configuration for the trading bot.
NEVER commit real API keys to source control - use environment variables.
"""
import os
import datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

# Loads variables from a .env file in this directory if one exists - makes
# local runs easy (no OS-specific export/set commands needed). On the VPS,
# systemd's EnvironmentFile= sets these before Python even starts, so this
# is a no-op there if no .env file is present (load_dotenv never overrides
# variables that are already set).
load_dotenv()

# --- Exchange clock ---
# Never rely on the VPS local timezone. Most servers default to UTC, while
# NSE schedules and the daily trading date are defined in India time.
MARKET_TIMEZONE = ZoneInfo("Asia/Kolkata")

# --- Telegram alerts (optional but recommended - see alerts.py) ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# --- Zerodha Kite Connect credentials (set as environment variables) ---
KITE_API_KEY = os.environ.get("KITE_API_KEY", "")
KITE_API_SECRET = os.environ.get("KITE_API_SECRET", "")
KITE_ACCESS_TOKEN_FILE = "access_token.txt"  # refreshed daily by auth.py

# --- Mode ---
# ALWAYS start in "paper" mode. Only switch to "live" after backtesting AND
# paper trading has validated the system for weeks, and after you've read
# SEBI's retail algo rules (static IP whitelisting, 10 orders/sec cap - see
# README). Set via environment variable so it's never accidentally hardcoded.
MODE = os.environ.get("BOT_MODE", "paper")  # "paper" or "live"

# --- Dashboard ---
# macOS ControlCenter commonly occupies port 5000, so use 5001 by default.
DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "5001"))

# --- Instruments ---
# Lot sizes and expiry structure are revised by NSE periodically - these are
# current as of early 2026, but ALWAYS verify against kite.instruments("NFO")
# at runtime rather than trusting this file. See data_feed.get_lot_size().
UNDERLYINGS = {
    "NIFTY": {
        "lot_size": 65, "weekly_expiry": True,
        "index_exchange": "NSE", "index_symbol": "NIFTY 50",
        "option_exchange": "NFO", "option_segment": "NFO-OPT",
    },
    # Sensex options trade on BSE's derivatives segment (BFO); lot size and
    # expiry come from the live instrument dump.
    "SENSEX": {
        "lot_size": 20, "weekly_expiry": True,
        "index_exchange": "BSE", "index_symbol": "SENSEX",
        "option_exchange": "BFO", "option_segment": "BFO-OPT",
    },
}

# --- Risk limits (tune these to your own capital and risk tolerance) ---
STARTING_CAPITAL = 100000          # used for drawdown calculation - set to your real capital
MAX_DAILY_LOSS_RUPEES = 5000
MAX_DRAWDOWN_PCT = 10              # halt trading entirely if equity draws down this % from its peak
MAX_LOTS_PER_TRADE = 10
LOTS_PER_STRATEGY = 1
MAX_LOTS_PER_UNDERLYING = 2        # cap total exposure per underlying across all open positions
MAX_OPEN_POSITIONS = 2
KILL_SWITCH_FILE = "KILL_SWITCH"   # create this empty file to force-stop the bot
AUTO_ENTRIES_PAUSED_FILE = "PAUSE_AUTOMATIC_ENTRIES"  # pauses scheduled entries only
BROKER_RECONCILIATION_FILE = "broker_reconciliation.json"
BROKER_RECONCILIATION_MAX_AGE_SECONDS = 90

# --- Position-level exits (independent of what the strategy/regime says) ---
STOP_LOSS_PCT = 50                 # close a position after losing 50% of entry premium
TAKE_PROFIT_PCT = 50               # close a position after capturing 50% of max profit
LEG_PROFIT_GIVEBACK_PCT = 30         # warn when an open leg gives back this share of peak profit
POSITION_SYNC_INTERVAL_SECONDS = 30  # REST safety-net cadence (see ws_monitor.py) - real-time
                                      # stop-loss/take-profit checks now happen on every
                                      # WebSocket tick, not on this timer. This just resyncs
                                      # the position cache and covers a dropped WebSocket.
ORDER_FILL_TIMEOUT_SECONDS = 30       # market orders should settle quickly; cancel if they do not
ORDER_STATUS_POLL_SECONDS = 0.5
ORDER_CANCEL_CONFIRM_TIMEOUT_SECONDS = 10
EXIT_RETRY_SECONDS = 5
UNWIND_RETRY_ATTEMPTS = 3

# --- Entry filters ---
ENABLE_DAY_DIRECTION_FILTER = "yes"  # "yes" or "no": block bull trades on down days, bear trades on up days
MIN_ENTRY_INTERVAL_MINUTES = 60    # minimum minutes between strategy entries
REQUIRE_FLAT_BEFORE_ENTRY = "yes"  # "yes" or "no": wait for open strategy to close before entering next
MIN_NET_TARGET_PROFIT_RUPEES = 200  # per complete strategy, after estimated round-trip friction
ESTIMATED_SLIPPAGE_PCT = 0.5       # extra adverse movement per leg, per side, beyond bid/ask
MIN_SLIPPAGE_POINTS = 0.05         # minimum premium-point allowance per leg, per side
MAX_ENTRY_QUOTE_AGE_SECONDS = 15
MAX_BID_ASK_SPREAD_PCT = 5         # reject strikes with a wider spread than this - illiquid
VIX_SPIKE_HALT_PCT = 15            # halt new entries if India VIX jumps this % intraday
NO_NEW_ENTRY_AFTER = datetime.time(14, 45)  # no new positions in the last ~45 min of trading
INTRADAY_SQUARE_OFF_AT = datetime.time(15, 15)
INTRADAY_EXIT_DEADLINE = datetime.time(15, 25)

# --- Regime classifier thresholds ---
# Starting points only - backtest and tune on your own historical data before
# trusting these. See regime_classifier.py.
ADX_TREND_THRESHOLD = 25
INTRADAY_REGIME_MINUTES = "45"    # "15" or "45"; 45 is built from 15-minute candles
ENTRY_REGIME_SOURCE = "both"  # daily, 15minute, or both
RUN_VOLATILE_STRATEGY = "no"
# Debit spreads (bull call / bear put) need a stronger trend than the
# 25 ADX used to call direction. Below this, keep selling premium.
ADX_DEBIT_THRESHOLD = 35
IV_RANK_HIGH = 70  # percentile of India VIX vs its own trailing history
IV_RANK_LOW = 30
VIX_PERCENTILE_LOOKBACK_DAYS = 252  # ~1 trading year of history to rank the current VIX level against
BACKTEST_LOOKBACK_DAYS = 500  # ~2 trading years for backtest.py

# --- Iron condor (neutral regime) strike selection ---
# Starting points, not backtested. Short strikes are placed this % away from
# spot; wings are placed this % further out again to cap max loss. Both are
# expressed as % of spot rather than fixed points, so the same config works
# for Nifty and Sensex despite their very different index levels.
IRON_CONDOR_SHORT_STRIKE_OTM_PCT = 0.02  # ~2% OTM for the short put/call
IRON_CONDOR_WING_WIDTH_PCT = 0.01        # long strikes ~1% further OTM again

# --- Bull put spread (bullish regime) strike selection ---
# Separate constants from the iron condor's, even though the starting values
# match - this is a directional bet, not one side of a symmetric structure,
# and you'll likely want to tune it independently once backtested.
BULL_PUT_SHORT_STRIKE_OTM_PCT = 0.02  # ~2% OTM for the short put
BULL_PUT_WING_WIDTH_PCT = 0.01        # long put ~1% further OTM again

# --- Bear call spread (bearish regime) strike selection ---
BEAR_CALL_SHORT_STRIKE_OTM_PCT = 0.02  # ~2% OTM for the short call
BEAR_CALL_WING_WIDTH_PCT = 0.01        # long call ~1% further OTM again

# --- Bull call spread (strong bullish + VIX not high) ---
# Buy a near-ATM call and sell a further OTM call. Same spot-distance
# style as the credit spreads; tune independently once backtested.
BULL_CALL_LONG_STRIKE_OTM_PCT = 0.0   # buy ATM (or nearest) call
BULL_CALL_WING_WIDTH_PCT = 0.01       # sell call ~1% further OTM

# --- Bear put spread (strong bearish + VIX not high) ---
BEAR_PUT_LONG_STRIKE_OTM_PCT = 0.0    # buy ATM (or nearest) put
BEAR_PUT_WING_WIDTH_PCT = 0.01        # sell put ~1% further OTM

# --- Long straddle (volatile regime) sanity check ---
# Buying ATM options is a debit, not a credit - there's a real cost to being
# wrong. This isn't a real volatility model, just a ceiling that skips the
# trade if the straddle is already pricing in an unreasonably large move
# (as a % of spot) before you've even entered.
MAX_STRADDLE_PREMIUM_PCT = 0.03  # skip if ATM call + put together cost >3% of spot

# --- Custom strategies (dashboard "Custom strategies" tab) ---
# Manually launched from the dashboard; they skip the trade-economics screen
# but every run MUST carry a stop-loss. The stricter (smaller) of the rupee
# stop, the %-of-credit stop and the global STOP_LOSS_PCT always applies.
# Paper/live for custom strategies is chosen per run and is independent of
# MODE above. This is only the dropdown's default; live always needs a confirm.
CUSTOM_DEFAULT_MODE = "live" if os.environ.get("CUSTOM_BOT_MODE") == "live" else "paper"
CUSTOM_IRON_FLY_WING_WIDTH_PCT = 0.01   # wings ~1% of spot away from the ATM body
CUSTOM_SPREAD_WING_WIDTH_PCT = 0.01     # credit-spread protective leg ~1% of spot beyond the short strike
CUSTOM_SPREAD_SHORT_OTM_PCT = 0.005     # credit-spread short strike ~0.5% of spot out of the money
CUSTOM_DEBIT_SPREAD_LONG_OTM_PCT = 0.0  # debit spread: buy the nearest-to-ATM strike (this % of spot OTM)
CUSTOM_DEBIT_SPREAD_WING_WIDTH_PCT = 0.01  # debit spread: sell the further strike ~1% of spot beyond it
# --- Dynamic straddle -> strangle (custom strategy "dynamic_straddle") ---
# Sell the ATM straddle, stop each leg at +DYN_STRADDLE_SL_PCT %, trail the
# survivor to cost, and at hourly checkpoints re-centre / ladder into a
# strangle (see straddle_adjust.py). SENSEX point bands scale by the entry
# SENSEX/NIFTY entry-spot ratio; strike spacing comes from its live option chain.
# All times are IST.
DYN_STRADDLE_LOT_SIZE = None                    # None = exchange lot size from the instrument list (75 for NIFTY at the time of writing)
DYN_STRADDLE_STRIKE_STEP = 50                   # fallback if the option chain has fewer than 2 strikes
DYN_STRADDLE_ENTRY_TIME = datetime.time(9, 20)  # earliest manual entry
DYN_STRADDLE_LATEST_ENTRY = datetime.time(14, 0)  # leave time for gamma protection and mandatory square-off
DYN_STRADDLE_CHECKPOINTS = (
    datetime.time(10, 15), datetime.time(11, 15), datetime.time(12, 15),
    datetime.time(13, 15), datetime.time(14, 15),
)
DYN_STRADDLE_EOD_EXIT = datetime.time(15, 15)   # mandatory bot exit; may be after the documented 15:05 broker auto square-off
DYN_STRADDLE_SL_PCT = 30                        # per-leg hard SL: entry * (1 + this/100)
DYN_STRADDLE_MAX_SHIFTS = 2                     # shifted legs sold per day
DYN_STRADDLE_DECAY_TRAIL_PCT = 40               # leg premium decayed this % from entry -> SL to cost
DYN_STRADDLE_SHIFTED_TRAIL_CHECKPOINTS = (datetime.time(12, 15), datetime.time(13, 15))  # when shifted legs get the decay trail
DYN_STRADDLE_MIN_CHECKPOINTS_AFTER_SL = 1       # whole checkpoints that must pass after an SL before any shift
DYN_STRADDLE_STALL_BAND_PCT = 0.25              # "consolidation": spot within this % of the previous checkpoint extreme
DYN_STRADDLE_RUNAWAY_PCT = 0.35                 # "runaway": spot moved this % (or more) since the previous checkpoint
DYN_STRADDLE_FLAT_CANDLES = 3                   # momentum check looks at the last N candles (5-minute)
DYN_STRADDLE_FLAT_MOMENTUM_PCT = 0.10           # ...net move at most this % of spot
DYN_STRADDLE_FLAT_RANGE_PCT = 0.30              # ...and high-low range at most this % of spot
DYN_STRADDLE_GAMMA_CHECKPOINT = datetime.time(14, 15)
DYN_STRADDLE_GAMMA_EXIT_LTP = 22                # close a leg trading at or below this (Rs 20-25 band)
DYN_STRADDLE_GAMMA_SL_BUFFER = 12               # other legs: SL = LTP + this (Rs 10-15 band)
DYN_STRADDLE_RUN_STOP_PCT_OF_CREDIT = 60        # run-level backstop on realised + open loss, % of the opening credit
# These are NIFTY point baselines; SENSEX scales them by the entry-spot ratio.
# Placement of shifted legs: (min points from spot, max points from spot, target |delta| or None).
# With a delta the strike in that band closest to it wins; without one, the strike nearest the band's middle.
DYN_STRADDLE_BULL_STALL_PUT = (50, 100, 0.375)     # CE stopped, consolidating: re-centre the PE
DYN_STRADDLE_BULL_STALL_CALL = (150, 200, 0.225)   # ...then add a safe OTM CE
DYN_STRADDLE_BULL_RUNAWAY_PUT = (100, 100, None)   # CE stopped, runaway up: roll the PE up (no CE sold)
DYN_STRADDLE_BEAR_STALL_CALL = (50, 100, None)     # PE stopped, support holds: roll the CE down
DYN_STRADDLE_BEAR_STALL_PUT = (200, 250, 0.175)    # ...then a wider OTM PE
DYN_STRADDLE_BEAR_RUNAWAY_CALL = (100, 100, None)  # PE stopped, runaway down: roll the CE down (no PE sold)

CUSTOM_STOP_LOSS_PCT_OF_CREDIT = 50     # default: lose at most this % of the credit received
CUSTOM_STOP_LOSS_RUPEES = 2000          # default: absolute loss cap per run
CUSTOM_STOP_LOSS_MAX_PCT_OF_CREDIT = 100  # ceiling a run may request for the %-of-credit stop
CUSTOM_STOP_LOSS_MAX_RUPEES = 20000     # ceiling a run may request for the rupee stop
CUSTOM_CHART_INTERVAL = "5minute"
CUSTOM_HIGH_VOLUME_MULTIPLE = 2.0       # candle volume >= this x trailing average = "high volume"
CUSTOM_HIGH_VOLUME_LOOKBACK = 20        # candles in the trailing average
CUSTOM_CANDLE_CACHE_SECONDS = 10        # candle history is re-fetched at most this often
