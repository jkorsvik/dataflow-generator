-- BigQuery Clickstream & Marketing Attribution Funnel
CREATE TABLE raw_events.page_views (
    event_id STRING PRIMARY KEY,
    session_id STRING,
    user_id STRING,
    page_path STRING,
    event_ts TIMESTAMP
);

CREATE TABLE raw_events.add_to_cart_events (
    event_id STRING PRIMARY KEY,
    session_id STRING,
    product_id STRING,
    cart_value_usd FLOAT64,
    event_ts TIMESTAMP
);

CREATE TABLE raw_events.checkout_events (
    order_id STRING PRIMARY KEY,
    session_id STRING,
    user_id STRING,
    revenue_usd FLOAT64,
    checkout_ts TIMESTAMP
);

CREATE TABLE raw_events.user_sessions (
    session_id STRING PRIMARY KEY,
    user_id STRING,
    campaign_id STRING,
    device_type STRING,
    started_ts TIMESTAMP
);

CREATE TABLE raw_events.campaign_utm (
    campaign_id STRING PRIMARY KEY,
    utm_source STRING,
    utm_medium STRING,
    ad_spend_usd FLOAT64
);

CREATE VIEW analytics_stg.stg_page_views AS
SELECT event_id, session_id, user_id, page_path, event_ts
FROM raw_events.page_views;

CREATE VIEW analytics_stg.stg_cart_events AS
SELECT event_id, session_id, product_id, cart_value_usd, event_ts
FROM raw_events.add_to_cart_events;

CREATE VIEW analytics_stg.stg_checkout_events AS
SELECT order_id, session_id, user_id, revenue_usd, checkout_ts
FROM raw_events.checkout_events;

CREATE VIEW analytics_stg.stg_sessions AS
SELECT session_id, user_id, campaign_id, device_type, started_ts
FROM raw_events.user_sessions;

CREATE TABLE analytics_stg.int_session_funnel AS
SELECT s.session_id, s.user_id, s.campaign_id, COUNT(pv.event_id) AS page_views_cnt, SUM(c.cart_value_usd) AS cart_usd, SUM(co.revenue_usd) AS checkout_usd
FROM analytics_stg.stg_sessions s
LEFT JOIN analytics_stg.stg_page_views pv ON s.session_id = pv.session_id
LEFT JOIN analytics_stg.stg_cart_events c ON s.session_id = c.session_id
LEFT JOIN analytics_stg.stg_checkout_events co ON s.session_id = co.session_id
GROUP BY s.session_id, s.user_id, s.campaign_id;

CREATE VIEW analytics_stg.int_attribution AS
SELECT f.session_id, f.campaign_id, u.utm_source, u.utm_medium, f.checkout_usd
FROM analytics_stg.int_session_funnel f
JOIN raw_events.campaign_utm u ON f.campaign_id = u.campaign_id;

CREATE TABLE analytics_mart.dim_campaigns AS
SELECT campaign_id, utm_source, utm_medium, ad_spend_usd
FROM raw_events.campaign_utm;

CREATE TABLE analytics_mart.fct_session_events AS
SELECT s.session_id, s.device_type, f.page_views_cnt, f.cart_usd, f.checkout_usd
FROM analytics_stg.stg_sessions s
JOIN analytics_stg.int_session_funnel f ON s.session_id = f.session_id;

CREATE TABLE analytics_mart.fct_funnel_conversion AS
SELECT a.campaign_id, a.utm_source, COUNT(a.session_id) AS sessions, SUM(a.checkout_usd) AS attributed_revenue_usd
FROM analytics_stg.int_attribution a
GROUP BY a.campaign_id, a.utm_source;

CREATE MATERIALIZED VIEW analytics_mart.mv_hourly_traffic AS
SELECT s.device_type, COUNT(s.session_id) AS session_count, SUM(f.checkout_usd) AS revenue_usd
FROM analytics_mart.fct_session_events f
JOIN analytics_stg.stg_sessions s ON f.session_id = s.session_id
GROUP BY s.device_type;

CREATE VIEW analytics_mart.rpt_marketing_roi AS
SELECT c.utm_source, c.ad_spend_usd, f.attributed_revenue_usd, f.attributed_revenue_usd / NULLIF(c.ad_spend_usd, 0) AS roas
FROM analytics_mart.dim_campaigns c
JOIN analytics_mart.fct_funnel_conversion f ON c.campaign_id = f.campaign_id;
