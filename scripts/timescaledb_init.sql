-- TimescaleDB initialization for the stock pipeline.
-- Single write path: Spark consumer -> public.realtime_quotes_staging -> public.realtime_quotes.
-- Medallion (BRONZE/SILVER/DW) lives on Snowflake; see consumers/snowflake_sync_job.py and warehouse/.

CREATE EXTENSION IF NOT EXISTS timescaledb;

-- One row per matched trade.
CREATE TABLE IF NOT EXISTS public.realtime_quotes (
    row_id BIGSERIAL,                       -- load order, used as the cursor of the Bronze loader
    time TIMESTAMPTZ NOT NULL,              -- match time from the provider, not the polling time
    ticker VARCHAR(10) NOT NULL,
    trade_id TEXT NOT NULL,                 -- tells apart trades of the same second
    price NUMERIC(18,4),
    volume BIGINT,                          -- size of this trade, not cumulative
    change NUMERIC(18,4),
    percent_change NUMERIC(12,6),
    high NUMERIC(18,4),                     -- session values: null unless the provider sends them
    low NUMERIC(18,4),
    open_price NUMERIC(18,4),
    close_price NUMERIC(18,4),
    quote_time VARCHAR(50),
    ingest_time TIMESTAMPTZ DEFAULT NOW(),
    data_source VARCHAR(50) DEFAULT 'vnstock',
    PRIMARY KEY (ticker, time, trade_id)
);

SELECT create_hypertable('public.realtime_quotes', 'time', if_not_exists => TRUE);

CREATE INDEX IF NOT EXISTS idx_realtime_quotes_time
    ON public.realtime_quotes (time DESC);

CREATE INDEX IF NOT EXISTS idx_realtime_quotes_row_id
    ON public.realtime_quotes (row_id);

-- Landing table for the current Spark micro-batch. It is truncated before every batch,
-- so it needs neither keys nor WAL.
CREATE UNLOGGED TABLE IF NOT EXISTS public.realtime_quotes_staging (
    LIKE public.realtime_quotes
);
ALTER TABLE public.realtime_quotes_staging DROP COLUMN IF EXISTS row_id;
