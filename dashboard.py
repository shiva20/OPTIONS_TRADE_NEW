"""
Local dashboard for the trading bot - trades, logs, live positions, and the
live option chain, viewable at http://localhost:5001 while testing.

Normally started by main.py in the same process as the background trading
worker. It reads the files the bot writes for status, and shares the active
position monitor in-process for explicitly requested strategy exits. When
there is no active monitor, manual exits are unavailable.

The one thing this needs its own Kite session for is the live option chain,
since that's live market data the bot doesn't otherwise expose to a file.

Built on FastAPI + uvicorn (an ASGI server - FastAPI has no built-in dev
server the way Flask does, so uvicorn.run() is how this actually starts
listening).
"""
import csv
import datetime
import json
import os
import secrets
import threading
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, StrictBool

import config
import custom_analytics
import custom_runs
import custom_strategies
import risk_settings
from alerts import dashboard_alerts_after
from data_feed import get_spot_price, get_nearest_expiry, get_option_chain

app = FastAPI()
templates = Jinja2Templates(directory="templates")

TRADES_FILE = "trades.csv"
LOG_FILE = "trades.log"
POSITIONS_FILE = "positions_snapshot.json"
STATUS_FILE = "bot_status.json"

# Established once at startup, reused across requests. None if unavailable -
# every route that needs it checks for this rather than assuming it worked,
# so the rest of the dashboard (trades/logs/positions) still works without it.
_kite = None
_monitor = None
_monitor_lock = threading.Lock()
_exit_token = secrets.token_urlsafe(32)


def set_kite_session(kite):
    """Share the session established by main.py with the dashboard."""
    global _kite
    _kite = kite


def set_position_monitor(monitor):
    global _monitor
    with _monitor_lock:
        _monitor = monitor


def clear_position_monitor(monitor):
    global _monitor
    with _monitor_lock:
        if _monitor is monitor:
            _monitor = None


class RiskSettingsUpdate(BaseModel):
    values: dict[str, object]


class KillSwitchUpdate(BaseModel):
    active: StrictBool


class AutomaticEntryPauseUpdate(BaseModel):
    paused: StrictBool


class CustomRunRequest(BaseModel):
    strategy: str
    underlying: str
    lots: int | None = None
    wing_points: float | None = None
    stop_loss_pct: float | None = None
    stop_loss_rupees: float | None = None
    mode: str | None = None
    confirm_live: bool | None = None


def _try_connect_kite():
    global _kite
    try:
        from auth import get_kite_session
        _kite = get_kite_session()
        print("Dashboard: Kite session ready - live option chain available.")
    except Exception as e:
        _kite = None
        print(f"Dashboard: no Kite session available ({e}). "
              f"Trades/logs/positions still work; option chain will not. "
              f"Log in via main.py first, then restart the dashboard, to enable it.")


@app.get("/")
def index(request: Request):
    underlyings = list(config.UNDERLYINGS.keys())
    return templates.TemplateResponse(request, "dashboard.html", {
        "underlyings_json": json.dumps(underlyings),
        "exit_token_json": json.dumps(_exit_token),
        "custom_config_json": json.dumps(_custom_config()),
    })


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
def dashboard_icon():
    # Browsers request these automatically even when the dashboard does not
    # provide branded artwork. An empty successful response avoids noisy 404s.
    return Response(status_code=204)


@app.get("/api/status")
def api_status():
    if not os.path.exists(STATUS_FILE):
        return {"available": False}
    with open(STATUS_FILE) as f:
        data = json.load(f)
    data["available"] = True
    with _monitor_lock:
        monitor = _monitor
    if monitor is not None:
        # The status file is rewritten only by the entry loop (up to every 5
        # minutes), but exits - including custom runs - update the risk
        # manager the moment they fill. Read the live totals instead.
        risk = monitor.risk_manager
        with risk.lock:
            data["daily_pnl"] = risk.daily_pnl
            data["open_positions"] = risk.open_positions
    elif _snapshot_is_from_earlier_day(data.get("updated_at")):
        # A leftover file from a previous session must not be shown as today's P&L.
        data["daily_pnl"] = None
        data["open_positions"] = None
    return data


