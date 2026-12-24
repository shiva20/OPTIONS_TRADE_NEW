# Nifty/BankNifty regime-based options bot (skeleton)

A starting scaffold, not a finished trading system. It runs end-to-end in
**paper mode** out of the box; every strategy function currently returns no
trades until you fill in real strike-selection logic.

## What's here

- `config.py` - all settings: mode, risk limits, regime thresholds
- `auth.py` - Kite Connect daily login (manual token paste - safest option)
- `data_feed.py` - India VIX, historical candles, live lot-size/option-chain lookups
- `regime_classifier.py` - rule-based bullish/bearish/neutral/volatile classifier
- `strategies.py` - one function per regime, currently structural placeholders
- `risk_manager.py` - pre-trade checks: kill switch, daily loss limit, max
  drawdown, per-underlying exposure caps, margin check, liquidity filter,
  VIX-spike and time-of-day entry halts
- `position_monitor.py` - broker-position retrieval for the periodic REST
  safety net in `ws_monitor.py`
- `ws_monitor.py` - real-time position monitoring via Kite's WebSocket
  ticker (`KiteTicker`). Reacts to stop-loss/take-profit on every live
  tick instead of polling - see "Position monitoring" below.
- `order_execution.py` - places orders (or logs them, in paper mode); if one
  leg of a multi-leg strategy fails after another already filled, automatically
  unwinds the confirmed fill rather than leaving a naked position
- `alerts.py` - sends risk events to Telegram so you're not relying on
  watching a console (optional - degrades to console/log only if unset)
- `trade_ledger.py` - writes every order attempt to a structured `trades.csv`
- `summary.py` - sends an end-of-day digest to Telegram
- `tradingbot.service` / `.env.example` - systemd deployment files (see below)
- `backtest.py` / `pricing.py` - regime classifier backtest and Black-Scholes-based strategy P&L estimation (see "Backtesting" below - important caveats)
- `dashboard.py` / `templates/dashboard.html` - local web dashboard (see "Dashboard" below)
- `main.py` - the loop that ties it all together

## Setup

```bash
pip install -r requirements.txt
export KITE_API_KEY=your_key
export KITE_API_SECRET=your_secret
export BOT_MODE=paper   # keep this until you've backtested + paper traded

# Optional but recommended - risk alerts sent to Telegram instead of only
# console/log output. Create a bot via @BotFather to get a token, message it
# once, then get your chat_id from https://api.telegram.org/bot<token>/getUpdates
export TELEGRAM_BOT_TOKEN=your_bot_token
export TELEGRAM_CHAT_ID=your_chat_id

python main.py
```

Before going live, review every value in the "Risk limits" and "Position-level
exits" sections of `config.py` against your actual capital - the defaults
(₹1L starting capital, ₹5k daily loss cap, 50% stop-loss/take-profit) are
placeholders, not recommendations.

This bot follows an explicit intraday policy: new entries stop at 14:45 IST,
all bot-managed strategies begin square-off at 15:15 IST, and failed or
partial exits are retried with broker reconciliation. If anything remains
open at 15:25 IST, the bot sends a critical alert. It does not intentionally
carry positions overnight.

Directional entries use two-stage confirmation. The broad bullish/bearish
bias is calculated from completed daily candles only; today's forming daily
candle is excluded. An entry then requires the latest two completed
15-minute candles to agree through close/EMA20/EMA50 alignment and RSI
(above 55 for bullish, below 45 for bearish). Conflicting or unconfirmed
signals are skipped. A neutral daily regime may open an iron condor only when
both latest completed 15-minute candles have ADX below 20 and RSI between
45 and 55. Volatile daily regimes do not open trades.

You'll need a Kite Connect (paid, ~500/month) subscription for live/historical
market data - the free Personal API only covers order placement.

## Deployment

Run this on a small VPS in an Indian region (DigitalOcean Bangalore, or AWS
ap-south-1/Mumbai), not a home PC - Kite Connect's mandatory IP whitelist
needs a fixed IP, which most home internet connections don't have.

