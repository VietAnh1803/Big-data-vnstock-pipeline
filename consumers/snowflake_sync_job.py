#!/usr/bin/env python3
"""
Load new trades from TimescaleDB into Snowflake Bronze, then exit. Airflow runs it (dags/vnstock_warehouse.py).
Source: public.realtime_quotes
Target: BRONZE.RAW_QUOTES. dbt builds Silver and the star schema from there (warehouse/).

How a load stays correct:
- The cursor is realtime_quotes.row_id, not a timestamp. It is unique and grows in commit
  order, so LIMIT cannot cut through rows with equal values, and a trade that arrives
  late still gets a higher row_id than everything already loaded.
- A batch and its cursor change in one Snowflake transaction. After a crash the same rows are
  read again and nothing is loaded twice.
- A backfill only adds rows at or below the cursor that Bronze does not have yet.
"""

import argparse
import logging
import os
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import psycopg2
import snowflake.connector

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logging.getLogger("snowflake.connector").setLevel(logging.WARNING)  # it logs every request at INFO
logger = logging.getLogger("snowflake_sync")


BOOTSTRAP_LOOKBACK_HOURS = int(os.getenv("SNOWFLAKE_BOOTSTRAP_LOOKBACK_HOURS", "6"))
BATCH_LIMIT = int(os.getenv("SNOWFLAKE_SYNC_BATCH_LIMIT", "5000"))
TABLES_SQL = Path(__file__).resolve().parents[1] / "scripts" / "snowflake" / "02_tables.sql"
CURSOR_KEY = "TS_TO_SF_BRONZE"
VIETNAM = timezone(timedelta(hours=7))


def get_pg_conn():
    return psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "timescaledb"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("POSTGRES_DB", "stock_db"),
        user=os.getenv("POSTGRES_USER", "stock_app"),
        password=os.getenv("POSTGRES_PASSWORD", ""),
    )


def get_sf_conn():
    # Same variables as warehouse/profiles.yml, so the loader and dbt share one user and role.
    params = {
        "account": os.environ["SNOWFLAKE_ACCOUNT"],
        "user": os.environ["SNOWFLAKE_USER"],
        "password": os.environ["SNOWFLAKE_PASSWORD"],
        "role": os.getenv("SNOWFLAKE_ROLE") or None,
        "warehouse": os.getenv("SNOWFLAKE_WAREHOUSE", "STOCK_WH"),
        "database": os.getenv("SNOWFLAKE_DATABASE", "STOCK_DWH"),
        "autocommit": False,
    }
    if os.getenv("SNOWFLAKE_HOST"):  # only the emulator needs an address
        params["host"] = os.environ["SNOWFLAKE_HOST"]
        params["port"] = int(os.environ["SNOWFLAKE_PORT"])
        params["protocol"] = os.environ["SNOWFLAKE_PROTOCOL"]
    return snowflake.connector.connect(**params)


@contextmanager
def transaction(sf):
    try:
        yield
        sf.commit()
    except Exception:
        sf.rollback()
        raise


def create_tables(sf):
    with closing(sf.cursor()) as cur:
        for stmt in TABLES_SQL.read_text(encoding="utf-8").split(";"):
            if stmt.strip():
                cur.execute(stmt)
    sf.commit()


def read_cursor(pg_cur, sf_cur) -> int:
    """Return the last loaded row_id; on the first run start at the lookback window."""
    sf_cur.execute("SELECT LAST_ROW_ID FROM DW.SYNC_CURSOR WHERE CURSOR_KEY = %s", (CURSOR_KEY,))
    row = sf_cur.fetchone()
    if row is not None:
        return int(row[0])

    pg_cur.execute(
        """
        SELECT COALESCE(
                 (SELECT MIN(row_id) - 1 FROM public.realtime_quotes
                  WHERE time >= now() - %s * INTERVAL '1 hour'),
                 (SELECT MAX(row_id) FROM public.realtime_quotes),
                 0)
        """,
        (BOOTSTRAP_LOOKBACK_HOURS,),
    )
    start = int(pg_cur.fetchone()[0])
    sf_cur.execute(
        "INSERT INTO DW.SYNC_CURSOR (CURSOR_KEY, LAST_ROW_ID) VALUES (%s, %s)", (CURSOR_KEY, start)
    )
    return start


def write_cursor(sf_cur, last_row_id: int) -> None:
    sf_cur.execute(
        """
        UPDATE DW.SYNC_CURSOR
        SET LAST_ROW_ID = %s, UPDATED_AT = CURRENT_TIMESTAMP()
        WHERE CURSOR_KEY = %s
        """,
        (last_row_id, CURSOR_KEY),
    )


