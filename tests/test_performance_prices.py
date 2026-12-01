from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

import pandas as pd

from dca_tracker import performance, portfolio


class PerformancePricesTest(unittest.TestCase):
    def test_closed_position_has_zero_value_and_no_missing_price(self):
        first_day = "2026-10-12"
        close_day = "2026-10-13"
        txs = [
            {"date": first_day, "asset": "CRCL", "side": "buy", "amount_usd": 1.0, "shares": 0.1},
            {"date": first_day, "asset": "CRCL", "side": "buy", "amount_usd": 2.0, "shares": 0.2},
            {"date": close_day, "asset": "CRCL", "side": "sell", "amount_usd": 4.0, "shares": -0.3},
        ]
        with (
            patch.object(portfolio, "list_transactions", return_value=list(reversed(txs))),
            patch.object(performance, "_transactions", return_value=txs),
            patch.object(performance, "_price_maps", return_value=({"CRCL": {first_day: 10.0}}, [])),
            patch.object(performance, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
            summary = portfolio.portfolio_summary({"CRCL": None})
            curve = performance.performance()
        asset = summary["assets"][0]
        self.assertEqual(asset["shares"], 0.0)
        self.assertIsNone(asset["avg_cost"])
        self.assertEqual(asset["value"], 0.0)
        self.assertEqual(summary["missing_price_assets"], [])
        self.assertTrue(curve["data_ok"])
        self.assertEqual(curve["series"][-1]["missing_prices"], [])
        self.assertEqual(curve["summary"]["value"], 0.0)
        self.assertEqual(curve["summary"]["pnl"], 1.0)

    def test_small_purchase_still_counts_as_open_position(self):
        buy = {"asset": "BTC", "side": "buy", "amount_usd": 5e-10, "shares": 1e-14}
        with patch.object(portfolio, "list_transactions", return_value=[buy]):
            asset = portfolio.portfolio_summary({"BTC": None})["assets"][0]
        self.assertEqual(asset["shares"], 1e-14)
        self.assertFalse(asset["price_data_ok"])

    def test_weekend_start_uses_previous_close_for_valuation(self):
        history = pd.DataFrame(
            {"Close": [83.50, 83.87]},
            index=pd.to_datetime(["2026-10-09", "2026-10-12"]),
        )
        transaction = {
            "date": "2026-10-10",
            "bucket": "CRCL_GROWTH",
            "asset": "CRCL",
            "side": "buy",
            "amount_usd": 835.0,
            "price": 83.50,
            "shares": 10.0,
        }
        with (
            patch.object(performance, "datetime", wraps=datetime) as clock,
            patch.object(performance.prices, "history", return_value=history),
            patch.object(performance, "_transactions", return_value=[transaction]),
        ):
            clock.now.side_effect = lambda tz: datetime(2026, 10, 12, 16, 15, tzinfo=timezone.utc).astimezone(tz)
            result = performance.performance("CRCL_GROWTH")

        self.assertTrue(result["data_ok"])
        self.assertEqual(result["errors"], [])
        self.assertEqual([point["value"] for point in result["series"]], [835.0, 835.0, 838.7, 838.7])
        self.assertTrue(all(not point["missing_prices"] for point in result["series"]))
        self.assertEqual(result["summary"]["value"], 838.7)

    def test_holiday_start_preserves_previous_quote_without_extra_output_dates(self):
        history = pd.DataFrame(
            {"Close": [100.0, 110.0]},
            index=pd.to_datetime(["2026-12-24", "2026-12-28"]),
        )
        with patch.object(performance.prices, "history", return_value=history):
            maps, errors = performance._price_maps({"VOO": date(2026, 12, 25)}, date(2026, 12, 28))

        self.assertEqual(errors, [])
        self.assertEqual(maps["VOO"], {
            "2026-12-25": 100.0,
            "2026-12-26": 100.0,
            "2026-12-27": 100.0,
            "2026-12-28": 110.0,
        })

    def test_missing_previous_quote_is_not_filled_with_a_future_price(self):
        history = pd.DataFrame(
            {"Close": [83.87]},
            index=pd.to_datetime(["2026-10-12"]),
        )
        with patch.object(performance.prices, "history", return_value=history):
            maps, errors = performance._price_maps({"CRCL": date(2026, 10, 10)}, date(2026, 10, 13))

        self.assertEqual(errors, [])
        self.assertEqual(maps["CRCL"], {"2026-10-12": 83.87, "2026-10-13": 83.87})

    def test_trading_day_start_uses_that_days_quote(self):
        history = pd.DataFrame(
            {"Close": [83.50, 83.87]},
            index=pd.to_datetime(["2026-10-09", "2026-10-12"]),
        )
        with patch.object(performance.prices, "history", return_value=history):
            maps, errors = performance._price_maps({"CRCL": date(2026, 10, 12)}, date(2026, 10, 13))

        self.assertEqual(errors, [])
        self.assertEqual(maps["CRCL"], {"2026-10-12": 83.87, "2026-10-13": 83.87})

    def test_equity_lookback_does_not_extend_past_fmp_limit(self):
        history = pd.DataFrame({"Close": [100.0]}, index=pd.to_datetime(["2021-10-13"]))
        with (
            patch.object(performance.prices, "fmp_history_start", return_value=date(2021, 10, 13)),
            patch.object(performance.prices, "history", return_value=history) as fetch,
        ):
            maps, errors = performance._price_maps({"VOO": date(2021, 10, 14)}, date(2021, 10, 14))
        fetch.assert_called_once_with("VOO", start="2021-10-13")
        self.assertEqual(errors, [])
        self.assertEqual(maps["VOO"], {"2021-10-14": 100.0})

    def test_profitable_sell_keeps_positive_returns_and_remaining_cost_basis(self):
        buy = {"date": "2026-10-12", "asset": "CRCL", "side": "buy", "amount_usd": 100, "shares": 10}
        sell = {"date": "2026-10-13", "asset": "CRCL", "side": "sell", "amount_usd": 120, "shares": 3}
        hist = pd.DataFrame({"Close": [10, 40]}, index=pd.to_datetime([buy["date"], sell["date"]]))
        with (
            patch.object(portfolio, "list_transactions", return_value=[sell, buy]),
            patch.object(performance, "_transactions", return_value=[buy, sell]),
            patch.object(performance.prices, "history", return_value=hist),
            patch.object(performance, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
            positions = portfolio.portfolio_summary({"CRCL": 40})
            curve = performance.performance()
        asset = positions["assets"][0]
        self.assertEqual((asset["shares"], asset["cost"], asset["avg_cost"]), (7, -20, 10))
        self.assertEqual(asset["pnl"], 300)
        self.assertEqual(asset["pnl_pct"], 300)
        self.assertEqual(positions["buckets"][0]["pnl_pct"], 300)
        self.assertEqual(positions["total_pnl_pct"], 300)
        self.assertEqual(curve["summary"], {"cost": -20, "value": 280, "pnl": 300, "pnl_pct": 300})


if __name__ == "__main__":
    unittest.main()
