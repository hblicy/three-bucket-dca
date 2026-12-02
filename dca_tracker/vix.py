from __future__ import annotations

import csv
import logging
import math
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import requests

from . import cache
from .db import write_lock
from .notify import CLAIM_TTL
from .us_market_calendar import last_completed_us_trading_day


SOURCE_URL = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
STATE_KEY = "cboe_vix"
BUY_THRESHOLD = 30
SELL_THRESHOLD = 15
VIX_CLOSE_DELAY = timedelta(minutes=15)
logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _signal(value: float) -> str | None:
    if value >= BUY_THRESHOLD:
        return "buy"
    if value <= SELL_THRESHOLD:
        return "sell"
    return None


def _fetch_reading(session: str) -> dict:
    response = requests.get(SOURCE_URL, timeout=8)
    response.raise_for_status()
    rows = csv.DictReader(response.text.lstrip("\ufeff").splitlines(), strict=True)
    if not {"DATE", "CLOSE"}.issubset(rows.fieldnames or []):
        raise ValueError("Cboe VIX 日线缺少 DATE 或 CLOSE 字段")
    # Cboe publishes the file in ascending trade-date order.
    latest = None
    for row in rows:
        latest = row
    if not latest or not latest["DATE"] or not latest["CLOSE"]:
        raise ValueError("Cboe VIX 日线缺少最新收盘数据")
    as_of = datetime.strptime(latest["DATE"], "%m/%d/%Y").date().isoformat()
    value = float(latest["CLOSE"])
    if as_of > session or not math.isfinite(value) or value <= 0:
        raise ValueError(f"Cboe VIX 收盘数据无效，数据日期={as_of}，最近已收盘交易日={session}")
    return {"value": value, "as_of": as_of}


def snapshot(*, now: datetime | None = None) -> dict:
    state = cache.get_cache(STATE_KEY)
    if state is None:
        return {"value": None, "as_of": None, "stale": False, "signal": None}
    session = last_completed_us_trading_day(now or _now(), close_delay=VIX_CLOSE_DELAY).isoformat()
    return {
        "value": state["value"],
        "as_of": state["as_of"],
        "stale": state["as_of"] != session,
        "signal": _signal(state["value"]),
    }


def poll(send: Callable[[str], bool], *, now: datetime | None = None) -> str:
    now = now or _now()
    session = last_completed_us_trading_day(now, close_delay=VIX_CLOSE_DELAY).isoformat()
    state = cache.get_cache(STATE_KEY)
    reading = None
    if state is None or state["as_of"] < session:
        try:
            reading = _fetch_reading(session)
        except (requests.RequestException, csv.Error, ValueError):
            logger.warning("Cboe VIX fetch failed: source=%s session=%s", SOURCE_URL, session, exc_info=True)
            return "unavailable"

    with write_lock():
        state = cache.get_cache(STATE_KEY)
        if reading and (state is None or state["as_of"] < reading["as_of"]):
            state = {**reading, "sent": False, "pending_since": None}
            cache.set_cache(STATE_KEY, state)
        if state["as_of"] != session:
            return "awaiting_close" if state["as_of"] < session else "outdated"
        signal = _signal(state["value"])
        if signal is None or state["sent"]:
            return "unchanged"
        pending = state["pending_since"]
        if pending and now - datetime.fromisoformat(pending) < CLAIM_TTL:
            return "in_progress"
        claim = now.isoformat()
        state.pop("cache", None)
        state["pending_since"] = claim
        cache.set_cache(STATE_KEY, state)

    rule = f"买入（VIX ≥ {BUY_THRESHOLD}）" if signal == "buy" else f"卖出（VIX ≤ {SELL_THRESHOLD}）"
    message = f"VIX 指数提醒\n{rule}\nVIX 收盘值：{state['value']:.2f}\n美东交易日：{session}\n来源：Cboe"
    sent = False
    try:
        sent = send(message)
    finally:
        with write_lock():
            current = cache.get_cache(STATE_KEY)
            if current and current["as_of"] == session and current["pending_since"] == claim:
                current.pop("cache", None)
                current.update(sent=sent, pending_since=None)
                cache.set_cache(STATE_KEY, current)
    return "sent" if sent else "send_failed"
