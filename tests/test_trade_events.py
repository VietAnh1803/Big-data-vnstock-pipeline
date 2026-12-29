"""One provider page -> one event per matched trade, with nothing made up."""

from datetime import datetime

import pandas as pd
import pytz

from kafka_producers.trade_events import event_key, page_to_events

POLLED_AT = datetime.now(pytz.timezone("Asia/Ho_Chi_Minh")).replace(2026, 1, 14, 10, 0, 0, 0)


def kbs_page(*trades):
    """A page as vnstock returns it for KBS: newest first, naive Vietnam time."""
    rows = [
        {"time": pd.Timestamp(time), "price": price, "volume": volume, "match_type": "buy", "id": f"{time}_{price}_{volume}"}
        for time, price, volume in trades
    ]
    return pd.DataFrame(rows[::-1])


def test_session_prices_are_null_when_the_provider_does_not_send_them():
    [event] = page_to_events(kbs_page(("2026-01-14 09:15:03", 25.0, 100)), "HPG", POLLED_AT)

    assert event["price"] == 25.0
    assert [event[name] for name in ("high", "low", "open_price", "close_price")] == [None] * 4
    assert event["change"] is None and event["percent_change"] is None


def test_session_prices_are_passed_through_when_present():
    page = kbs_page(("2026-01-14 09:15:03", 25.0, 100)).assign(high=25.4, low=24.6, open=24.9)

    [event] = page_to_events(page, "HPG", POLLED_AT)

    assert (event["high"], event["low"], event["open_price"]) == (25.4, 24.6, 24.9)


def test_event_time_is_the_match_time_not_the_polling_time():
    [event] = page_to_events(kbs_page(("2026-01-14 09:15:03", 25.0, 100)), "HPG", POLLED_AT)

    assert event["trade_time"] == "2026-01-14T09:15:03+07:00"
    assert event["ingest_time"].startswith("2026-01-14T10:00:00")


def test_bare_clock_time_belongs_to_the_polling_day():
    page = pd.DataFrame([{"time": "09:15:03", "price": 25.0, "volume": 100}])

    [event] = page_to_events(page, "HPG", POLLED_AT)

    assert event["trade_time"] == "2026-01-14T09:15:03+07:00"


def test_events_are_ordered_and_change_is_against_the_previous_trade():
    page = kbs_page(("2026-01-14 09:15:03", 25.0, 100), ("2026-01-14 09:15:09", 25.5, 300))

    first, second = page_to_events(page, "HPG", POLLED_AT)

    assert (first["price"], second["price"]) == (25.0, 25.5)
    assert (second["change"], second["percent_change"]) == (0.5, 2.0)


def test_identical_trades_in_one_second_keep_separate_keys():
    same = ("2026-01-14 09:15:03", 25.0, 100)

    events = page_to_events(kbs_page(same, same, same), "HPG", POLLED_AT)

    assert len({event_key(event) for event in events}) == 3


def test_polling_the_same_trades_again_gives_the_same_keys():
    trades = [("2026-01-14 09:15:03", 25.0, 100), ("2026-01-14 09:15:03", 25.0, 100), ("2026-01-14 09:15:09", 25.5, 300)]
    first_poll = page_to_events(kbs_page(*trades), "HPG", POLLED_AT)
    # The next page is cut in the middle of 09:15:03 and has one new trade.
    second_poll = page_to_events(kbs_page(*trades[1:], ("2026-01-14 09:16:00", 25.6, 50)), "HPG", POLLED_AT)

    new = {event_key(e) for e in second_poll} - {event_key(e) for e in first_poll}

    assert [time for _, time, _ in new] == ["2026-01-14T09:16:00+07:00"]


def test_trades_without_price_volume_or_time_are_skipped():
    page = pd.DataFrame(
        [
            {"time": "2026-01-14 09:15:03", "price": None, "volume": 100},
            {"time": "2026-01-14 09:15:04", "price": 25.0, "volume": None},
            {"time": "not a time", "price": 25.0, "volume": 100},
            {"time": "2026-01-14 09:15:05", "price": 25.0, "volume": 100},
        ]
    )

    assert [e["quote_time"] for e in page_to_events(page, "HPG", POLLED_AT)] == ["09:15:05"]
