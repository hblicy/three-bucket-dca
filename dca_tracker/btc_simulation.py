"""Replay actual BTC buys alongside two paper strategies. No order or notification hooks."""
from __future__ import annotations

import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

import pandas as pd

from . import db, prices
from .config import BEIJING_TZ


START = "2026-01-04"
HISTORY_START = "2017-08-17"
FEE = 0.001
_MARKET_LOCK = threading.Lock()
_WARMUP: pd.Series | None = None
_BAR_CACHE: tuple[datetime, pd.DataFrame] | None = None
_BAR_TTL = timedelta(seconds=60)
_STEP = timedelta(hours=4)
# Peak drawdown %, fraction of the original net sale, optional score percentile.
TIERS = {
    "E": [(50, .10, "p25"), (60, .20, None), (65, .25, "p10"), (70, .25, None), (75, .20, None)],
    "B": [(60, 1 / 3, None), (70, 1 / 3, None), (75, 1 / 3, None)],
}


@dataclass
class Lot:
    date: str
    proceeds: float
    filled: set[int] = field(default_factory=set)
    spent: float = 0

    @property
    def remaining(self):
        return self.proceeds - self.spent


@dataclass
class Account:
    plan: str
    btc: float = 0
    units: float = 0
    peak: float = 1
    drawdown: float = 0
    lots: list[Lot] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)

    @property
    def cash(self):
        return sum(lot.remaining for lot in self.lots)

    def value(self, price):
        return self.btc * price + self.cash

    def deposit(self, amount, shares, price):
        # Issue units before adding the external cash flow. Ledger shares are already net.
        nav = self.value(price) / self.units if self.units else 1
        self.units += amount / nav
        self.btc += shares

    def mark(self, high, low):
        if self.units:
            # Conservatively allow the high to precede the low within a four-hour bar.
            self.peak = max(self.peak, self.value(high) / self.units)
            self.drawdown = min(self.drawdown, self.value(low) / self.units / self.peak - 1)

    def trade(self, day, price, down, up, drop, score):
        if down and self.btc:
            sold = self.btc * .65
            self.btc -= sold
            proceeds = sold * price * (1 - FEE)
            self.lots.append(Lot(day, proceeds))
            self.events.append(dict(day=day, reason="跌破 MA50 · 减仓 65%", price=price,
                                    btc=-sold, cash=proceeds, lot=day))
        for lot in self.lots:
            if lot.date == day:
                continue
            if self.plan == "E" and up:
                reason, cost = "站回 MA50 · 买回余款", lot.remaining
            else:
                triggers, cost = [], 0
                for depth, weight, gate in TIERS[self.plan]:
                    if depth in lot.filled or drop < depth:
                        continue
                    if gate and score["dca_score"] > score[gate]:
                        continue
                    triggers.append(f"{depth}%" + (f" 且 ≤ {gate.upper()}" if gate else ""))
                    lot.filled.add(depth)
                    cost += lot.proceeds * weight
                if not triggers:
                    continue
                reason = "买回 · " + "、".join(triggers)
                if len(lot.filled) == len(TIERS[self.plan]):
                    cost = lot.remaining
            bought = cost * (1 - FEE) / price
            self.btc += bought
            lot.spent += cost
            self.events.append(dict(day=day, reason=reason, price=price, btc=bought, cash=-cost, lot=lot.date))
        self.lots = [lot for lot in self.lots if lot.remaining > 1e-10]


def _updated_bars(now, cached):
    expected = pd.Timestamp(now).tz_convert(None).floor("4h")
    # Always re-fetch the last, previously unfinished candle, including across a rollover.
    cursor = cached.index[-1] if cached is not None else pd.Timestamp(START)
    end = int(now.timestamp() * 1000)
    for attempt in range(3):
        start = int(cursor.tz_localize("UTC").timestamp() * 1000)
        tail = prices._binance_klines(start, end, "4h")
        if tail.index[0] != cursor:
            raise RuntimeError("币安 BTCUSDT 4 小时行情覆盖不完整，已停止模拟")
        if ((tail.High < tail.Open) | (tail.High < tail.Close) |
                (tail.Low > tail.Open) | (tail.Low > tail.Close)).any():
            raise RuntimeError("币安 BTCUSDT 4 小时高低价异常，已停止模拟")
        bars = tail if cached is None else pd.concat([cached.iloc[:-1], tail])
        if bars.index[-1] == expected:
            return bars
        if bars.index[-1] != expected - _STEP or attempt == 2:
            raise RuntimeError("币安 BTCUSDT 4 小时行情覆盖不完整，已停止模拟，请稍后重试")
        # At the boundary the new opening price may not be published yet.
        cached, cursor = bars, bars.index[-1]
        time.sleep(attempt + 1)


def _market(now):
    global _WARMUP, _BAR_CACHE
    with _MARKET_LOCK:
        if _WARMUP is None:
            first = pd.Timestamp(HISTORY_START, tz="UTC")
            start = pd.Timestamp(START, tz="UTC")
            days = prices._binance_klines(int(first.timestamp() * 1000), int(start.timestamp() * 1000) - 1, "1d")
            if days.index[0] != first.tz_localize(None) or days.index[-1] != start.tz_localize(None) - timedelta(days=1):
                raise RuntimeError("币安 BTCUSDT 历史日线覆盖不完整，已停止模拟")
            _WARMUP = days.Close.copy()
        cached_at, bars = _BAR_CACHE or (None, None)
        # Request timestamps precede lock acquisition, so either request can arrive here first.
        if (bars is None or abs(now - cached_at) >= _BAR_TTL or
                bars.index[-1] != pd.Timestamp(now).tz_convert(None).floor("4h")):
            # An older queued request must not roll back a newer snapshot.
            if cached_at is not None and now < cached_at:
                bars = None
            bars = _updated_bars(now, bars)
            if cached_at is None or now >= cached_at:
                _BAR_CACHE = (now, bars)
        daily = pd.concat([_WARMUP, bars.Close.resample("1D").last()]).rename("Price")
        return daily, bars.copy()


