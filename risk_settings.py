"""
Live-editable risk management settings, backed by risk_settings.json
instead of the static constants in config.py.

config.py still defines these values as hardcoded defaults - used to SEED
risk_settings.json the first time it's created, and as the reference
"default" the dashboard shows next to each field. Once risk_settings.json
exists, it IS the source of truth: risk_manager.py, ws_monitor.py, and
position_monitor.py all read through this module instead of importing
config.X directly for these fields, so a change made here (e.g. by the
dashboard) reaches the running bot without a restart. Editing config.py
later does NOT change a limit that's already in risk_settings.json.

Cached in memory with a short TTL rather than re-read from disk on every
check - _check_tick() in ws_monitor.py fires on every WebSocket tick, and
hitting the filesystem that often would be wasteful for values that don't
need millisecond precision. A few seconds of staleness is an acceptable,
explicit trade-off for "no restart needed."

Safety properties, since the dashboard and the bot are separate processes
sharing this one file:
- Every value is checked against a type and a sanity range before it is
  saved, and a save is all-or-nothing. NaN/infinity are rejected - either
  would make a comparison like "loss <= -limit" quietly never fire.
- Writes are atomic (temp file + rename), so the bot can never read a
  half-written file.
- If the file can't be read, or one value in it is invalid, the bot keeps
  the last limits it was already using instead of snapping to defaults -
  a tightened limit shouldn't silently loosen because of a bad edit.
- Every change is appended to risk_changes.csv.
- Paper/live mode is deliberately NOT editable from here.
"""
import csv
import json
import logging
import math
import os
import time
import threading
import datetime
import config

SETTINGS_FILE = "risk_settings.json"
HISTORY_FILE = "risk_changes.csv"
HISTORY_FIELDS = ["timestamp", "setting", "old_value", "new_value"]
_REFRESH_INTERVAL_SECONDS = 5

