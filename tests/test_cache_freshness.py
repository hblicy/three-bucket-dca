from __future__ import annotations

import json
import unittest
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

import app
from fastapi import HTTPException, Request
from dca_tracker import cache, db


class CacheFreshnessTest(unittest.TestCase):
    def test_dashboard_retries_failed_build_and_ignores_legacy_error_cache(self):
        with TemporaryDirectory() as tmpdir, patch.object(db, "DB_PATH", Path(tmpdir) / "dca.db"):
            db.init_db()
            unavailable = {"has_errors": True, "errors": [{"asset": "QQQM", "message": "等待月末收盘价"}]}
            recovered = {"has_errors": False, "decisions": []}
            cache.set_cache(cache.DASHBOARD_KEY, unavailable | {"from_previous_build": True})
            with patch.object(cache, "build_dashboard", side_effect=[unavailable.copy(), recovered]) as build:
                failing = app.dashboard(None, False)
                self.assertTrue(failing["has_errors"])
                self.assertFalse(failing["cache"]["hit"])
                self.assertTrue(cache.get_cache(cache.DASHBOARD_KEY)["from_previous_build"])
                result = app.dashboard(None, False)
                self.assertFalse(result["has_errors"])
                self.assertTrue(app.dashboard(None, False)["cache"]["hit"])
                self.assertEqual(build.call_count, 2)

    def test_failed_dashboard_refresh_preserves_last_successful_cache(self):
        with TemporaryDirectory() as tmpdir, patch.object(db, "DB_PATH", Path(tmpdir) / "dca.db"):
            db.init_db()
            cache.set_cache(cache.DASHBOARD_KEY, {"has_errors": False, "decisions": []})
            with patch.object(cache, "build_dashboard", return_value={"has_errors": True}):
                self.assertTrue(app.dashboard(None, True)["has_errors"])
            self.assertFalse(cache.get_cache(cache.DASHBOARD_KEY)["has_errors"])

    def test_cache_writes_utc_and_still_reads_legacy_local_timestamps(self):
        with TemporaryDirectory() as tmpdir, patch.object(db, "DB_PATH", Path(tmpdir) / "dca.db"):
            db.init_db()
            cache.set_cache("test-time", {"valid": True})
            recent = timedelta(minutes=5)
            new_entry = cache.get_cache("test-time", max_age=recent)
            self.assertEqual(datetime.fromisoformat(new_entry["cache"]["updated_at"]).tzinfo, timezone.utc)
            with db.connect() as conn:
                conn.execute("UPDATE api_cache SET updated_at = ? WHERE cache_key = ?",
                             ((datetime.now() - timedelta(minutes=1)).isoformat(), "test-time"))
            self.assertTrue(cache.get_cache("test-time", max_age=recent)["valid"])

    def test_write_to_missing_transaction_does_not_make_backup(self):
        with (
            TemporaryDirectory() as tmpdir,
            patch.object(db, "DB_PATH", Path(tmpdir) / "dca.db"),
            patch.object(db, "BACKUP_DIR", Path(tmpdir) / "backups"),
            patch.object(app, "WRITE_TOKEN", "test-token"),
            patch.object(app, "_WRITE_ATTEMPTS", OrderedDict()),
            patch.object(app, "backup_db", wraps=app.backup_db) as backup,
        ):
            db.init_db()
            request = Request({"type": "http", "client": ("192.0.2.1", 80), "headers": []})
            item = app.TransactionIn(date="2026-12-01", bucket="BTC_CYCLE", asset="BTC", amount_usd=100, price=50000)
            with self.assertRaises(HTTPException) as error:
                app.update_transaction(1, item, request, "test-token")
            self.assertEqual(error.exception.status_code, 404)
            self.assertEqual(app.delete_transaction(1, request, "test-token"), {"deleted": 0})
            backup.assert_not_called()
            created = app.add_transaction(item, request, "test-token")
            backup.reset_mock()
            tx_id = created["id"]
            self.assertEqual(app.update_transaction(tx_id, item, request, "test-token")["id"], tx_id)
            self.assertEqual(app.delete_transaction(tx_id, request, "test-token"), {"deleted": 1})
            self.assertEqual(backup.call_count, 2)

    def test_expired_performance_is_rebuilt_and_failed_refresh_retains_last_good_data(self):
        with TemporaryDirectory() as tmpdir, patch.object(db, "DB_PATH", Path(tmpdir) / "dca.db"):
            db.init_db()
            key = cache.performance_key("all")
            previous = {"series": [{"value": 100}], "data_ok": True, "errors": []}
            cache.set_cache(key, previous)
            with db.connect() as conn:
                conn.execute("UPDATE api_cache SET updated_at = '2025-01-01' WHERE cache_key = ?", (key,))
            with patch.object(cache, "build_performance", side_effect=RuntimeError("price source unavailable")) as build:
                response = app.performance_api("all", None, False)
            build.assert_called_once()
            self.assertFalse(response["data_ok"])
            self.assertTrue(response["cache"]["stale"])
            self.assertEqual(response["series"], previous["series"])
            self.assertTrue(cache.get_cache(key)["data_ok"])

    def test_transaction_invalidates_overview_and_curve_without_running_browser(self):
        with (
            TemporaryDirectory() as tmpdir,
            patch.object(db, "DB_PATH", Path(tmpdir) / "dca.db"),
            patch.object(db, "BACKUP_DIR", Path(tmpdir) / "backups"),
            patch.object(app, "WRITE_TOKEN", "test-token"),
            patch.object(app, "_WRITE_ATTEMPTS", OrderedDict()),
            patch.object(cache, "refresh_all") as scheduled_refresh,
        ):
            db.init_db()
            cache.set_cache(cache.DASHBOARD_KEY, {"old": True})
            cache.set_cache(cache.performance_key("all"), {"old": True})
            cache.set_cache(cache.STRATEGY_BTC_COST_KEY, {"avg_cost_usd": 75000})
            request = Request({"type": "http", "client": ("192.0.2.1", 80), "headers": []})
            item = app.TransactionIn(
                date="2026-12-01", bucket="BTC_CYCLE", asset="BTC", amount_usd=100, price=50000
            )
            app.add_transaction(item, request, "test-token")
            self.assertIsNone(cache.get_cache(cache.DASHBOARD_KEY))
            self.assertIsNone(cache.get_cache(cache.performance_key("all")))
            self.assertEqual(cache.strategy_btc_cost()["avg_cost_usd"], 75000)
            scheduled_refresh.assert_not_called()

    def test_old_dashboard_build_cannot_overwrite_cache_after_trade(self):
        with TemporaryDirectory() as tmpdir, patch.object(db, "DB_PATH", Path(tmpdir) / "dca.db"):
            db.init_db()

            def stale_build():
                with db.write_lock(), db.connect() as conn:
                    cache.invalidate_trade_caches(conn)
                cache.set_cache(cache.DASHBOARD_KEY, {"new": True})
                return {"new": False}

            with patch.object(cache, "build_dashboard", side_effect=stale_build):
                cache.refresh_dashboard()
            self.assertTrue(cache.get_cache(cache.DASHBOARD_KEY)["new"])

    def test_write_attempt_tracker_bounds_storage_and_expires_idle_clients(self):
        first = Request({"type": "http", "client": ("192.0.2.1", 80), "headers": []})
        second = Request({"type": "http", "client": ("192.0.2.2", 80), "headers": []})
        with (
            patch.object(app, "_WRITE_ATTEMPTS", OrderedDict()),
            patch.object(app, "_WRITE_CLIENT_LIMIT", 1),
            patch.object(app, "_WRITE_LIMIT", 1),
            patch.object(app, "monotonic", return_value=100) as clock,
        ):
            app.rate_limit_write(first)
            for request in (first, second):
                with self.assertRaises(HTTPException) as error:
                    app.rate_limit_write(request)
                self.assertEqual(error.exception.status_code, 429)
            clock.return_value = 160
            app.rate_limit_write(second)
            self.assertEqual(list(app._WRITE_ATTEMPTS), ["192.0.2.2"])

    def test_transaction_requires_valid_date_and_matching_bucket(self):
        for day, asset in [("2026-2-1", "BTC"), ("2026-02-30", "BTC"), ("2026-02-01", "VOO")]:
            with self.subTest(day=day, asset=asset), self.assertRaises(ValueError):
                app.TransactionIn(date=day, bucket="BTC_CYCLE", asset=asset, amount_usd=100, price=50000)

    def test_source_switch_ignores_fresh_yahoo_cache_without_deleting_it(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            with patch.object(db, "DB_PATH", Path(tmpdir) / "dca.db"):
                db.init_db()
                with db.connect() as conn:
                    conn.execute("INSERT INTO api_cache(cache_key, payload, updated_at) VALUES (?, ?, ?)",
                                 ("dashboard", json.dumps({"decisions": [{"recommended_amount": 999}]}), datetime.now().isoformat()))
                with patch.object(cache, "build_dashboard", return_value={"decisions": []}) as build:
                    result = app.dashboard(None, False)
                build.assert_called_once_with()
                self.assertEqual(result["decisions"], [])
                with db.connect() as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM api_cache WHERE cache_key='dashboard'").fetchone()[0], 1)

    def test_dashboard_rebuilds_instead_of_returning_stale_formal_advice(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            db_path = Path(tmpdir) / "data" / "dca_tracker.db"
            stale_payload = {
                "updated_at": "2025-01-01T00:00:00",
                "decisions": [{"data_ok": True, "recommended_amount": 999.0}],
            }
            with patch.object(db, "DB_PATH", db_path):
                db.init_db()
                with db.connect() as conn:
                    conn.execute(
                        "INSERT INTO api_cache(cache_key, payload, updated_at) VALUES (?, ?, ?)",
                        (
                            cache.DASHBOARD_KEY,
                            json.dumps(stale_payload),
                            (datetime.now() - timedelta(minutes=16)).isoformat(timespec="seconds"),
                        ),
                    )
                fresh_payload = {"updated_at": datetime.now().isoformat(timespec="seconds"), "decisions": []}
                with patch.object(cache, "build_dashboard", return_value=fresh_payload) as builder:
                    result = app.dashboard(None, False)

        builder.assert_called_once_with()
        self.assertFalse(result["cache"]["hit"])
        self.assertEqual(result["decisions"], [])


if __name__ == "__main__":
    unittest.main()