SOURCE_COLUMNS = """
    row_id, time, ingest_time, ticker, trade_id, price, volume, change,
    percent_change, high, low, open_price, close_price, quote_time, data_source
"""

SELECT_BATCH_SQL = f"""
    SELECT {SOURCE_COLUMNS}
    FROM public.realtime_quotes
    WHERE row_id > %s
    ORDER BY row_id
    LIMIT %s
"""

SELECT_RANGE_SQL = f"""
    SELECT {SOURCE_COLUMNS}
    FROM public.realtime_quotes
    WHERE time >= %s AND time < %s AND row_id > %s AND row_id <= %s
    ORDER BY row_id
    LIMIT %s
"""

LOADED_IDS_SQL = """
    SELECT SOURCE_ROW_ID
    FROM BRONZE.RAW_QUOTES
    WHERE EVENT_TIME >= %s AND EVENT_TIME < %s AND SOURCE_ROW_ID BETWEEN %s AND %s
"""

INSERT_BRONZE_SQL = """
    INSERT INTO BRONZE.RAW_QUOTES (
      SOURCE_ROW_ID, EVENT_TIME, INGEST_TIME, TICKER, TRADE_ID, PRICE, VOLUME, CHANGE,
      PERCENT_CHANGE, HIGH, LOW, OPEN_PRICE, CLOSE_PRICE, QUOTE_TIME, DATA_SOURCE
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def sync_once(pg_cur, sf_cur, limit: int = BATCH_LIMIT) -> int:
    """Load the next batch and return its row count. The caller commits or rolls back."""
    pg_cur.execute(SELECT_BATCH_SQL, (read_cursor(pg_cur, sf_cur), limit))
    rows = pg_cur.fetchall()
    if rows:
        sf_cur.executemany(INSERT_BRONZE_SQL, rows)
        write_cursor(sf_cur, rows[-1][0])
    return len(rows)


def sync_all(pg, sf) -> int:
    """Load batch by batch until the source is drained, one transaction per batch."""
    total = 0
    with closing(pg.cursor()) as pg_cur, closing(sf.cursor()) as sf_cur:
        while True:
            with transaction(sf):
                count = sync_once(pg_cur, sf_cur, BATCH_LIMIT)
            total += count
            if count < BATCH_LIMIT:
                return total


def backfill(pg, sf, from_date: date, to_date: date) -> int:
    """Load the trades of these days that Bronze lacks, such as those older than the first run's window.

    Rows above the cursor are left to sync_all, so no row is loaded twice.
    """
    from_time = datetime.combine(from_date, time.min, VIETNAM)
    to_time = datetime.combine(to_date, time.min, VIETNAM) + timedelta(days=1)
    total = 0
    after_row_id = 0
    with closing(pg.cursor()) as pg_cur, closing(sf.cursor()) as sf_cur:
        cursor = read_cursor(pg_cur, sf_cur)
        while True:
            pg_cur.execute(SELECT_RANGE_SQL, (from_time, to_time, after_row_id, cursor, BATCH_LIMIT))
            rows = pg_cur.fetchall()
            if not rows:
                return total
            sf_cur.execute(LOADED_IDS_SQL, (from_time, to_time, rows[0][0], rows[-1][0]))
            loaded = {int(row[0]) for row in sf_cur.fetchall()}
            missing = [row for row in rows if row[0] not in loaded]
            if missing:
                with transaction(sf):
                    sf_cur.executemany(INSERT_BRONZE_SQL, missing)
            total += len(missing)
            after_row_id = rows[-1][0]


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Load new trades from TimescaleDB into Snowflake Bronze.")
    parser.add_argument("--from-date", type=date.fromisoformat, help="also backfill from this trading day")
    parser.add_argument("--to-date", type=date.fromisoformat, help="last trading day of the backfill, included")
    args = parser.parse_args(argv)
    if (args.from_date is None) != (args.to_date is None):
        parser.error("--from-date and --to-date must be given together")
    if args.from_date and args.from_date > args.to_date:
        parser.error("--from-date is after --to-date")
    return args


def main(argv=None):
    args = parse_args(argv)
    with closing(get_pg_conn()) as pg, closing(get_sf_conn()) as sf:
        pg.autocommit = True  # read only; do not hold a snapshot between batches
        create_tables(sf)
        logger.info("Loaded %s new trades", sync_all(pg, sf))
        if args.from_date:
            count = backfill(pg, sf, args.from_date, args.to_date)
            logger.info("Backfilled %s trades of %s to %s", count, args.from_date, args.to_date)


if __name__ == "__main__":
    main()
