-- A refund changes which orders count. Only sales fields supply revenue values.
CREATE TABLE current_orders (
    order_id INTEGER,
    sold_on DATE,
    gross_amount NUMERIC(12, 2),
    discount NUMERIC(12, 2)
);

CREATE TABLE archived_orders (
    legacy_id INTEGER,
    purchased_on DATE,
    subtotal NUMERIC(12, 2)
);

CREATE TABLE refunds (
    refunded_order_id INTEGER,
    processed_on DATE
);

-- UNION ALL aligns the three values by position even when the names differ.
CREATE VIEW all_sales AS
SELECT order_id, sold_on, gross_amount - discount AS net_amount
FROM current_orders
UNION ALL
SELECT legacy_id, purchased_on, subtotal
FROM archived_orders;

CREATE VIEW daily_revenue AS
SELECT s.sold_on, SUM(s.net_amount) AS revenue
FROM all_sales AS s
WHERE NOT EXISTS (
    SELECT r.refunded_order_id
    FROM refunds AS r
    WHERE r.refunded_order_id = s.order_id
)
GROUP BY s.sold_on;