1. Provision the smallest Ubuntu box available, note its static IP.
2. Whitelist that IP in your Kite Connect developer dashboard.
3. Copy the project over, `pip install -r requirements.txt` inside a venv.
4. Copy `.env.example` to `.env`, fill in real values, `chmod 600 .env`.
5. Copy `tradingbot.service` to `/etc/systemd/system/`, edit the `User` and
   path fields, then `systemctl daemon-reload && systemctl enable --now tradingbot`.
6. Restrict SSH to key-based auth only - this box holds your API credentials.

Running it under systemd (rather than a raw `python main.py` in an SSH
session) means it survives disconnects, restarts automatically if it
crashes, and its output is captured centrally instead of vanishing when the
terminal closes.

## Viewing logs

There are three different things you might want to see, in increasing order
of convenience:

- **`journalctl -u tradingbot -f`** - live-follow everything the bot prints,
  same idea as `tail -f`. Needs an SSH session.
- **`trades.csv`** (via `trade_ledger.py`) - a clean, structured row per
  order attempt: timestamp, underlying, regime, symbol, status. Open it
  directly on the server, or `scp` it down to view in Excel/Sheets.
- **Telegram** - risk events arrive immediately (via `alerts.py`), and an
  end-of-day summary (via `summary.py`) lands automatically after market
  close, so routine days don't require checking anything at all.

For what actually executed on the exchange, always cross-check against
**Zerodha's own records** - the Orders/Positions tabs in Kite, or the full
Tradebook under Console (console.zerodha.com) > Reports. That's the broker's
ground truth; `trades.csv` is the bot's own record and additionally shows
paper trades and failed/unwound attempts that never reached the exchange.

## Backtesting

**Read this before trusting any numbers `backtest.py` produces.** Kite
Connect does not provide historical price data for expired option
contracts - confirmed directly by Zerodha's own team on their developer
forum. That means there's no way to backtest these strategies against real
historical option prices through this API; Zerodha's own suggestion is to
use a paid, exchange-registered data vendor instead.

Given that, `backtest.py` does two things with two different confidence
levels:

1. **Backtests the regime classifier for real**, using actual historical
   Nifty/Sensex and India VIX data. No data gap here.
2. **Estimates strategy P&L** using Black-Scholes (`pricing.py`), fed by
   historical spot price and India VIX as a volatility proxy, instead of
   real option premiums. Treat this as a sanity check on the strategy logic
   and regime alignment - not a return estimate. It doesn't model
   volatility skew, doesn't model the live bot's intraday stop-loss/
   take-profit exits (positions are held to a fixed horizon), and ignores
   transaction costs. Full list of simplifications is in the module
   docstring.

It deliberately reuses the real strike-selection functions from
`strategies.py` rather than reimplementing that logic, so it's testing
exactly what the live bot would do.

Run it with:

```bash
python backtest.py
```

## Dashboard

Use **Risk management > Pause automatic entries** to stop scheduled bot
entries until resumed. Manual/custom entries and management of open positions,
including dynamic-strategy adjustments, continue. This is separate from
**Stop new trades**, which blocks all new orders.

In live mode, the dashboard also shows the latest broker reconciliation:
Kite net positions and current order statuses/fill quantities compared with
the bot's tracked live legs. A position mismatch, an unfinished order, or an
unavailable broker check automatically pauses scheduled entries and raises
an alert. Once the broker state is matched and reviewed, resume automatic
entries manually; the reconciliation pause does not automatically clear.
Checks older than 90 seconds are treated as stale and also block live
automatic entries until a fresh broker check succeeds.

