"""dbt models on the emulator: minutes split over two loads, late trades, ties, validation, backfill."""

import json
from datetime import timezone
from decimal import Decimal

import pytest
from conftest import DBT_PROJECT, DuckSource, query, utc
from dbt.cli.main import dbtRunner

from consumers import snowflake_sync_job as job


@pytest.fixture
def source():
    # The loader tests already cover the real TimescaleDB schema.
    return DuckSource()


@pytest.fixture(scope="session")
def dbt(emulator, dbt_packages, tmp_path_factory):
    """Run a dbt command and return {node name: status}."""
    artifacts = tmp_path_factory.mktemp("dbt")
    runner = dbtRunner()

    def run(*args, **variables):
        result = runner.invoke(
            [
                *args,
                *("--project-dir", str(DBT_PROJECT), "--profiles-dir", str(DBT_PROJECT)),
                *("--target-path", str(artifacts / "target"), "--log-path", str(artifacts / "logs")),
                *("--vars", json.dumps(variables)),
            ]
        )
        if result.exception:
            raise result.exception
        return {node.node.name: str(node.status) for node in result.result}

    return run


@pytest.fixture
def build(dbt, source, warehouse):
    """Load the new source rows and build everything, like one DAG run. Every dbt test must pass."""

    def run(**variables):
        job.sync_all(source, warehouse)
        statuses = dbt("build", **variables)
        assert set(statuses.values()) <= {"success", "pass"}, statuses

    return run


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
    result = {(r[0], r[1].astimezone(timezone.utc).strftime("%H:%M")): tuple(map(float, r[2:])) for r in rows}
    assert len(result) == len(rows), "duplicate fact rows"
    return result


def test_minute_split_over_two_loads_is_complete(add_trades, build, warehouse):
    add_trades(("HPG", utc(2, 15, 5), "a", 25.0, 100), ("HPG", utc(2, 15, 20), "b", 26.0, 200))
    build()
    add_trades(("HPG", utc(2, 15, 40), "c", 24.0, 300), ("HPG", utc(2, 16, 1), "d", 24.5, 50))
    build()

    assert facts(warehouse) == {
        ("HPG", "02:15"): (25.0, 26.0, 24.0, 24.0, 600, 3),
        ("HPG", "02:16"): (24.5, 24.5, 24.5, 24.5, 50, 1),
    }


def test_late_trade_updates_its_minute(add_trades, build, warehouse):
    add_trades(("HPG", utc(2, 15, 30), "a", 25.0, 100), ("HPG", utc(2, 20, 0), "b", 26.0, 200))
    build()
    # Matched before everything loaded so far, but it reaches TimescaleDB afterwards.
    add_trades(("HPG", utc(2, 15, 10), "late", 23.0, 70))
    build()

    assert facts(warehouse) == {
        ("HPG", "02:15"): (23.0, 25.0, 23.0, 25.0, 170, 2),
        ("HPG", "02:20"): (26.0, 26.0, 26.0, 26.0, 200, 1),
    }


def test_same_second_trades_split_over_two_loads(add_trades, build, warehouse):
    trades = [("HPG", utc(2, 15, 5), str(i), 25.0 + i, 100) for i in range(5)]
    add_trades(*trades[:2], ("FPT", utc(2, 15, 5), "a", 90.0, 10))
    build()
    add_trades(*trades[2:], ("VCB", utc(2, 15, 5), "a", 60.0, 10))
    build()

    assert facts(warehouse) == {
        ("HPG", "02:15"): (25.0, 29.0, 25.0, 29.0, 500, 5),
        ("FPT", "02:15"): (90.0, 90.0, 90.0, 90.0, 10, 1),
        ("VCB", "02:15"): (60.0, 60.0, 60.0, 60.0, 10, 1),
    }


def test_silver_rejects_invalid_rows_and_bronze_keeps_them(add_trades, build, warehouse):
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
    build()

    kept = query(warehouse, "SELECT TRADE_ID FROM SILVER.REALTIME_QUOTES_CLEAN ORDER BY TRADE_ID")
    assert kept == [("ok",), ("zero-volume",)]
    assert query(warehouse, "SELECT COUNT(*) FROM BRONZE.RAW_QUOTES") == [(7,)]


