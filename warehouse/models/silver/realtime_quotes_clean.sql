-- One row per (TICKER, EVENT_TIME, TRADE_ID); the row loaded last wins.
-- New rows are those above the highest SOURCE_ROW_ID already here, so rows left behind by a
-- failed run are picked up by the next one.
{{ config(
    unique_key=['TICKER', 'EVENT_TIME', 'TRADE_ID'],
    cluster_by=['TO_DATE(EVENT_TIME)', 'TICKER']
) }}

select *, current_timestamp() as LOAD_TS
from {{ ref('stg_valid_quotes') }}
{% if is_incremental() %}
where SOURCE_ROW_ID > (select coalesce(max(SOURCE_ROW_ID), 0) from {{ this }})
    {{ or_in_backfill_range('EVENT_TIME') }}
{% endif %}
qualify row_number() over (
    partition by TICKER, EVENT_TIME, TRADE_ID order by SOURCE_ROW_ID desc
) = 1