# What the dashboard shows and enforces for each editable setting. min/max
# are sanity bounds - mostly to catch a typo like an extra zero on a lot
# count - not opinions about what's wise. Help text describes what the code
# actually does today, including its quirks.
SETTINGS = [
    {"key": "MIN_NET_TARGET_PROFIT_RUPEES", "group": "Trade economics", "label": "Minimum net profit at target",
     "unit": "\u20b9 per strategy", "kind": "float", "min": 0, "max": 10_000_000,
     "help": "Skip entry unless the current take-profit target leaves at least this much after estimated entry/exit charges, spread and slippage. A screening estimate, not guaranteed profit. Zero still requires positive net profit."},
    {"key": "ESTIMATED_SLIPPAGE_PCT", "group": "Trade economics", "label": "Extra slippage per side",
     "unit": "% of ask premium", "kind": "float", "min": 0, "max": 20,
     "help": "Reserve extra adverse movement beyond bid/ask for each leg at entry and exit. Uses the larger of this percentage and Minimum slippage points."},
    {"key": "MIN_SLIPPAGE_POINTS", "group": "Trade economics", "label": "Minimum slippage points",
     "unit": "premium points per side", "kind": "float", "min": 0, "max": 100,
     "help": "Minimum extra slippage per unit of every leg, on both entry and exit. Multiplied by order quantity; bid-ask spread is reserved separately."},
    {"key": "RUN_VOLATILE_STRATEGY", "group": "Entry filters", "label": "Run volatile strategy",
     "unit": "", "kind": "choice", "min": None, "max": None,
     "options": [
         {"value": "no", "label": "No (skip volatile entries)"},
         {"value": "yes", "label": "Yes (allow long straddle)"},
     ],
     "help": "When VIX percentile is 70 or higher, Yes allows the ATM long straddle regardless of regime source. No skips new entries. Premium cap and all risk limits still apply; existing positions are unchanged."},
    {"key": "ENTRY_REGIME_SOURCE", "group": "Entry filters", "label": "Regime source",
     "unit": "", "kind": "choice", "min": None, "max": None,
     "options": [
         {"value": "both", "label": "Both (must agree)"},
         {"value": "daily", "label": "Daily only"},
         {"value": "15minute", "label": "Intraday only (see candle size)"},
     ],
     "help": "Select which completed-candle signals allow new entries. Both skips conflicts; 15-minute only skips unconfirmed signals. VIX and risk limits always apply."},
    {"key": "INTRADAY_REGIME_MINUTES", "group": "Entry filters", "label": "Intraday candle size",
     "unit": "", "kind": "choice", "min": None, "max": None,
     "options": [
         {"value": "15", "label": "15 minutes (faster signals)"},
         {"value": "45", "label": "45 minutes (slower, steadier)"},
     ],
     "help": "Candle size for the intraday signal used when Regime source is Both or 15-minute only. 45-minute candles are built from three 15-minute candles from the 09:15 open."},
    {"key": "MAX_DAILY_LOSS_RUPEES", "group": "Daily limits", "label": "Max daily loss",
     "unit": "\u20b9", "kind": "float", "min": 1, "max": 100_000_000,
     "help": "Stops new trades for the day once realized losses reach this. Open positions are still watched."},
    {"key": "MAX_DRAWDOWN_PCT", "group": "Daily limits", "label": "Max drawdown",
     "unit": "%", "kind": "float", "min": 0.5, "max": 100,
     "help": "Stops new trades if equity falls this far below its peak (starting capital plus realized profit/loss)."},
    {"key": "MAX_OPEN_POSITIONS", "group": "Position size", "label": "Max open positions",
     "unit": "", "kind": "int", "min": 1, "max": 50,
     "help": "No new trades while this many complete multi-leg strategies are open."},
    {"key": "LOTS_PER_STRATEGY", "group": "Position size", "label": "Lots per strategy",
     "unit": "lots per leg", "kind": "int", "min": 1, "max": 50,
     "help": "Number of lots on every leg of a new strategy. Entries that exceed either lot cap are skipped, not resized."},
    {"key": "MAX_LOTS_PER_TRADE", "group": "Position size", "label": "Max lots per leg",
     "unit": "lots", "kind": "int", "min": 1, "max": 50,
     "help": "Largest quantity allowed on any single leg, in lots."},
    {"key": "MAX_LOTS_PER_UNDERLYING", "group": "Position size", "label": "Max lots per index",
     "unit": "lots", "kind": "int", "min": 1, "max": 200,
     "help": "Total strategy lots open per index. Multi-leg structures count once and capacity is released when fully closed."},
    {"key": "STOP_LOSS_PCT", "group": "Exits", "label": "Stop-loss",
     "unit": "% of entry premium", "kind": "float", "min": 1, "max": 1000,
     "help": "Closes a leg when its loss reaches this share of the premium it was opened at."},
    {"key": "TAKE_PROFIT_PCT", "group": "Exits", "label": "Take-profit",
     "unit": "% of entry premium", "kind": "float", "min": 1, "max": 1000,
     "help": "Closes the entire strategy when combined gross profit reaches this share of its net entry premium. The entry cost screen checks whether this target can cover estimated costs; it does not raise the exit target."},
    {"key": "MAX_BID_ASK_SPREAD_PCT", "group": "Entry filters", "label": "Max bid-ask spread",
     "unit": "% of ask", "kind": "float", "min": 0.1, "max": 100,
     "help": "Skips a trade in paper or live mode if any leg's bid-ask spread is wider than this. The cost screen also requires enough quantity at the best bid and ask."},
    {"key": "VIX_SPIKE_HALT_PCT", "group": "Entry filters", "label": "VIX spike halt",
     "unit": "% above open", "kind": "float", "min": 1, "max": 500,
     "help": "Stops new trades if India VIX climbs this much above its opening level."},
    {"key": "ENABLE_DAY_DIRECTION_FILTER", "group": "Entry filters", "label": "Day direction filter",
     "unit": "", "kind": "choice", "min": None, "max": None,
     "options": [
         {"value": "yes", "label": "Yes (block bull trades on down days, bear trades on up days)"},
         {"value": "no", "label": "No (rely only on regime indicators)"},
     ],
     "help": "Blocks bullish strategies if spot is below yesterday's close or today's open, and bearish strategies if spot is above. Non-directional strategies (iron condor, straddle) are not affected."},
    {"key": "MIN_ENTRY_INTERVAL_MINUTES", "group": "Entry filters", "label": "Min minutes between trades",
     "unit": "minutes", "kind": "int", "min": 0, "max": 360,
     "help": "Minimum time that must elapse after entering a strategy before another strategy can be entered. Set to 60 for 1-hour interval; 0 disables the gap."},
    {"key": "REQUIRE_FLAT_BEFORE_ENTRY", "group": "Entry filters", "label": "Require flat before new trade",
     "unit": "", "kind": "choice", "min": None, "max": None,
     "options": [
         {"value": "yes", "label": "Yes (no overlapping trades; wait for exit)"},
         {"value": "no", "label": "No (allow simultaneous trades up to Max open positions)"},
     ],
     "help": "When Yes, the bot will not open a new strategy while an existing strategy is still running."},
    {"key": "NO_NEW_ENTRY_AFTER", "group": "Entry filters", "label": "No new entries after",
     "unit": "time", "kind": "time", "min": "09:15", "max": "15:30",
     "help": "No new trades at or after this time, on this computer's clock. Must be during market hours."},
]
_SPEC = {s["key"]: s for s in SETTINGS}

