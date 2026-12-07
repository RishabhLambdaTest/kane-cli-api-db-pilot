# Test environment for the availability API

The API base URL is the server URL in the OpenAPI spec. Endpoint: GET /api/v1/availability/forward-look

This environment is backed by a database that already holds all the test data. Tests need no setup, fixture or
precondition steps: every test step calls the endpoint directly with the full URL and asserts on the HTTP status
and the response body.

## Test values are variables

Test values differ per environment and are written into .testmuai/variables/assurance.json from the database
before every run. Every test must reference them as {{name}} exactly as listed below, never as literal values,
and send the header X-LP-User-Id: {{lp_user_id}} on every request.

Assertions check only the HTTP status and the response body. Never assert on the outgoing request, its URL or its
headers: the request is built from these variables, and the API itself rejects a missing or invalid header.

| variable | meaning |
|---|---|
| {{lp_user_id}} | Value for the required X-LP-User-Id header: a positive integer user id the API accepts. |
| {{division_id}} | divisionId of an active product that has configured calendar slots. |
| {{market_code}} | marketCode of that division whose calendar has configured slots. |
| {{product_code}} | productCode of the active product with configured calendar slots, for that division and market. |
| {{from_date}} | fromDate (yyyy-MM-dd): the first date from today that has at least one open slot for that product. |
| {{empty_division_id}} | divisionId of an active product that has no configured slots (the API returns 200 with an empty days list). |
| {{empty_market_code}} | marketCode for that division. |
| {{empty_product_code}} | productCode of that active product with no configured slots. |
| {{inactive_division_id}} | divisionId of an inactive product (the API returns 400, code 1005). |
| {{inactive_market_code}} | marketCode for that division. |
| {{inactive_product_code}} | productCode of that inactive product. |
| {{unknown_division_id}} | A valid-format divisionId that does not exist (the API returns 404, code 1004). |
| {{unknown_market_code}} | A valid-format marketCode that does not exist for division_id (the API returns 404, code 1004). |

## Not reproducible in this environment

HTTP 500 (unexpected internal error) and HTTP 503 (required inputs unavailable, assignment search limit exceeded)
cannot be produced here. Do not design tests for them.
