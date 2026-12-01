from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from sqlite3 import Connection
from zoneinfo import ZoneInfo

from .config import BEIJING_TZ, WEWORK_BOT_WEBHOOK
from .db import connect, write_lock
from .rules import Decision, btc_decision, crcl_decision, us_index_decisions
from .us_market_calendar import last_us_trading_day, next_us_trading_day, previous_month


CLAIM_TTL = timedelta(minutes=2)


def _today() -> datetime:
    return datetime.now(ZoneInfo(BEIJING_TZ))


def is_us_index_signal_due(now: datetime | None = None) -> bool:
    now = now or _today()
    if now.hour != 16:
        return False
    year, month = previous_month(now.date())
    signal_day = next_us_trading_day(last_us_trading_day(year, month))
    return now.date() == signal_day


def is_due(decision: Decision, now: datetime | None = None) -> bool:
    now = now or _today()
    if not decision.data_ok:
        return False
    if decision.bucket == "BTC_CYCLE":
        return decision.status in {"buy", "pause"} and now.weekday() == 0 and now.hour == 16
    if decision.bucket == "CRCL_GROWTH":
        return decision.status in {"buy", "pause"} and now.weekday() == 1 and now.hour == 16
    if decision.bucket == "US_INDEX_CORE":
        return decision.recommended_amount > 0 and is_us_index_signal_due(now)
    return False


def _utc_stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _reminder_available(conn: Connection, bucket: str, now: datetime) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM reminder_history
        WHERE bucket = ? AND reminder_date = ?
        AND (channel = 'wework' OR (channel = 'wework_pending' AND sent_at > ?))
        LIMIT 1
        """,
        (bucket, now.date().isoformat(), _utc_stamp(now - CLAIM_TTL)),
    ).fetchone()
    return row is None


def claim_reminder(decision: Decision, reminder_date: str, now: datetime) -> str | None:
    claim = _utc_stamp(now)
    with write_lock(), connect() as conn:
        if not _reminder_available(conn, decision.bucket, now):
            return None
        conn.execute(
            "DELETE FROM reminder_history WHERE channel = 'wework_pending' AND reminder_date < ?",
            (reminder_date,),
        )
        cur = conn.execute(
            """
            INSERT INTO reminder_history(bucket, asset, reminder_date, channel, sent_at)
            VALUES (?, ?, ?, 'wework_pending', ?)
            ON CONFLICT(bucket, asset, reminder_date, channel) DO UPDATE SET sent_at = excluded.sent_at
            WHERE reminder_history.sent_at <= ?
            """,
            (decision.bucket, decision.asset, reminder_date, claim, _utc_stamp(now - CLAIM_TTL)),
        )
        return claim if cur.rowcount == 1 else None


def finish_reminder(decision: Decision, reminder_date: str, claim: str, sent: bool) -> None:
    with write_lock(), connect() as conn:
        removed = conn.execute(
            """
            DELETE FROM reminder_history
            WHERE bucket=? AND asset=? AND reminder_date=? AND channel='wework_pending' AND sent_at=?
            """,
            (decision.bucket, decision.asset, reminder_date, claim),
        )
        if removed.rowcount and sent:
            conn.execute(
                """
                INSERT OR IGNORE INTO reminder_history(bucket, asset, reminder_date, channel, sent_at)
                VALUES (?, ?, ?, 'wework', ?)
                """,
                (decision.bucket, decision.asset, reminder_date, datetime.now(timezone.utc).isoformat()),
            )


def send_wework_text(content: str) -> bool:
    if not WEWORK_BOT_WEBHOOK:
        print("WEWORK_BOT_WEBHOOK not configured; skip reminder.")
        return False
    payload = json.dumps({"msgtype": "text", "text": {"content": content}}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        WEWORK_BOT_WEBHOOK,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
        print(f"WeWork send failed: {exc}")
        return False
    if data.get("errcode") != 0:
        print(f"WeWork send failed: {data}")
        return False
    return True


def message(decision: Decision) -> str:
    price = "-" if decision.price is None else f"${decision.price:,.2f}"
    quote = decision.metrics.get("spot_quote") if decision.asset == "BTC" else decision.metrics.get("market_quote")
    if quote and decision.asset == "BTC" and decision.price is not None:
        price = f"{decision.price:,.2f} USDT"
    lines = [
        f"三仓定投提醒 - {decision.asset}",
        f">仓位：{decision.bucket_name}",
        f">动作：{decision.action}",
        f">建议金额：${decision.recommended_amount:,.2f}",
        f">当前价格：{price}",
        f">原因：{decision.reason}",
        f">窗口：{decision.next_window}",
    ]
    if quote:
        quote_time = quote["updated_at"]
        collected_at = datetime.fromisoformat(quote_time).astimezone(ZoneInfo(BEIJING_TZ))
        source = "币安现货 BTC/USDT" if decision.asset == "BTC" else f"币安美股 {decision.asset}"
        lines[5:5] = [
            f">行情来源：{source}",
            f">取价时间：{collected_at:%Y-%m-%d %H:%M:%S} 北京时间",
        ]
    return "\n".join(lines)


def send_due_reminders() -> dict:
    now = _today()
    reminder_date = now.date().isoformat()
    sent = []
    skipped = []
    failed = []
    due_decisions = []
    if now.hour == 16:
        with connect() as conn:
            btc_due = now.weekday() == 0 and _reminder_available(conn, "BTC_CYCLE", now)
            crcl_due = now.weekday() == 1 and _reminder_available(conn, "CRCL_GROWTH", now)
            index_due = is_us_index_signal_due(now) and _reminder_available(conn, "US_INDEX_CORE", now)
        if btc_due:
            due_decisions.append(btc_decision())
        if crcl_due:
            due_decisions.append(crcl_decision())
        if index_due:
            due_decisions.extend(us_index_decisions())

    for decision in due_decisions:
        dispatch_time = _today()
        if dispatch_time.date() != now.date() or not is_due(decision, dispatch_time):
            skipped.append(decision.asset)
            continue
        content = message(decision)
        claim = claim_reminder(decision, reminder_date, dispatch_time)
        if claim is None:
            skipped.append(decision.asset)
            continue
        ok = False
        try:
            ok = send_wework_text(content)
        finally:
            finish_reminder(decision, reminder_date, claim, ok)
        if ok:
            sent.append(decision.asset)
        else:
            failed.append(decision.asset)
    return {"date": reminder_date, "sent": sent, "skipped": skipped, "failed": failed}
