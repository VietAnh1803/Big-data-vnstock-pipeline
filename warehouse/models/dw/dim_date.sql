-- Calendar for 2020-2035 (5,844 days). After the first run there is nothing left to add.
{{ config(unique_key='DATE_SK') }}

with days as (
    -- seq4() can have gaps, row_number() cannot
    select dateadd(day, row_number() over (order by seq4()) - 1, '2020-01-01'::date)::date as D
    from table(generator(rowcount => 5844))
),

calendar as (
    select
        (year(D) * 10000 + month(D) * 100 + day(D))::number(8, 0) as DATE_SK,
        D as CALENDAR_DATE,
        year(D) as YEAR,
        quarter(D) as QUARTER,
        month(D) as MONTH,
        day(D) as DAY,
        dayofweekiso(D) as DAY_OF_WEEK,
        dayofweekiso(D) in (6, 7) as IS_WEEKEND
    from days
)

select * from calendar
{% if is_incremental() %}
where DATE_SK not in (select DATE_SK from {{ this }})
{% endif %}
