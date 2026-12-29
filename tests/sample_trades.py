"""
Insert made-up trades into TimescaleDB, so the warehouse DAG has data without the market API.

- The last hour: a normal run loads these.
- The same hour yesterday: older than the first run's window (SNOWFLAKE_BOOTSTRAP_LOOKBACK_HOURS),
  so only a backfill loads them.
"""

import random
from datetime import datetime, timedelta, timezone

from consumers.snowflake_sync_job import VIETNAM, get_pg_conn

TICKERS = {"ACB": 25.0, "FPT": 95.0, "HPG": 26.0, "SSI": 30.0, "VCB": 60.0}


def sample_trades(end: datetime, minutes: int = 60):
    """Yield (ticker, time, trade_id, price, volume), about one trade every 10 seconds per ticker."""
    rng = random.Random(end.timestamp())
    prices = dict(TICKERS)
    for step in range(minutes * 6):
        at = end - timedelta(seconds=10 * (minutes * 6 - step))
        for ticker in prices:
            prices[ticker] = round(prices[ticker] * (1 + rng.uniform(-0.001, 0.001)), 2)
            yield ticker, at, f"sample-{step}", prices[ticker], rng.randint(1, 50) * 100


def main():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    conn = get_pg_conn()
    with conn, conn.cursor() as cur:
        for end in (now - timedelta(days=1), now):
            cur.executemany(
                "INSERT INTO public.realtime_quotes (ticker, time, trade_id, price, volume, data_source)"
                " VALUES (%s, %s, %s, %s, %s, 'sample') ON CONFLICT DO NOTHING",
                list(sample_trades(end)),
            )
            print(f"Inserted sample trades up to {end.astimezone(VIETNAM):%Y-%m-%d %H:%M} Vietnam time")
    conn.close()


if __name__ == "__main__":
    main()
