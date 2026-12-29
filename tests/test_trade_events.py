"""DNSE rows -> one event per matched trade, with nothing made up."""

from datetime import datetime

import pytz

from demo.fake_dnse import day_of_trades
from kafka_producers.trade_events import event_key, missing_shares, trades_to_events

POLLED_AT = datetime.now(pytz.timezone("Asia/Ho_Chi_Minh")).replace(2026, 1, 14, 10, 0, 0, 0)


def events_of(*trades):
    """Newest first, as the API may send them."""
    return trades_to_events(day_of_trades(*trades)[::-1], "HPG", POLLED_AT)


def test_volume_is_the_size_of_one_trade_in_shares():
    first, second = events_of(("09:15:03.070", 25.0, 100), ("09:15:09.500", 25.5, 300))

    assert (first["volume"], second["volume"]) == (100, 300)


def test_volume_unit_agrees_with_the_documented_examples():
    """matchQtty * 10 is the only reading that gives DNSE's own grossTradeAmount (billion VND)."""
    documented = [
        # totalVolumeTraded, price in thousand VND, grossTradeAmount
        (12070, 87.872, 10.60617),  # REST example, with its average price
        (1184240, 24.25, 287.17458),  # WebSocket example, no average: its open price, low 24.15, high 24.35
    ]
    for total, price, amount in documented:
        row = day_of_trades(("10:29:51.070", price, 100))[0] | {"totalVolumeTraded": total}
        [event] = trades_to_events([row], "HPG", POLLED_AT)
        value = int(event["trade_id"]) * price * 1_000 / 1e9
        assert abs(value - amount) / amount < 0.001


def test_event_time_is_the_match_time_in_vietnam_with_milliseconds():
    [event] = events_of(("09:15:03.070", 25.0, 100))

    assert event["trade_time"] == "2026-01-14T09:15:03.070+07:00"
    assert event["ingest_time"].startswith("2026-01-14T10:00:00")


def test_both_documented_time_formats_give_the_same_key():
    row = day_of_trades(("09:15:03.070", 25.0, 100))[0]
    iso = row | {"time": "2026-01-14T09:15:03.070"}

    assert event_key(trades_to_events([row], "HPG", POLLED_AT)[0]) == event_key(
        trades_to_events([iso], "HPG", POLLED_AT)[0]
    )


def test_identical_trades_in_one_millisecond_keep_separate_keys():
    same = ("09:15:03.070", 25.0, 100)

    events = events_of(same, same, same)

    assert len({event_key(event) for event in events}) == 3


def test_sorting_the_keys_as_text_gives_the_matching_order():
    """The consumer loads by (time, trade_id), which decides the open and close of a minute."""
    events = events_of(("09:15:03.070", 25.0, 9_900), ("09:15:03.070", 25.1, 200), ("09:15:03.070", 25.2, 100))

    assert [event["price"] for event in events] == [25.0, 25.1, 25.2]
    assert sorted(events, key=event_key) == events


def test_a_page_cut_anywhere_gives_the_same_keys():
    rows = day_of_trades(("09:15:03.070", 25.0, 100), ("09:15:03.070", 25.0, 100), ("09:15:09.000", 25.5, 300))

    whole_day = trades_to_events(rows, "HPG", POLLED_AT)
    later_page = trades_to_events(rows[1:], "HPG", POLLED_AT)

    assert [event_key(e) for e in later_page] == [event_key(e) for e in whole_day[1:]]


def test_change_is_against_the_previous_trade_and_session_prices_come_from_the_source():
    first, second = events_of(("09:15:03.070", 25.0, 100), ("09:15:09.000", 25.5, 300))

    assert first["change"] is None and first["percent_change"] is None
    assert (second["change"], second["percent_change"]) == (0.5, 2.0)
    assert (second["open_price"], second["high"], second["low"]) == (25.0, 25.5, 25.0)
    assert second["close_price"] is None


def test_a_trade_that_was_not_received_shows_up_in_the_running_total():
    events = events_of(("09:15:03.070", 25.0, 100), ("09:15:05.000", 25.0, 700), ("09:15:09.000", 25.5, 300))

    assert missing_shares(events, total_before=0) == 0
    assert missing_shares([events[0], events[2]], total_before=0) == 700
    assert missing_shares(events[2:], total_before=800) == 0


def test_trades_without_price_volume_or_time_are_skipped():
    good = day_of_trades(("09:15:05.000", 25.0, 100))[0]
    bad = [good | {"matchPrice": None}, good | {"matchQtty": None}, good | {"totalVolumeTraded": None}]
    bad += [good | {"time": "not a time"}, good | {"time": None}]

    assert [e["quote_time"] for e in trades_to_events(bad + [good], "HPG", POLLED_AT)] == ["09:15:05"]