def _snapshot_is_from_earlier_day(updated_at):
    try:
        stamp = datetime.datetime.fromisoformat(updated_at)
    except (TypeError, ValueError):
        return True
    today = datetime.datetime.now(config.MARKET_TIMEZONE).date()
    return stamp.astimezone(config.MARKET_TIMEZONE).date() != today


@app.get("/api/positions")
def api_positions():
    with _monitor_lock:
        monitor = _monitor
    states = monitor.strategy_exit_states() if monitor else {}
    if not os.path.exists(POSITIONS_FILE):
        return {"available": False, "positions": [], "total_unrealised": None,
                "exit_controls_available": bool(monitor), "strategy_states": states}
    with open(POSITIONS_FILE) as f:
        data = json.load(f)
    data["available"] = True
    data["exit_controls_available"] = bool(monitor)
    data["strategy_states"] = states
    unrealised = [pos.get("unrealised") for pos in data["positions"]]
    data["total_unrealised"] = (
        sum(unrealised) if all(value is not None for value in unrealised) else None
    )
    return data


@app.get("/api/broker-reconciliation")
def api_broker_reconciliation():
    if not os.path.exists(config.BROKER_RECONCILIATION_FILE):
        return {
            "status": "unavailable" if config.MODE == "live" else "not-applicable",
            "mode": config.MODE,
            "message": "Broker reconciliation has not run yet.",
            "broker_positions": [],
            "open_orders": [],
            "mismatches": [],
            "automatic_entries_paused": risk_settings.automatic_entries_effectively_paused(),
        }
    try:
        with open(config.BROKER_RECONCILIATION_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError) as error:
        return {
            "status": "unavailable",
            "mode": config.MODE,
            "message": f"Could not read broker reconciliation snapshot: {error}",
            "broker_positions": [],
            "open_orders": [],
            "mismatches": [],
            "automatic_entries_paused": risk_settings.automatic_entries_effectively_paused(),
        }
    data["automatic_entries_paused"] = risk_settings.automatic_entries_effectively_paused()
    if config.MODE == "live":
        data = risk_settings.broker_reconciliation_state()
        data["automatic_entries_paused"] = risk_settings.automatic_entries_effectively_paused()
    return data


@app.post("/api/strategies/{strategy_id}/exit")
def api_exit_strategy(strategy_id: str, x_exit_token: str = Header(default="")):
    if not secrets.compare_digest(x_exit_token, _exit_token):
        return JSONResponse({"status": "forbidden", "message": "Invalid exit token. Reload the dashboard."}, status_code=403)
    with _monitor_lock:
        monitor = _monitor
    if monitor is None:
        return JSONResponse({"status": "unavailable", "message": "No active position monitor. Check positions and broker manually."}, status_code=503)
    result = monitor.request_manual_exit(strategy_id)
    if result == "not_found":
        return JSONResponse({"status": result, "message": "Strategy is no longer open or is not managed by this bot."}, status_code=404)
    if result == "unavailable":
        return JSONResponse({"status": result, "message": "Exit could not be started. Check positions and broker immediately."}, status_code=503)
    return JSONResponse({
        "status": result,
        "message": "Exit requested; monitor the remaining legs and broker orders until fully closed.",
    }, status_code=202)

def _custom_config():
    return {
        "strategies": custom_strategies.strategy_catalog(),
        "default_stop_loss_pct": config.CUSTOM_STOP_LOSS_PCT_OF_CREDIT,
        "default_stop_loss_rupees": config.CUSTOM_STOP_LOSS_RUPEES,
        "max_stop_loss_pct": config.CUSTOM_STOP_LOSS_MAX_PCT_OF_CREDIT,
        "max_stop_loss_rupees": config.CUSTOM_STOP_LOSS_MAX_RUPEES,
        "default_interval": config.CUSTOM_CHART_INTERVAL,
        "intervals": list(custom_analytics.INTERVAL_MINUTES),
        "high_volume_multiple": config.CUSTOM_HIGH_VOLUME_MULTIPLE,
        "default_mode": config.CUSTOM_DEFAULT_MODE,
        "bot_mode": config.MODE,
        "dynamic_max_shifts": config.DYN_STRADDLE_MAX_SHIFTS,
    }


