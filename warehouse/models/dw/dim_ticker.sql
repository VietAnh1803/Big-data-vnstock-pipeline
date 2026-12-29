-- One row per ticker. Only the code is known today; the attributes stay null until a source
-- provides them. The key is a hash, so rebuilding this table does not break the fact.
{{ config(unique_key='TICKER_CODE') }}

with tickers as (
    select distinct TICKER from {{ ref('realtime_quotes_clean') }}
)

select
    md5(TICKER) as TICKER_SK,
    TICKER as TICKER_CODE,
    null::varchar as COMPANY_NAME,
    null::varchar as EXCHANGE,
    null::varchar as SECTOR,
    null::varchar as INDUSTRY,
    true as IS_ACTIVE,
    current_timestamp()::timestamp_tz as VALID_FROM,
    null::timestamp_tz as VALID_TO,
    true as IS_CURRENT
from tickers
{% if is_incremental() %}
where TICKER not in (select TICKER_CODE from {{ this }})
{% endif %}
