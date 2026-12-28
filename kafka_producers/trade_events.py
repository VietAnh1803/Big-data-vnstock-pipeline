"""
Turn a vnstock intraday page into one event per matched trade.

What the provider returns (checked in the vnstock v3.5.0 source, KBS and VCI):
- `volume` is the size of ONE matched trade (KBS `FV`, VCI `matchVol`). It is not
  the cumulative volume of the day, so it can be summed only if every trade is
  counted exactly once.
- `time` is the match time in Vietnam local time, with a precision of one second.
- `id` is unique for VCI, but KBS builds it from time + price + volume, so two
  identical trades in the same second share one id.

An event is therefore identified by (ticker, trade_time, trade_id).
This module has no Kafka or vnstock dependency, so it can be tested on its own.
"""

from collections import Counter
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Tuple

import pandas as pd

PRICE_FIELDS = ("price", "match_price", "averagePrice", "close")
VOLUME_FIELDS = ("volume", "match_volume", "match_qtty")
TIME_FIELDS = ("time", "match_time")
CHANGE_FIELDS = ("price_change", "change", "prevPriceChange")

EventKey = Tuple[str, str, str]


def _first_value(row: Mapping[str, Any], names) -> Optional[Any]:
    """Return the first field that is present and not null."""
    for name in names:
        value = row.get(name)
        if value is not None and not pd.isna(value):
            return value
    return None


def _number(row: Mapping[str, Any], *names: str) -> Optional[float]:
    value = pd.to_numeric(_first_value(row, names), errors="coerce")
    return None if value is None or pd.isna(value) else float(value)


def parse_trade_time(raw: Any, polled_at: datetime) -> Optional[datetime]:
    """
    Parse the provider's match time as a timezone-aware datetime.

    Naive values are Vietnam local time. A bare HH:MM:SS belongs to the polling day.
    Returns None when the value cannot be parsed: a trade without a time is
    rejected instead of being stamped with the polling time.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if len(text) <= 8 and ":" in text:
        text = f"{polled_at.date().isoformat()} {text}"
    parsed = pd.to_datetime(text, errors="coerce")
    if pd.isna(parsed):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.tz_localize(polled_at.tzinfo)
    return parsed.tz_convert(polled_at.tzinfo).to_pydatetime()


def event_key(event: Mapping[str, Any]) -> EventKey:
    return event["ticker"], event["trade_time"], event["trade_id"]


def page_to_events(page: pd.DataFrame, ticker: str, polled_at: datetime) -> List[Dict[str, Any]]:
    """
    Convert one page of trades to events, oldest first.

    Nothing is estimated. Session open/high/low/close stay null unless the provider
    sends them; the one-minute OHLC is derived from observed prices in the fact load.
    `change` is the provider's value, or the difference to the previous trade in this
    page, or null when there is no previous trade.
    """
    trades = []
    for row in page.to_dict("records"):
        price = _number(row, *PRICE_FIELDS)
        volume = _number(row, *VOLUME_FIELDS)
        trade_time = parse_trade_time(_first_value(row, TIME_FIELDS), polled_at)
        if price is None or volume is None or trade_time is None:
            continue
        trades.append((trade_time, price, int(volume), row))
    trades.sort(key=lambda trade: trade[0])

    events: List[Dict[str, Any]] = []
    occurrences: Counter = Counter()
    previous_price: Optional[float] = None
    for trade_time, price, volume, row in trades:
        # Number identical trades of the same second (#1, #2, ...). If the page starts in
        # the middle of a second the numbers are lower, never higher, so a trade
        # can never be counted twice.
        base_id = str(_first_value(row, ("id",)) or f"{price:g}_{volume}")
        repeat = occurrences[(trade_time, base_id)]
        occurrences[(trade_time, base_id)] += 1

        change = _number(row, *CHANGE_FIELDS)
        if change is None and previous_price is not None:
            change = price - previous_price
        base_price = price - change if change is not None else None
        previous_price = price

        events.append(
            {
                "ticker": ticker,
                "trade_time": trade_time.isoformat(),
                "trade_id": base_id if repeat == 0 else f"{base_id}#{repeat}",
                "price": round(price, 2),
                "volume": volume,
                "change": None if change is None else round(change, 2),
                "percent_change": round(change / base_price * 100, 2) if base_price else None,
                "high": _number(row, "high"),
                "low": _number(row, "low"),
                "open_price": _number(row, "open", "open_price"),
                "close_price": _number(row, "close", "close_price"),
                "quote_time": trade_time.strftime("%H:%M:%S"),
                "ingest_time": polled_at.isoformat(),
                "data_source": "VNStock Real Data",
            }
        )
    return events
