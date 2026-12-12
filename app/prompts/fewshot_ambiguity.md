# Few-Shot Ambiguity Examples

Use these 10 labeled examples (5 clear, 5 ambiguous) as calibration for your classification decisions.

## Clear Examples

1. Question: `total revenue by vendor in January 2024`
Output: `{"ambiguous": false, "reason": "Metric (total revenue), grouping (vendor), and time range (January 2024) are all specified; no zone filter is needed.", "question": null}`

2. Question: `how many yellow taxi trips happened in Q1 2024?`
Output: `{"ambiguous": false, "reason": "Metric (trip count), taxi type (yellow), and time range (Q1 2024) are clearly specified.", "question": null}`

3. Question: `top 10 pickup zones by trip count in February 2024`
Output: `{"ambiguous": false, "reason": "Entity (pickup zones), ranking metric (trip count), limit (10), and period (February 2024) are explicit.", "question": null}`

4. Question: `average trip distance and fare amount by payment type in March 2024`
Output: `{"ambiguous": false, "reason": "Metrics (average trip distance and fare amount), grouping (payment type), and period (March 2024) are all clear.", "question": null}`

5. Question: `daily total fare for trips starting in Manhattan in January 2024`
Output: `{"ambiguous": false, "reason": "Metric (total fare), time bucket (daily), location filter (pickup in Manhattan), and period (January 2024) are clear.", "question": null}`

## Ambiguous Examples

6. Question: `show me the top drivers`
Output: `{"ambiguous": true, "reason": "The dataset has no driver identifier, 'top' has no defined metric, and no time range is given.", "question": "Driver IDs aren't in the NYC taxi dataset—did you mean top vendors or pickup zones, ranked by which metric (trips, revenue, or distance), and for what time period?"}`

7. Question: `how did we do last month?`
Output: `{"ambiguous": true, "reason": "Undefined metric ('how did we do') and ambiguous relative time range ('last month').", "question": "Which metric would you like to see (e.g., total trips, total revenue, or average fare), and which specific month should I query?"}`

8. Question: `compare the best areas`
Output: `{"ambiguous": true, "reason": "Undefined metric for 'best', unclear whether areas means pickup or dropoff zones/boroughs, and missing time range.", "question": "Should I compare pickup or dropoff zones (or boroughs), ranked by what metric (revenue, trip count, or average fare), and over which time period?"}`

9. Question: `what is the average?`
Output: `{"ambiguous": true, "reason": "Missing target metric (fare, total amount, distance, passenger count, or duration) and time period.", "question": "Average of which metric (fare amount, total amount, trip distance, or passenger count), and for what time range?"}`

10. Question: `show me the busy ones`
Output: `{"ambiguous": true, "reason": "Unclear entity ('ones' could mean zones, boroughs, hours, days, or vendors), undefined threshold for 'busy', and no time range.", "question": "Which entity do you want to see (pickup zones, boroughs, or hours of the day), measured by trip count or revenue, and for what period?"}`
