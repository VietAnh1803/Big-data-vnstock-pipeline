"""
Shared fixtures.

- Snowflake is replaced by fakesnow, which runs the job's real SQL on DuckDB.
- The source table runs on DuckDB by default. When TEST_POSTGRES_URL points to a
  TimescaleDB server, the same sync tests also run on the real schema.
"""

import os
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import psycopg2
import pytest

ROOT = Path(__file__).resolve().parents[1]
os.environ["SNOWFLAKE_SQL_DIR"] = str(ROOT / "scripts" / "snowflake")

POSTGRES_URL = os.getenv("TEST_POSTGRES_URL", "")


def utc(hour, minute, second=0):
    return datetime(2026, 1, 14, hour, minute, second, tzinfo=timezone.utc)


class DuckCursor:
    """Just enough of the psycopg2 cursor for the sync job."""

    def __init__(self, conn):
        self._cur = conn.cursor()

    def execute(self, sql, params=()):
        self._cur.execute(sql.replace("%s", "?"), list(params))

    def fetchall(self):
        return self._cur.fetchall()

    def fetchone(self):
        return self._cur.fetchone()

    def close(self):
        self._cur.close()


class DuckSource:
    def __init__(self):
        self._conn = duckdb.connect()
        self._conn.execute("SET TimeZone = 'UTC'")
        self._conn.execute("CREATE SCHEMA IF NOT EXISTS public")
        self._conn.execute("CREATE SEQUENCE row_ids")
        self._conn.execute(
            """
            CREATE TABLE public.realtime_quotes (
                row_id BIGINT DEFAULT nextval('row_ids'), time TIMESTAMPTZ, ticker TEXT, trade_id TEXT,
                price DECIMAL(18,4), volume BIGINT, change DECIMAL(18,4), percent_change DECIMAL(12,6),
                high DECIMAL(18,4), low DECIMAL(18,4), open_price DECIMAL(18,4), close_price DECIMAL(18,4),
                quote_time TEXT, ingest_time TIMESTAMPTZ DEFAULT now(), data_source TEXT DEFAULT 'vnstock',
                PRIMARY KEY (ticker, time, trade_id)
            )
            """
        )

    def cursor(self):
        return DuckCursor(self._conn)


@pytest.fixture
def pg():
    """Connection to an empty TimescaleDB schema built from the real init script."""
    if not POSTGRES_URL:
        pytest.skip("TEST_POSTGRES_URL is not set")
    conn = psycopg2.connect(POSTGRES_URL)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS public.realtime_quotes, public.realtime_quotes_staging CASCADE")
        cur.execute((ROOT / "scripts" / "timescaledb_init.sql").read_text(encoding="utf-8"))
    yield conn
    conn.close()


@pytest.fixture(params=["duckdb", pytest.param("postgres", marks=pytest.mark.postgres)])
def source(request):
    """The realtime_quotes table that snowflake-sync reads."""
    if request.param == "postgres":
        return request.getfixturevalue("pg")
    return DuckSource()


@pytest.fixture
def add_trades(source):
    """Insert (ticker, time, trade_id, price, volume) rows in the given order."""

    def add(*trades):
        cur = source.cursor()
        for trade in trades:
            cur.execute(
                "INSERT INTO public.realtime_quotes (ticker, time, trade_id, price, volume)"
                " VALUES (%s, %s, %s, %s, %s)",
                trade,
            )
        cur.close()

    return add
