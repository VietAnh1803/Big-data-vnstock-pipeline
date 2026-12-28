"""Publishing: new trades only, and a failed send is repeated by the next poll."""

from types import SimpleNamespace

import pandas as pd
import pytest
import pytz
from kafka.errors import KafkaTimeoutError

from kafka_producers.real_data_producer import VietnamStockRealDataProducer


class FakeKafka:
    def __init__(self):
        self.sent = []
        self.broken = False

    def send(self, topic, key, value):
        broken = self.broken

        def get(timeout):
            if broken:
                raise KafkaTimeoutError("broker down")

        if not broken:
            self.sent.append(value["quote_time"])
        return SimpleNamespace(get=get)

    def flush(self):
        pass


@pytest.fixture
def producer():
    producer = VietnamStockRealDataProducer.__new__(VietnamStockRealDataProducer)
    producer.timezone = pytz.timezone("Asia/Ho_Chi_Minh")
    producer.vnstock_source = "KBS"
    producer.intraday_page_size = 3
    producer._last_page_keys = {}
    producer.producer = FakeKafka()
    producer.page = pd.DataFrame()
    quote = SimpleNamespace(intraday=lambda page_size, show_log: producer.page)
    producer.vnstock_client = SimpleNamespace(stock=lambda symbol, source: SimpleNamespace(quote=quote))
    return producer


def poll(producer, *seconds):
    producer.page = pd.DataFrame(
        [{"time": f"2026-01-14 09:15:{s:02d}", "price": 25.0, "volume": 100} for s in seconds]
    )
    events = producer._fetch_new_trades("HPG")
    if events:
        producer._publish_to_kafka("realtime_quotes", "HPG", events)


def test_overlapping_polls_publish_every_trade_once(producer):
    poll(producer, 1, 2, 3)
    poll(producer, 1, 2, 3)
    poll(producer, 2, 3, 4)
    poll(producer, 4, 5, 6)

    assert producer.producer.sent == [f"09:15:0{s}" for s in (1, 2, 3, 4, 5, 6)]


def test_trades_of_a_failed_send_are_published_by_the_next_poll(producer):
    producer.producer.broken = True
    with pytest.raises(KafkaTimeoutError):
        poll(producer, 1, 2, 3)

    producer.producer.broken = False
    poll(producer, 1, 2, 3)

    assert producer.producer.sent == ["09:15:01", "09:15:02", "09:15:03"]


def test_a_gap_between_two_polls_is_logged(producer, caplog):
    poll(producer, 1, 2, 3)
    poll(producer, 7, 8, 9)

    assert "some trades were probably missed" in caplog.text
