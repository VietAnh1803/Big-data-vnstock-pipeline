#!/usr/bin/env python3
"""
Incremental sync from local TimescaleDB to Snowflake DWH.
Source: public.realtime_quotes
Target: STOCK_DWH.BRONZE/SILVER/DW

How a sync stays correct:
- The cursor is realtime_quotes.row_id, not a timestamp. It is unique and grows in commit
  order, so LIMIT cannot cut through rows with equal values, and a trade that arrives
  late still gets a higher row_id than everything already synced.
- Bronze, Silver, dimension, fact and the cursor change in one Snowflake transaction. After
  a crash the same rows are read again and nothing is loaded twice.
- The fact is rebuilt for every minute the batch touches, from all Silver rows of that
  minute, so a minute split over two syncs ends up complete.
"""

import os
import time
import logging
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import psycopg2
import snowflake.connector
from snowflake.connector.errors import ProgrammingError

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("snowflake_sync")


SYNC_INTERVAL_SECONDS = int(os.getenv("SNOWFLAKE_SYNC_INTERVAL_SECONDS", "120"))
BOOTSTRAP_LOOKBACK_HOURS = int(os.getenv("SNOWFLAKE_BOOTSTRAP_LOOKBACK_HOURS", "6"))
BATCH_LIMIT = int(os.getenv("SNOWFLAKE_SYNC_BATCH_LIMIT", "5000"))
SQL_DIR = Path(os.getenv("SNOWFLAKE_SQL_DIR", "/app/scripts/snowflake"))
SETUP_SCRIPTS = ("01_setup.sql", "02_tables.sql", "04_seed_dim_date.sql", "05_bi_views.sql")
CURSOR_KEY = "TS_TO_SF_BRONZE"


def get_pg_conn():
    return psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "timescaledb"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("POSTGRES_DB", "stock_db"),
        user=os.getenv("POSTGRES_USER", "stock_app"),
        password=os.getenv("POSTGRES_PASSWORD", ""),
    )


def get_sf_conn():
    account = os.environ["SNOWFLAKE_ACCOUNT"]
    user = os.environ["SNOWFLAKE_USER"]
    password = os.environ["SNOWFLAKE_PASSWORD"]
    warehouse = os.getenv("SNOWFLAKE_WAREHOUSE", "STOCK_WH")
    database = os.getenv("SNOWFLAKE_DATABASE", "STOCK_DWH")
    requested_role = os.getenv("SNOWFLAKE_ROLE", "").strip()

    # Try configured role first; fall back to default-role login when role is not granted.
    if requested_role:
        try:
            return snowflake.connector.connect(
                account=account,
                user=user,
                password=password,
                role=requested_role,
                warehouse=warehouse,
                database=database,
                autocommit=False,
            )
        except Exception as e:
            logger.warning("Role '%s' is not usable, fallback to default role login: %s", requested_role, e)

    return snowflake.connector.connect(
        account=account,
        user=user,
        password=password,
        warehouse=warehouse,
        database=database,
        autocommit=False,
    )


def ensure_snowflake_setup(cur):
    def execute_with_privilege_fallback(stmt: str):
        try:
            cur.execute(stmt)
        except ProgrammingError as exc:
            msg = str(exc)
            # App role may not have full DDL privileges in shared Snowflake accounts.
            # Skip non-critical setup statements and continue with incremental sync.
            if "Insufficient privileges" in msg:
                logger.warning("Skipping setup statement due to limited role privileges")
                return
            raise

    for script in SETUP_SCRIPTS:
        sql = (SQL_DIR / script).read_text(encoding="utf-8")
        for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
            execute_with_privilege_fallback(stmt)

    cur.execute("USE DATABASE STOCK_DWH")
    cur.execute("USE WAREHOUSE STOCK_WH")


def read_cursor(pg_cur, sf_cur) -> int:
    """Return the last synced row_id; on the first run start at the lookback window."""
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


SELECT_BATCH_SQL = """
    SELECT row_id, time, ingest_time, ticker, trade_id, price, volume, change,
           percent_change, high, low, open_price, close_price, quote_time, data_source
    FROM public.realtime_quotes
    WHERE row_id > %s
    ORDER BY row_id
    LIMIT %s
"""

