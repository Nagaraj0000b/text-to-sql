# Evaluation Failures (score < 2)

## Q31: Show trips count per borough of pickup location

- Score: 1/3 | executed: False | rows: 0
- Tables ok: True | keywords ok: True
- Error: SqlExecError: column z.location_id does not exist
LINE 1: ...ips AS t JOIN taxi_zones AS z ON t.pulocationid = z.location...
                                                             ^
HINT:  Perhaps you meant to reference the column "z.locationid".
- Heal attempts: 1

```sql
SELECT z.borough, COUNT(*) AS trip_count FROM trips AS t JOIN taxi_zones AS z ON t.pulocationid = z.location_id GROUP BY z.borough ORDER BY trip_count DESC LIMIT 1000
```

## Q34: What is the longest trip distance recorded and which zone did it start from?

- Score: 1/3 | executed: False | rows: 0
- Tables ok: True | keywords ok: False
- Error: SqlExecError: column t.pu_location_id does not exist
LINE 1: ..._distance FROM trips AS t JOIN taxi_zones AS z ON t.pu_locat...
                                                             ^
HINT:  Perhaps you meant to reference the column "t.pulocationid".
- Heal attempts: 1

```sql
SELECT z.zone AS pickup_zone, z.borough AS pickup_borough, t.trip_distance FROM trips AS t JOIN taxi_zones AS z ON t.pu_location_id = z.location_id WHERE t.trip_distance IS NOT NULL ORDER BY t.trip_distance DESC LIMIT 1
```

## Q35: Average trip distance for trips with airport fee

- Score: 1/3 | executed: False | rows: 0
- Tables ok: True | keywords ok: False
- Error: SqlExecError: column t.pu_location_id does not exist
LINE 1: ...distance FROM trips AS t JOIN taxi_zones AS pz ON t.pu_locat...
                                                             ^
HINT:  Perhaps you meant to reference the column "t.pulocationid".
- Heal attempts: 1

```sql
WITH airport_trips AS (SELECT t.trip_distance FROM trips AS t JOIN taxi_zones AS pz ON t.pu_location_id = pz.location_id JOIN taxi_zones AS dz ON t.do_location_id = dz.location_id WHERE pz.zone ILIKE '%airport%' OR dz.zone ILIKE '%airport%') SELECT ROUND(CAST(AVG(trip_distance) AS DECIMAL), 2) AS avg_trip_distance FROM airport_trips LIMIT 1
```

## Q42: Top 5 zones by average trip distance from them

- Score: 1/3 | executed: False | rows: 0
- Tables ok: True | keywords ok: True
- Error: SqlExecError: column z.location_id does not exist
LINE 1: ...ips AS t JOIN taxi_zones AS z ON t.PULocationID = z.location...
                                                             ^
HINT:  Perhaps you meant to reference the column "z.locationid".
- Heal attempts: 1

```sql
SELECT z.zone AS pickup_zone, z.borough, ROUND(CAST(AVG(t.trip_distance) AS DECIMAL), 2) AS avg_trip_distance FROM trips AS t JOIN taxi_zones AS z ON t.PULocationID = z.location_id WHERE t.trip_distance IS NOT NULL GROUP BY z.zone, z.borough ORDER BY avg_trip_distance DESC LIMIT 5
```

## Q50: Show the 10 longest trips with their pickup zone names and total amounts

- Score: 1/3 | executed: False | rows: 0
- Tables ok: True | keywords ok: True
- Error: SqlExecError: column z.location_id does not exist
LINE 1: ...ips AS t JOIN taxi_zones AS z ON t.pulocationid = z.location...
                                                             ^
HINT:  Perhaps you meant to reference the column "z.locationid".
- Heal attempts: 1

```sql
SELECT z.zone AS pickup_zone, t.trip_distance, t.total_amount FROM trips AS t JOIN taxi_zones AS z ON t.pulocationid = z.location_id ORDER BY t.trip_distance DESC NULLS LAST LIMIT 10
```

