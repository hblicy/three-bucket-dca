from __future__ import annotations

import logging
import secrets
import sqlite3
import threading
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import date
from ipaddress import ip_address
from time import monotonic

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationInfo, field_validator

from dca_tracker import btc_simulation, cache, db, fear_greed, portfolio, prices, vix
from dca_tracker.config import HOST, PORT, READ_TOKEN, ROOT, WEWORK_BOT_WEBHOOK, WRITE_TOKEN
from dca_tracker.db import backup_db, connect, init_db, rows_to_dicts, write_lock
from dca_tracker.portfolio import VALID_ASSETS, VALID_BUCKETS


WEB_DIR = ROOT / "web"

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="DCA Tracker", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")

_WRITE_ATTEMPTS: OrderedDict[str, list[float]] = OrderedDict()
_WRITE_ATTEMPTS_LOCK = threading.Lock()
_WRITE_LIMIT = 30
_WRITE_WINDOW_SECONDS = 60
_WRITE_CLIENT_LIMIT = 4096


class TransactionIn(BaseModel):
    date: str
    bucket: str
    asset: str
    side: str = Field(default="buy", pattern="^(buy|sell)$")
    amount_usd: float = Field(gt=0, allow_inf_nan=False)
    price: float = Field(gt=0, allow_inf_nan=False)
    shares: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    note: str = ""

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
        raise ValueError("日期必须是有效的 YYYY-MM-DD")

    @field_validator("bucket")
    @classmethod
    def validate_bucket(cls, value: str) -> str:
        value = value.strip().upper()
        if value not in VALID_BUCKETS:
            raise ValueError(f"unknown bucket: {value}")
        return value

    @field_validator("asset")
    @classmethod
    def validate_asset(cls, value: str, info: ValidationInfo) -> str:
        value = value.strip().upper()
        if value not in VALID_ASSETS:
            raise ValueError(f"unknown asset: {value}")
        bucket = info.data.get("bucket")
        if bucket is not None and bucket != portfolio.ASSET_BUCKETS[value]:
            raise ValueError(f"{value} 不属于仓位 {bucket}")
        return value


def require_write_token(token: str | None) -> None:
    if not WRITE_TOKEN:
        raise HTTPException(status_code=500, detail="DCA_WRITE_TOKEN 未配置")
    if not secrets.compare_digest((token or "").encode(), WRITE_TOKEN.encode()):
        raise HTTPException(status_code=403, detail="写操作 token 错误")


def require_read_token(token: str | None) -> None:
    if READ_TOKEN and not secrets.compare_digest((token or "").encode(), READ_TOKEN.encode()):
        raise HTTPException(status_code=403, detail="读操作 token 错误")


def rate_limit_write(request: Request) -> None:
    client = _client_key(request)
    with _WRITE_ATTEMPTS_LOCK:
        now = monotonic()
        cutoff = now - _WRITE_WINDOW_SECONDS
        while _WRITE_ATTEMPTS and next(iter(_WRITE_ATTEMPTS.values()))[-1] <= cutoff:
            _WRITE_ATTEMPTS.popitem(last=False)
        recent = [t for t in _WRITE_ATTEMPTS.get(client, []) if t > cutoff]
        if len(recent) >= _WRITE_LIMIT or (
            client not in _WRITE_ATTEMPTS and len(_WRITE_ATTEMPTS) >= _WRITE_CLIENT_LIMIT
        ):
            raise HTTPException(status_code=429, detail="写操作过于频繁，请稍后再试")
        recent.append(now)
        _WRITE_ATTEMPTS[client] = recent
        _WRITE_ATTEMPTS.move_to_end(client)


