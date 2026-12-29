-- Every valid Bronze trade must be in Silver. Fails when a backfill loaded Bronze but its
-- dbt step never finished: run that backfill again. It runs after the fact, so a gap in old
-- data does not stop new minutes from being built.
-- depends_on: {{ ref('fact_quote_1m') }}
select b.TICKER, b.EVENT_TIME, b.TRADE_ID
from {{ ref('stg_valid_quotes') }} b
left join {{ ref('realtime_quotes_clean') }} s
    on s.TICKER = b.TICKER and s.EVENT_TIME = b.EVENT_TIME and s.TRADE_ID = b.TRADE_ID
where s.TRADE_ID is null
