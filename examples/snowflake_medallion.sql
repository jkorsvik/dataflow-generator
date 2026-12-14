-- Snowflake Medallion Lakehouse (Bronze -> Silver -> Gold)
CREATE TABLE raw.orders (
    order_id VARCHAR PRIMARY KEY,
    customer_id VARCHAR,
    product_id VARCHAR,
    currency VARCHAR,
    gross_amount NUMBER(14,2),
    order_ts TIMESTAMP_NTZ
);

CREATE TABLE raw.order_items (
    item_id VARCHAR PRIMARY KEY,
    order_id VARCHAR,
    product_id VARCHAR,
    qty INT,
    unit_price NUMBER(12,2)
);

CREATE TABLE raw.customers (
    customer_id VARCHAR PRIMARY KEY,
    account_name VARCHAR,
    tier VARCHAR,
    region VARCHAR
);

CREATE TABLE raw.products (
    product_id VARCHAR PRIMARY KEY,
    sku VARCHAR,
    category VARCHAR,
    cost_usd NUMBER(12,2)
);

CREATE TABLE raw.click_events (
    event_id VARCHAR PRIMARY KEY,
    customer_id VARCHAR,
    channel VARCHAR,
    event_ts TIMESTAMP_NTZ
);

CREATE TABLE raw.fx_rates (
    currency VARCHAR PRIMARY KEY,
    usd_rate NUMBER(10,4),
    rate_date DATE
);

CREATE VIEW silver.stg_orders AS
SELECT o.order_id, o.customer_id, o.currency, o.gross_amount, o.order_ts
FROM raw.orders o;

CREATE VIEW silver.stg_customers AS
SELECT c.customer_id, c.account_name, c.tier, c.region
FROM raw.customers c;

CREATE VIEW silver.stg_order_items AS
SELECT i.item_id, i.order_id, i.product_id, i.qty, i.unit_price
FROM raw.order_items i;

CREATE VIEW silver.stg_products AS
SELECT p.product_id, p.sku, p.category, p.cost_usd
FROM raw.products p;

CREATE TABLE silver.int_fx_normalized AS
SELECT o.order_id, o.customer_id, o.gross_amount * fx.usd_rate AS amount_usd, o.order_ts
FROM silver.stg_orders o
JOIN raw.fx_rates fx ON o.currency = fx.currency;

CREATE TABLE silver.int_customer_orders AS
SELECT c.customer_id, c.tier, c.region, COUNT(o.order_id) AS total_orders, SUM(o.amount_usd) AS ltv_usd
FROM silver.stg_customers c
LEFT JOIN silver.int_fx_normalized o ON c.customer_id = o.customer_id
GROUP BY c.customer_id, c.tier, c.region;

CREATE VIEW silver.int_product_velocity AS
SELECT i.product_id, p.category, SUM(i.qty) AS units_sold, SUM(i.qty * i.unit_price) AS item_revenue
FROM silver.stg_order_items i
JOIN silver.stg_products p ON i.product_id = p.product_id
GROUP BY i.product_id, p.category;

CREATE TABLE gold.dim_customers AS
SELECT co.customer_id, co.tier, co.region, MAX(e.channel) AS acquisition_channel
FROM silver.int_customer_orders co
LEFT JOIN raw.click_events e ON co.customer_id = e.customer_id
GROUP BY co.customer_id, co.tier, co.region;

CREATE TABLE gold.dim_products AS
SELECT p.product_id, p.sku, p.category, p.cost_usd, v.units_sold
FROM silver.stg_products p
LEFT JOIN silver.int_product_velocity v ON p.product_id = v.product_id;

CREATE TABLE gold.fct_orders AS
SELECT o.order_id, o.customer_id, c.region, o.amount_usd, o.order_ts
FROM silver.int_fx_normalized o
JOIN gold.dim_customers c ON o.customer_id = c.customer_id;

CREATE MATERIALIZED VIEW gold.mv_daily_gmv AS
SELECT DATE_TRUNC('DAY', f.order_ts) AS order_day, f.region, SUM(f.amount_usd) AS gmv_usd, COUNT(f.order_id) AS orders_count
FROM gold.fct_orders f
GROUP BY DATE_TRUNC('DAY', f.order_ts), f.region;

CREATE VIEW gold.rpt_executive_kpis AS
SELECT m.region, SUM(m.gmv_usd) AS total_gmv_usd, SUM(m.orders_count) AS total_orders
FROM gold.mv_daily_gmv m
GROUP BY m.region;

CREATE VIEW gold.rpt_cohort_retention AS
SELECT dc.tier, dc.region, COUNT(dc.customer_id) AS customers, SUM(co.ltv_usd) AS cohort_ltv_usd
FROM gold.dim_customers dc
JOIN silver.int_customer_orders co ON dc.customer_id = co.customer_id
GROUP BY dc.tier, dc.region;
