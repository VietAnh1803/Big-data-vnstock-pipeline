"""Bronze loader: cursor boundaries, retries, backfill."""

from datetime import date

import pytest
from conftest import query, utc

from consumers import snowflake_sync_job as job


def sync(source, warehouse, limit=100):
    count = job.sync_once(source.cursor(), warehouse.cursor(), limit)
    warehouse.commit()
    return count


def bronze(conn):
    """Trade ids in Bronze, duplicates included."""
    return [trade_id for (trade_id,) in query(conn, "SELECT TRADE_ID FROM BRONZE.RAW_QUOTES ORDER BY SOURCE_ROW_ID")]


def test_limit_does_not_skip_rows_with_the_same_timestamp(source, add_trades, warehouse):
    add_trades(*[("HPG", utc(2, 15, 5), trade_id, 25.0, 100) for trade_id in "abcde"])

    assert [sync(source, warehouse, limit=2) for _ in range(4)] == [2, 2, 1, 0]
    assert bronze(warehouse) == list("abcde")


def test_late_trade_is_loaded(source, add_trades, warehouse):
    add_trades(("HPG", utc(2, 20), "a", 25.0, 100))
    sync(source, warehouse)
    # Matched before everything loaded so far, but it reaches TimescaleDB afterwards.
    add_trades(("HPG", utc(2, 15), "late", 25.0, 100))
    sync(source, warehouse)

    assert bronze(warehouse) == ["a", "late"]


def test_failed_batch_leaves_nothing_behind_and_is_retried(source, add_trades, warehouse, monkeypatch):
    add_trades(("HPG", utc(2, 15, 5), "a", 25.0, 100))
    with monkeypatch.context() as patch:
        patch.setattr(job, "write_cursor", lambda cur, _: cur.execute("SELECT * FROM DW.NO_SUCH_TABLE"))
        with pytest.raises(Exception, match="(?i)NO_SUCH_TABLE"):
            job.sync_all(source, warehouse)
    assert bronze(warehouse) == []

    assert job.sync_all(source, warehouse) == 1
    assert bronze(warehouse) == ["a"]


def test_sync_all_drains_the_backlog(source, add_trades, warehouse, monkeypatch):
    monkeypatch.setattr(job, "BATCH_LIMIT", 2)
    add_trades(*[("HPG", utc(2, 15, i), str(i), 25.0, 10) for i in range(5)])

    assert job.sync_all(source, warehouse) == 5
    assert bronze(warehouse) == list("01234")


@pytest.mark.parametrize("hours_old, expected", [(1, 0), (48, 1)])
def test_first_run_starts_at_the_lookback_window(source, warehouse, hours_old, expected):
    warehouse.cursor().execute("DELETE FROM DW.SYNC_CURSOR")
    source.cursor().execute(
        "INSERT INTO public.realtime_quotes (ticker, time, trade_id, price, volume)"
        " VALUES ('HPG', now() - %s * INTERVAL '1 hour', 'a', 25, 100)",
        (hours_old,),
    )

    assert job.read_cursor(source.cursor(), warehouse.cursor()) == expected


def test_backfill_loads_only_the_missing_rows_of_the_range(source, add_trades, warehouse, monkeypatch):
    monkeypatch.setattr(job, "BATCH_LIMIT", 2)
    add_trades(
        ("HPG", utc(2, 0), "old-1", 25.0, 100),
        ("HPG", utc(2, 1), "old-2", 25.0, 100),
        ("HPG", utc(2, 2), "old-3", 25.0, 100),
        # 17:00 UTC is midnight in Vietnam, so this trade belongs to the next day.
        ("HPG", utc(17, 0), "next-day", 25.0, 100),
        ("HPG", utc(2, 3), "loaded", 25.0, 100),
    )
    # The first run started after the first four rows and loaded the fifth.
    job.write_cursor(warehouse.cursor(), 4)
    job.sync_all(source, warehouse)
    add_trades(("HPG", utc(2, 4), "above-cursor", 25.0, 100))

    day = date(2026, 1, 14)
    assert job.backfill(source, warehouse, day, day) == 3
    assert job.backfill(source, warehouse, day, day) == 0
    assert bronze(warehouse) == ["old-1", "old-2", "old-3", "loaded"]


@pytest.mark.parametrize("argv", [["--from-date", "2026-01-14"], ["--from-date", "2026-01-15", "--to-date", "2026-01-14"]])
def test_incomplete_or_reversed_range_is_rejected(argv):
    with pytest.raises(SystemExit):
        job.parse_args(argv)
