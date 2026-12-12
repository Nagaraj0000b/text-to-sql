### Example 1: Simple aggregate (total revenue)
Question: What was the total revenue across all trips in January 2024?
SQL:
SELECT SUM(total_amount) AS total_revenue
FROM trips
WHERE pickup_datetime >= TIMESTAMP '2024-01-01 00:00:00'
  AND pickup_datetime < TIMESTAMP '2024-02-01 00:00:00'
LIMIT 1;

### Example 2: Time bucketing (monthly with date_trunc)
Question: Show monthly trip counts and total revenue for 2024.
SQL:
SELECT
    date_trunc('month', pickup_datetime) AS month,
    COUNT(*) AS trip_count,
    ROUND(SUM(total_amount)::numeric, 2) AS total_revenue
FROM trips
WHERE pickup_datetime >= TIMESTAMP '2024-01-01 00:00:00'
  AND pickup_datetime < TIMESTAMP '2025-01-01 00:00:00'
GROUP BY 1
ORDER BY 1
LIMIT 100;

### Example 3: Join trips and taxi_zones for zone names
Question: What is the total revenue by pickup borough in Q1 2024?
SQL:
SELECT
    z.borough,
    COUNT(*) AS trip_count,
    ROUND(SUM(t.total_amount)::numeric, 2) AS total_revenue
FROM trips AS t
JOIN taxi_zones AS z
  ON t.pickup_location_id = z.location_id
WHERE t.pickup_datetime >= TIMESTAMP '2024-01-01 00:00:00'
  AND t.pickup_datetime < TIMESTAMP '2024-04-01 00:00:00'
GROUP BY z.borough
ORDER BY total_revenue DESC
LIMIT 100;

### Example 4: Top-N busiest pickup zones
Question: What are the top 10 busiest pickup zones by number of trips?
SQL:
SELECT
    z.zone AS pickup_zone,
    z.borough,
    COUNT(*) AS trip_count
FROM trips AS t
JOIN taxi_zones AS z
  ON t.pickup_location_id = z.location_id
GROUP BY z.zone, z.borough
ORDER BY trip_count DESC
LIMIT 10;

### Example 5: Filter by payment type
Question: How many trips were paid by credit card versus cash in February 2024?
SQL:
SELECT
    CASE payment_type
        WHEN 1 THEN 'Credit card'
        WHEN 2 THEN 'Cash'
    END AS payment_method,
    COUNT(*) AS trip_count,
    ROUND(SUM(total_amount)::numeric, 2) AS total_revenue
FROM trips
WHERE payment_type IN (1, 2)
  AND pickup_datetime >= TIMESTAMP '2024-02-01 00:00:00'
  AND pickup_datetime < TIMESTAMP '2024-03-01 00:00:00'
GROUP BY payment_type
ORDER BY trip_count DESC
LIMIT 10;

### Example 6: Average trip distance
Question: What is the average trip distance and fare amount for trips from JFK Airport?
SQL:
SELECT
    z.zone AS pickup_zone,
    ROUND(AVG(t.trip_distance)::numeric, 2) AS avg_trip_distance,
    ROUND(AVG(t.fare_amount)::numeric, 2) AS avg_fare_amount
FROM trips AS t
JOIN taxi_zones AS z
  ON t.pickup_location_id = z.location_id
WHERE z.zone = 'JFK Airport'
GROUP BY z.zone
LIMIT 10;

### Example 7: Hourly pattern
Question: Show the number of trips and average total amount by hour of day.
SQL:
SELECT
    EXTRACT(HOUR FROM pickup_datetime)::int AS pickup_hour,
    COUNT(*) AS trip_count,
    ROUND(AVG(total_amount)::numeric, 2) AS avg_total_amount
FROM trips
GROUP BY 1
ORDER BY 1
LIMIT 24;

### Example 8: Vendor comparison
Question: Compare trip volume, average fare, and total revenue across vendors.
SQL:
SELECT
    vendor,
    COUNT(*) AS trip_count,
    ROUND(AVG(fare_amount)::numeric, 2) AS avg_fare_amount,
    ROUND(SUM(total_amount)::numeric, 2) AS total_revenue
FROM trips
GROUP BY vendor
ORDER BY total_revenue DESC
LIMIT 20;
