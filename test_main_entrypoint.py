import datetime
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import dashboard
import main


class FakeThread:
    created = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        FakeThread.created = self

    def start(self):
        self.started = True


class MainEntrypointTests(unittest.TestCase):
    def test_market_hours_are_evaluated_in_india_time(self):
        utc = ZoneInfo("UTC")

        self.assertTrue(main.market_is_open(
            datetime.datetime(2026, 9, 28, 3, 45, tzinfo=utc),
        ))
        self.assertTrue(main.market_is_open(
            datetime.datetime(2026, 9, 28, 10, 0, tzinfo=utc),
        ))
        self.assertFalse(main.market_is_open(
            datetime.datetime(2026, 9, 28, 3, 44, tzinfo=utc),
        ))
        self.assertFalse(main.market_is_open(
            datetime.datetime(2026, 9, 28, 10, 1, tzinfo=utc),
        ))
        self.assertFalse(main.market_is_open(
            datetime.datetime(2026, 10, 3, 4, 0, tzinfo=utc),
        ))

    def test_market_hours_reject_ambiguous_naive_time(self):
        with self.assertRaises(ValueError):
            main.market_is_open(datetime.datetime(2026, 9, 28, 9, 15))

    def test_intraday_exit_policy_times_are_ordered(self):
        self.assertLess(
            main.config.NO_NEW_ENTRY_AFTER,
            main.config.INTRADAY_SQUARE_OFF_AT,
        )
        self.assertLess(
            main.config.INTRADAY_SQUARE_OFF_AT,
            main.config.INTRADAY_EXIT_DEADLINE,
        )
        self.assertLess(
            main.config.INTRADAY_EXIT_DEADLINE,
            datetime.time(15, 30),
        )

    def test_main_authenticates_starts_worker_and_serves_dashboard(self):
        trading_session = object()
        monitor_session = object()

        with (
            patch.object(
                main,
                "get_kite_session",
                side_effect=[trading_session, monitor_session],
            ) as login,
            patch.object(main.threading, "Thread", FakeThread),
            patch.object(main, "write_empty_positions_snapshot") as reset_snapshot,
            patch.object(dashboard, "set_kite_session") as share_session,
            patch("uvicorn.run") as run_server,
        ):
            main.main()

        self.assertEqual(login.call_count, 2)
        reset_snapshot.assert_called_once_with(
            reason="server restarted; waiting for trading worker"
        )
        share_session.assert_called_once_with(trading_session)
        self.assertTrue(FakeThread.created.started)
        self.assertIs(
            FakeThread.created.kwargs["target"],
            main._trading_service,
        )
        self.assertEqual(
            FakeThread.created.kwargs["args"],
            (trading_session, monitor_session),
        )
        run_server.assert_called_once_with(
            dashboard.app,
            host="127.0.0.1",
            port=main.config.DASHBOARD_PORT,
        )


if __name__ == "__main__":
    unittest.main()
