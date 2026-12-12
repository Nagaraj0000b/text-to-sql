# Text-to-SQL Evaluation Report

- Questions: **50**
- Passing (score >= 2): **45** (90.0%)
- Gate (>= 95% passing): **FAIL**
- Average score: **2.68 / 3**
- Average latency: **28057 ms**
- Questions healed by auto-retry: **9**

| ID | Score | Executed | Rows | Tables | Keywords | Latency (ms) | Question |
|---:|------:|----------|-----:|--------|----------|-------------:|----------|
| 1 | 3/3 | yes | 2 | ok | ok | 36675 | Total revenue by vendor in January 2024 |
| 2 | 3/3 | yes | 1 | ok | ok | 57868 | How many trips were there in total in 2024? |
| 3 | 2/3 | yes | 1 | ok | MISS | 46339 | What is the average fare amount for yellow taxi trips? |
| 4 | 3/3 | yes | 5 | ok | ok | 32674 | Which are the top 5 pickup zones by total revenue? |
| 5 | 3/3 | yes | 7 | ok | ok | 16909 | Show monthly revenue for 2024 |
| 6 | 3/3 | yes | 1 | ok | ok | 71140 | How many trips started at JFK airport? |
| 7 | 3/3 | yes | 7 | ok | ok | 6744 | What is the average trip distance by payment type? |
| 8 | 3/3 | yes | 24 | ok | ok | 36652 | Count trips by hour of day for January 2024 |
| 9 | 3/3 | yes | 1 | ok | ok | 2236 | Which borough has the most pickup zones? |
| 10 | 3/3 | yes | 1 | ok | ok | 72244 | Total number of green taxi trips in February 2024 |
| 11 | 3/3 | yes | 1 | ok | ok | 28566 | What is the maximum fare amount recorded? |
| 12 | 3/3 | yes | 1 | ok | ok | 3608 | Average passenger count for trips longer than 10 miles |
| 13 | 3/3 | yes | 10 | ok | ok | 21895 | Show the top 10 pickup zones by number of trips in March 202 |
| 14 | 3/3 | yes | 1 | ok | ok | 26651 | How much revenue came from credit card payments in April 202 |
| 15 | 3/3 | yes | 1 | ok | ok | 5764 | What percentage of trips in 2024 had congestion surcharge? |
| 16 | 3/3 | yes | 1 | ok | ok | 6252 | Average trip duration in minutes for yellow taxis |
| 17 | 2/3 | yes | 1 | ok | MISS | 8799 | Which day of the week has the most trips? |
| 18 | 2/3 | yes | 1 | ok | MISS | 9539 | Total tips collected by yellow taxi vendors in May 2024 |
| 19 | 3/3 | yes | 1 | ok | ok | 84637 | Count of trips that started in Manhattan borough |
| 20 | 3/3 | yes | 1 | ok | ok | 9935 | What is the median trip distance? (use percentile or approxi |
| 21 | 3/3 | yes | 2 | ok | ok | 16396 | Revenue per trip on average for each vendor |
| 22 | 3/3 | yes | 1 | ok | ok | 4912 | How many trips had exactly 1 passenger in June 2024? |
| 23 | 3/3 | yes | 3 | ok | ok | 30446 | Top 3 most common rate codes |
| 24 | 3/3 | yes | 1 | ok | ok | 16382 | Total revenue from trips to LaGuardia Airport |
| 25 | 3/3 | yes | 1 | ok | ok | 34486 | Average fare per mile for trips over 5 miles |
| 26 | 3/3 | yes | 12 | ok | ok | 30474 | Count trips by vendor and payment type combination |
| 27 | 3/3 | yes | 1 | ok | ok | 50625 | Which hour of the day has the highest average fare? |
| 28 | 3/3 | yes | 1 | ok | ok | 20599 | Total trips from Newark airport zone in 2024 |
| 29 | 3/3 | yes | 1 | ok | ok | 46763 | What is the total distance covered by all trips in January 2 |
| 30 | 3/3 | yes | 1 | ok | ok | 11425 | Average number of passengers per trip for green taxis |
| 31 | 1/3 | no | 0 | ok | ok | 6248 | Show trips count per borough of pickup location |
| 32 | 3/3 | yes | 1 | ok | ok | 3963 | How many store-and-forward trips were recorded? |
| 33 | 3/3 | yes | 7 | ok | ok | 7022 | Total revenue by day of week for 2024 |
| 34 | 1/3 | no | 0 | ok | MISS | 79482 | What is the longest trip distance recorded and which zone di |
| 35 | 1/3 | no | 0 | ok | MISS | 96206 | Average trip distance for trips with airport fee |
| 36 | 2/3 | yes | 2 | ok | MISS | 8304 | Count of trips in December 2023 vs January 2024 |
| 37 | 3/3 | yes | 1 | ok | ok | 6572 | Which payment type is most common overall? |
| 38 | 2/3 | yes | 2 | ok | MISS | 5695 | Total amount collected including tips and surcharges by vend |
| 39 | 3/3 | yes | 1 | ok | ok | 9497 | Average duration of trips starting between 5pm and 7pm |
| 40 | 3/3 | yes | 1 | ok | ok | 62793 | How many unique pickup locations were used in 2024? |
| 41 | 3/3 | yes | 1 | ok | ok | 4003 | Revenue from trips with more than 2 passengers |
| 42 | 1/3 | no | 0 | ok | ok | 79848 | Top 5 zones by average trip distance from them |
| 43 | 2/3 | yes | 1 | ok | MISS | 71629 | What fraction of yellow trips in 2024 were cash payments? |
| 44 | 3/3 | yes | 15 | ok | ok | 43944 | Count trips per rate code per vendor |
| 45 | 3/3 | yes | 1 | ok | ok | 2813 | Average total amount for trips longer than 20 miles |
| 46 | 3/3 | yes | 1 | ok | ok | 15921 | Which zone had the most dropoffs in February 2024? |
| 47 | 3/3 | yes | 2 | ok | ok | 6971 | Total revenue for weekend trips vs weekday trips in 2024 |
| 48 | 3/3 | yes | 1 | ok | ok | 3582 | How many trips had zero fare amount? |
| 49 | 3/3 | yes | 2 | ok | ok | 29566 | Average improvement surcharge per trip by vendor |
| 50 | 1/3 | no | 0 | ok | ok | 11141 | Show the 10 longest trips with their pickup zone names and t |
