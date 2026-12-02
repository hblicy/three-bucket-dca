from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import requests

import app
from dca_tracker import cache, db, notify
from dca_tracker.notify import is_due
from dca_tracker.rules import Decision
from scripts import update


def decision(bucket: str, status: str, amount: float, data_ok: bool = True) -> Decision:
    return Decision(
        bucket=bucket,
        bucket_name=bucket,
        asset="BTC" if bucket == "BTC_CYCLE" else "CRCL" if bucket == "CRCL_GROWTH" else "QQQM",
        title="test",
        status=status,
        action="test",
        recommended_amount=amount,
        price=100.0,
        reason="test",
        next_window="test",
        schedule="test",
        metrics={},
        data_ok=data_ok,
    )


class ReminderTest(unittest.TestCase):
    tz = ZoneInfo("Asia/Shanghai")

    def setUp(self):
        tmpdir = TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(tmpdir.name) / "dca.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()

    def test_weekly_signal_does_not_fetch_decision_outside_delivery_window(self):
        now = datetime(2026, 9, 7, 15, 55, tzinfo=self.tz)
        with patch.object(notify, "_today", return_value=now), patch.object(notify, "btc_decision") as decide:
            notify.send_due_reminders()
        decide.assert_not_called()

    def test_update_job_failure_does_not_stop_other_jobs(self):
        with (
            patch.dict(update.os.environ, {"DCA_UPDATE_MIGRATE_LEGACY": "false"}),
            patch.object(update.fear_greed, "poll", side_effect=RuntimeError("offline")),
            patch.object(update.vix, "poll", return_value="unchanged") as vix_poll,
            patch.object(update, "send_due_reminders", return_value={}) as reminders,
            patch.object(update, "refresh_all", return_value={}) as refresh,
            self.assertLogs(update.__name__, level="ERROR"),
        ):
            self.assertEqual(update.main(), 1)
        reminders.assert_called_once()
        vix_poll.assert_called_once_with(update.send_wework_text)
        refresh.assert_called_once()

    def test_expired_claim_can_retry_and_confirmed_send_skips_future_decisions(self):
        now = datetime(2026, 9, 7, 16, 0, tzinfo=self.tz)
        signal = decision("BTC_CYCLE", "buy", 100)
        reminder_date = now.date().isoformat()
        abandoned = notify.claim_reminder(signal, reminder_date, now)
        self.assertIsNotNone(abandoned)
        with (
            patch.object(notify, "_today", return_value=now + timedelta(minutes=1)) as clock,
            patch.object(notify, "btc_decision", return_value=signal) as decide,
            patch.object(notify, "send_wework_text", return_value=True) as sender,
        ):
            self.assertEqual(notify.send_due_reminders()["sent"], [])
            clock.return_value = now + timedelta(minutes=3)
            self.assertEqual(notify.send_due_reminders()["sent"], ["BTC"])
            self.assertEqual(notify.send_due_reminders()["sent"], [])
        decide.assert_called_once()
        sender.assert_called_once()

    def test_btc_zero_amount_pause_is_due_on_monday(self):
        now = datetime(2026, 9, 7, 16, 0, tzinfo=self.tz)
        self.assertTrue(is_due(decision("BTC_CYCLE", "pause", 0.0), now))

    def test_crcl_zero_amount_pause_is_due_on_tuesday(self):
        now = datetime(2026, 9, 8, 16, 0, tzinfo=self.tz)
        self.assertTrue(is_due(decision("CRCL_GROWTH", "pause", 0.0), now))

    def test_error_decision_is_never_due(self):
        now = datetime(2026, 9, 7, 16, 0, tzinfo=self.tz)
        self.assertFalse(is_due(decision("BTC_CYCLE", "error", 0.0, data_ok=False), now))

    def test_us_index_off_cycle_zero_amount_is_not_due(self):
        now = datetime(2026, 9, 1, 16, 0, tzinfo=self.tz)
        self.assertFalse(is_due(decision("US_INDEX_CORE", "off_cycle", 0.0), now))

    def test_btc_zero_amount_pause_runs_complete_send_flow(self):
        now = datetime(2026, 9, 7, 16, 0, tzinfo=self.tz)
        pause = decision("BTC_CYCLE", "pause", 0.0)
        pause.action = "暂停定投"
        with (
            patch.object(notify, "_today", return_value=now),
            patch.object(notify, "btc_decision", return_value=pause),
            patch.object(notify, "send_wework_text", return_value=True) as sender,
        ):
            result = notify.send_due_reminders()
        self.assertEqual(result["sent"], ["BTC"])
        self.assertIn("暂停定投", sender.call_args.args[0])
        self.assertIn("建议金额：$0.00", sender.call_args.args[0])

    def test_crcl_zero_amount_pause_runs_complete_send_flow(self):
        now = datetime(2026, 9, 8, 16, 0, tzinfo=self.tz)
        pause = decision("CRCL_GROWTH", "pause", 0.0)
        pause.action = "暂停定投"
        with (
            patch.object(notify, "_today", return_value=now),
            patch.object(notify, "crcl_decision", return_value=pause),
            patch.object(notify, "send_wework_text", return_value=True) as sender,
        ):
            result = notify.send_due_reminders()
        self.assertEqual(result["sent"], ["CRCL"])
        self.assertIn("暂停定投", sender.call_args.args[0])
        self.assertIn("建议金额：$0.00", sender.call_args.args[0])