def test_turnover_dates_and_view(add_trades, build, warehouse):
    add_trades(("HPG", utc(2, 15, 5), "a", 25.5, 100), ("HPG", utc(2, 15, 6), "b", 26.0, 10))
    add_trades(("HPG", utc(2, 16, 0), "c", 27.0, 10))
    build()

    assert query(warehouse, "SELECT DATE_SK, TURNOVER FROM DW.FACT_QUOTE_1M ORDER BY BUCKET_MINUTE") == [
        (20260114, Decimal("2810.0000")),
        (20260114, Decimal("270.0000")),
    ]
    assert query(
        warehouse, "SELECT DAY_OF_WEEK, IS_WEEKEND FROM DW.DIM_DATE WHERE DATE_SK IN (20260114, 20260117) ORDER BY 1"
    ) == [(3, False), (6, True)]
    assert query(warehouse, "SELECT COUNT(*), MAX(DATE_SK) FROM DW.DIM_DATE") == [(5844, 20351231)]
    assert query(
        warehouse, "SELECT TICKER, CHANGE_ABS FROM DW.VW_FACT_QUOTE_1M_ENRICHED ORDER BY BUCKET_MINUTE DESC LIMIT 1"
    ) == [("HPG", Decimal("1.0000"))]


def test_next_run_builds_what_a_failed_run_left_in_bronze(add_trades, source, build, warehouse):
    add_trades(("HPG", utc(2, 15, 5), "a", 25.0, 100))
    build()
    add_trades(("HPG", utc(2, 15, 20), "b", 26.0, 200))
    job.sync_all(source, warehouse)  # this run stops before dbt
    build()

    assert facts(warehouse) == {("HPG", "02:15"): (25.0, 26.0, 25.0, 26.0, 300, 2)}


def test_backfill_adds_old_trades_to_silver_and_the_fact(add_trades, source, build, dbt, warehouse):
    add_trades(("HPG", utc(2, 15, 5), "old", 24.0, 50), ("HPG", utc(2, 15, 20), "a", 25.0, 100))
    job.write_cursor(warehouse.cursor(), 1)  # the first run started after "old"
    build()
    assert facts(warehouse) == {("HPG", "02:15"): (25.0, 25.0, 25.0, 25.0, 100, 1)}

    day = utc(0, 0).date()
    assert job.backfill(source, warehouse, day, day) == 1
    # A normal run cannot see the old row, and its reconciliation test says so.
    statuses = dbt("build")
    assert {name for name, status in statuses.items() if status == "fail"} == {"valid_bronze_rows_are_in_silver"}

    build(from_date="2026-01-14", to_date="2026-01-14")
    assert facts(warehouse) == {("HPG", "02:15"): (24.0, 25.0, 24.0, 25.0, 150, 2)}


def test_backfill_that_stopped_before_the_fact_is_reported(add_trades, source, build, dbt, warehouse):
    add_trades(("HPG", utc(2, 15, 5), "old", 24.0, 50), ("HPG", utc(2, 15, 20), "a", 25.0, 100))
    job.write_cursor(warehouse.cursor(), 1)
    build()

    day = utc(0, 0).date()
    job.backfill(source, warehouse, day, day)
    dbt("run", "--select", "realtime_quotes_clean", from_date="2026-01-14", to_date="2026-01-14")
    statuses = dbt("build")
    assert {name for name, status in statuses.items() if status == "fail"} == {"fact_matches_silver"}

    build(from_date="2026-01-14", to_date="2026-01-14")
    assert facts(warehouse) == {("HPG", "02:15"): (24.0, 25.0, 24.0, 25.0, 150, 2)}


def test_build_fails_when_the_fact_misses_a_trade(add_trades, build, dbt, warehouse):
    add_trades(("HPG", utc(2, 15, 5), "a", 25.0, 100))
    build()
    warehouse.cursor().execute("UPDATE DW.FACT_QUOTE_1M SET VOLUME = 90")
    warehouse.commit()

    assert dbt("test", "--select", "fact_quote_1m")["fact_matches_silver"] == "fail"


@pytest.mark.parametrize("minutes_old, status", [(5, "pass"), (20, "warn"), (60, "error")])
def test_source_freshness(dbt, warehouse, minutes_old, status):
    warehouse.cursor().execute(
        "INSERT INTO BRONZE.RAW_QUOTES (SOURCE_ROW_ID, INGEST_TIME)"
        f" SELECT 1, DATEADD(MINUTE, -{minutes_old}, CURRENT_TIMESTAMP())"
    )
    warehouse.commit()

    assert dbt("source", "freshness") == {"RAW_QUOTES": status}