INSERT_BRONZE_SQL = """
    INSERT INTO BRONZE.RAW_QUOTES (
      SOURCE_ROW_ID, EVENT_TIME, INGEST_TIME, TICKER, TRADE_ID, PRICE, VOLUME, CHANGE,
      PERCENT_CHANGE, HIGH, LOW, OPEN_PRICE, CLOSE_PRICE, QUOTE_TIME, DATA_SOURCE
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

# The statements below take the same parameters: the row_id range of the batch, and its
# event-time range (whole minutes), which lets Snowflake prune micro-partitions.
MERGE_SILVER_SQL = """
    MERGE INTO SILVER.REALTIME_QUOTES_CLEAN t
    USING (
      SELECT
        SOURCE_ROW_ID, EVENT_TIME,
        COALESCE(INGEST_TIME, CURRENT_TIMESTAMP()) AS INGEST_TIME,
        TICKER, TRADE_ID, PRICE, VOLUME, CHANGE, PERCENT_CHANGE, HIGH, LOW, OPEN_PRICE, CLOSE_PRICE,
        COALESCE(DATA_SOURCE, 'vnstock') AS DATA_SOURCE
      FROM BRONZE.RAW_QUOTES
      WHERE SOURCE_ROW_ID > %(after_row_id)s AND SOURCE_ROW_ID <= %(last_row_id)s
        AND EVENT_TIME IS NOT NULL
        AND TRADE_ID IS NOT NULL
        AND REGEXP_LIKE(TICKER, '^[A-Z]{2,5}$')
        AND PRICE > 0
        AND VOLUME >= 0
      QUALIFY ROW_NUMBER() OVER (
        PARTITION BY TICKER, EVENT_TIME, TRADE_ID ORDER BY SOURCE_ROW_ID DESC
      ) = 1
    ) s
    ON t.TICKER = s.TICKER AND t.EVENT_TIME = s.EVENT_TIME AND t.TRADE_ID = s.TRADE_ID
    WHEN MATCHED THEN UPDATE SET
      SOURCE_ROW_ID = s.SOURCE_ROW_ID, INGEST_TIME = s.INGEST_TIME, PRICE = s.PRICE, VOLUME = s.VOLUME,
      CHANGE = s.CHANGE, PERCENT_CHANGE = s.PERCENT_CHANGE, HIGH = s.HIGH, LOW = s.LOW,
      OPEN_PRICE = s.OPEN_PRICE, CLOSE_PRICE = s.CLOSE_PRICE, DATA_SOURCE = s.DATA_SOURCE
    WHEN NOT MATCHED THEN INSERT (
      SOURCE_ROW_ID, EVENT_TIME, INGEST_TIME, TICKER, TRADE_ID, PRICE, VOLUME, CHANGE, PERCENT_CHANGE,
      HIGH, LOW, OPEN_PRICE, CLOSE_PRICE, DATA_SOURCE
    ) VALUES (
      s.SOURCE_ROW_ID, s.EVENT_TIME, s.INGEST_TIME, s.TICKER, s.TRADE_ID, s.PRICE, s.VOLUME, s.CHANGE,
      s.PERCENT_CHANGE, s.HIGH, s.LOW, s.OPEN_PRICE, s.CLOSE_PRICE, s.DATA_SOURCE
    )
"""

MERGE_DIM_TICKER_SQL = """
    MERGE INTO DW.DIM_TICKER d
    USING (
      SELECT DISTINCT TICKER
      FROM SILVER.REALTIME_QUOTES_CLEAN
      WHERE SOURCE_ROW_ID > %(after_row_id)s AND SOURCE_ROW_ID <= %(last_row_id)s
        AND EVENT_TIME >= %(from_time)s AND EVENT_TIME < %(to_time)s
    ) s
    ON d.TICKER_CODE = s.TICKER AND d.IS_CURRENT = TRUE
    WHEN NOT MATCHED THEN INSERT (TICKER_CODE, IS_ACTIVE, VALID_FROM, IS_CURRENT)
    VALUES (s.TICKER, TRUE, CURRENT_TIMESTAMP(), TRUE)