class VixReminderTest(unittest.TestCase):
    def setUp(self):
        tmpdir = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmpdir.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(tmpdir.name) / "dca.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()
        self.now = datetime(2026, 11, 16, 22, tzinfo=timezone.utc)
        request = patch.object(requests, "get")
        self.get = request.start()
        self.addCleanup(request.stop)
        self.send = Mock(return_value=True)

    def set_close(self, value, days_ago=0):
        day = self.now - timedelta(days=days_ago)
        self.get.return_value.text = (
            "DATE,OPEN,HIGH,LOW,CLOSE\n11/13/2026,18.70,19.25,17.30,18.40\n"
            f"{day:%m/%d/%Y},40.0,41.0,10.0,{value}\n"
        )

    def poll(self):
        from dca_tracker import vix

        return vix.poll(self.send, now=self.now)

    def test_dashboard_exposes_vix_for_cached_and_refreshed_data(self):
        cache.set_cache(cache.DASHBOARD_KEY, {"decisions": []})
        with patch.object(cache, "refresh_dashboard", return_value={"decisions": []}):
            for refresh in (False, True):
                data = app.dashboard(None, refresh)
                self.assertEqual(data.get("vix"), {"value": None, "as_of": None, "stale": False, "signal": None})
                self.assertIn("fear_greed", data)
        self.get.assert_not_called()

    def test_thresholds_send_once_per_session_including_consecutive_days(self):
        for day, value, action in [(16, "30.00", "买入"), (17, "30.01", "买入"),
                                   (18, "29.99", None), (19, "15.01", None), (20, "15.00", "卖出")]:
            with self.subTest(value=value):
                self.now = self.now.replace(day=day)
                self.set_close(value)
                previous_count = self.send.call_count
                self.assertEqual(self.poll(), "sent" if action else "unchanged")
                if action:
                    self.assertIn(action, self.send.call_args.args[0])
                    self.assertIn(value, self.send.call_args.args[0])
                    self.assertIn(f"2026-11-{day}", self.send.call_args.args[0])
                self.assertEqual(self.poll(), "unchanged")
                self.assertEqual(self.send.call_count, previous_count + bool(action))
        self.now += timedelta(days=2)
        self.assertEqual(self.poll(), "unchanged")
        self.assertEqual(self.get.call_count, 5)

    def test_new_close_pending_or_invalid_keeps_previous_reading_for_display_only(self):
        from dca_tracker import vix

        self.set_close("17.12")
        self.assertEqual(self.poll(), "unchanged")
        self.now += timedelta(days=1)
        self.set_close("36", days_ago=1)
        self.assertEqual(self.poll(), "awaiting_close")
        self.set_close("NaN")
        with self.assertLogs("dca_tracker.vix", level="WARNING"):
            self.assertEqual(self.poll(), "unavailable")
        cache.set_cache(cache.DASHBOARD_KEY, {"decisions": []})
        with patch.object(vix, "_now", return_value=self.now):
            self.assertEqual(app.dashboard(None, False)["vix"], {
                "value": 17.12, "as_of": "2026-11-16", "stale": True, "signal": None,
            })
        self.send.assert_not_called()

    def test_failed_send_retries_without_overlapping_delivery(self):
        self.set_close("14.50")
        self.send.return_value = False
        self.assertEqual(self.poll(), "send_failed")

        def complete_send(_):
            self.assertEqual(self.poll(), "in_progress")
            return True

        self.send.side_effect = complete_send
        self.assertEqual(self.poll(), "sent")
        self.assertEqual(self.poll(), "unchanged")
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.get.call_count, 1)

    def test_vix_session_rolls_over_at_the_correct_us_close(self):
        from dca_tracker.vix import VIX_CLOSE_DELAY
        from dca_tracker.us_market_calendar import last_completed_us_trading_day

        for check_time, expected in (
            ("2026-01-05T21:14:59+00:00", "2026-01-02"),  # 16:14:59 EST
            ("2026-01-05T21:15:00+00:00", "2026-01-05"),
            ("2026-07-01T20:14:59+00:00", "2026-06-30"),  # 16:14:59 EDT
            ("2026-07-01T20:15:00+00:00", "2026-07-01"),
            ("2026-07-02T17:15:00+00:00", "2026-07-01"),  # July 2 stays a full session.
            ("2026-07-03T21:15:00+00:00", "2026-07-02"),  # Observed Independence Day.
            ("2026-11-26T21:15:00+00:00", "2026-11-25"),  # Thanksgiving.
            ("2026-11-27T18:14:59+00:00", "2026-11-25"),
            ("2026-11-27T18:15:00+00:00", "2026-11-27"),  # 13:15 EST on Black Friday.
            ("2026-12-24T18:14:59+00:00", "2026-12-23"),
            ("2026-12-24T18:15:00+00:00", "2026-12-24"),  # Christmas Eve early close.
            ("2027-12-24T21:15:00+00:00", "2027-12-23"),  # Observed Christmas Day.
            ("2028-07-03T17:14:59+00:00", "2028-06-30"),
            ("2028-07-03T17:15:00+00:00", "2028-07-03"),  # Independence Day early close.
        ):
            with self.subTest(check_time=check_time):
                session = last_completed_us_trading_day(datetime.fromisoformat(check_time), close_delay=VIX_CLOSE_DELAY)
                self.assertEqual(session.isoformat(), expected)


if __name__ == "__main__":
    unittest.main()
