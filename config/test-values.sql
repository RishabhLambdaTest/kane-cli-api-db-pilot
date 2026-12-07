-- Test values for assurance.json, read from the database on every run.
-- run_pipeline.sh runs:  psql "$DB_URL" -v user_id=... -f config/test-values.sql > .testmuai/variables/assurance.json
-- Each value has the shape KaneCLI reads: {"value": "...", "secret": false, "description": "..."}.
-- For another API, change the queries below to fit your tables; keep the variable names the tests use.
--
-- Why from the database: the tests never contain hard-coded ids or dates. Each run asks the DB for
-- values that are true right now (e.g. "the first date from today with an open slot"), so the
-- same tests keep working as the data changes. These are INPUTS only: expected answers are
-- worked out separately by db_check.py after the run.
--
-- What each block picks:
--   slotted    → the main happy-path product (division / market / product with the most slots)
--   empty      → an active product with no slots          → API should return 200, empty days
--   inactive   → an inactive product                      → API should return 400 / 1005
--   first_open → first date from today with an open slot  → from_date
--   plus an unknown division (MAX+1) and an unknown market ('ZZZ') → API should return 404 / 1004

\pset tuples_only on
\pset format unaligned

WITH
slotted AS (            -- the active product with the most configured slots
  SELECT p.division_id, s.market_code, p.product_code
  FROM product p JOIN slot s ON s.division_id = p.division_id AND s.product_code = p.product_code
  WHERE p.active
  GROUP BY p.division_id, s.market_code, p.product_code
  ORDER BY COUNT(*) DESC, p.product_code LIMIT 1),
empty AS (              -- an active product with no configured slots
  SELECT p.division_id, m.market_code, p.product_code
  FROM product p JOIN market m ON m.division_id = p.division_id
  WHERE p.active AND NOT EXISTS (SELECT 1 FROM slot s WHERE s.division_id = p.division_id AND s.product_code = p.product_code)
  ORDER BY p.division_id, p.product_code LIMIT 1),
inactive AS (           -- an inactive product
  SELECT p.division_id, m.market_code, p.product_code
  FROM product p JOIN market m ON m.division_id = p.division_id
  WHERE NOT p.active ORDER BY p.division_id, p.product_code LIMIT 1),
first_open AS (         -- the first date from today with an open slot for the slotted product
  SELECT MIN(s.slot_date) AS d FROM slot s JOIN slotted x
    ON s.division_id = x.division_id AND s.market_code = x.market_code AND s.product_code = x.product_code
  WHERE s.slot_date >= CURRENT_DATE AND s.advisor_assigned AND s.booked < s.capacity)
SELECT jsonb_pretty(jsonb_build_object(
  'lp_user_id',            jsonb_build_object('value', :'user_id', 'secret', false, 'description', 'Value for the required X-LP-User-Id header: a positive integer user id the API accepts.'),
  'division_id',           jsonb_build_object('value', (SELECT division_id::text FROM slotted), 'secret', false, 'description', 'divisionId of an active product that has configured calendar slots.'),
  'market_code',           jsonb_build_object('value', (SELECT market_code FROM slotted), 'secret', false, 'description', 'marketCode of that division whose calendar has configured slots.'),
  'product_code',          jsonb_build_object('value', (SELECT product_code FROM slotted), 'secret', false, 'description', 'productCode of the active product with configured calendar slots, for that division and market.'),
  'from_date',             jsonb_build_object('value', (SELECT d::text FROM first_open), 'secret', false, 'description', 'fromDate (yyyy-MM-dd): the first date from today that has at least one open slot for that product.'),
  'empty_division_id',     jsonb_build_object('value', (SELECT division_id::text FROM empty), 'secret', false, 'description', 'divisionId of an active product that has no configured slots (the API returns 200 with an empty days list).'),
  'empty_market_code',     jsonb_build_object('value', (SELECT market_code FROM empty), 'secret', false, 'description', 'marketCode for that division.'),
  'empty_product_code',    jsonb_build_object('value', (SELECT product_code FROM empty), 'secret', false, 'description', 'productCode of that active product with no configured slots.'),
  'inactive_division_id',  jsonb_build_object('value', (SELECT division_id::text FROM inactive), 'secret', false, 'description', 'divisionId of an inactive product (the API returns 400, code 1005).'),
  'inactive_market_code',  jsonb_build_object('value', (SELECT market_code FROM inactive), 'secret', false, 'description', 'marketCode for that division.'),
  'inactive_product_code', jsonb_build_object('value', (SELECT product_code FROM inactive), 'secret', false, 'description', 'productCode of that inactive product.'),
  'unknown_division_id',   jsonb_build_object('value', (SELECT (MAX(division_id) + 1)::text FROM division), 'secret', false, 'description', 'A valid-format divisionId that does not exist (the API returns 404, code 1004).'),
  'unknown_market_code',   jsonb_build_object('value', (SELECT 'ZZZ' WHERE NOT EXISTS (SELECT 1 FROM market WHERE market_code = 'ZZZ')), 'secret', false, 'description', 'A valid-format marketCode that does not exist for division_id (the API returns 404, code 1004).')
));
