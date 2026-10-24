import json
import unittest
from unittest.mock import patch

from pydantic import ValidationError

import dashboard
import risk_settings


class DashboardRiskApiTests(unittest.TestCase):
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
        ):
            response = dashboard.api_risk_settings()

        self.assertEqual(response, {
            "settings": settings,
            "history": history,
            "kill_switch": True,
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


if __name__ == "__main__":
    unittest.main()