_DEFAULTS = {
    "MIN_NET_TARGET_PROFIT_RUPEES": config.MIN_NET_TARGET_PROFIT_RUPEES,
    "ESTIMATED_SLIPPAGE_PCT": config.ESTIMATED_SLIPPAGE_PCT,
    "MIN_SLIPPAGE_POINTS": config.MIN_SLIPPAGE_POINTS,
    "RUN_VOLATILE_STRATEGY": config.RUN_VOLATILE_STRATEGY,
    "ENTRY_REGIME_SOURCE": config.ENTRY_REGIME_SOURCE,
    "INTRADAY_REGIME_MINUTES": config.INTRADAY_REGIME_MINUTES,
    "MAX_DAILY_LOSS_RUPEES": config.MAX_DAILY_LOSS_RUPEES,
    "MAX_DRAWDOWN_PCT": config.MAX_DRAWDOWN_PCT,
    "LOTS_PER_STRATEGY": config.LOTS_PER_STRATEGY,
    "MAX_LOTS_PER_TRADE": config.MAX_LOTS_PER_TRADE,
    "MAX_LOTS_PER_UNDERLYING": config.MAX_LOTS_PER_UNDERLYING,
    "MAX_OPEN_POSITIONS": config.MAX_OPEN_POSITIONS,
    "STOP_LOSS_PCT": config.STOP_LOSS_PCT,
    "TAKE_PROFIT_PCT": config.TAKE_PROFIT_PCT,
    "MAX_BID_ASK_SPREAD_PCT": config.MAX_BID_ASK_SPREAD_PCT,
    "VIX_SPIKE_HALT_PCT": config.VIX_SPIKE_HALT_PCT,
    "ENABLE_DAY_DIRECTION_FILTER": config.ENABLE_DAY_DIRECTION_FILTER,
    "MIN_ENTRY_INTERVAL_MINUTES": config.MIN_ENTRY_INTERVAL_MINUTES,
    "REQUIRE_FLAT_BEFORE_ENTRY": config.REQUIRE_FLAT_BEFORE_ENTRY,
    "NO_NEW_ENTRY_AFTER": config.NO_NEW_ENTRY_AFTER.strftime("%H:%M"),
}

_lock = threading.Lock()          # guards _cache
_update_lock = threading.Lock()   # makes read-modify-write in update() one step
_cache = None
_cache_loaded_at = 0.0


class ValidationError(ValueError):
    """Raised by update() when values are rejected. .errors maps setting key
    to a message, so the dashboard can show every problem at once."""

    def __init__(self, errors):
        self.errors = errors
        super().__init__("; ".join(f"{k}: {m}" for k, m in errors.items()))


def _fmt_num(n):
    return str(int(n)) if float(n).is_integer() else str(n)


def _coerce(spec, raw):
    """Turns a raw value (from JSON, a form, or the file) into the clean
    value for this setting, or raises ValueError with a plain-language
    message."""
    if spec["kind"] == "choice":
        if not isinstance(raw, str) or raw not in {option["value"] for option in spec["options"]}:
            choices = ", ".join(option["value"] for option in spec["options"])
            raise ValueError(f"Select a valid {spec['label'].lower()}: {choices}.")
        return raw
    if spec["kind"] == "time":
        if not isinstance(raw, str):
            raise ValueError("Enter a time as HH:MM.")
        try:
            parsed = datetime.datetime.strptime(raw.strip(), "%H:%M").time()
        except ValueError:
            raise ValueError("Enter a time as HH:MM.")
        lo = datetime.datetime.strptime(spec["min"], "%H:%M").time()
        hi = datetime.datetime.strptime(spec["max"], "%H:%M").time()
        if not lo <= parsed <= hi:
            raise ValueError(f"Must be between {spec['min']} and {spec['max']}, while the market is open.")
        return parsed.strftime("%H:%M")

    if isinstance(raw, bool) or raw is None:
        raise ValueError("Enter a number.")
    try:
        number = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Enter a number.")
    if not math.isfinite(number):
        raise ValueError("Enter a number.")

    if spec["kind"] == "int":
        if number != int(number):
            raise ValueError("Enter a whole number.")
        number = int(number)
    elif number.is_integer():
        number = int(number)  # 5000.0 -> 5000, purely cosmetic

    if not spec["min"] <= number <= spec["max"]:
        raise ValueError(f"Must be between {_fmt_num(spec['min'])} and {_fmt_num(spec['max'])}.")
    return number


