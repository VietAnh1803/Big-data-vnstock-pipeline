-- One-minute OHLCV, one row per ticker and minute.
-- Every minute that received a trade is rebuilt from all of its Silver rows, so a minute split
-- over two loads ends up complete and a late trade corrects its own minute.
{{ config(
    unique_key=['TICKER_SK', 'BUCKET_MINUTE'],
    cluster_by=['TO_DATE(BUCKET_MINUTE)', 'TICKER_SK']
) }}

with minutes_to_build as (
    select distinct TICKER, date_trunc('minute', EVENT_TIME) as BUCKET_MINUTE
    from {{ ref('realtime_quotes_clean') }}
    {% if is_incremental() %}
    where SOURCE_ROW_ID > (select coalesce(max(LAST_SOURCE_ROW_ID), 0) from {{ this }})
        {{ or_in_backfill_range('EVENT_TIME') }}
    {% endif %}
),

-- Trades have a precision of one second. SOURCE_ROW_ID breaks ties when the first or last second
-- of a minute has several trades.
trades as (
    select
        q.TICKER,
        m.BUCKET_MINUTE,
        q.PRICE,
        q.VOLUME,
        q.SOURCE_ROW_ID,
        row_number() over (
            partition by q.TICKER, m.BUCKET_MINUTE order by q.EVENT_TIME, q.SOURCE_ROW_ID
        ) as RN_FIRST,
        row_number() over (
            partition by q.TICKER, m.BUCKET_MINUTE order by q.EVENT_TIME desc, q.SOURCE_ROW_ID desc
        ) as RN_LAST
    from {{ ref('realtime_quotes_clean') }} q
    join minutes_to_build m
        on m.TICKER = q.TICKER and m.BUCKET_MINUTE = date_trunc('minute', q.EVENT_TIME)
)

select
    d.TICKER_SK,
    to_number(to_char(t.BUCKET_MINUTE::date, 'YYYYMMDD'))::number(8, 0) as DATE_SK,
    t.BUCKET_MINUTE,
    max(case when t.RN_FIRST = 1 then t.PRICE end) as OPEN_PRICE,
    max(t.PRICE) as HIGH_PRICE,
    min(t.PRICE) as LOW_PRICE,
    max(case when t.RN_LAST = 1 then t.PRICE end) as CLOSE_PRICE,
    sum(t.VOLUME) as VOLUME,
    sum(t.PRICE * t.VOLUME)::number(24, 4) as TURNOVER, -- thousand VND, the price unit of the source
    count(*) as SOURCE_ROWS,
    max(t.SOURCE_ROW_ID) as LAST_SOURCE_ROW_ID,
    current_timestamp() as LOAD_TS
from trades t
join {{ ref('dim_ticker') }} d on d.TICKER_CODE = t.TICKER and d.IS_CURRENT
group by d.TICKER_SK, t.BUCKET_MINUTE