In **Risk management > Entry filters > Regime source**, choose **Both
(must agree)** (default), **Daily only**, or **15-minute only**. Save to
apply to subsequent entry checks without another restart once this version
is running. Daily uses completed daily candles; 15-minute uses the existing
two-completed-bar confirmation. Both skips disagreement, and missing or
unconfirmed selected signals always skip. Disabled timeframes are not fetched
or used to veto an entry. Strategy selection uses daily ADX in Daily/Both
mode, and completed 15-minute ADX in 15-minute-only mode. High VIX percentile,
VIX spike limits, entry cutoff, and all other risk protections remain active.
Changing the source does not close or reclassify existing positions.
The setting is persisted as `ENTRY_REGIME_SOURCE` in `risk_settings.json`;
older files default to `both` until you save a change.

**Risk management > Position size > Lots per strategy** sets the actual
number of lots on every leg of a new strategy (default: one). The bot
multiplies the broker's contract lot size by this setting and checks the
full quantity against the per-leg and per-index caps. The per-index cap
includes existing open strategies; the bot skips rather than reducing
order size. This setting applies in both paper and live mode and does
not resize open positions.

**Risk management > Trade economics** screens every proposed complete
strategy in both paper and live mode. By default, the existing percentage
take-profit target must leave at least **INR 200 per strategy** after
estimated round-trip costs, or the entry is skipped. This is potential
profit **if the target is reached**, not expected return or a guarantee.
The screen never raises the take-profit percentage to force a trade.

- **Minimum net profit at target** defaults to INR 200. Zero still requires
  strictly positive estimated net profit.
- **Extra slippage per side** defaults to 0.5% of each leg's ask premium;
  **Minimum slippage points** defaults to 0.05 premium points per unit.
  The larger allowance is reserved on every leg at both entry and exit,
  in addition to the current bid-ask spread. Quantity matters: 0.05 points
  on 65 units is INR 3.25 per leg per side, not INR 0.05 per order.
- Quotes are fetched together. All legs need positive two-sided depth,
  enough quantity at the best bid and ask, spreads within the configured
  limit, and quote timestamps no older than 15 seconds. Missing/invalid
  data skips rather than falling back to last-traded prices alone.
- Kite's [virtual contract note](https://kite.trade/docs/connect/v3/margins/#virtual-contract-note)
  supplies brokerage, STT, exchange fees, SEBI charges, stamp duty and GST.
  It is an estimate-only API: no orders are placed. A two-leg strategy
  budgets four executed orders; a condor budgets eight. Missing charges,
  API failures, stale quotes after estimation, zero net premiums and
  targets beyond the strategy's payoff cap all skip entry.

The gross-target budget uses the smaller absolute net premium from LTP
marks and estimated bid/ask-plus-slippage entries. To avoid understating
charges, the hypothetical contract note uses the larger of LTP and the
ask-plus-slippage price for entry turnover, and increases that price by
the target percentage for exit turnover on **every** leg. Actual exit
turnover may still be larger. No estimate can guarantee future spreads,
slippage, partial-fill/unwind fees or an exit during a connectivity outage;
exercise/assignment charges, subscriptions and income tax are not covered.
The existing intraday square-off is intended to avoid holding to exercise.
Verify the broker's final contract note.

The live log shows gross target, total entry-plus-exit charges,
spread/slippage allowance, estimated net target, minimum and allow/skip
decision. Existing positions, stop-losses and scheduled square-off are
unchanged: exits are never held back to recover charges. Changing the
take-profit setting later changes existing positions' gross exit target;
their entry screen is not rerun. Dashboard and trade-ledger P/L remain
**gross** (fees are not deducted from those accounting fields). The new
settings use these defaults for older settings files and are persisted
when saved from the dashboard.

**Entry filters > Run volatile strategy** defaults to **No** (also for older
settings files). Choose **Yes** and save to allow the existing ATM long
straddle (buy a call and a put) when VIX percentile is at least 70. This
high-volatility branch takes priority over Daily/15-minute/Both selection;
it does not require directional agreement. Below that threshold, normal
regime-source rules still apply. The straddle premium cap and all risk
limits, including the VIX spike halt, remain active. No skips volatile
entries; changing this setting never closes existing positions.