def validate(changes):
    """Checks every submitted value. Returns (cleaned, errors) - errors is
    empty when everything is acceptable."""
    cleaned, errors = {}, {}
    for key, raw in changes.items():
        spec = _SPEC.get(key)
        if spec is None:
            errors[key] = "Unknown setting."
            continue
        try:
            cleaned[key] = _coerce(spec, raw)
        except ValueError as e:
            errors[key] = str(e)
    return cleaned, errors


def _write_atomic(values):
    """Temp file + rename, so a reader never sees a half-written file. On
    Windows the rename can fail for a moment if another process has the file
    open, so retry briefly."""
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(values, f, indent=2)
    for attempt in range(6):
        try:
            os.replace(tmp, SETTINGS_FILE)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05)


def _read_from_disk(fallback):
    """fallback = the values to keep for anything that can't be read: the
    limits already in use if there are any, otherwise the config.py defaults."""
    if not os.path.exists(SETTINGS_FILE):
        try:
            _write_atomic(_DEFAULTS)
        except OSError as e:
            logging.error(f"Could not create {SETTINGS_FILE}: {e}")
        return dict(_DEFAULTS)

    try:
        with open(SETTINGS_FILE) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except Exception as e:
        logging.error(f"{SETTINGS_FILE} unreadable ({e}); keeping the risk limits already in use.")
        return dict(fallback)

    values = {}
    for spec in SETTINGS:
        key = spec["key"]
        if key not in data:
            values[key] = _DEFAULTS[key]  # older file missing a newer field
            continue
        try:
            values[key] = _coerce(spec, data[key])
        except ValueError as e:
            logging.error(f"{SETTINGS_FILE} has an invalid {key} ({data[key]!r}: {e}); keeping {fallback[key]!r}.")
            values[key] = fallback[key]
    return values


def _get_all(force=False):
    global _cache, _cache_loaded_at
    now = time.time()
    with _lock:
        if force or _cache is None or (now - _cache_loaded_at) > _REFRESH_INTERVAL_SECONDS:
            previous = _cache
            fresh = _read_from_disk(previous or _DEFAULTS)
            if previous is not None and fresh != previous:
                # In the bot this lands in trades.log, so a change made from
                # the dashboard is visible in the live log when it applies.
                logging.info("Risk settings reloaded: " + ", ".join(
                    f"{k}: {previous.get(k)} -> {fresh[k]}" for k in fresh if previous.get(k) != fresh[k]))
            _cache = fresh
            _cache_loaded_at = now
        return dict(_cache)


def get(key):
    return _get_all()[key]


def get_no_new_entry_after():
    """Returns the configured entry cutoff as a datetime.time object."""
    hh, mm = _get_all()["NO_NEW_ENTRY_AFTER"].split(":")
    return datetime.time(int(hh), int(mm))


def update(changes):
    """Validates and writes new values - called by the dashboard's save
    action. Raises ValidationError (a ValueError) listing every rejected
    field, and writes nothing if any value is invalid. Returns the full
    updated settings dict."""
    global _cache, _cache_loaded_at
    cleaned, errors = validate(changes)
    if errors:
        raise ValidationError(errors)

    with _update_lock:
        current = _get_all(force=True)
        updated = {**current, **cleaned}
        diffs = [(k, current[k], updated[k]) for k in cleaned if current[k] != updated[k]]
        if not diffs:
            return updated

        _write_atomic(updated)
        with _lock:
            _cache = dict(updated)
            _cache_loaded_at = time.time()
        _append_history(diffs)
    return updated


# --- audit trail ---

