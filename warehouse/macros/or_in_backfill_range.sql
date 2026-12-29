{#
  Extends an incremental filter with every row of the trading days given in from_date and to_date
  (Vietnam time). Renders nothing in a normal run.
#}
{% macro or_in_backfill_range(column) -%}
{%- if var('from_date') and var('to_date') -%}
or (
    {{ column }} >= '{{ var("from_date") }}T00:00:00+07:00'::timestamp_tz
    and {{ column }} < dateadd(day, 1, '{{ var("to_date") }}T00:00:00+07:00'::timestamp_tz)
)
{%- endif -%}
{%- endmacro %}
