{% set sales = source('sales', 'orders') %}

with incoming as (
    select * from {{ sales }}
)
select
    order_id,
    customer_id,
    cast(ordered_at as date) as order_date,
    amount as gross_amount,
    discount,
    row_number() over (
        partition by customer_id order by ordered_at asc
    ) as order_number
from incoming
