"""
Persistent record of custom-strategy runs: entry time, index level at entry,
strikes, stop-loss plan and (once closed) exit time, reason and realised P&L.

The dashboard chart reads this file to draw entry/exit markers. Writes are
atomic (temp file + rename) and serialised, because the dashboard request
thread records entries while the position-monitor thread records exits.
"""
import json
import logging
import os
import threading

RUNS_FILE = "custom_runs.json"
MAX_RUNS_KEPT = 200

_lock = threading.Lock()


def _read():
    if not os.path.exists(RUNS_FILE):
        return []
    try:
        with open(RUNS_FILE) as f:
            runs = json.load(f)
        return runs if isinstance(runs, list) else []
    except (OSError, ValueError) as error:
        logging.error("Could not read %s: %s", RUNS_FILE, error)
        return []


def _write(runs):
    tmp = f"{RUNS_FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(runs[-MAX_RUNS_KEPT:], f)
    os.replace(tmp, RUNS_FILE)


def list_runs():
    with _lock:
        return _read()


def add_run(run):
    with _lock:
        runs = _read()
        runs.append(run)
        _write(runs)


def update_run(run_id, **fields):
    with _lock:
        runs = _read()
        for run in runs:
            if run.get("id") == run_id:
                run.update(fields)
                _write(runs)
                return True
    return False


def close_run(run_id, summary):
    """Callback target for PositionMonitor: mark a run closed."""
    return update_run(
        run_id,
        status="closed",
        exit_ts=summary.get("exit_ts"),
        exit_reason=summary.get("exit_reason"),
        realized_pnl=summary.get("realized_pnl"),
    )
