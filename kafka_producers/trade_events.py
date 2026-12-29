"""
Turn DNSE trades into one event per matched trade.

What GET /price/{symbol}/trades returns, and how it is read here:
- `matchQtty` is the size of ONE matched trade, `totalVolumeTraded` the running total of
  the day. For stocks both are in units of 10 shares. The documentation does not say so,
  but in its two stock examples totalVolumeTraded * average price equals grossTradeAmount
  (billion VND) only with a factor of 10.
- `time` is Vietnam local time (UTC+7) with milliseconds, documented in the DNSE
  changelog of 2026-05-26.
- There is no trade id. Every trade raises the running total, so the total after the trade
  identifies it within a day, also when two identical trades share one millisecond.

An event is therefore identified by (ticker, trade_time, trade_id), where trade_id is the
running total in shares. It is zero-padded, so sorting the text gives the matching order.
This module has no Kafka or HTTP dependency, so it can be tested on its own.
"""

from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

SHARES_PER_VOLUME_UNIT = 10

EventKey = Tuple[str, str, str]


def _number(value: Any) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _shares(value: Any) -> Optional[int]:
    number = _number(value)
    return None if number is None else round(number * SHARES_PER_VOLUME_UNIT)


def parse_trade_time(raw: Any, polled_at: datetime) -> Optional[datetime]:
    """
    Parse the match time as a timezone-aware datetime; naive values are Vietnam time.

    Returns None when the value cannot be parsed: a trade without a time is rejected
    instead of being stamped with the polling time.
    """
    try:
        parsed = datetime.fromisoformat(str(raw).strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=polled_at.tzinfo)
    return parsed.astimezone(polled_at.tzinfo)


def event_key(event: Mapping[str, Any]) -> EventKey:
    return event["ticker"], event["trade_time"], event["trade_id"]


def missing_shares(events: List[Mapping[str, Any]], total_before: int) -> int:
    """
    Shares matched after `total_before` that no event accounts for; 0 when nothing is missing.

    `events` must be in matching order. The running total makes a lost trade visible.
    """
    if not events:
        return 0
    return int(events[-1]["trade_id"]) - total_before - sum(event["volume"] for event in events)


def trades_to_events(
    trades: Iterable[Mapping[str, Any]], ticker: str, polled_at: datetime, data_source: str = "DNSE"
) -> List[Dict[str, Any]]:
    """
    Convert DNSE trades to events, in matching order.

    Nothing is estimated. `high`, `low` and `open_price` are the session values sent by
    DNSE; `close_price` stays null. `change` is the difference to the previous trade in
    this list, or null for the first one.
    """
    parsed = []
    for row in trades:
        price = _number(row.get("matchPrice"))
        volume = _shares(row.get("matchQtty"))
        total = _shares(row.get("totalVolumeTraded"))
        trade_time = parse_trade_time(row.get("time"), polled_at)
        if price is None or volume is None or total is None or trade_time is None:
            continue
        parsed.append((trade_time, total, price, volume, row))
    parsed.sort(key=lambda trade: trade[:2])

    events: List[Dict[str, Any]] = []
    previous_price: Optional[float] = None
    for trade_time, total, price, volume, row in parsed:
        change = None if previous_price is None else price - previous_price
        percent_change = round(change / previous_price * 100, 2) if previous_price else None
        previous_price = price

        events.append(
            {
                "ticker": ticker,
                "trade_time": trade_time.isoformat(timespec="milliseconds"),
                "trade_id": f"{total:012d}",
                "price": round(price, 2),
                "volume": volume,
                "change": None if change is None else round(change, 2),
                "percent_change": percent_change,
                "high": _number(row.get("highestPrice")),
                "low": _number(row.get("lowestPrice")),
                "open_price": _number(row.get("openPrice")),
                "close_price": None,
                "quote_time": trade_time.strftime("%H:%M:%S"),
                "ingest_time": polled_at.isoformat(),
                "data_source": data_source,
            }
        )
    return events