**Entry filters > Day direction filter** (defaults to **Yes**) checks the
index spot price against yesterday's close and today's open before entering
directional trades. Bullish strategies (`bullish`, `bull_call`) are blocked if
spot is below yesterday's close or today's open (red day/candle). Bearish
strategies (`bearish`, `bear_put`) are blocked if spot is above yesterday's
close or today's open (green day/candle). Non-directional strategies
(`neutral`, `volatile`) are unaffected.

**Entry filters > Min minutes between trades** enforces a minimum time gap
between new strategy entries across all underlyings (defaults to **60 minutes**
for hourly intervals; set to 0 to disable). **Require flat before new trade**
(defaults to **Yes**) ensures any currently open strategy is fully closed
before a new strategy can be entered, avoiding overlapping trades even if
the time interval has elapsed.

A local web dashboard at `http://localhost:5001` shows open positions
(live P&L), the live option chain, recent trades, and a live log tail.
Built on FastAPI + uvicorn.

Each managed group in **Open positions** has an **Exit strategy** button.
Confirm to request closing every remaining leg of that specific strategy;
short options are closed before their protective long legs. The request is
asynchronous: **Exit pending** is not proof of closure. Verify the dashboard,
logs and (in live mode) Kite positions and order book. Failed or partially
filled legs remain pending and may be retried; uncertain live orders require
an immediate broker check instead of blind manual retries. Other strategies
stay open, and the bot can open new trades later under normal entry rules.
The button requires an active in-process position monitor and cannot manage
untracked broker positions or stale snapshots. A network or order failure can
prevent closure. The button does not replace the entry kill switch.

Temporary connection/DNS failures or timeouts fetching the trading loop's
VIX quote pause new entries and retry every 30 seconds with the existing
position/risk state intact. The status phase is `waiting-for-vix` until
quotes recover. Scheduled square-off does not require a fresh VIX quote.
This does not guarantee execution during an outage: live exits still need
broker connectivity, and price-based protection needs a working price feed
(or live-mode REST fallback).

The **Open P&L (INR)** total sums unrealised P&L across all open legs and
strategies, refreshing every two seconds from the latest WebSocket-price
snapshot. It is separate from realised daily P&L and excludes fees. With no
open positions it is zero; if any leg has no price, the total is unavailable
rather than a partial sum. The positions panel shows the snapshot timestamp;
prices do not advance when the market is closed or the price feed is down.

```bash
python main.py
```

Port 5001 is used by default to avoid conflicts with macOS services that may
occupy port 5000. Set `DASHBOARD_PORT` in the environment or `.env` file to
choose a different available port.

`main.py` is the single entry point: it validates or prompts for the daily
Kite token, starts the trading worker, and serves the dashboard. The server
stays available outside market hours; the trading worker waits for the next
market session. Market scheduling always uses `Asia/Kolkata`, independent of
the VPS operating-system timezone. It reads the same files the bot writes:

- `trades.csv` - recent trades table
- `trades.log` - live log tail
- `positions_snapshot.json` - open positions with live P&L (written by
  `ws_monitor.py` on every tick, throttled to once/second)
- `bot_status.json` - mode, VIX, current regime per underlying, daily P&L
  (written by `main.py` once per loop cycle)

Strategy entry prices are initialized from one multi-leg quote request
(confirmed fill prices remain authoritative in live mode). WebSocket price
batches are applied before strategy-level stops are evaluated, avoiding
temporary losses caused by evaluating halfway through the same batch.
This does not synchronize exchange trades across contracts: last-traded
prices can still be stale, and very small net credits remain sensitive to
small price changes.

If none of these files exist yet (bot never run), the dashboard still
starts - panels just show empty states instead of crashing.

The option-chain panel uses the same authenticated Kite session established
by `main.py`. If `access_token.txt` is missing or expired, the terminal shows
one login URL and asks for one `request_token` before the server starts.

### Custom strategies tab

