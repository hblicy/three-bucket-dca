from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .config import LEGACY_PATHS
from .cache import invalidate_trade_caches
from .db import connect, init_db, write_lock


def _legacy_conn(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    conn.row_factory = sqlite3.Row
    return conn


def _empty_stats() -> dict[str, int | str]:
    return {"scanned": 0, "imported": 0, "status": "missing_source"}


def migrate_btc() -> dict[str, int | str]:
    src = _legacy_conn(LEGACY_PATHS["btc"])
    if src is None:
        return _empty_stats()
    try:
        rows = src.execute("SELECT id, date, amount, price, btc_bought, notes FROM investments ORDER BY id").fetchall()
    finally:
        src.close()
    with write_lock(), connect() as dst:
        count = 0
        for row in rows:
            cur = dst.execute(
                """
                INSERT OR IGNORE INTO transactions
                (date, bucket, asset, side, amount_usd, price, shares, note, source, legacy_id)
                VALUES (?, ?, ?, 'buy', ?, ?, ?, ?, 'BTC_DDCA_old999', ?)
                """,
                (
                    row["date"],
                    "BTC_CYCLE",
                    "BTC",
                    float(row["amount"]),
                    float(row["price"]),
                    float(row["btc_bought"]),
                    row["notes"] or "",
                    str(row["id"]),
                ),
            )
            count += cur.rowcount
        dst.execute(
            "INSERT OR REPLACE INTO migration_state(source, migrated_at, row_count) VALUES (?, ?, ?)",
            ("BTC_DDCA_old999", datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"), len(rows)),
        )
        if count:
            invalidate_trade_caches(dst)
    return {"scanned": len(rows), "imported": count, "status": "ok"}


def migrate_crcl() -> dict[str, int | str]:
    src = _legacy_conn(LEGACY_PATHS["crcl"])
    if src is None:
        return _empty_stats()
    try:
        rows = src.execute("SELECT id, type, date, amount_usd, price, shares, notes FROM investments ORDER BY id").fetchall()
    finally:
        src.close()
    with write_lock(), connect() as dst:
        count = 0
        for row in rows:
            shares = float(row["shares"])
            side = (row["type"] or "").strip().lower() or ("sell" if shares < 0 else "buy")
            cur = dst.execute(
                """
                INSERT OR IGNORE INTO transactions
                (date, bucket, asset, side, amount_usd, price, shares, note, source, legacy_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CRCL_DCA', ?)
                """,
                (
                    row["date"],
                    "CRCL_GROWTH",
                    "CRCL",
                    side,
                    float(row["amount_usd"]),
                    float(row["price"]),
                    -abs(shares) if side == "sell" else shares,
                    row["notes"] or "",
                    str(row["id"]),
                ),
            )
            count += cur.rowcount
        dst.execute(
            "INSERT OR REPLACE INTO migration_state(source, migrated_at, row_count) VALUES (?, ?, ?)",
            ("CRCL_DCA", datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"), len(rows)),
        )
        if count:
            invalidate_trade_caches(dst)
    return {"scanned": len(rows), "imported": count, "status": "ok"}


def migrate_us_index() -> dict[str, int | str]:
    src = _legacy_conn(LEGACY_PATHS["us_index"])
    if src is None:
        return _empty_stats()
    try:
        rows = src.execute("SELECT id, date, symbol, amount_usd, price, shares, note FROM investments ORDER BY id").fetchall()
    finally:
        src.close()
    with write_lock(), connect() as dst:
        count = 0
        for row in rows:
            cur = dst.execute(
                """
                INSERT OR IGNORE INTO transactions
                (date, bucket, asset, side, amount_usd, price, shares, note, source, legacy_id)
                VALUES (?, ?, ?, 'buy', ?, ?, ?, ?, 'US_INDEX_DCA', ?)
                """,
                (
                    row["date"],
                    "US_INDEX_CORE",
                    row["symbol"].upper(),
                    float(row["amount_usd"]),
                    float(row["price"]),
                    float(row["shares"]),
                    row["note"] or "",
                    str(row["id"]),
                ),
            )
            count += cur.rowcount
        dst.execute(
            "INSERT OR REPLACE INTO migration_state(source, migrated_at, row_count) VALUES (?, ?, ?)",
            ("US_INDEX_DCA", datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"), len(rows)),
        )
        if count:
            invalidate_trade_caches(dst)
    return {"scanned": len(rows), "imported": count, "status": "ok"}


def migrate_all() -> dict:
    init_db()
    return {
        "BTC_DDCA_old999": migrate_btc(),
        "CRCL_DCA": migrate_crcl(),
        "US_INDEX_DCA": migrate_us_index(),
    }