@app.get("/api/custom/strategies")
def api_custom_strategies():
    return _custom_config()


@app.get("/api/custom/runs")
def api_custom_runs():
    runs = custom_runs.list_runs()
    runs.sort(key=lambda run: run.get("entry_ts") or 0, reverse=True)
    return {"runs": runs[:50]}


@app.post("/api/custom/run")
def api_custom_run(payload: CustomRunRequest, x_exit_token: str = Header(default="")):
    if not secrets.compare_digest(x_exit_token, _exit_token):
        return JSONResponse({"status": "forbidden", "message": "Invalid token. Reload the dashboard."}, status_code=403)
    with _monitor_lock:
        monitor = _monitor
    if monitor is None or _kite is None:
        return JSONResponse({
            "status": "unavailable",
            "message": "No active position monitor/Kite session. Custom strategies can only be run while the bot is live during market hours.",
        }, status_code=503)
    try:
        run = custom_strategies.launch(_kite, monitor, payload.model_dump(exclude_none=True))
    except custom_strategies.CustomRunError as error:
        return JSONResponse({"status": "rejected", "message": str(error)}, status_code=error.status_code)
    except Exception as error:
        return JSONResponse({"status": "error", "message": f"Run failed: {error}. Check positions and broker."}, status_code=500)
    return JSONResponse({"status": "placed", "run": run}, status_code=201)


@app.get("/api/custom/view/{underlying}")
def api_custom_view(underlying: str, interval: str = "", lots: int = 1, wing_points: float | None = None,
                    strategy: str = "iron_butterfly"):
    if _kite is None:
        return {"available": False, "message": "No Kite session. Run main.py to log in first, then restart the dashboard."}
    if underlying not in config.UNDERLYINGS:
        return JSONResponse({"available": False, "message": f"Unknown underlying: {underlying}"}, status_code=404)
    if strategy not in custom_strategies.CUSTOM_STRATEGIES:
        return JSONResponse({"available": False, "message": f"Unknown custom strategy: {strategy}"}, status_code=404)
    interval = interval or config.CUSTOM_CHART_INTERVAL
    if interval not in custom_analytics.INTERVAL_MINUTES:
        return JSONResponse({"available": False, "message": f"Unsupported interval: {interval}"}, status_code=400)
    runs = custom_runs.list_runs()
    open_run = next(
        (run for run in sorted(runs, key=lambda r: r.get("entry_ts") or 0, reverse=True)
         if run.get("underlying") == underlying and run.get("status") == "open"),
        None,
    )
    try:
        with _monitor_lock:
            monitor = _monitor
        return custom_analytics.build_view(
            _kite, underlying, interval, open_run, runs,
            custom_strategies.CUSTOM_STRATEGIES[strategy]["builder"], max(1, lots), wing_points,
            datetime.datetime.now(config.MARKET_TIMEZONE), monitor=monitor,
        ) | {"open_run": open_run}
    except Exception as error:
        return {"available": False, "message": f"Could not build view: {error}"}


@app.get("/api/trades")
def api_trades():
    if not os.path.exists(TRADES_FILE):
        return {"trades": []}
    with open(TRADES_FILE, newline="") as f:
        rows = list(csv.DictReader(f))
    rows.reverse()  # most recent first
    return {"trades": rows[:100]}


@app.get("/api/logs")
def api_logs():
    if not os.path.exists(LOG_FILE):
        return {"lines": []}
    with open(LOG_FILE) as f:
        lines = f.readlines()[-200:]
    return {"lines": [line.rstrip() for line in lines]}


@app.get("/api/alerts")
def api_alerts(after: int = 0):
    return dashboard_alerts_after(max(after, 0))


@app.get("/api/risk-settings")
def api_risk_settings():
    return {
        "settings": risk_settings.describe(),
        "history": risk_settings.recent_history(),
        "kill_switch": risk_settings.kill_switch_active(),
        "automatic_entries_paused": risk_settings.automatic_entries_effectively_paused(),
    }


