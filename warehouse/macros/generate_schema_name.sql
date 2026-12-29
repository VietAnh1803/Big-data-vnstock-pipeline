{# Use SILVER and DW as they are. The dbt default would prefix them with the profile schema. #}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {{ (custom_schema_name or target.schema) | trim }}
{%- endmacro %}
