"""Sync job: minutes split over two syncs, cursor boundaries, retries, validation rules."""

from decimal import Decimal

import fakesnow
import pytest
from conftest import utc

from consumers import snowflake_sync_job as job


@pytest.fixture
def warehouse(monkeypatch):
    for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"):
        monkeypatch.setenv(name, "fake")
    # fakesnow has no warehouses, roles or grants (01_setup) and cannot run the DIM_DATE seed (04).
    monkeypatch.setattr(job, "SETUP_SCRIPTS", ("02_tables.sql", "05_bi_views.sql"))
    with fakesnow.patch():
        conn = job.get_sf_conn()
        job.ensure_snowflake_setup(conn.cursor())
        # Start at the first row whatever the date of the test data is.
        conn.cursor().execute(
            "INSERT INTO DW.SYNC_CURSOR (CURSOR_KEY, LAST_ROW_ID) VALUES (%s, 0)", (job.CURSOR_KEY,)
        )
        conn.commit()
        yield conn


def query(conn, sql):
    return conn.cursor().execute(sql).fetchall()


def facts(conn):
    """{(ticker, 'HH:MM' UTC): (open, high, low, close, volume, source_rows)}"""
    rows = query(
        conn,
        """
        SELECT d.TICKER_CODE, f.BUCKET_MINUTE, f.OPEN_PRICE, f.HIGH_PRICE, f.LOW_PRICE, f.CLOSE_PRICE,
               f.VOLUME, f.SOURCE_ROWS
        FROM DW.FACT_QUOTE_1M f JOIN DW.DIM_TICKER d ON d.TICKER_SK = f.TICKER_SK
        """,
    )
    result = {(r[0], r[1].astimezone(utc(0, 0).tzinfo).strftime("%H:%M")): tuple(map(float, r[2:])) for r in rows}
    assert len(result) == len(rows), "duplicate fact rows"
    return result


def sync(source, warehouse, limit=100):
    count = job.sync_once(source.cursor(), warehouse.cursor(), limit)
    warehouse.commit()
    return count


def test_minute_split_over_two_syncs_is_complete(source, add_trades, warehouse):
    add_trades(("HPG", utc(2, 15, 5), "a", 25.0, 100), ("HPG", utc(2, 15, 20), "b", 26.0, 200))
    sync(source, warehouse)
    add_trades(("HPG", utc(2, 15, 40), "c", 24.0, 300), ("HPG", utc(2, 16, 1), "d", 24.5, 50))
    sync(source, warehouse)

    assert facts(warehouse) == {
        ("HPG", "02:15"): (25.0, 26.0, 24.0, 24.0, 600, 3),
        ("HPG", "02:16"): (24.5, 24.5, 24.5, 24.5, 50, 1),
    }


def test_late_trade_updates_its_minute(source, add_trades, warehouse):
    add_trades(("HPG", utc(2, 15, 30), "a", 25.0, 100), ("HPG", utc(2, 20, 0), "b", 26.0, 200))
    sync(source, warehouse)
    # Matched before everything synced so far, but it reaches TimescaleDB afterwards.
    add_trades(("HPG", utc(2, 15, 10), "late", 23.0, 70))
    sync(source, warehouse)

    assert facts(warehouse)[("HPG", "02:15")] == (23.0, 25.0, 23.0, 25.0, 170, 2)
    assert facts(warehouse)[("HPG", "02:20")] == (26.0, 26.0, 26.0, 26.0, 200, 1)


def test_limit_does_not_skip_rows_with_the_same_timestamp(source, add_trades, warehouse):
    same_time = utc(2, 15, 5)
    add_trades(*[(ticker, same_time, "a", 25.0, 100) for ticker in ("ACB", "FPT", "HPG", "SSI", "VCB")])

    assert [sync(source, warehouse, limit=2) for _ in range(4)] == [2, 2, 1, 0]
    assert sorted(ticker for ticker, _ in facts(warehouse)) == ["ACB", "FPT", "HPG", "SSI", "VCB"]


def test_same_second_trades_of_one_ticker_split_by_limit(source, add_trades, warehouse):
    add_trades(*[("HPG", utc(2, 15, 5), str(i), 25.0 + i, 100) for i in range(5)])
    while sync(source, warehouse, limit=2):
        pass

    assert facts(warehouse) == {("HPG", "02:15"): (25.0, 29.0, 25.0, 29.0, 500, 5)}


def test_failed_sync_leaves_nothing_behind_and_is_retried(source, add_trades, warehouse, monkeypatch):
    add_trades(("HPG", utc(2, 15, 5), "a", 25.0, 100))
    with monkeypatch.context() as patch:
        patch.setattr(job, "MERGE_FACT_SQL", "SELECT * FROM DW.NO_SUCH_TABLE")
        with pytest.raises(Exception, match="(?i)NO_SUCH_TABLE"):
            job.sync_all(source, warehouse)
    assert query(warehouse, "SELECT COUNT(*) FROM BRONZE.RAW_QUOTES") == [(0,)]

    assert job.sync_all(source, warehouse) == 1
    assert query(warehouse, "SELECT COUNT(*) FROM BRONZE.RAW_QUOTES") == [(1,)]
    assert facts(warehouse) == {("HPG", "02:15"): (25.0, 25.0, 25.0, 25.0, 100, 1)}


def test_sync_all_drains_the_backlog(source, add_trades, warehouse, monkeypatch):
    monkeypatch.setattr(job, "BATCH_LIMIT", 2)
    add_trades(*[("HPG", utc(2, 15, i), str(i), 25.0, 10) for i in range(5)])

    assert job.sync_all(source, warehouse) == 5
    assert facts(warehouse)[("HPG", "02:15")][4] == 50


def test_silver_rejects_invalid_rows_and_bronze_keeps_them(source, add_trades, warehouse):
    at = utc(2, 15, 5)
    add_trades(
        ("HPG", at, "ok", 25.0, 100),
        ("HPG", at, "zero-volume", 25.0, 0),
        ("HPG", at, "zero-price", 0, 100),
        ("HPG", at, "no-price", None, 100),
        ("HPG", at, "negative-volume", 25.0, -1),
        ("MSN02", at, "warrant", 25.0, 100),
        ("hpg", at, "lowercase", 25.0, 100),
    )
    sync(source, warehouse)

    kept = query(warehouse, "SELECT TRADE_ID FROM SILVER.REALTIME_QUOTES_CLEAN ORDER BY TRADE_ID")
    assert kept == [("ok",), ("zero-volume",)]
    assert query(warehouse, "SELECT COUNT(*) FROM BRONZE.RAW_QUOTES") == [(7,)]


def test_turnover_and_date_key(source, add_trades, warehouse):
    add_trades(("HPG", utc(2, 15, 5), "a", 25.5, 100), ("HPG", utc(2, 15, 6), "b", 26.0, 10))
    sync(source, warehouse)

    assert query(warehouse, "SELECT DATE_SK, TURNOVER FROM DW.FACT_QUOTE_1M") == [(20260114, Decimal("2810.0000"))]


@pytest.mark.parametrize("hours_old, expected", [(1, 0), (48, 1)])
def test_first_run_starts_at_the_lookback_window(source, warehouse, hours_old, expected):
    warehouse.cursor().execute("DELETE FROM DW.SYNC_CURSOR")
    source.cursor().execute(
        "INSERT INTO public.realtime_quotes (ticker, time, trade_id, price, volume)"
        " VALUES ('HPG', now() - %s * INTERVAL '1 hour', 'a', 25, 100)",
        (hours_old,),
    )

    assert job.read_cursor(source.cursor(), warehouse.cursor()) == expected
