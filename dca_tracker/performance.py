from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from . import prices
from .config import BEIJING_TZ
from .db import connect, rows_to_dicts
from .portfolio import ASSET_BUCKETS, BUCKET_NAMES, return_pct, shares_after_trade, trade_amounts


def performance(scope: str = "all") -> dict:
    scope = scope.upper()
    if scope != "ALL" and scope not in BUCKET_NAMES:
        raise ValueError(f"unknown performance scope: {scope}")

    txs = _transactions(scope)
    end = datetime.now(ZoneInfo(BEIJING_TZ)).date()
    trades_by_day = defaultdict(list)
    asset_starts = {}
    errors = []
    for tx in txs:
        asset = tx["asset"].upper()
        try:
            day = pd.to_datetime(tx["date"], errors="coerce")
            if pd.isna(day):
                raise ValueError("无法解析交易日期")
            day = day.date()
        except (TypeError, ValueError, OverflowError):
            errors.append({"asset": asset, "message": f"交易 #{tx['id']} 日期无效，请在交易记录中修正"})
            continue
        if day <= end:
            trades_by_day[day].append(tx)
            asset_starts[asset] = min(day, asset_starts.get(asset, day))
    if not trades_by_day:
        return {**_empty_result(scope), "data_ok": not errors, "errors": errors}

    start = min(trades_by_day)
    price_maps, price_errors = _price_maps(asset_starts, end)
    errors.extend(price_errors)

    series = []
    cost = 0.0
    buys_usd = 0.0
    shares_by_asset = dict.fromkeys(sorted(asset_starts), 0.0)
    for day in _date_range(start, end):
        day_key = day.isoformat()
        for tx in trades_by_day.get(day, ()):
            asset = tx["asset"].upper()
            amount, shares = trade_amounts(tx)
            cost += amount
            if tx["side"] == "buy":
                buys_usd += amount
            shares_by_asset[asset] = shares_after_trade(shares_by_asset[asset], shares)
        value = 0.0
        missing = []
        for asset, shares in shares_by_asset.items():
            if not shares:
                continue
            price = price_maps[asset].get(day_key)
            if price is None:
                missing.append(asset)
                continue
            value += shares * price
        pnl = value - cost if not missing else None
        pnl_pct = return_pct(pnl, buys_usd)
        series.append({
            "date": day_key,
            "cost": round(cost, 2),
            "value": round(value, 2) if not missing else None,
            "pnl": round(pnl, 2) if pnl is not None else None,
            "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
            "missing_prices": missing,
        })

    latest = series[-1]
    return {
        "scope": "all" if scope == "ALL" else scope,
        "title": "总组合" if scope == "ALL" else BUCKET_NAMES[scope],
        "summary": {
            "cost": latest["cost"],
            "value": latest["value"],
            "pnl": latest["pnl"],
            "pnl_pct": latest["pnl_pct"],
        },
        "series": series,
        "data_ok": not errors and not any(point["missing_prices"] for point in series[-5:]),
        "errors": errors,
    }


def _transactions(scope: str) -> list[dict]:
    assets = [asset for asset, bucket in ASSET_BUCKETS.items() if scope in {"ALL", bucket}]
    placeholders = ",".join("?" for _ in assets)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT id, date, asset, side, amount_usd, shares
            FROM transactions
            WHERE UPPER(asset) IN ({placeholders})
            ORDER BY date ASC, id ASC
            """,
            assets,
        ).fetchall()
    return rows_to_dicts(rows)


def _price_maps(asset_starts: dict[str, date], end: date) -> tuple[dict[str, dict[str, float]], list[dict]]:
    out: dict[str, dict[str, float]] = {}
    errors: list[dict] = []
    fmp_start = prices.fmp_history_start()
    for asset, start in asset_starts.items():
        symbol = "BTC-USD" if asset == "BTC" else asset
        fetch_start = start - timedelta(days=7)
        if asset != "BTC" and start >= fmp_start:
            fetch_start = max(fetch_start, fmp_start)
        try:
            hist = prices.history(symbol, start=fetch_start.isoformat())
            daily = hist["Close"].dropna().copy()
            daily.index = pd.to_datetime(daily.index).tz_localize(None).normalize()
            all_days = pd.date_range(start=start, end=end, freq="D")
            filled = daily.reindex(all_days, method="ffill")
            out[asset] = {
                idx.date().isoformat(): float(value)
                for idx, value in filled.dropna().items()
            }
        except Exception as exc:
            logging.getLogger(__name__).warning("Performance prices unavailable: asset=%s", asset, exc_info=True)
            errors.append({"asset": asset, "message": str(exc)})
            out[asset] = {}
    return out, errors


def _date_range(start: date, end: date):
    cur = start
    while cur <= end:
        yield cur
        cur += timedelta(days=1)


def _empty_result(scope: str) -> dict:
    return {
        "scope": "all" if scope == "ALL" else scope,
        "title": "总组合" if scope == "ALL" else BUCKET_NAMES.get(scope, scope),
        "summary": {"cost": 0.0, "value": 0.0, "pnl": 0.0, "pnl_pct": 0.0},
        "series": [],
        "data_ok": True,
        "errors": [],
    }
