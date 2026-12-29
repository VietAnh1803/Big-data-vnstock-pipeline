"""
SQL shared by the dashboard pages. No Streamlit here, so it can be tested on its own.

Every page that shows a price, a volume or a change reads DAY_QUOTES: one row per ticker
for one trading day in Vietnam time. `volume` is the whole day and `change` is against the
first trade of the day. Reading the newest row instead would give the size of one trade
(TimescaleDB) or of one minute (Snowflake).

The day is the latest one in the table, so the last session stays visible after the close
and on holidays. Use %s placeholders only; both drivers accept them.
"""

_RESULT = """
SELECT
    ticker, price, volume, open_price, high, low, last_time,
    price - open_price AS change,
    COALESCE((price - open_price) / NULLIF(open_price, 0) * 100, 0) AS percent_change
FROM day_quotes
"""

_TIMESCALE = """
WITH day_quotes AS (
    SELECT
        ticker,
        (ARRAY_AGG(price ORDER BY time DESC, row_id DESC))[1] AS price,
        CAST(SUM(volume) AS BIGINT) AS volume,
        (ARRAY_AGG(price ORDER BY time, row_id))[1] AS open_price,
        MAX(price) AS high,
        MIN(price) AS low,
        MAX(time) AS last_time
    FROM realtime_quotes
    WHERE {ticker_filter}
      AND time >= (
          SELECT DATE_TRUNC('day', MAX(time), 'Asia/Ho_Chi_Minh') FROM realtime_quotes WHERE {ticker_filter}
      )
    GROUP BY ticker
)
"""

_SNOWFLAKE = """
WITH day_quotes AS (
    SELECT
        TICKER AS ticker,
        MAX_BY(CLOSE_PRICE, BUCKET_MINUTE) AS price,
        SUM(VOLUME) AS volume,
        MIN_BY(OPEN_PRICE, BUCKET_MINUTE) AS open_price,
        MAX(HIGH_PRICE) AS high,
        MIN(LOW_PRICE) AS low,
        MAX(BUCKET_MINUTE) AS last_time
    FROM STOCK_DWH.DW.VW_FACT_QUOTE_1M_ENRICHED
    WHERE {ticker_filter}
      AND CAST(CONVERT_TIMEZONE('Asia/Ho_Chi_Minh', BUCKET_MINUTE) AS DATE) = (
          SELECT CAST(CONVERT_TIMEZONE('Asia/Ho_Chi_Minh', MAX(BUCKET_MINUTE)) AS DATE)
          FROM STOCK_DWH.DW.VW_FACT_QUOTE_1M_ENRICHED WHERE {ticker_filter}
      )
    GROUP BY TICKER
)
"""

_SOURCES = {"legacy": _TIMESCALE, "snowflake": _SNOWFLAKE}


def day_quotes(source: str, order_by: str = "volume DESC") -> str:
    """One row per ticker for the latest trading day. Parameter: the maximum number of rows."""
    return _SOURCES[source].format(ticker_filter="1 = 1") + _RESULT + f"ORDER BY {order_by}, ticker LIMIT %s"


def ticker_day_quote(source: str) -> str:
    """The same row for one ticker, on the latest day that ticker traded. Parameters: the ticker, twice."""
    return _SOURCES[source].format(ticker_filter="ticker = %s") + _RESULT


def market_summary(source: str) -> str:
    """Totals of DAY_QUOTES over all tickers."""
    return _SOURCES[source].format(ticker_filter="1 = 1") + """
SELECT
    COUNT(*) AS total_tickers,
    COALESCE(SUM(volume), 0) AS total_volume,
    COALESCE(AVG(price), 0) AS avg_price,
    COUNT(CASE WHEN price > open_price THEN 1 END) AS gainers,
    COUNT(CASE WHEN price < open_price THEN 1 END) AS losers,
    COUNT(CASE WHEN price = open_price THEN 1 END) AS unchanged,
    MAX(last_time) AS last_update
FROM day_quotes
"""
