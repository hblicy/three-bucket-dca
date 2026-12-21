from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd
from fastapi import HTTPException, Response

import app
from dca_tracker import btc_simulation as sim, db, notify, prices


class SimulationTest(unittest.TestCase):
    def test_ladders_fee_gates_no_repeat_and_reclaim(self):
        e, b = sim.Account("E", btc=1), sim.Account("B", btc=1)
        for account in (e, b):
            account.trade("01", 100, True, False, 75, None)
            self.assertAlmostEqual(account.btc, .35)
            self.assertAlmostEqual(account.cash, 65 * .999)
            account.trade("02", 40, False, False, 65, dict(dca_score=25, p25=25, p10=10))
            account.trade("03", 40, False, False, 65, dict(dca_score=25, p25=25, p10=10))
            self.assertEqual(len(account.events), 2)
        self.assertAlmostEqual(e.cash, 65 * .999 * .70)
        self.assertAlmostEqual(e.btc, .35 + 65 * .999 ** 2 * .30 / 40)
        self.assertAlmostEqual(b.cash, 65 * .999 * 2 / 3)
        e.trade("04", 35, False, False, 65, dict(dca_score=10, p10=10))
        self.assertAlmostEqual(e.cash, 65 * .999 * .45)
        for account in (e, b):
            account.trade("05", 90, False, True, 10, None)
        self.assertEqual(e.cash, 0)
        self.assertAlmostEqual(b.cash, 65 * .999 * 2 / 3)
        b.trade("06", 25, False, False, 75, None)
        self.assertEqual(b.cash, 0)

    def test_independent_sale_lots_and_gap_across_all_tiers(self):
        for plan in ("E", "B"):
            account = sim.Account(plan, btc=1)
            score = dict(dca_score=5, p10=10, p25=25)
            account.trade("01", 90, True, False, 10, None)
            account.trade("02", 25, True, False, 75, score)
            self.assertEqual([lot.date for lot in account.lots], ["02"])
            self.assertAlmostEqual(account.cash, .35 * .65 * 25 * .999)
            account.trade("03", 20, False, False, 80, score)
            self.assertEqual(account.cash, 0)
            self.assertEqual([event["lot"] for event in account.events], ["01", "02", "01", "02"])

    def test_cash_flows_do_not_mask_drawdown(self):
        a = sim.Account("E")
        a.deposit(100, 1, 100)
        a.mark(100, 100)
        a.deposit(1000, 20, 50)
        a.mark(50, 50)
        self.assertEqual(a.drawdown, -.5)
        a.mark(100, 40)
        self.assertAlmostEqual(a.drawdown, -.6)

    def test_no_retroactive_sale_closed_week_only_and_same_day_order(self):
        daily = pd.Series(100., index=pd.date_range("2017-08-17", "2026-01-26"), name="Price")
        daily.loc["2025-12-28":"2026-01-04"] = 80
        daily.loc["2026-01-11"] = 110
        daily.loc["2026-01-18":] = 90
        daily.loc["2026-01-19"] = 120  # Unseen by the Jan 19 decision.
        bars = pd.DataFrame({"Open": 80., "Close": 80., "High": 80., "Low": 80.},
                            index=pd.date_range(sim.START, "2026-01-26 08:00", freq="4h"))
        buys = [dict(date=d, amount_usd=80., shares=1.) for d in (sim.START, "2026-01-19")]
        with patch.object(prices, "_read_btc_halving_cache", return_value=None):
            result = sim._replay(buys, daily, bars, "2026-01-26")
        for a in result["accounts"]:
            self.assertEqual([e["day"] for e in a["events"]], ["2026-01-19"])
            self.assertAlmostEqual(a["btc"], 1.35)
            self.assertAlmostEqual(a["value"], 160 - .65 * 80 * .001)
        self.assertEqual(result["principal"], 160)
        self.assertEqual(result["baseline"]["value"], 160)
        self.assertEqual(result["baseline"]["btc"], 2)
        self.assertEqual(result["baseline"]["events"], [])
        self.assertEqual(result["baseline"]["drawdown_pct"], 0)
        for account in result["accounts"]:
            self.assertAlmostEqual(account["vs_baseline"], -.65 * 80 * .001)

    def test_touching_ma50_keeps_last_direction_until_a_true_cross(self):
        daily = pd.Series(100., index=pd.date_range(sim.HISTORY_START, "2026-02-09"), name="Price")
        # The changes cancel in the rolling sum, leaving two consecutive flat weeks.
        daily.loc["2026-01-04"] = 101
        daily.loc["2026-01-11"] = 99
        daily.loc["2026-02-01"] = 99
        daily.loc["2026-02-08"] = 101
        bars = pd.DataFrame(100., columns=["Open", "Close", "High", "Low"],
                            index=pd.date_range(sim.START, "2026-02-09 08:00", freq="4h"))
        bars.loc["2026-02-02 08:00", "Low"] = 70
        buys = [dict(date=sim.START, amount_usd=100, shares=1)]
        result = sim._replay(buys, daily, bars, "2026-02-09")
        e, b = result["accounts"]
        self.assertEqual([ev["day"] for ev in e["events"]], ["2026-01-12", "2026-02-09"])
        self.assertEqual([ev["day"] for ev in b["events"]], ["2026-01-12"])
        self.assertAlmostEqual(b["btc"], .35)
        self.assertAlmostEqual(result["baseline"]["drawdown_pct"], -30)
        self.assertEqual(result["baseline"]["cash"], 0)
        self.assertGreater(e["drawdown_pct"], -30)

    def test_score_uses_only_snapshot_not_monday_close_or_live_halving_update(self):
        data = pd.Series([100., 99.], index=pd.date_range("2026-01-03", periods=2), name="Price")
        with patch.object(prices, "_btc_indicators_from_history",
                          return_value=pd.DataFrame([dict(dca_score=20, p25=25, p10=10)])) as compute:
            sim._score(data, pd.Timestamp("2026-01-05"), 50, None)
        self.assertEqual(compute.call_args.args[0].Price.tolist(), [100, 99, 50])
        self.assertEqual(len(data), 2)

    def test_halving_cache_cannot_silently_extend_old_rewards(self):
        day = pd.Timestamp("2028-05-01")
        halving = pd.Timestamp("2028-04-15 11:40")
        cache = dict(tip_height=prices.BTC_2028_HALVING_HEIGHT - 1, halving_time=None,
                     checked_at=datetime(2028, 4, 15, tzinfo=timezone.utc), age=timedelta(days=16))
        with patch.object(prices, "_confirmed_2028_halving_time") as live:
            for invalid in (None, cache, dict(cache, tip_height=prices.BTC_2028_HALVING_HEIGHT, halving_time=halving)):
                with self.assertRaisesRegex(RuntimeError, "减半"):
                    sim._halving_for_score(day, invalid)
            self.assertIsNone(sim._halving_for_score(pd.Timestamp("2028-04-01"), cache))
            self.assertIsNone(sim._halving_for_score(pd.Timestamp("2026-12-07"), None))
            recent = dict(cache, checked_at=datetime(2028, 5, 1, 7, 59, 45, tzinfo=timezone.utc),
                          age=timedelta(seconds=20))
            self.assertIsNone(sim._halving_for_score(day, recent))
            confirmed = dict(cache, tip_height=prices.BTC_2028_HALVING_HEIGHT + 5, halving_time=halving)
            self.assertEqual(sim._halving_for_score(day, confirmed), halving)
            self.assertIsNone(sim._halving_for_score(pd.Timestamp("2028-04-15"), confirmed))
            live.assert_not_called()

    def test_no_reads_before_authorization_and_explicit_failure(self):
        with patch.object(app, "READ_TOKEN", "test"), patch.object(sim, "simulate", side_effect=RuntimeError("行情异常")) as replay:
            with self.assertRaises(HTTPException) as denied:
                app.btc_simulation_report(Response(), None)
            self.assertEqual(denied.exception.status_code, 403)
            replay.assert_not_called()
            with self.assertLogs(level="ERROR"), self.assertRaises(HTTPException) as failed:
                app.btc_simulation_report(Response(), "test")
            self.assertEqual(failed.exception.status_code, 503)
            self.assertEqual(failed.exception.detail, "行情异常")

    def test_only_actual_btc_buys_no_writes_or_alerts_on_refresh(self):
        with TemporaryDirectory() as tmp, patch.object(db, "DB_PATH", Path(tmp) / "test.db"):
            db.init_db()
            with patch.object(sim, "_market") as market:
                self.assertEqual(sim.simulate()["count"], 0)
                market.assert_not_called()
            with db.connect() as conn:
                conn.executemany(
                    "INSERT INTO transactions(date,bucket,asset,side,amount_usd,price,shares,legacy_id) "
                    "VALUES(?, 'BTC', ?, ?, 100, 100, .99, ?)",
                    [("2026-01-03", "BTC", "buy", "0"), (sim.START, "btc", "buy", "1"),
                     (sim.START, "BTC", "sell", "2"), (sim.START, "VOO", "buy", "3"),
                     ("2999-01-04", "BTC", "buy", "4")])
            daily = pd.Series([100.], index=pd.to_datetime([sim.START]))
            bars = pd.DataFrame(100., columns=["Open", "Close", "High", "Low"],
                                index=pd.to_datetime([sim.START + " 08:00"]))
            with (patch.object(sim, "_market", return_value=(daily, bars)),
                  patch.object(notify, "send_due_reminders") as reminders,
                  patch.object(notify, "send_wework_text") as wework,
                  patch.object(app.cache, "refresh_dashboard") as refresh,
                  patch.object(prices, "_confirmed_2028_halving_time") as update_halving,
                  patch.object(sim.sqlite3, "connect", wraps=sim.sqlite3.connect) as connect):
                for _ in range(2):
                    response = Response()
                    data = app.btc_simulation_report(response, app.READ_TOKEN)
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    self.assertEqual((data["count"], data["excluded"], data["principal"]), (1, 1, 100))
                    self.assertEqual([a["btc"] for a in data["accounts"]], [.99, .99])
                    self.assertEqual(data["baseline"]["btc"], .99)
                    self.assertEqual(connect.call_args.kwargs["timeout"], 30)
                    self.assertIn("mode=ro", connect.call_args.args[0])
                reminders.assert_not_called()
                wework.assert_not_called()
                refresh.assert_not_called()
                update_halving.assert_not_called()
            with db.connect() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 5)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM reminder_history").fetchone()[0], 0)