**Paper or live, per run.** Each custom run has its own *Order mode* dropdown
(Paper or Live), independent of `BOT_MODE`, which still governs the regime
strategies. So you can keep the bot in paper and run a custom strategy live,
or the reverse. Live runs place real orders, need a second explicit
confirmation, and show in red in the Runs table. The dropdown defaults to
paper; set `CUSTOM_BOT_MODE=live` to default it to live. The stop loss, exit
button and chart behave identically in both modes; broker sync only touches
live runs, and paper runs are never sent to Kite.

The **Custom strategies** tab lets you hand-launch strategies that are
separate from the regime-driven ones. Pick a strategy, an index, lots and
stop-loss values, then press **Run strategy** (confirmation required; only
available while the bot is live, because the run is handed to the position
monitor). Registered strategy:

- **Iron butterfly** - sell 1 ATM call + 1 ATM put (the body) and buy 1 OTM
  call above and 1 OTM put below the short strike (the wings). Wings default
  to about 1% of spot (`CUSTOM_IRON_FLY_WING_WIDTH_PCT`); set *Wing width* to
  override.
- **Bull put spread** - bullish credit spread: sell 1 OTM put and buy 1
  further OTM put below it.
- **Bear call spread** - bearish credit spread: sell 1 OTM call and buy 1
  further OTM call above it.

  For both spreads the short strike is about `CUSTOM_SPREAD_SHORT_OTM_PCT`
  (0.5%) of spot out of the money and the protective strike is
  `CUSTOM_SPREAD_WING_WIDTH_PCT` (1%) of spot further out; *Wing / spread
  width* overrides the distance. The long leg is always bought first.

- **Bear put spread (debit)** - from `strategies.py`'s `bear_put`: buy 1
  near-ATM put (`CUSTOM_DEBIT_SPREAD_LONG_OTM_PCT`, default at the money) and
  sell 1 put about `CUSTOM_DEBIT_SPREAD_WING_WIDTH_PCT` (1%) of spot lower. You
  pay a net debit, which is the most you can lose; the stop loss is the
  strictest of the rupee stop, the % of debit stop, the global stop-loss and
  that debit. Runs are refused if the quotes show no net debit or a debit at
  or above the spread width.

- **Bull call spread (debit)** - from `strategies.py`'s `bull_call`: the mirror
  image. Buy 1 near-ATM call and sell 1 call about 1% of spot higher. Same
  debit, stop-loss and refusal rules; the break-even is the long strike plus
  the debit.

- **Dynamic straddle-to-strangle** (`straddle_adjust.py`, NIFTY and SENSEX) - a
  *managed* intraday strategy. Click Run between 09:20 and 14:00 IST (both
  configurable) to sell the ATM call + put, each with a hard SL at entry +30%.
  Phases: `STRADDLE` -> `SINGLE_LEG` (one initial leg stopped, the survivor's
  SL moved to cost) -> `SHIFTED` (strangle / ladder) -> `DONE`.
  At 10:15, 11:15, 12:15, 13:15 and 14:15 it trails legs that decayed 40% to
  cost and, after a stop-out, classifies the trend against VWAP and the
  previous checkpoint: *consolidation* re-centres the surviving leg and adds a
  wider OTM leg on the stopped side (bullish case: shift 1 re-centres the PE,
  shift 2 sells a safe OTM CE; bearish case: roll the CE down and sell a wider
  PE); a *runaway* move only rolls the survivor closer and sells nothing on the
  stopped side. At most 2 shifted legs a day; if a shifted leg is then stopped
  out everything is closed and the run halts. At 14:15 legs at or below Rs 22
  are closed and the others get SL = LTP + 12; at 15:15 everything is squared
  off. Every checkpoint decision, shift and exit is logged in the Open run card
  and stored with the run (`state`), including a daily summary (entry/exit
  times, strikes, per-leg P&L, shifts, net points and INR). All parameters are
  the `DYN_STRADDLE_*` block in `config.py`. For SENSEX, shift distances are
  scaled by the entry-time SENSEX/NIFTY spot ratio and strike spacing is read from the
  option chain.
  Notes: the stop % / rupee / width inputs are ignored for this strategy (a
  run-level backstop of `DYN_STRADDLE_RUN_STOP_PCT_OF_CREDIT` % of the credit
  still applies). Per-leg SLs are watched in software on every price tick and
  exit at market - Zerodha does not accept SL-M orders on options. "At least
  one hour after an SL" is implemented as one whole checkpoint after the stop
  (`DYN_STRADDLE_MIN_CHECKPOINTS_AFTER_SL`), "previous checkpoint high/low" is
  the spot range of the interval before that checkpoint, and delta targets are
  Black-Scholes estimates. The engine thread is not resumed after a restart.

