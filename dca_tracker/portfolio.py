from __future__ import annotations

from collections import defaultdict
from math import isclose

from . import prices
from .db import connect, rows_to_dicts


BUCKET_NAMES = {
    "BTC_CYCLE": "BTC：周期进攻仓",
    "CRCL_GROWTH": "CRCL：加密金融成长仓",
    "US_INDEX_CORE": "QQQM + VOO：美股长期底仓",
}

VALID_BUCKETS = set(BUCKET_NAMES)
ASSET_BUCKETS = {
    "BTC": "BTC_CYCLE",
    "CRCL": "CRCL_GROWTH",
    "QQQM": "US_INDEX_CORE",
    "VOO": "US_INDEX_CORE",
}
VALID_ASSETS = set(ASSET_BUCKETS)


def trade_amounts(tx: dict) -> tuple[float, float]:
    amount = float(tx["amount_usd"])
    shares = float(tx["shares"])
    return (-abs(amount), -abs(shares)) if tx["side"] == "sell" else (amount, shares)


def shares_after_trade(current: float, change: float) -> float:
    remaining = current + change
    if abs(remaining) < 1e-12 and isclose(current, -change, rel_tol=1e-12):
        return 0.0
    return remaining


def return_pct(pnl: float | None, buys_usd: float) -> float | None:
    return pnl / buys_usd * 100 if pnl is not None and buys_usd > 0 else None


def list_transactions() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM transactions ORDER BY date DESC, id DESC").fetchall()
    return rows_to_dicts(rows)


def current_prices() -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for asset in sorted(VALID_ASSETS):
        try:
            quote = prices.btc_spot_quote() if asset == "BTC" else prices.equity_quote(asset)
            out[asset] = float(quote["price"])
        except Exception:
            out[asset] = None
    return out


def portfolio_summary(price_map: dict[str, float | None] | None = None) -> dict:
    price_map = price_map or current_prices()
    txs = [tx for tx in list_transactions() if tx["asset"].upper() in VALID_ASSETS]
    by_asset = defaultdict(lambda: {
        "shares": 0.0, "cost": 0.0, "open_cost": 0.0, "buys_usd": 0.0, "buys": 0, "sells": 0,
    })
    by_bucket = defaultdict(lambda: {"cost": 0.0, "buys_usd": 0.0, "value": 0.0, "missing_prices": []})

    for tx in reversed(txs):
        asset = tx["asset"].upper()
        amount, shares = trade_amounts(tx)
        item = by_asset[asset]
        previous_shares = item["shares"]
        remaining_shares = shares_after_trade(previous_shares, shares)
        if tx["side"] == "sell":
            if previous_shares > 0:
                item["open_cost"] *= max(remaining_shares, 0.0) / previous_shares
            item["sells"] += 1
        else:
            if shares > 0:
                item["open_cost"] += amount * min(shares, max(remaining_shares, 0.0)) / shares
            item["buys_usd"] += amount
            item["buys"] += 1
        item["shares"] = remaining_shares
        item["cost"] += amount

    assets = []
    for asset, item in sorted(by_asset.items()):
        price = price_map.get(asset)
        value = 0.0 if not item["shares"] else item["shares"] * price if price is not None else None
        pnl = value - item["cost"] if value is not None else None
        pnl_pct = return_pct(pnl, item["buys_usd"])
        avg_cost = item["open_cost"] / item["shares"] if item["shares"] > 0 else None
        bucket = ASSET_BUCKETS[asset]
        by_bucket[bucket]["cost"] += item["cost"]
        by_bucket[bucket]["buys_usd"] += item["buys_usd"]
        if value is None:
            by_bucket[bucket]["missing_prices"].append(asset)
        else:
            by_bucket[bucket]["value"] += value
        assets.append({
            "asset": asset,
            "bucket": bucket,
            "bucket_name": BUCKET_NAMES.get(bucket, bucket),
            "shares": item["shares"],
            "cost": item["cost"],
            "avg_cost": avg_cost,
            "price": price,
            "value": value,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "price_data_ok": value is not None,
            "buys": item["buys"],
            "sells": item["sells"],
        })

    buckets = []
    for bucket, item in sorted(by_bucket.items()):
        pnl = item["value"] - item["cost"] if not item["missing_prices"] else None
        buckets.append({
            "bucket": bucket,
            "bucket_name": BUCKET_NAMES.get(bucket, bucket),
            "cost": item["cost"],
            "value": None if item["missing_prices"] else item["value"],
            "pnl": pnl,
            "pnl_pct": return_pct(pnl, item["buys_usd"]),
            "price_data_ok": not item["missing_prices"],
            "missing_prices": item["missing_prices"],
        })

    total_cost = sum(x["cost"] for x in assets)
    missing_price_assets = [x["asset"] for x in assets if not x["price_data_ok"]]
    total_value = None if missing_price_assets else sum(x["value"] or 0.0 for x in assets)
    total_pnl = total_value - total_cost if total_value is not None else None
    return {
        "assets": assets,
        "buckets": buckets,
        "total_cost": total_cost,
        "total_value": total_value,
        "total_pnl": total_pnl,
        "total_pnl_pct": return_pct(total_pnl, sum(item["buys_usd"] for item in by_asset.values())),
        "price_data_ok": not missing_price_assets,
        "missing_price_assets": missing_price_assets,
        "transaction_count": len(txs),
    }