def _client_key(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if peer in {"127.0.0.1", "::1"}:
        # Nginx overwrites this header. Uvicorn leaves the socket peer intact.
        try:
            return str(ip_address(request.headers.get("x-real-ip", "")))
        except ValueError:
            pass
    return peer


def _asset_filter_sql() -> tuple[str, tuple[str, ...]]:
    assets = tuple(sorted(VALID_ASSETS))
    placeholders = ",".join("?" for _ in assets)
    return f"UPPER(asset) IN ({placeholders})", assets


@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/transactions")
def transactions_page():
    return FileResponse(WEB_DIR / "transactions.html")


@app.get("/settings")
def settings_page():
    return FileResponse(WEB_DIR / "settings.html")


@app.get("/rules")
def rules_page():
    return FileResponse(WEB_DIR / "rules.html")


@app.get("/btc-simulation")
def btc_simulation_page():
    return FileResponse(WEB_DIR / "btc-simulation.html")


@app.get("/api/btc-simulation")
def btc_simulation_report(response: Response, x_dca_read_token: str | None = Header(default=None)):
    require_read_token(x_dca_read_token)
    response.headers["Cache-Control"] = "no-store"
    try:
        return btc_simulation.simulate()
    except sqlite3.Error as exc:
        logging.exception("BTC simulation ledger read failed")
        raise HTTPException(status_code=503, detail="无法读取 BTC 交易账本") from exc
    except RuntimeError as exc:
        logging.exception("BTC simulation failed")
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/health")
def health(x_dca_read_token: str | None = Header(default=None)):
    require_read_token(x_dca_read_token)
    return {"ok": True, "module": "DCA Tracker", "version": app.version}


@app.get("/api/dashboard")
def dashboard(x_dca_read_token: str | None = Header(default=None), refresh: bool = False):
    require_read_token(x_dca_read_token)
    if not refresh:
        cached = cache.get_cache(
            cache.DASHBOARD_KEY, max_age=cache.DASHBOARD_CACHE_MAX_AGE
        )
        if cached and not cached.get("has_errors"):
            return {**cached, "fear_greed": fear_greed.snapshot(), "vix": vix.snapshot()}
    with prices.refresh_market_data(refresh):
        data = cache.refresh_dashboard()
    data["cache"] = {"key": cache.DASHBOARD_KEY, "hit": False}
    return {**data, "fear_greed": fear_greed.snapshot(), "vix": vix.snapshot()}


@app.get("/api/performance")
def performance_api(scope: str = "all", x_dca_read_token: str | None = Header(default=None), refresh: bool = False):
    require_read_token(x_dca_read_token)
    if scope.upper() != "ALL" and scope.upper() not in VALID_BUCKETS:
        raise HTTPException(status_code=400, detail=f"unknown performance scope: {scope.upper()}")
    key = cache.performance_key(scope)
    if not refresh:
        cached = cache.get_cache(key, max_age=cache.PERFORMANCE_CACHE_MAX_AGE)
        if cached and cached.get("data_ok") is not False:
            return cached
    with prices.refresh_market_data(refresh):
        return cache.refresh_performance(scope)


@app.get("/api/transactions")
def list_transactions(
    limit: int = 10,
    offset: int = 0,
    asset: str | None = None,
    bucket: str | None = None,
    side: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
    x_dca_read_token: str | None = Header(default=None),
):
    require_read_token(x_dca_read_token)
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    asset_filter, assets = _asset_filter_sql()
    where_parts = [asset_filter]
    params: list[str] = list(assets)
    if asset:
        asset = asset.strip().upper()
        if asset not in VALID_ASSETS:
            raise HTTPException(status_code=400, detail=f"未知资产: {asset}")
        where_parts.append("UPPER(asset) = ?")
        params.append(asset)
    if bucket:
        bucket = bucket.strip().upper()
        if bucket not in VALID_BUCKETS:
            raise HTTPException(status_code=400, detail=f"未知仓位: {bucket}")
        where_parts.append("bucket = ?")
        params.append(bucket)
    if side:
        side = side.strip().lower()
        if side not in {"buy", "sell"}:
            raise HTTPException(status_code=400, detail=f"未知方向: {side}")
        where_parts.append("side = ?")
        params.append(side)
    if date_from:
        where_parts.append("date >= ?")
        params.append(date_from)
    if date_to:
        where_parts.append("date <= ?")
        params.append(date_to)
    if q:
        like = f"%{q.strip()}%"
        where_parts.append("(UPPER(asset) LIKE UPPER(?) OR bucket LIKE ? OR note LIKE ?)")
        params.extend([like, like, like])
    where_sql = " AND ".join(where_parts)
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM transactions WHERE {where_sql}", tuple(params)).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT * FROM transactions
            WHERE {where_sql}
            ORDER BY date DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
    return {"rows": rows_to_dicts(rows), "total": total, "limit": limit, "offset": offset}


@app.post("/api/transactions")
def add_transaction(item: TransactionIn, request: Request, x_dca_token: str | None = Header(default=None)):
    rate_limit_write(request)
    require_write_token(x_dca_token)
    with write_lock():
        backup_db()
        shares = item.shares if item.shares is not None else item.amount_usd / item.price
        if item.side == "sell" and shares > 0:
            shares = -shares
        with connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO transactions(date, bucket, asset, side, amount_usd, price, shares, note, source, legacy_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?, CURRENT_TIMESTAMP)
                """,
                (
                    item.date,
                    item.bucket,
                    item.asset,
                    item.side,
                    item.amount_usd,
                    item.price,
                    shares,
                    item.note,
                    f"manual-{uuid.uuid4().hex}",
                ),
            )
            row = conn.execute("SELECT * FROM transactions WHERE id = ?", (cur.lastrowid,)).fetchone()
            cache.invalidate_trade_caches(conn)
    return dict(row)


@app.put("/api/transactions/{tx_id}")
def update_transaction(tx_id: int, item: TransactionIn, request: Request, x_dca_token: str | None = Header(default=None)):
    rate_limit_write(request)
    require_write_token(x_dca_token)
    with write_lock(), connect() as conn:
        if conn.execute("SELECT 1 FROM transactions WHERE id = ?", (tx_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="交易记录不存在")
        backup_db()
        shares = item.shares if item.shares is not None else item.amount_usd / item.price
        if item.side == "sell" and shares > 0:
            shares = -shares
        conn.execute(
            """
            UPDATE transactions
            SET date=?, bucket=?, asset=?, side=?, amount_usd=?, price=?, shares=?, note=?, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (item.date, item.bucket, item.asset, item.side, item.amount_usd, item.price, shares, item.note, tx_id),
        )
        row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        cache.invalidate_trade_caches(conn)
    return dict(row)