Rules for custom runs:

- **No trade-economics check** (the fee/slippage edge screen is skipped).
  The ordinary risk gates still apply: kill switch, VIX, daily loss/drawdown,
  position limits, order validation and (live) margin.
- **Every run has a strict stop loss.** The monitor enforces the strictest of
  the rupee stop, the %-of-credit stop, the global `STOP_LOSS_PCT` and the
  structure's defined max loss. Zero, negative or oversized values are
  rejected; omitted values use `CUSTOM_STOP_LOSS_*` in `config.py`.
- Runs are stored in `custom_runs.json` and can be exited from the runs table.

The tab shows the index candlestick chart with ENTRY and EXIT (with P&L and
reason) markers, the strike/wing/break-even levels of an open run, and a
right-hand metrics panel: delta, gamma, theta, vega, India VIX, VWAP and a
High-volume flag. With no open run the greeks are a preview of what the
current settings would trade.

An **Experimental chart cue** may show BUY CE, BUY PE, SELL CE or SELL PE
defined-risk spread indications when the enabled completed-candle regime(s)
confirm direction, option quotes are fresh and liquid, and candidate spread
delta, gamma, theta and vega have the expected signs. Before an entry, it shows
WAIT when data or conditions are insufficient or conflicting, or an open
strategy is already running. After an entry cue, missing data keeps it
conditional and pauses exit assessment; **EXIT IF ENTERED** appears if the
enabled regime turns opposite, neutral, or no longer confirms the setup with
sufficient completed data. Tracking is hypothetical
and in memory only, resets on app restart, and does not know whether you
entered or your fill price. Cues never place or modify orders and have not
been validated against licensed historical option prices or out-of-sample
results.

Caveats: greeks are Black-Scholes estimates (implied volatility per leg from
its last price, India VIX as fallback), not exchange values. Experimental
cue Greeks use option bid/ask midpoints and Black-Scholes estimates. Indices
have no traded volume, so VWAP and the high-volume flag
(`CUSTOM_HIGH_VOLUME_MULTIPLE` times the trailing average) use the nearest
index future. The chart needs internet access to load the lightweight-charts
library from unpkg.com.

The tab refreshes every 2 seconds. To stay inside Kite's REST rate limits,
live prices (index, India VIX, option legs) stream from the position
monitor's WebSocket after the first REST quote, with REST as the fallback if
the socket is down. Candle history is re-fetched at most every
`CUSTOM_CANDLE_CACHE_SECONDS` (10) and the still-forming candle is updated
from the live price.

## Checking profit and loss

