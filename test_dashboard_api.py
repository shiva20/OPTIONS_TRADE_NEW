import datetime
import json
import os
import tempfile
import unittest
from unittest.mock import mock_open, patch

from pydantic import ValidationError

import config
import dashboard
import risk_settings
from alerts import publish_dashboard_alert


class DashboardPositionsApiTests(unittest.TestCase):
    def test_dashboard_returns_stop_alerts_after_the_requested_id(self):
        before = dashboard.api_alerts()["latest_id"]
        publish_dashboard_alert(
            "Buy to close NIFTY option; no order placed.",
            action="BUY TO CLOSE",
            symbol="NIFTY25000CE",
        )

        response = dashboard.api_alerts(after=before)

        self.assertEqual(len(response["alerts"]), 1)
        self.assertEqual(response["alerts"][0]["action"], "BUY TO CLOSE")
        self.assertEqual(response["alerts"][0]["symbol"], "NIFTY25000CE")
        self.assertGreater(response["latest_id"], before)

    def test_manual_exit_rejects_invalid_token_and_unavailable_monitor(self):
        monitor = unittest.mock.Mock()
        with patch.object(dashboard, "_monitor", monitor):
            response = dashboard.api_exit_strategy("strategy-1", x_exit_token="invalid")
        self.assertEqual(response.status_code, 403)
        monitor.request_manual_exit.assert_not_called()
        with patch.object(dashboard, "_monitor", None):
            response = dashboard.api_exit_strategy("strategy-1", x_exit_token=dashboard._exit_token)
        self.assertEqual(response.status_code, 503)

    def test_manual_exit_returns_accepted_pending_or_not_found(self):
        monitor = unittest.mock.Mock()
        with patch.object(dashboard, "_monitor", monitor):
            for result, status in (("accepted", 202), ("pending", 202), ("not_found", 404), ("unavailable", 503)):
                with self.subTest(result=result):
                    monitor.request_manual_exit.return_value = result
                    response = dashboard.api_exit_strategy("strategy-1", x_exit_token=dashboard._exit_token)
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(json.loads(response.body)["status"], result)
            self.assertEqual(monitor.request_manual_exit.call_count, 4)

    def test_old_monitor_cannot_clear_replacement(self):
        old, new = object(), object()
        with patch.object(dashboard, "_monitor", None):
            dashboard.set_position_monitor(old)
            dashboard.set_position_monitor(new)
            dashboard.clear_position_monitor(old)
            self.assertIs(dashboard._monitor, new)
            dashboard.clear_position_monitor(new)
            self.assertIsNone(dashboard._monitor)

    def test_total_covers_all_open_legs_and_strategies(self):
        snapshot = {
            "updated_at": "2026-11-04T15:00:00+05:30",
            "positions": [
                {"strategy_id": "one", "unrealised": 125.5},
                {"strategy_id": "one", "unrealised": -25},
                {"strategy_id": "two", "unrealised": -200},
            ],
        }
        with (
            patch("dashboard.os.path.exists", return_value=True),
            patch("builtins.open", mock_open(read_data=json.dumps(snapshot))),
        ):
            response = dashboard.api_positions()

        self.assertEqual(response["total_unrealised"], -99.5)
        self.assertEqual(response["positions"], snapshot["positions"])
        self.assertEqual(response["updated_at"], snapshot["updated_at"])

    def test_total_changes_with_prices_and_returns_zero_when_flat(self):
        for values, expected in [
            ([20, -10], 10),
            ([5, -30], -25),
            ([0, 0], 0),
            ([], 0),
            ([20, None], None),
        ]:
            with self.subTest(values=values):
                snapshot = {"positions": [{"unrealised": v} for v in values]}
                with (
                    patch("dashboard.os.path.exists", return_value=True),
                    patch("builtins.open", mock_open(read_data=json.dumps(snapshot))),
                ):
                    response = dashboard.api_positions()
                self.assertEqual(response["total_unrealised"], expected)
                self.assertTrue(response["available"])

    def test_missing_snapshot_is_not_reported_as_zero(self):
        with patch("dashboard.os.path.exists", return_value=False):
            response = dashboard.api_positions()
        self.assertFalse(response["available"])
        self.assertIsNone(response["total_unrealised"])