"""

# High and low come from observed trade prices. Trades have a precision of one second, so
# SOURCE_ROW_ID breaks ties when the first or last second of a minute has several trades.
MERGE_FACT_SQL = """
    MERGE INTO DW.FACT_QUOTE_1M f
    USING (
      WITH affected AS (
        SELECT DISTINCT TICKER, DATE_TRUNC('MINUTE', EVENT_TIME) AS BUCKET_MINUTE
        FROM SILVER.REALTIME_QUOTES_CLEAN
        WHERE SOURCE_ROW_ID > %(after_row_id)s AND SOURCE_ROW_ID <= %(last_row_id)s
          AND EVENT_TIME >= %(from_time)s AND EVENT_TIME < %(to_time)s
      ),
      minute_trades AS (
        SELECT
          q.TICKER, a.BUCKET_MINUTE, q.PRICE, q.VOLUME,
          ROW_NUMBER() OVER (
            PARTITION BY q.TICKER, a.BUCKET_MINUTE ORDER BY q.EVENT_TIME, q.SOURCE_ROW_ID
          ) AS RN_FIRST,
          ROW_NUMBER() OVER (
            PARTITION BY q.TICKER, a.BUCKET_MINUTE ORDER BY q.EVENT_TIME DESC, q.SOURCE_ROW_ID DESC
          ) AS RN_LAST
        FROM SILVER.REALTIME_QUOTES_CLEAN q
        JOIN affected a
          ON a.TICKER = q.TICKER AND a.BUCKET_MINUTE = DATE_TRUNC('MINUTE', q.EVENT_TIME)
        WHERE q.EVENT_TIME >= %(from_time)s AND q.EVENT_TIME < %(to_time)s
      )
      SELECT
        d.TICKER_SK,
        TO_NUMBER(TO_CHAR(CAST(m.BUCKET_MINUTE AS DATE), 'YYYYMMDD')) AS DATE_SK,
        m.BUCKET_MINUTE,
        MAX(CASE WHEN m.RN_FIRST = 1 THEN m.PRICE END) AS OPEN_PRICE,
        MAX(m.PRICE) AS HIGH_PRICE,
        MIN(m.PRICE) AS LOW_PRICE,
        MAX(CASE WHEN m.RN_LAST = 1 THEN m.PRICE END) AS CLOSE_PRICE,
        SUM(m.VOLUME) AS VOLUME,
        SUM(m.PRICE * m.VOLUME) AS TURNOVER,
        COUNT(*) AS SOURCE_ROWS
      FROM minute_trades m
      JOIN DW.DIM_TICKER d ON d.TICKER_CODE = m.TICKER AND d.IS_CURRENT = TRUE
      GROUP BY d.TICKER_SK, m.BUCKET_MINUTE
    ) s
    ON f.TICKER_SK = s.TICKER_SK AND f.BUCKET_MINUTE = s.BUCKET_MINUTE
    WHEN MATCHED THEN UPDATE SET
      DATE_SK = s.DATE_SK, OPEN_PRICE = s.OPEN_PRICE, HIGH_PRICE = s.HIGH_PRICE, LOW_PRICE = s.LOW_PRICE,
      CLOSE_PRICE = s.CLOSE_PRICE, VOLUME = s.VOLUME, TURNOVER = s.TURNOVER, SOURCE_ROWS = s.SOURCE_ROWS,
      LOAD_TS = CURRENT_TIMESTAMP()
    WHEN NOT MATCHED THEN INSERT (
      TICKER_SK, DATE_SK, BUCKET_MINUTE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, CLOSE_PRICE, VOLUME, TURNOVER, SOURCE_ROWS
    ) VALUES (
      s.TICKER_SK, s.DATE_SK, s.BUCKET_MINUTE, s.OPEN_PRICE, s.HIGH_PRICE, s.LOW_PRICE, s.CLOSE_PRICE, s.VOLUME, s.TURNOVER, s.SOURCE_ROWS
    )
"""


def sync_once(pg_cur, sf_cur, limit: int = BATCH_LIMIT) -> int:
    """Load the next batch and return its row count. The caller commits or rolls back."""
    after_row_id = read_cursor(pg_cur, sf_cur)
    pg_cur.execute(SELECT_BATCH_SQL, (after_row_id, limit))
    rows = pg_cur.fetchall()
    if not rows:
        return 0

    last_row_id = rows[-1][0]
    event_times = [row[1] for row in rows]
    batch = {
        "after_row_id": after_row_id,
        "last_row_id": last_row_id,
        "from_time": min(event_times).replace(second=0, microsecond=0),
        "to_time": max(event_times).replace(second=0, microsecond=0) + timedelta(minutes=1),
    }

    sf_cur.executemany(INSERT_BRONZE_SQL, rows)
    sf_cur.execute(MERGE_SILVER_SQL, batch)
    sf_cur.execute(MERGE_DIM_TICKER_SQL, batch)
    sf_cur.execute(MERGE_FACT_SQL, batch)
    write_cursor(sf_cur, last_row_id)
    return len(rows)


def sync_all(pg, sf) -> int:
    """Sync batch by batch until the source is drained, one transaction per batch."""
    total = 0
    with closing(pg.cursor()) as pg_cur, closing(sf.cursor()) as sf_cur:
        while True:
            try:
                count = sync_once(pg_cur, sf_cur, BATCH_LIMIT)
                sf.commit()
            except Exception:
                sf.rollback()
                raise
            total += count
            if count < BATCH_LIMIT:
                return total


def run():
    logger.info("Starting Snowflake sync worker")
    setup_checked = False
    while True:
        try:
            with closing(get_pg_conn()) as pg, closing(get_sf_conn()) as sf:
                pg.autocommit = True  # read only; do not hold a snapshot between batches
                if not setup_checked:
                    with closing(sf.cursor()) as cur:
                        ensure_snowflake_setup(cur)
                    sf.commit()
                    setup_checked = True
                logger.info("Snowflake sync completed: %s trades", sync_all(pg, sf))
        except Exception as e:
            logger.exception("Snowflake sync failed, the next run retries the same rows: %s", e)
        time.sleep(SYNC_INTERVAL_SECONDS)


if __name__ == "__main__":
    run()