- **`trades.csv`** now has `price` and `pnl` columns. Entries are usually
  blank on `price`/`pnl` (a fill's exact price isn't always known
  synchronously, and P&L doesn't exist until a position closes) - exit rows
  (`risk-exit-ws`, `risk-exit`) show the real exit price and the realized
  P&L that triggered the exit.
- **Telegram's daily summary** (`summary.py`) reports `risk_manager.daily_pnl`
  - the running total of realized P&L for the day, updated every time a
  position closes via stop-loss or take-profit.
- **Currently open positions' unrealized P&L** isn't surfaced anywhere on
  demand yet - it's computed internally on every tick to decide whether to
  exit, but only persisted at the moment of exit. Real positions can always
  be checked directly in the Kite app in the meantime; paper positions have
  no such view outside the bot's own memory. Worth adding a periodic
  snapshot if you want to check on an open paper position mid-day.

Historical note: `daily_pnl` was silently stuck at 0 for a while before this
was fixed - the P&L was being calculated correctly to decide exits, but
never fed back into `risk_manager`, which also meant the daily-loss-limit
safety check could never actually trigger. Fixed by passing the computed
P&L into `risk_manager.update_pnl()` at the moment of exit, in both
`ws_monitor.py` (WebSocket path) and `position_monitor.py` (REST fallback).

## Before this touches real money

1. **Backtest** every strategy across multiple full market cycles (trending,
   ranging, and volatile years) - not just recent months.
2. **Paper trade** for several weeks and watch how often the regime
   classifier disagrees with what you'd have called by eye.
3. Fill in the `TODO`s in `strategies.py` and `main.py` (strike selection,
   option chain fetching, VIX percentile calculation, expiry selection).
4. Add a way to trigger the kill switch remotely (e.g. a Telegram bot that
   creates the `KILL_SWITCH` file on command) so you can stop the bot without
   SSH access if something looks wrong.

## Regulatory notes (current as of 2026 - verify on Zerodha/NSE's sites, this evolves)

- **Static IP whitelisting is mandatory** for all API order placement,
  regardless of trade frequency. Set this in your Kite Connect developer
  dashboard, matching your VPS's IP.
- **10 orders/second (per exchange) rate limit** - stay under this and you do
  not need to register your strategy with the exchange. This covers
  effectively all retail-paced strategies.
- Orders should carry a `tag` (see `order_execution.py`) - exchanges are
  moving toward requiring traceable algo IDs on every order.
- Lot sizes get revised periodically (Nifty lot size changed in
  Jan 2026) - `data_feed.get_lot_size()` always pulls the live value rather
  than trusting `config.py`.
- Sensex options trade on BSE (`BFO`); lot size and expiries are read from Kite.

## Position monitoring

Stop-loss/take-profit exits are handled by `ws_monitor.py` via Kite's
WebSocket ticker (`KiteTicker`), not REST polling:

- On connect, and right after this bot opens or closes a **live** position,
  it pulls your current positions via REST once, then subscribes to live
  ticks for exactly those instrument tokens.
- Every incoming tick recomputes aggregate P&L across the complete strategy.
  A threshold closes all legs, short legs first, instead of independently
  closing a hedge and potentially leaving naked risk.
- Every `POSITION_SYNC_INTERVAL_SECONDS` (default 30s), `ws_monitor.py`
  refreshes positions through REST and evaluates the same grouped P&L as a
  **live-mode** fallback. A WebSocket outage therefore gives slower
  protection instead of none.

**Paper mode gets the same real-time protection, with one real gap.** A
paper "fill" never reaches Zerodha, so there's nothing to poll via REST -
`register_strategy_fill()` registers the simulated strategy directly into
the same grouped cache and tick handler live positions use, priced at a genuine
live quote at the moment of the paper fill (only order routing is
simulated, not the price). This means paper mode gets true tick-by-tick
stop-loss/take-profit checking against real live prices, not just simulated
entries. The gap: since there's no broker-side state for a paper position,
there's no REST fallback if the WebSocket drops - protection pauses until it
reconnects, with a Telegram alert either way. That's an accepted trade-off
for a mode with no real money on the line; it's why live mode keeps the REST
safety net and paper mode doesn't.

## Honest limitations of this design

Regime misclassification - not bad strategy logic - is the most common way
these systems lose money: the classifier calls "bullish" right before a
reversal, or "neutral" right before a breakout, and fires the wrong options
structure. Treat the thresholds in `config.py` as a first draft, and expect
to spend more time on the classifier and its backtest than on the strategies
themselves.

The WebSocket monitor's own reconnect logic can only do so much - if the
server loses its network connection entirely (not just the Kite socket),
both the fast path and the REST fallback are down simultaneously. There's
no substitute for occasionally checking the Telegram alerts or the server
itself, even on a system built for "no human intervention."