@app.post("/api/risk-settings")
def api_update_risk_settings(payload: RiskSettingsUpdate):
    before = risk_settings.current()
    try:
        after = risk_settings.update(payload.values)
    except risk_settings.ValidationError as e:
        return JSONResponse(
            {"saved": False, "errors": e.errors, "changes": []},
            status_code=400,
        )

    labels = {
        setting["key"]: setting["label"]
        for setting in risk_settings.SETTINGS
    }
    changes = [
        {
            "key": key,
            "label": labels.get(key, key),
            "old": before.get(key),
            "new": after.get(key),
        }
        for key in payload.values
        if before.get(key) != after.get(key)
    ]
    return {"saved": True, "errors": {}, "changes": changes}


@app.get("/api/kill-switch")
def api_kill_switch():
    return {"active": risk_settings.kill_switch_active()}


@app.post("/api/kill-switch")
def api_update_kill_switch(payload: KillSwitchUpdate):
    changed = risk_settings.set_kill_switch(payload.active)
    return {
        "active": risk_settings.kill_switch_active(),
        "changed": changed,
    }


@app.get("/api/automatic-entry-pause")
def api_automatic_entry_pause():
    return {"paused": risk_settings.automatic_entries_effectively_paused()}


@app.post("/api/automatic-entry-pause")
def api_update_automatic_entry_pause(payload: AutomaticEntryPauseUpdate):
    if (
        not payload.paused
        and config.MODE == "live"
        and risk_settings.broker_reconciliation_state().get("status") != "matched"
    ):
        return JSONResponse(
            {
                "paused": True,
                "changed": False,
                "message": "Kite reconciliation must be fresh and matched before resuming automatic entries.",
            },
            status_code=409,
        )
    changed = risk_settings.set_automatic_entries_paused(payload.paused)
    return {
        "paused": risk_settings.automatic_entries_effectively_paused(),
        "changed": changed,
    }


@app.get("/api/option-chain/{underlying}")
def api_option_chain(underlying: str):
    if _kite is None:
        return {
            "available": False,
            "message": "No Kite session. Run main.py to log in first, then restart the dashboard.",
        }
    if underlying not in config.UNDERLYINGS:
        return JSONResponse(
            {"available": False, "message": f"Unknown underlying: {underlying}"},
            status_code=404,
        )

    try:
        spot = get_spot_price(_kite, underlying)
        expiry = get_nearest_expiry(_kite, underlying)
        chain = get_option_chain(_kite, underlying, expiry)

        strikes = sorted({inst["strike"] for inst in chain})
        atm = min(strikes, key=lambda s: abs(s - spot))
        atm_index = strikes.index(atm)
        # A window of strikes around spot rather than the whole chain - both
        # for a readable table and to keep the batched quote() call small.
        window = strikes[max(0, atm_index - 15): atm_index + 16]

        symbol_by_strike = {}
        for inst in chain:
            if inst["strike"] in window:
                symbol_by_strike.setdefault(inst["strike"], {})[inst["instrument_type"]] = inst["tradingsymbol"]

        exchange = config.UNDERLYINGS[underlying]["option_exchange"]
        quote_symbols = [f"{exchange}:{sym}" for strikes_dict in symbol_by_strike.values() for sym in strikes_dict.values()]
        quotes = _kite.quote(quote_symbols) if quote_symbols else {}

        rows = []
        for strike in window:
            leg = symbol_by_strike.get(strike, {})
            ce_symbol, pe_symbol = leg.get("CE"), leg.get("PE")
            ce_ltp = quotes.get(f"{exchange}:{ce_symbol}", {}).get("last_price") if ce_symbol else None
            pe_ltp = quotes.get(f"{exchange}:{pe_symbol}", {}).get("last_price") if pe_symbol else None
            rows.append({
                "strike": strike, "is_atm": strike == atm,
                "ce_symbol": ce_symbol, "ce_ltp": ce_ltp,
                "pe_symbol": pe_symbol, "pe_ltp": pe_ltp,
            })

        return {
            "available": True, "underlying": underlying, "spot": spot,
            "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry),
            "rows": rows,
        }
    except Exception as e:
        return {"available": False, "message": f"Option chain fetch failed: {e}"}


if __name__ == "__main__":
    import uvicorn
    _try_connect_kite()
    uvicorn.run(app, host="127.0.0.1", port=config.DASHBOARD_PORT)
