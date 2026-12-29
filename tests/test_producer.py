"""Polling and publishing: every trade once, and a failed send is repeated by the next poll."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz
from kafka.errors import KafkaTimeoutError

from demo.fake_dnse import API_KEY, API_SECRET, DemoMarket, FakeDnse, day_of_trades
from kafka_producers import real_data_producer
from kafka_producers.dnse_client import DnseClient
from kafka_producers.real_data_producer import VietnamStockRealDataProducer
from kafka_producers.trade_events import event_key

ZONE = pytz.timezone("Asia/Ho_Chi_Minh")


class FakeKafka:
    def __init__(self):
        self.sent = []
        self.events = []
        self.broken = False

    def send(self, topic, key, value):
        broken = self.broken

        def get(timeout):
            if broken:
                raise KafkaTimeoutError("broker down")

        if not broken:
            self.sent.append(value["quote_time"])
            self.events.append(value)
        return SimpleNamespace(get=get)

    def flush(self):
        pass


@pytest.fixture
def clock(monkeypatch):
    """Set the producer's clock: clock("09:20") or clock("09:20", day=15)."""
    current = {}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current["now"].astimezone(tz)

    def set_time(text, day=14):
        hour, minute = map(int, text.split(":"))
        current["now"] = ZONE.localize(datetime(2026, 1, day, hour, minute))

    monkeypatch.setattr(real_data_producer, "datetime", Clock)
    set_time("09:20")
    return set_time


@pytest.fixture
def producer(clock):
    server = FakeDnse(page_size=2)
    producer = VietnamStockRealDataProducer.__new__(VietnamStockRealDataProducer)
    producer.timezone = ZONE
    producer.source = DnseClient(API_KEY, API_SECRET, server.url)
    producer._published = {}
    producer.data_source = "DEMO"
    producer.ignore_market_hours = False
    producer.vn_market_holidays = set()
    producer.market_open_hour, producer.market_close_hour = 9, 15
    producer.producer = FakeKafka()
    producer.dnse = server
    yield producer
    server.close()


def trades(*clock_times, day="2026-01-14"):
    return day_of_trades(*[(f"{text}.070", 25.0, 100) for text in clock_times], day=day)


def poll(producer):
    events = producer._fetch_new_trades("HPG")
    if events:
        producer._publish_to_kafka("realtime_quotes", "HPG", events)


def test_every_trade_is_published_once_over_several_polls(producer, clock):
    producer.dnse.trades["HPG"] = trades("09:15:01", "09:15:02", "09:15:03")
    poll(producer)
    poll(producer)
    producer.dnse.trades["HPG"] = trades("09:15:01", "09:15:02", "09:15:03", "09:15:03", "09:21:07")
    clock("09:22")
    poll(producer)

    assert producer.producer.sent == ["09:15:01", "09:15:02", "09:15:03", "09:15:03", "09:21:07"]


def test_a_poll_asks_only_for_the_time_since_the_last_trade(producer):
    producer.dnse.trades["HPG"] = trades("09:15:01", "09:19:30")
    poll(producer)
    poll(producer)

    first, *_, last = [int(query["from"]) for query in producer.dnse.queries]
    assert datetime.fromtimestamp(first, ZONE).strftime("%H:%M:%S") == "00:00:00"
    assert datetime.fromtimestamp(last, ZONE).strftime("%H:%M:%S") == "09:18:30"


def test_trades_of_a_failed_send_are_published_by_the_next_poll(producer):
    producer.dnse.trades["HPG"] = trades("09:15:01", "09:15:02", "09:15:03")
    producer.producer.broken = True
    with pytest.raises(KafkaTimeoutError):
        poll(producer)

    producer.producer.broken = False
    poll(producer)

    assert producer.producer.sent == ["09:15:01", "09:15:02", "09:15:03"]


def test_trades_of_a_failed_request_are_fetched_by_the_next_poll(producer, caplog):
    producer.dnse.trades["HPG"] = trades("09:15:01", "09:15:02")
    producer.dnse.fail_with = 429
    poll(producer)
    assert producer.producer.sent == [] and "HTTP 429" in caplog.text

    producer.dnse.fail_with = None
    poll(producer)

    assert producer.producer.sent == ["09:15:01", "09:15:02"]


def test_a_new_day_starts_from_a_new_running_total(producer, clock, caplog):
    producer.dnse.trades["HPG"] = trades("09:15:01", "14:45:00")
    clock("14:50")
    poll(producer)
    producer.dnse.trades["HPG"] += trades("09:15:02", day="2026-01-15")
    clock("09:20", day=15)
    poll(producer)

    assert producer.producer.sent == ["09:15:01", "14:45:00", "09:15:02"]
    assert "in no trade received" not in caplog.text


def test_a_trade_missing_from_the_response_is_logged(producer, caplog):
    rows = trades("09:15:01", "09:15:02", "09:15:03")
    producer.dnse.trades["HPG"] = [rows[0], rows[2]]
    poll(producer)

    assert "100 matched shares are in the day's total but in no trade received" in caplog.text


def test_market_hours_apply_unless_the_demo_ignores_them(producer, clock):
    clock("20:00")
    assert not producer._is_market_open()

    producer.ignore_market_hours = True
    assert producer._is_market_open()


def test_the_demo_market_is_consistent_across_midnight(producer, clock, caplog):
    """The made-up trades must obey the rules the pipeline relies on, or the demo proves nothing."""
    midnight = ZONE.localize(datetime(2026, 1, 15))
    producer.dnse.page_size = 100
    market = DemoMarket(producer.dnse, midnight - timedelta(minutes=2), seed=1)

    clock("23:58")
    events = producer._fetch_new_trades("DEMOA")
    producer._publish_to_kafka("realtime_quotes", "DEMOA", events)
    for second in range(120, -60, -1):
        market.tick(midnight - timedelta(seconds=second))
    clock("00:02", day=15)
    events = producer._fetch_new_trades("DEMOA")
    producer._publish_to_kafka("realtime_quotes", "DEMOA", events)

    today = [event for event in producer.producer.events if event["trade_time"].startswith("2026-01-15")]
    assert today and sum(event["volume"] for event in today) == int(today[-1]["trade_id"])
    assert len({event_key(event) for event in producer.producer.events}) == len(producer.producer.events)
    assert {event["data_source"] for event in producer.producer.events} == {"DEMO"}
    assert "in no trade received" not in caplog.text
