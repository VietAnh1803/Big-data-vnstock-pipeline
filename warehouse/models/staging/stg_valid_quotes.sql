-- Bronze rows that pass the validation rules. The Spark consumer applies the same rules.
select
    SOURCE_ROW_ID,
    EVENT_TIME,
    coalesce(INGEST_TIME, current_timestamp()) as INGEST_TIME,
    TICKER,
    TRADE_ID,
    PRICE,
    VOLUME,
    CHANGE,
    PERCENT_CHANGE,
    HIGH,
    LOW,
    OPEN_PRICE,
    CLOSE_PRICE,
    coalesce(DATA_SOURCE, 'vnstock') as DATA_SOURCE
from {{ source('bronze', 'RAW_QUOTES') }}
where EVENT_TIME is not null
    and TRADE_ID is not null
    and regexp_like(TICKER, '^[A-Z]{2,5}$')
    and PRICE > 0
    and VOLUME >= 0