def _halving_for_score(day, cache):
    # The year only gates cache validation. The actual block time determines the reward.
    decision = day + timedelta(hours=8)
    if cache:
        event = cache["halving_time"]
        if event is not None:
            if event > decision:
                return None
            confirmations = cache["tip_height"] - prices.BTC_2028_HALVING_HEIGHT + 1
            if (confirmations >= prices.BTC_HALVING_FINALITY_CONFIRMATIONS or
                    cache["age"] <= prices.BTC_HALVING_NEAR_CACHE_MAX_AGE):
                return event
        else:
            checked = pd.Timestamp(cache["checked_at"]).tz_convert(None)
            remaining = prices.BTC_2028_HALVING_HEIGHT - cache["tip_height"]
            ttl = (prices.BTC_HALVING_NEAR_CACHE_MAX_AGE if remaining <= prices.BTC_HALVING_NEAR_TARGET_BLOCKS
                   else prices.BTC_HALVING_CACHE_MAX_AGE)
            if checked >= decision or cache["age"] <= ttl:
                return None
    if day.year < 2028:
        return None
    raise RuntimeError(f"{day:%Y-%m-%d} BTC 减半缓存缺失或未能确认当时的区块奖励，请先更新 BTC 指标")


def _score(history, day, snapshot, halving):
    # Only the 04:00–08:00 UTC candle has closed at the Monday decision.
    series = history.copy()
    series.loc[day] = snapshot
    result = prices._btc_indicators_from_history(series.rename_axis("Date").reset_index(), halving)
    score = result.iloc[-1][["dca_score", "p10", "p25"]].to_dict()
    if not all(isfinite(value) for value in score.values()):
        raise RuntimeError(f"{day:%Y-%m-%d} BTC 分位数据不足，已停止模拟")
    return score


def _replay(buys, daily, bars, today):
    by_day = defaultdict(list)
    for row in buys:
        by_day[row["date"]].append(row)
    strategies = [Account("E"), Account("B")]
    baseline = Account("baseline")
    accounts = [*strategies, baseline]
    weekly = daily[daily.index.weekday == 6]
    # Compare integer cents to the rolling sum to avoid rounding a touch into a cross.
    cents = (weekly * 100).round()
    total = cents.rolling(50).sum()
    ma = total / 5000
    distance = cents * 50 - total
    direction = distance.mask(distance == 0).ffill()
    halving_cache = prices._read_btc_halving_cache()
    signal = None
    previous = None
    for bar in bars.itertuples():
        stamp = bar.Index
        if stamp.hour == 8:
            day = stamp.date().isoformat()
            if stamp.weekday() == 0:
                monday = stamp.normalize()
                sunday = monday - timedelta(days=1)
                prior = sunday - timedelta(days=7)
                before, current = direction[prior], direction[sunday]
                down, up = before > 0 > current, before < 0 < current
                history = daily.loc[:sunday]
                peak = float(history.max())
                drop = (peak - previous) * 100 / peak
                score = None
                if not up and any(depth <= drop and depth not in lot.filled
                                  for lot in strategies[0].lots for depth in (50, 65)):
                    score = _score(history, monday, previous, _halving_for_score(monday, halving_cache))
                for account in strategies:
                    account.trade(day, bar.Open, down, up, drop, score)
                signal = dict(day=day, weekly=float(weekly[sunday]), ma50=float(ma[sunday]),
                              peak=peak, snapshot=previous, drop=drop)
            for row in by_day.pop(day, []):
                for account in accounts:
                    account.deposit(row["amount_usd"], row["shares"], bar.Open)
        previous = bar.Close
        for account in accounts:
            account.mark(bar.High, bar.Low)

    # Include buys already entered today before 16:00 Beijing, without anticipating a signal.
    for row in by_day.pop(today, []):
        for account in accounts:
            account.deposit(row["amount_usd"], row["shares"], previous)
            account.mark(previous, previous)
    if by_day:
        raise RuntimeError("存在未能匹配行情日期的 BTC 买入记录")
    principal = sum(row["amount_usd"] for row in buys)
    reference = baseline.value(previous)

    def summary(account):
        value = account.value(previous)
        return dict(plan=account.plan, btc=account.btc, cash=account.cash, value=value,
                    return_pct=(value / principal - 1) * 100, drawdown_pct=account.drawdown * 100,
                    vs_baseline=value - reference, events=account.events)

    return dict(principal=principal, price=previous, signal=signal, baseline=summary(baseline),
                accounts=[summary(account) for account in strategies])


def simulate():
    now = datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo(BEIJING_TZ))
    today = local.date().isoformat()
    with closing(sqlite3.connect(db.DB_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT date, lower(side) AS side, amount_usd, shares FROM transactions "
            "WHERE upper(asset)='BTC' AND date BETWEEN ? AND ? ORDER BY date, id", (START, today)
        ).fetchall()
    buys = [row for row in rows if row["side"] == "buy"]
    result = dict(start=START, as_of=local.strftime("%Y-%m-%d %H:%M"), count=len(buys), excluded=len(rows) - len(buys))
    if not buys:
        return result
    if any(prices._positive_real(row[key]) is None for row in buys for key in ("amount_usd", "shares")):
        raise RuntimeError("BTC 买入金额或数量无效，已停止模拟")
    daily, bars = _market(now)
    return dict(result, last_buy=buys[-1]["date"], **_replay(buys, daily, bars, today))