@app.delete("/api/transactions/{tx_id}")
def delete_transaction(tx_id: int, request: Request, x_dca_token: str | None = Header(default=None)):
    rate_limit_write(request)
    require_write_token(x_dca_token)
    with write_lock(), connect() as conn:
        if conn.execute("SELECT 1 FROM transactions WHERE id = ?", (tx_id,)).fetchone() is None:
            return {"deleted": 0}
        backup_db()
        cur = conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        if cur.rowcount:
            cache.invalidate_trade_caches(conn)
    return {"deleted": cur.rowcount}


@app.get("/api/settings")
def settings(x_dca_read_token: str | None = Header(default=None)):
    require_read_token(x_dca_read_token)
    with connect() as conn:
        migration = rows_to_dicts(conn.execute("SELECT * FROM migration_state ORDER BY source").fetchall())
        cache_rows = rows_to_dicts(conn.execute("SELECT cache_key, updated_at FROM api_cache ORDER BY cache_key").fetchall())
    return {
        "write_token_configured": bool(WRITE_TOKEN),
        "read_token_configured": bool(READ_TOKEN),
        "wework_configured": bool(WEWORK_BOT_WEBHOOK),
        "db_path": str(db.DB_PATH),
        "migration_state": migration,
        "cache_state": cache_rows,
        "buckets": portfolio.BUCKET_NAMES,
    }


@app.get("/api/rules")
def rules_api(x_dca_read_token: str | None = Header(default=None)):
    require_read_token(x_dca_read_token)
    return {
        "BTC": "每周一 16:00 北京时间；Proxy vFinal / AHR999 / Puell 按 40% / 25% / 35% 生成 DCA Score，三个指标必须齐全，再按历史分位决定 0/0.5/1/2/4 倍基础金额。",
        "CRCL": "每周二 16:00 北京时间；价格分位、MA60 偏离、距 90 日高点回撤合成并归一化为 DCA Score，决定 0/0.5/1/2 倍基础金额；USDC 24 小时流通量异常下降超过 5% 时暂停。",
        "US_INDEX": "月末美股收盘后计算；下一个美股交易日 16:00 北京时间推送。奇数月 VOO 稳投 1x，偶数月 QQQM 按纳指 PE 分层，跌破 10 月均线时降一级。",
    }


if __name__ == "__main__":
    uvicorn.run("app:app", host=HOST, port=PORT, reload=False, proxy_headers=False)
