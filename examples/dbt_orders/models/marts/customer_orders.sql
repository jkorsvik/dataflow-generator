{{ config(alias='orders_for_reporting') }}

with purchases as (
    select * from {{ ref('stg_sales') }}
)
select * from purchases
