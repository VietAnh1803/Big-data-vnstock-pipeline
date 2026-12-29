"""Spark consumer: validation rules, and what happens when a batch write fails."""

import os
from datetime import datetime, timezone

import psycopg2
import pytest
from pyspark.sql import SparkSession

from consumers import spark_structured_streaming_consumer as consumer_module
from consumers.spark_structured_streaming_consumer import VietnamStockSparkConsumer

POSTGRES_URL = os.getenv("TEST_POSTGRES_URL", "")

VALID = {
    "ticker": "HPG",
    "trade_time": "2026-01-14T09:15:03+07:00",
    "trade_id": "a",
    "price": 25.5,
    "volume": 100,
    "quote_time": "09:15:03",
    "ingest_time": "2026-01-14T09:15:10.123456+07:00",
    "data_source": "VNStock Real Data",
}


@pytest.fixture(scope="module")
def spark():
    builder = (
        SparkSession.builder.master("local[2]")
        .config("spark.ui.enabled", "false")
        .config("spark.sql.shuffle.partitions", "2")
        .config("spark.sql.session.timeZone", "UTC")
    )
    if POSTGRES_URL:
        builder = builder.config("spark.jars.packages", "org.postgresql:postgresql:42.6.0")
    session = builder.getOrCreate()
    yield session
    session.stop()


@pytest.fixture
def consumer():
    """A consumer without its own Spark session or Kafka connection."""
    consumer = VietnamStockSparkConsumer.__new__(VietnamStockSparkConsumer)
    dsn = psycopg2.extensions.parse_dsn(POSTGRES_URL) if POSTGRES_URL else {}
    address = f"postgresql://{dsn.get('host')}:{dsn.get('port', 5432)}/{dsn.get('dbname')}"
    consumer.postgres_dsn = address
    consumer.postgres_config = {
        "url": f"jdbc:{address}",
        "user": dsn.get("user"),
        "password": dsn.get("password"),
        "driver": "org.postgresql.Driver",
    }
    return consumer


def clean(spark, consumer, *records):
    schema = consumer.get_schema()
    rows = [tuple(record.get(name) for name in schema.names) for record in records]
    return consumer._clean_and_validate_data(spark.createDataFrame(rows, schema))


def test_valid_trade_is_kept_and_timestamps_are_parsed(spark, consumer):
    [row] = clean(spark, consumer, VALID).selectExpr("cast(time as string) t", "price", "volume", "high").collect()

    assert (row.t, row.price, row.volume, row.high) == ("2026-01-14 02:15:03", 25.5, 100, None)


@pytest.mark.parametrize(
    "ingest_time",
    ["2026-01-14T09:15:10+07:00", "2026-01-14T09:15:10.123456+07:00"],
    ids=["whole-second", "microseconds"],
)
def test_ingest_time_is_parsed_with_and_without_a_fraction(spark, consumer, ingest_time):
    [row] = clean(spark, consumer, {**VALID, "ingest_time": ingest_time}).selectExpr("cast(ingest_time as string) t").collect()

    assert row.t.startswith("2026-01-14 02:15:10")


def test_invalid_records_are_dropped(spark, consumer):
    broken = [
        {"ticker": None},
        {"ticker": "hpg"},
        {"ticker": "A"},
        {"ticker": "MSN02"},
        {"price": None},
        {"price": 0.0},
        {"price": -1.0},
        {"volume": None},
        {"volume": -1},
        {"trade_time": None},
        {"trade_time": "not a time"},
        {"trade_id": None},
        {"trade_id": ""},
    ]
    records = [{**VALID, **change} for change in broken] + [VALID, {**VALID, "trade_id": "b", "volume": 0}]

    assert sorted(row.trade_id for row in clean(spark, consumer, *records).collect()) == ["a", "b"]


def test_write_error_reaches_spark(consumer):
    """If the error were swallowed, Spark would save the offsets and lose the batch."""

    class BrokenFrame:
        def select(self, *columns):
            raise ConnectionError("database is down")

    with pytest.raises(ConnectionError):
        consumer.write_to_postgres(BrokenFrame(), 1)


@pytest.mark.postgres
def test_retried_batch_is_neither_lost_nor_duplicated(spark, consumer, pg, monkeypatch):
    batch = clean(spark, consumer, VALID, {**VALID, "trade_id": "b", "volume": 200}, VALID)

    def fail(conn):
        raise psycopg2.OperationalError("connection lost")

    with monkeypatch.context() as patch:
        patch.setattr(consumer_module, "upsert_staged_batch", fail)
        with pytest.raises(psycopg2.OperationalError):
            consumer.write_to_postgres(batch, 7)
    with pg.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM public.realtime_quotes")
        assert cur.fetchone() == (0,)

        consumer.write_to_postgres(batch, 7)  # Spark runs the same batch again
        consumer.write_to_postgres(batch, 7)  # crash after the commit, before the checkpoint

        cur.execute("SELECT trade_id, time, price, volume, high FROM public.realtime_quotes ORDER BY trade_id")
        time = datetime(2026, 1, 14, 2, 15, 3, tzinfo=timezone.utc)
        assert [(r[0], r[1], float(r[2]), r[3], r[4]) for r in cur.fetchall()] == [
            ("a", time, 25.5, 100, None),
            ("b", time, 25.5, 200, None),
        ]


@pytest.mark.postgres
def test_row_id_grows_with_every_batch(spark, consumer, pg):
    """The Bronze loader reads by row_id, so a late trade must get a higher one."""
    consumer.write_to_postgres(clean(spark, consumer, VALID), 1)
    late = {**VALID, "trade_time": "2026-01-14T09:00:00+07:00", "trade_id": "late"}
    consumer.write_to_postgres(clean(spark, consumer, late), 2)

    with pg.cursor() as cur:
        cur.execute("SELECT trade_id FROM public.realtime_quotes ORDER BY row_id")
        assert cur.fetchall() == [("a",), ("late",)]
