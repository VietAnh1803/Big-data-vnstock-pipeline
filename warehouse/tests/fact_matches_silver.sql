-- Volume and trade count of every minute must equal those of its Silver rows. Fails when a
-- minute is missing, partial or counted twice.
with silver as (
    select
        md5(TICKER) as TICKER_SK,
        date_trunc('minute', EVENT_TIME) as BUCKET_MINUTE,
        sum(VOLUME) as VOLUME,
        count(*) as SOURCE_ROWS
    from {{ ref('realtime_quotes_clean') }}
    group by 1, 2
)

select s.TICKER_SK, s.BUCKET_MINUTE, s.VOLUME, f.VOLUME as FACT_VOLUME
from silver s
full outer join {{ ref('fact_quote_1m') }} f
    on f.TICKER_SK = s.TICKER_SK and f.BUCKET_MINUTE = s.BUCKET_MINUTE
where s.VOLUME is distinct from f.VOLUME or s.SOURCE_ROWS is distinct from f.SOURCE_ROWS