def _append_history(diffs):
    """diffs: list of (setting, old, new). Best-effort - a failure to write
    the audit line shouldn't undo a change that was already applied."""
    try:
        is_new = not os.path.exists(HISTORY_FILE)
        with open(HISTORY_FILE, "a", newline="") as f:
            writer = csv.writer(f)
            if is_new:
                writer.writerow(HISTORY_FIELDS)
            stamp = datetime.datetime.now().isoformat(timespec="seconds")
            for key, old, new in diffs:
                writer.writerow([stamp, key, old, new])
    except OSError as e:
        logging.error(f"Could not write {HISTORY_FILE}: {e}")


def recent_history(limit=10):
    """Most recent changes first, with friendly labels."""
    try:
        with open(HISTORY_FILE, newline="") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return []
    out = []
    for row in reversed(rows[-limit:]):
        key = row.get("setting", "")
        special_labels = {
            "KILL_SWITCH": "Kill switch",
            "AUTOMATIC_ENTRIES_PAUSED": "Automatic entries pause",
        }
        label = _SPEC[key]["label"] if key in _SPEC else special_labels.get(key, key)
        out.append({
            "timestamp": row.get("timestamp", ""), "label": label,
            "old": row.get("old_value", ""), "new": row.get("new_value", ""),
        })
    return out


# --- for the dashboard ---

def current():
    """All settings as the bot would see them right now (bypasses the cache)."""
    return _get_all(force=True)


def describe():
    """Everything the dashboard needs to draw the form: metadata, the
    config.py default, and the current value for each setting."""
    values = _get_all(force=True)
    fields = ("key", "group", "label", "unit", "kind", "min", "max", "help")
    return [
        {**{f: s[f] for f in fields}, "options": s.get("options", []),
         "default": _DEFAULTS[s["key"]], "value": values[s["key"]]}
        for s in SETTINGS
    ]


# --- kill switch ---
# The same file risk_manager.kill_switch_active() checks. Engaging it stops
# any new trade from being placed; open positions keep being monitored for
# stop-loss and take-profit. It's relative to the working directory, so the
# bot and the dashboard must be started from the same folder.

def kill_switch_active():
    return os.path.exists(config.KILL_SWITCH_FILE)


def set_kill_switch(active):
    """Returns True if the state actually changed."""
    was = kill_switch_active()
    if active == was:
        return False
    if active:
        open(config.KILL_SWITCH_FILE, "w").close()
    else:
        try:
            os.remove(config.KILL_SWITCH_FILE)
        except FileNotFoundError:
            pass
    _append_history([("KILL_SWITCH", "on" if was else "off", "on" if active else "off")])
    return True


def automatic_entries_paused():
    """Whether scheduled automatic entries are paused; manual entries are unaffected."""
    return os.path.exists(config.AUTO_ENTRIES_PAUSED_FILE)


def broker_reconciliation_state():
    """Return the latest broker check, treating missing or stale data as unsafe."""
    if config.MODE != "live":
        return {"status": "not-applicable", "message": "Broker reconciliation is only required in live mode."}
    try:
        with open(config.BROKER_RECONCILIATION_FILE) as f:
            data = json.load(f)
        checked_at = datetime.datetime.fromisoformat(data["checked_at"])
        if checked_at.tzinfo is None:
            raise ValueError("reconciliation timestamp has no timezone")
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"status": "unavailable", "message": f"Broker reconciliation unavailable: {error}"}

    age = (datetime.datetime.now(config.MARKET_TIMEZONE) -
           checked_at.astimezone(config.MARKET_TIMEZONE)).total_seconds()
    if age < 0 or age > config.BROKER_RECONCILIATION_MAX_AGE_SECONDS:
        return {
            **data,
            "status": "stale",
            "message": "Broker reconciliation is stale; waiting for a fresh broker check.",
        }
    return data


def automatic_entries_effectively_paused():
    """Includes a fail-closed block whenever live broker state is unverified."""
    if automatic_entries_paused():
        return True
    return config.MODE == "live" and broker_reconciliation_state().get("status") != "matched"


def set_automatic_entries_paused(paused):
    """Returns True if the pause state actually changed."""
    was = automatic_entries_paused()
    if paused == was:
        return False
    if paused:
        open(config.AUTO_ENTRIES_PAUSED_FILE, "w").close()
    else:
        try:
            os.remove(config.AUTO_ENTRIES_PAUSED_FILE)
        except FileNotFoundError:
            pass
    _append_history([
        ("AUTOMATIC_ENTRIES_PAUSED", "on" if was else "off", "on" if paused else "off")
    ])
    return True