class DashboardRiskApiTests(unittest.TestCase):
    def test_trade_economics_settings_validate_persist_and_default(self):
        updates = {
            "MIN_NET_TARGET_PROFIT_RUPEES": "200",
            "ESTIMATED_SLIPPAGE_PCT": "0.75",
            "MIN_SLIPPAGE_POINTS": "0.1",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(risk_settings, "SETTINGS_FILE", os.path.join(directory, "settings.json")),
            patch.object(risk_settings, "HISTORY_FILE", os.path.join(directory, "history.csv")),
            patch.object(risk_settings, "_cache", None),
            patch.object(risk_settings, "_cache_loaded_at", 0),
        ):
            self.assertEqual(risk_settings.current()["MIN_NET_TARGET_PROFIT_RUPEES"], 200)
            self.assertTrue(dashboard.api_update_risk_settings(
                dashboard.RiskSettingsUpdate(values=updates),
            )["saved"])
            for key, raw in updates.items():
                setting = next(s for s in risk_settings.describe() if s["key"] == key)
                self.assertEqual(setting["value"], float(raw))
            for key in updates:
                for bad in (-1, float("nan"), float("inf"), True, None):
                    _, errors = risk_settings.validate({key: bad})
                    self.assertIn(key, errors)

    def test_volatile_option_validation_and_safe_default(self):
        for value in ("yes", "no"):
            cleaned, errors = risk_settings.validate({"RUN_VOLATILE_STRATEGY": value})
            self.assertEqual(cleaned, {"RUN_VOLATILE_STRATEGY": value})
            self.assertEqual(errors, {})
        for value in (True, False, None, "true", "", 1):
            _, errors = risk_settings.validate({"RUN_VOLATILE_STRATEGY": value})
            self.assertIn("RUN_VOLATILE_STRATEGY", errors)
        with (
            patch("risk_settings.os.path.exists", return_value=True),
            patch("builtins.open", mock_open(read_data="{}")),
        ):
            values = risk_settings._read_from_disk(risk_settings._DEFAULTS)
        self.assertEqual(values["RUN_VOLATILE_STRATEGY"], "no")

    def test_volatile_option_is_saved_and_exposed_to_dashboard(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(risk_settings, "SETTINGS_FILE", os.path.join(directory, "settings.json")),
            patch.object(risk_settings, "HISTORY_FILE", os.path.join(directory, "history.csv")),
            patch.object(risk_settings, "_cache", None),
            patch.object(risk_settings, "_cache_loaded_at", 0),
        ):
            for value in ("yes", "no"):
                response = dashboard.api_update_risk_settings(
                    dashboard.RiskSettingsUpdate(values={"RUN_VOLATILE_STRATEGY": value})
                )
                self.assertTrue(response["saved"])
                with open(risk_settings.SETTINGS_FILE) as file:
                    self.assertEqual(json.load(file)["RUN_VOLATILE_STRATEGY"], value)
                setting = next(
                    s for s in risk_settings.describe() if s["key"] == "RUN_VOLATILE_STRATEGY"
                )
                self.assertEqual(setting["value"], value)
                self.assertEqual([o["value"] for o in setting["options"]], ["no", "yes"])
            self.assertEqual(len(risk_settings.recent_history()), 2)

    def test_regime_source_accepts_only_supported_choices(self):
        for source in ("daily", "15minute", "both"):
            cleaned, errors = risk_settings.validate({"ENTRY_REGIME_SOURCE": source})
            self.assertEqual(cleaned, {"ENTRY_REGIME_SOURCE": source})
            self.assertEqual(errors, {})
        for source in ("none", "", True, 1, None):
            _, errors = risk_settings.validate({"ENTRY_REGIME_SOURCE": source})
            self.assertIn("ENTRY_REGIME_SOURCE", errors)

    def test_regime_source_defaults_for_older_settings_files(self):
        with (
            patch("risk_settings.os.path.exists", return_value=True),
            patch("builtins.open", mock_open(read_data="{}")),
        ):
            values = risk_settings._read_from_disk(risk_settings._DEFAULTS)
        self.assertEqual(values["ENTRY_REGIME_SOURCE"], "both")

    def test_regime_source_is_saved_and_reloaded(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(risk_settings, "SETTINGS_FILE", os.path.join(directory, "settings.json")),
            patch.object(risk_settings, "HISTORY_FILE", os.path.join(directory, "history.csv")),
            patch.object(risk_settings, "_cache", None),
            patch.object(risk_settings, "_cache_loaded_at", 0),
        ):
            for source in ("daily", "15minute", "both"):
                response = dashboard.api_update_risk_settings(
                    dashboard.RiskSettingsUpdate(values={"ENTRY_REGIME_SOURCE": source})
                )
                self.assertTrue(response["saved"])
                self.assertEqual(risk_settings.current()["ENTRY_REGIME_SOURCE"], source)
                with open(risk_settings.SETTINGS_FILE) as file:
                    self.assertEqual(json.load(file)["ENTRY_REGIME_SOURCE"], source)

    def test_main_process_can_share_kite_session(self):
        session = object()

        dashboard.set_kite_session(session)

        self.assertIs(dashboard._kite, session)

    def test_browser_icon_requests_are_handled(self):
        response = dashboard.dashboard_icon()

        self.assertEqual(response.status_code, 204)

    def test_get_risk_settings_returns_panel_payload(self):
        settings = [{"key": "MAX_OPEN_POSITIONS", "label": "Max open positions"}]
        history = [{"label": "Max open positions", "old": "1", "new": "2"}]
        with (
            patch.object(dashboard.risk_settings, "describe", return_value=settings),
            patch.object(dashboard.risk_settings, "recent_history", return_value=history),
            patch.object(dashboard.risk_settings, "kill_switch_active", return_value=True),
            patch.object(dashboard.risk_settings, "automatic_entries_effectively_paused", return_value=True),
        ):
            response = dashboard.api_risk_settings()

        self.assertEqual(response, {
            "settings": settings,
            "history": history,
            "kill_switch": True,
            "automatic_entries_paused": True,
        })

    def test_update_risk_settings_returns_changes(self):
        with (
            patch.object(
                dashboard.risk_settings,
                "current",
                return_value={"MAX_OPEN_POSITIONS": 1},
            ),
            patch.object(
                dashboard.risk_settings,
                "update",
                return_value={"MAX_OPEN_POSITIONS": 2},
            ),
        ):
            response = dashboard.api_update_risk_settings(
                dashboard.RiskSettingsUpdate(
                    values={"MAX_OPEN_POSITIONS": "2"},
                )
            )

        body = response
        self.assertTrue(body["saved"])
        self.assertEqual(body["changes"][0], {
            "key": "MAX_OPEN_POSITIONS",
            "label": "Max open positions",
            "old": 1,
            "new": 2,
        })

    def test_validation_errors_are_returned_per_field(self):
        error = risk_settings.ValidationError({
            "MAX_OPEN_POSITIONS": "Enter a whole number.",
        })
        with (
            patch.object(
                dashboard.risk_settings,
                "current",
                return_value={"MAX_OPEN_POSITIONS": 1},
            ),
            patch.object(dashboard.risk_settings, "update", side_effect=error),
        ):
            response = dashboard.api_update_risk_settings(
                dashboard.RiskSettingsUpdate(
                    values={"MAX_OPEN_POSITIONS": "1.5"},
                )
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.body)["errors"]["MAX_OPEN_POSITIONS"],
            "Enter a whole number.",
        )

    def test_kill_switch_get_and_update(self):
        with patch.object(
            dashboard.risk_settings,
            "kill_switch_active",
            side_effect=[False, True],
        ):
            get_response = dashboard.api_kill_switch()
            with patch.object(
                dashboard.risk_settings,
                "set_kill_switch",
                return_value=True,
            ) as set_switch:
                post_response = dashboard.api_update_kill_switch(
                    dashboard.KillSwitchUpdate(active=True)
                )

        self.assertEqual(get_response, {"active": False})
        self.assertEqual(post_response, {"active": True, "changed": True})
        set_switch.assert_called_once_with(True)

    def test_kill_switch_rejects_non_boolean_values(self):
        with self.assertRaises(ValidationError):
            dashboard.KillSwitchUpdate(active="true")

    def test_automatic_entry_pause_get_and_update(self):
        with patch.object(
            dashboard.risk_settings,
            "automatic_entries_effectively_paused",
            side_effect=[False, True],
        ):
            get_response = dashboard.api_automatic_entry_pause()
            with patch.object(
                dashboard.risk_settings,
                "set_automatic_entries_paused",
                return_value=True,
            ) as set_pause:
                post_response = dashboard.api_update_automatic_entry_pause(
                    dashboard.AutomaticEntryPauseUpdate(paused=True)
                )

        self.assertEqual(get_response, {"paused": False})
        self.assertEqual(post_response, {"paused": True, "changed": True})
        set_pause.assert_called_once_with(True)

    def test_automatic_entry_pause_rejects_non_boolean_values(self):
        with self.assertRaises(ValidationError):
            dashboard.AutomaticEntryPauseUpdate(paused="true")

    def test_live_pause_cannot_be_cleared_until_reconciliation_matches(self):
        with (
            patch.object(config, "MODE", "live"),
            patch.object(
                dashboard.risk_settings,
                "broker_reconciliation_state",
                return_value={"status": "mismatch"},
            ),
            patch.object(dashboard.risk_settings, "set_automatic_entries_paused") as set_pause,
        ):
            response = dashboard.api_update_automatic_entry_pause(
                dashboard.AutomaticEntryPauseUpdate(paused=False)
            )

        self.assertEqual(response.status_code, 409)
        self.assertTrue(json.loads(response.body)["paused"])
        set_pause.assert_not_called()

    def test_automatic_entry_pause_persists_and_records_changes(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(config, "AUTO_ENTRIES_PAUSED_FILE", os.path.join(directory, "paused")),
            patch.object(risk_settings, "HISTORY_FILE", os.path.join(directory, "history.csv")),
        ):
            self.assertFalse(risk_settings.automatic_entries_paused())
            self.assertTrue(risk_settings.set_automatic_entries_paused(True))
            self.assertTrue(risk_settings.automatic_entries_paused())
            self.assertFalse(risk_settings.set_automatic_entries_paused(True))
            self.assertTrue(risk_settings.set_automatic_entries_paused(False))
            self.assertFalse(risk_settings.automatic_entries_paused())

            history = risk_settings.recent_history()

        self.assertEqual([row["label"] for row in history], [
            "Automatic entries pause", "Automatic entries pause",
        ])

    def test_broker_reconciliation_returns_saved_snapshot(self):
        snapshot = {
            "status": "mismatch",
            "mismatches": [{"symbol": "NIFTY-CE", "expected_quantity": -65, "broker_quantity": 0}],
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(config, "BROKER_RECONCILIATION_FILE", os.path.join(directory, "reconciliation.json")),
            patch.object(dashboard.risk_settings, "automatic_entries_effectively_paused", return_value=True),
        ):
            with open(config.BROKER_RECONCILIATION_FILE, "w") as file:
                json.dump(snapshot, file)
            response = dashboard.api_broker_reconciliation()

        self.assertEqual(response["status"], "mismatch")
        self.assertEqual(response["mismatches"], snapshot["mismatches"])
        self.assertTrue(response["automatic_entries_paused"])

    def test_live_broker_reconciliation_must_be_fresh(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(config, "MODE", "live"),
            patch.object(config, "BROKER_RECONCILIATION_FILE", os.path.join(directory, "reconciliation.json")),
            patch.object(config, "AUTO_ENTRIES_PAUSED_FILE", os.path.join(directory, "pause")),
        ):
            fresh = {
                "status": "matched",
                "checked_at": datetime.datetime.now(config.MARKET_TIMEZONE).isoformat(),
            }
            with open(config.BROKER_RECONCILIATION_FILE, "w") as file:
                json.dump(fresh, file)
            self.assertEqual(risk_settings.broker_reconciliation_state()["status"], "matched")
            self.assertFalse(risk_settings.automatic_entries_effectively_paused())

            stale = {
                "status": "matched",
                "recent_orders": [{"order_id": "order-1", "status": "COMPLETE"}],
                "checked_at": (
                    datetime.datetime.now(config.MARKET_TIMEZONE)
                    - datetime.timedelta(seconds=config.BROKER_RECONCILIATION_MAX_AGE_SECONDS + 1)
                ).isoformat(),
            }
            with open(config.BROKER_RECONCILIATION_FILE, "w") as file:
                json.dump(stale, file)
            state = risk_settings.broker_reconciliation_state()
            self.assertEqual(state["status"], "stale")
            self.assertEqual(state["recent_orders"], stale["recent_orders"])
            self.assertTrue(risk_settings.automatic_entries_effectively_paused())

    def test_entry_interval_and_flat_settings_validation_and_persistence(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(risk_settings, "SETTINGS_FILE", os.path.join(directory, "settings.json")),
            patch.object(risk_settings, "HISTORY_FILE", os.path.join(directory, "history.csv")),
            patch.object(risk_settings, "_cache", None),
            patch.object(risk_settings, "_cache_loaded_at", 0),
        ):
            updates = {
                "MIN_ENTRY_INTERVAL_MINUTES": "60",
                "REQUIRE_FLAT_BEFORE_ENTRY": "yes",
            }
            response = dashboard.api_update_risk_settings(
                dashboard.RiskSettingsUpdate(values=updates)
            )
            self.assertTrue(response["saved"])

            cleaned, errors = risk_settings.validate({"MIN_ENTRY_INTERVAL_MINUTES": -5})
            self.assertIn("MIN_ENTRY_INTERVAL_MINUTES", errors)

            cleaned, errors = risk_settings.validate({"REQUIRE_FLAT_BEFORE_ENTRY": "invalid"})
            self.assertIn("REQUIRE_FLAT_BEFORE_ENTRY", errors)


if __name__ == "__main__":
    unittest.main()
