"""The figures on the dashboard: whole-day volume, and change against the open of the day."""

from datetime import datetime, timedelta, timezone

import fakesnow
import psycopg2.extras
import pytest
import snowflake.connector

from dashboard.queries import day_quotes, market_summary, ticker_day_quote

VIETNAM = timezone(timedelta(hours=7))


def at(day, hour, minute, second=0):
    return datetime(2026, 1, day, hour, minute, second, tzinfo=VIETNAM)


# (ticker, time, price, shares). HPG opens at 25.0 and ends at 26.0, although its last trade
# is a fall from 26.5. OLD traded only the day before.
TRADES = [
    ("HPG", at(14, 14, 45), 30.0, 9_000),
    ("OLD", at(14, 10, 0), 10.0, 1_000),
    ("HPG", at(15, 9, 0, 1), 25.0, 100),
    ("HPG", at(15, 9, 0, 59), 24.5, 200),
    ("HPG", at(15, 9, 1, 5), 26.5, 300),
    ("HPG", at(15, 9, 1, 40), 26.0, 400),
    ("FPT", at(15, 9, 0, 1), 100.0, 500),
    ("FPT", at(15, 9, 3, 0), 99.0, 100),
    ("VCB", at(15, 9, 0, 1), 60.0, 700),
]


@pytest.fixture
def timescale(pg):
    with pg.cursor() as cur:
        for index, (ticker, time, price, shares) in enumerate(TRADES):
            cur.execute(
                "INSERT INTO realtime_quotes (ticker, time, trade_id, price, volume) VALUES (%s, %s, %s, %s, %s)",
                (ticker, time, str(index), price, shares),
            )

    def run(sql, params=None):
        with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    return "legacy", run


@pytest.fixture
def warehouse():
    """The same trades as one-minute candles, in the columns of VW_FACT_QUOTE_1M_ENRICHED."""
    minutes = {}
    for ticker, time, price, shares in TRADES:
        minutes.setdefault((ticker, time.replace(second=0)), []).append((price, shares))
    with fakesnow.patch():
        conn = snowflake.connector.connect(database="STOCK_DWH", schema="DW")
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE DW.VW_FACT_QUOTE_1M_ENRICHED (
                TICKER VARCHAR, BUCKET_MINUTE TIMESTAMP_TZ, OPEN_PRICE NUMBER(18,4), HIGH_PRICE NUMBER(18,4),
                LOW_PRICE NUMBER(18,4), CLOSE_PRICE NUMBER(18,4), VOLUME NUMBER(38,0)
            )
            """
        )
        for (ticker, minute), trades in minutes.items():
            prices = [price for price, _ in trades]
            cur.execute(
                "INSERT INTO DW.VW_FACT_QUOTE_1M_ENRICHED VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (ticker, minute.isoformat(), prices[0], max(prices), min(prices), prices[-1], sum(s for _, s in trades)),
            )

        def run(sql, params=None):
            rows = conn.cursor(snowflake.connector.DictCursor).execute(sql, params).fetchall()
            return [{name.lower(): value for name, value in row.items()} for row in rows]

        yield "snowflake", run


@pytest.fixture(params=[pytest.param("timescale", marks=pytest.mark.postgres), "warehouse"])
def database(request):
    return request.getfixturevalue(request.param)


def figures(row):
    return tuple(round(float(row[name]), 2) for name in ("price", "volume", "change", "percent_change", "high", "low"))


def test_volume_is_the_whole_day_and_change_is_against_the_open(database):
    source, run = database

    rows = {row["ticker"]: figures(row) for row in run(day_quotes(source), (10,))}

    assert rows == {
        "HPG": (26.0, 1000, 1.0, 4.0, 26.5, 24.5),
        "FPT": (99.0, 600, -1.0, -1.0, 100.0, 99.0),
        "VCB": (60.0, 700, 0.0, 0.0, 60.0, 60.0),
    }


def test_rows_are_ordered_and_limited(database):
    source, run = database

    assert [row["ticker"] for row in run(day_quotes(source), (2,))] == ["HPG", "VCB"]
    by_change = run(day_quotes(source, "percent_change DESC"), (10,))
    assert [row["ticker"] for row in by_change] == ["HPG", "VCB", "FPT"]


def test_market_summary_counts_the_latest_day_only(database):
    source, run = database

    [row] = run(market_summary(source))

    assert (row["total_tickers"], int(row["total_volume"])) == (3, 2300)
    assert (row["gainers"], row["losers"], row["unchanged"]) == (1, 1, 1)
    assert round(float(row["avg_price"]), 2) == round((26.0 + 99.0 + 60.0) / 3, 2)


def test_a_ticker_that_did_not_trade_today_shows_its_own_last_day(database):
    source, run = database

    [row] = run(ticker_day_quote(source), ("OLD", "OLD"))

    assert figures(row) == (10.0, 1000, 0.0, 0.0, 10.0, 10.0)


def test_an_unknown_ticker_gives_no_row(database):
    source, run = database

    assert run(ticker_day_quote(source), ("NONE", "NONE")) == []