class MarketTest(unittest.TestCase):
    def setUp(self):
        for name in ("_WARMUP", "_BAR_CACHE"):
            state = patch.object(sim, name, None, create=True)
            state.start()
            self.addCleanup(state.stop)
        self.now = datetime(2026, 1, 5, 8, tzinfo=timezone.utc)
        self.warmup = pd.DataFrame({"Close": 90.}, index=pd.date_range(sim.HISTORY_START, "2026-01-03"))
        self.bars = pd.DataFrame(100., columns=["Open", "Close", "High", "Low"],
                                 index=pd.date_range(sim.START, "2026-01-05 08:00", freq="4h"))

    def test_concurrent_requests_share_market_then_replace_partial_bar(self):
        later = self.bars.iloc[-1:].copy()
        later["High"] = 105
        later["Close"] = 103
        with patch.object(prices, "_binance_klines", side_effect=[self.warmup, self.bars, later]) as fetch:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(sim._market, [self.now] * 4))
            self.assertEqual(fetch.call_count, 2)
            results[0][1].iloc[-1, 0] = 0
            self.assertEqual(sim._market(self.now)[1].Open.iloc[-1], 100)
            daily, bars = sim._market(self.now + timedelta(minutes=2))
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(fetch.call_args.args[0], int(self.now.timestamp() * 1000))
            self.assertEqual(len(bars), len(self.bars))
            self.assertEqual(daily.iloc[-1], 103)

    def test_older_request_entering_lock_last_reuses_recent_same_bar(self):
        newer = self.now + timedelta(milliseconds=1)
        with patch.object(prices, "_binance_klines", side_effect=[self.warmup, self.bars, self.bars]) as fetch:
            # Reproduce lock acquisition order independently of thread scheduling.
            sim._market(newer)
            snapshot = sim._BAR_CACHE
            _, bars = sim._market(self.now)
            self.assertEqual(fetch.call_count, 2)
            self.assertIs(sim._BAR_CACHE, snapshot)
            pd.testing.assert_frame_equal(bars, self.bars)

    def test_older_request_outside_ttl_does_not_reuse_future_snapshot(self):
        newer = self.now + sim._BAR_TTL
        with patch.object(prices, "_binance_klines", side_effect=[self.warmup, self.bars, self.bars]) as fetch:
            sim._market(newer)
            snapshot = sim._BAR_CACHE
            sim._market(self.now)
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(fetch.call_args.args[1], int(self.now.timestamp() * 1000))
            self.assertIs(sim._BAR_CACHE, snapshot)

    def test_older_request_across_boundary_never_uses_or_replaces_newer_bar(self):
        older = self.now - timedelta(milliseconds=1)
        prior = self.bars.iloc[:-1].copy()
        prior.iloc[-1] = [100, 97, 100, 97]
        with patch.object(prices, "_binance_klines", side_effect=[self.warmup, self.bars, prior]) as fetch:
            sim._market(self.now)
            snapshot = sim._BAR_CACHE
            daily, bars = sim._market(older)
            self.assertEqual(fetch.call_args.args[1], int(older.timestamp() * 1000))
            pd.testing.assert_frame_equal(bars, prior)
            self.assertEqual(daily.iloc[-1], 97)
            self.assertIs(sim._BAR_CACHE, snapshot)
            pd.testing.assert_frame_equal(sim._market(self.now)[1], self.bars)
            self.assertEqual(fetch.call_count, 3)

    def test_boundary_ignores_ttl_retries_and_finalizes_previous_close(self):
        prior = self.bars.iloc[:-1]
        tail = self.bars.iloc[-2:].copy()
        tail.iloc[0] = [100, 99, 100, 99]
        with (patch.object(prices, "_binance_klines", side_effect=[self.warmup, prior, prior.tail(1), tail]) as fetch,
              patch("time.sleep") as wait):
            sim._market(self.now - timedelta(seconds=1))
            _, bars = sim._market(self.now)
            self.assertEqual(fetch.call_count, 4)
            wait.assert_called_once()
            self.assertEqual(bars.Close.iloc[-2], 99)
            self.assertEqual(bars.index[-1], pd.Timestamp("2026-01-05 08:00"))

    def test_truncated_market_data_is_rejected_without_caching_failure(self):
        prior = self.bars.iloc[:-1]
        with (patch.object(prices, "_binance_klines", side_effect=[self.warmup, prior, prior.tail(1), prior.tail(1)]),
              patch("time.sleep") as wait):
            with self.assertRaisesRegex(RuntimeError, "覆盖不完整"):
                sim._market(self.now)
            self.assertEqual(wait.call_count, 2)
            self.assertIsNone(sim._BAR_CACHE)

    def test_gap_is_never_filled_or_retried_as_a_late_bar(self):
        response = Mock()
        start = int(pd.Timestamp(sim.START, tz="UTC").timestamp() * 1000)
        response.json.return_value = [[start + i * 14400000, 100, 100, 100, 100, 1, 0] for i in (0, 2)]
        with (patch.object(sim, "_WARMUP", self.warmup.Close), patch.object(prices.requests, "get", return_value=response),
              patch("time.sleep") as wait):
            with self.assertRaisesRegex(RuntimeError, "缺失"):
                sim._market(self.now)
            wait.assert_not_called()
