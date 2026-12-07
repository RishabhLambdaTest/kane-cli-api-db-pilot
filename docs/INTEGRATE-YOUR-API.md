# Integrate your own API and database

This guide connects the pipeline to a real API and its database instead of the demo in `mock-api/`.
At the end, `./run_pipeline.sh full` designs tests from **your** spec, runs them against **your** API, and checks every response against **your** database.

You change four files and one settings file. The script (`run_pipeline.sh`) itself does not change.

```
 what you edit                         what it controls
 ─────────────────────────────────     ──────────────────────────────────────────────────
 config/pilot.env                      where the API, spec and database are
 config/test-values.sql                which real values the tests use (from your DB)
 config/test-environment.md            what kane-cli is told about your API and those values
 config/context.md                     hints kane-cli reads on every test run
 db_check.py  (check functions)        how a response is checked against your DB
```

Do the steps in order. Each one ends with a **check** you can run by itself, so you find problems early and don't spend kane-cli credits on a broken setup.

---

## Step 0. Collect what you need from the customer

| Item | Example | Notes |
|---|---|---|
| API base URL | `https://staging.api.example.com` | A test or staging environment, never production |
| OpenAPI spec | `https://staging.api.example.com/v3/api-docs` or a `.json` file | kane-cli designs the tests from this |
| How the API authenticates | `Authorization: Bearer <token>`, an API key header, a user id header | You'll need a test token or key |
| Database connection | host, port, database name | Must be reachable from where the pipeline runs (your laptop or the CI runner) |
| A **read-only** database user | `qa_reader` with SELECT only | Ask the DBA. The pipeline never writes. |
| Which tables back which endpoint | `GET /orders/{id}` reads `orders` + `order_items` | Someone who knows the data model, for about 30 minutes |
| The business rules | "status is SHIPPED when shipped_at is set" | Needed to write the expected answer in SQL |
| Stable data during a run | no data loads or resets during the 15 minutes | Otherwise the DB can change between the call and the check |

Ask the DBA to make the user read-only in the database itself (Postgres example):

```sql
CREATE ROLE qa_reader LOGIN PASSWORD '…';
GRANT CONNECT ON DATABASE appdb TO qa_reader;
GRANT USAGE ON SCHEMA public TO qa_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO qa_reader;
ALTER ROLE qa_reader SET default_transaction_read_only = on;
```

---

## Step 1. Point the settings at the real API and database

Edit `config/pilot.env`. Keep secrets **out** of the file: export them in your shell, or set them as CI secrets (environment values win over the file).

```bash
API_URL=${API_URL:-https://staging.api.example.com}
SPEC_URL=${SPEC_URL:-https://staging.api.example.com/v3/api-docs}   # or a local file: /path/to/openapi.json
DB_URL=${DB_URL:-postgresql://qa_reader@db.example.com:5432/appdb}
PGPASSWORD=${PGPASSWORD:-}            # leave empty here; export it or use a CI secret
TEST_USER_ID=${TEST_USER_ID:-12345}   # only if your API needs it; otherwise delete
MAX_TESTS_PER_USECASE=${MAX_TESTS_PER_USECASE:-6}
PARALLEL=${PARALLEL:-2}
LOCAL_API=${LOCAL_API:-0}             # 0 = test the real API; the demo API is not started
```

In your shell:

```bash
export PGPASSWORD='…'        # the read-only user's password
export API_TOKEN='…'         # only if the API needs a token (see step 3)
```

**Check:**

```bash
set -a; source config/pilot.env; set +a
psql "$DB_URL" -X -Atc "SELECT current_user, current_setting('default_transaction_read_only')"   # → qa_reader|on
curl -sf "$SPEC_URL" | jq '.info.title, (.paths | keys)'                                          # → your endpoints
```

If the second value in the first output is `off`, the user is not read-only. Fix that before going on.

---

## Step 2. Write the test inputs query: `config/test-values.sql`

This query picks **real values from your database** for the tests to use, such as an existing order id, a cancelled order, or an id that doesn't exist.
Tests never contain hard-coded ids. Each run asks the DB again, so the tests keep working as the data changes.

These are **inputs only**. Never put expected answers here: `db_check.py` works those out after the run.

Decide what situations your tests need, then write one value per situation. Example for an orders API:

```sql
\pset tuples_only on
\pset format unaligned

WITH
shipped   AS (SELECT order_id FROM orders WHERE status = 'SHIPPED'   ORDER BY created_at DESC LIMIT 1),
cancelled AS (SELECT order_id FROM orders WHERE status = 'CANCELLED' ORDER BY created_at DESC LIMIT 1)
SELECT jsonb_pretty(jsonb_build_object(
  'order_id',           jsonb_build_object('value', (SELECT order_id::text FROM shipped),   'secret', false,
                          'description', 'id of an existing shipped order (API returns 200 with its items).'),
  'cancelled_order_id', jsonb_build_object('value', (SELECT order_id::text FROM cancelled), 'secret', false,
                          'description', 'id of a cancelled order (API returns 200 with status CANCELLED).'),
  'unknown_order_id',   jsonb_build_object('value', (SELECT (MAX(order_id) + 1)::text FROM orders), 'secret', false,
                          'description', 'an order id that does not exist (API returns 404).')
));
```

Rules:
- Every entry has exactly the shape `{"value": "...", "secret": false, "description": "..."}`. Values are strings.
- Write the `description` for kane-cli: it reads them to understand what each value is for.
- For "does not exist" cases, compute a value that is guaranteed to be missing (`MAX + 1`, or a code checked with `NOT EXISTS`).

**Check** (no value should be `null`):

```bash
psql "$DB_URL" -X -q -v ON_ERROR_STOP=1 -v user_id="$TEST_USER_ID" -f config/test-values.sql | jq 'map_values(.value)'
```

---

## Step 3. Tell kane-cli about your API: `config/test-environment.md` and `config/context.md`

kane-cli's AI reads these files. Write them as plain, direct instructions, the way you'd brief a tester.

**`config/test-environment.md`** is ingested once, with the spec, when tests are designed. Replace the demo content with:
- the API name and the endpoint(s) to test;
- that the data is already in the database and tests need **no setup steps**;
- that tests must use the `{{variables}}`, never literal values, and which header(s) to send;
- a table of **the same variable names** as in `test-values.sql`, with their descriptions;
- anything that can't be reproduced here (e.g. 500 or 503), so no tests are designed for it.

Example:

```markdown
# Test environment for the Orders API

Endpoint: GET /api/v1/orders/{orderId}. The base URL is the server URL in the OpenAPI spec.
The database already holds all test data. Tests need no setup steps: every step calls the endpoint
directly and asserts on the HTTP status and the response body.

Every request sends the header `Authorization: Bearer {{api_token}}`.
Test values are variables written into assurance.json before every run. Always use them as {{name}}.

| variable | meaning |
|---|---|
| {{order_id}} | id of an existing shipped order (200 with its items) |
| {{cancelled_order_id}} | id of a cancelled order (200, status CANCELLED) |
| {{unknown_order_id}} | an order id that does not exist (404) |

HTTP 500 and 503 cannot be produced here. Do not design tests for them.
```

**`config/context.md`** is read on every test run. Keep it to a few lines, for example:

```markdown
# Test environment
The API's database already holds all test data; do not look for fixtures in the browser.
Every request to /api/v1/orders is an API call made directly with the header Authorization: Bearer {{api_token}}; never open the endpoint in the browser.
```

**Authentication:** if `API_TOKEN` is set in the environment, `run_pipeline.sh` adds it to `assurance.json` as the **secret** variable `{{api_token}}`. Reference it in the header as shown above. For an API key or a user id header instead, add a value to `test-values.sql` (or to the environment) and name the header the same way.

---

## Step 4. Teach `db_check.py` the expected answer

This is the only real code you write. For each endpoint, write one function that:
1. reads the question from the recorded URL (path and query parameters);
2. asks **your** database the same question with SQL;
3. compares each field of the API response with the DB result.

The evidence pack and the report code don't change. Only the check functions do.

### 4a. Route each call to its check function

Calls are currently filtered by `ENDPOINT` in `main()`. Replace the filter with a small router.

In `main()`, replace:

```python
            if ENDPOINT in (c["url"] or ""):
                results.append({**c, **check_call(db_url, c)})
```

with:

```python
            path = urlparse(c["url"] or "").path
            for pattern, fn in CHECKS:
                m = re.fullmatch(pattern, path)
                if m:
                    results.append({**c, **fn(db_url, c, m)})
                    break
```

Calls to paths that aren't listed in `CHECKS` are skipped.

### 4b. Write one check function per endpoint

Every function returns the same shape: `verdict` (`MATCH`, `MISMATCH` or `N/A`), `reason`, `checks` (one entry per field) and `sql` (shown in the report).
Example for `GET /api/v1/orders/{orderId}`:

```python
def check_order(db, call, m):
    order_id = int(m.group(1))                         # from the path /api/v1/orders/<id>
    body, status = call["response_body"], call["http_status"]
    res = {"verdict": "N/A", "reason": "", "checks": [], "sql": []}

    def check(field, expected, actual):
        res["checks"].append({"field": field, "db": expected, "api": actual, "ok": expected == actual})

    if status is None:
        res["reason"] = "no response captured"
        return res
    if status in (400, 401, 403):                      # rejected before the DB was read
        res["reason"] = f"HTTP {status}: input or auth rejected; the database is not read"
        return res

    sql = "SELECT status, total_cents, customer_id FROM orders WHERE order_id = ?"
    res["sql"].append(sql)
    row = one(db, sql, order_id)

    if row is None:                                    # not in the DB → the API must say 404
        check("http status", 404, status)
    else:                                              # in the DB → 200 and the same values
        check("http status", 200, status)
        if status == 200 and isinstance(body, dict):
            check("status",     row[0], body.get("status"))
            check("totalCents", row[1], body.get("totalCents"))
            check("customerId", row[2], body.get("customerId"))
            items_sql = "SELECT sku, qty FROM order_items WHERE order_id = ? ORDER BY sku"
            res["sql"].append(items_sql)
            check("items", [list(r) for r in query(db, items_sql, order_id)],
                  sorted([i.get("sku"), i.get("qty")] for i in body.get("items") or []))

    res["verdict"] = "MATCH" if all(c["ok"] for c in res["checks"]) else "MISMATCH"
    res["reason"] = f"{len(res['checks'])} fields compared"
    return res


CHECKS = [
    (r"/api/v1/orders/(\d+)", check_order),
    # (r"/api/v1/customers/(\d+)", check_customer),   # one line per endpoint
]
```

Tips:
- Put the **business rules** in SQL (`CASE WHEN … THEN 'SHIPPED'`). Don't copy them from the API's code; the check should be independent of it, as `SLOT_SQL` is in the demo.
- Compare like with like. Cast types where needed (`::text`, `round(...)`, ISO dates), and sort lists on both sides.
- For anything that depends on "today", use the call's own time, `call["called_at"]`, not now. The demo's `check_call()` shows how.
- Use `?` placeholders only. `query()` quotes the values safely.
- Once your functions work, delete the demo's `check_call()` and `SLOT_SQL`.

**Check without spending credits:** after your first run (step 5), you can re-run the database check on the evidence pack as often as you like:

```bash
R=runs/<your-run>
python3 db_check.py "$DB_URL" $R/.testmuai/variables/assurance.json /tmp/dbcheck $R/.testmuai/evidence/*.evidence
open /tmp/dbcheck/db-validation-report.html
```

---

## Step 5. Run it

```bash
./run_pipeline.sh full
```

Then look at:
1. `runs/<run>/.testmuai/tests/*_test.md`: did kane-cli design sensible tests, and do they use `{{variables}}`?
2. The step 6 line `N passed, N failed`. Open failures with `kane-cli evidence serve …` (the command is printed at the end).
3. `runs/<run>/reports/db-validation-report.html`: is every call MATCH or N/A?

If tests or checks are wrong, fix the cause, not the result:

| Symptom | Usually fixed in |
|---|---|
| Tests use literal ids or skip the header | `config/test-environment.md`, `config/context.md` |
| A variable is `null` or points at the wrong data | `config/test-values.sql` |
| MISMATCH where the API is right | your check function in `db_check.py` (rule, type or sort order) |
| MISMATCH where the DB is right | a real bug in the API. This is what the pipeline is for. |
| N/A where you expected a comparison | `CHECKS` doesn't match the path, or the status is treated as "rejected" |

Once the design looks good, use `./run_pipeline.sh run` for later runs. It reuses the tests, refreshes the values from the DB, and costs no design credits.

---

## Step 6. Run it in CI (GitHub Actions)

Edit `.github/workflows/pipeline.yml`:

1. **Remove** the `services: postgres` block and the `Create the demo database` step. Your DB already exists.
2. **Replace** the job's `env:` block:
   ```yaml
       env:
         MODE: ${{ inputs.mode || 'full' }}
         LOCAL_API: "0"
         API_URL:    ${{ vars.API_URL }}
         SPEC_URL:   ${{ vars.SPEC_URL }}
         DB_URL:     ${{ vars.DB_URL }}
         PGPASSWORD: ${{ secrets.PGPASSWORD }}
         API_TOKEN:  ${{ secrets.API_TOKEN }}
   ```
3. Set them:
   ```bash
   gh variable set API_URL  -R <owner>/<repo> -b https://staging.api.example.com
   gh variable set SPEC_URL -R <owner>/<repo> -b https://staging.api.example.com/v3/api-docs
   gh variable set DB_URL   -R <owner>/<repo> -b postgresql://qa_reader@db.example.com:5432/appdb
   gh secret   set PGPASSWORD -R <owner>/<repo>
   gh secret   set API_TOKEN  -R <owner>/<repo>
   ```
4. **Network:** GitHub's cloud runners are on the public internet. If the API or database is private (VPN, VPC, on-prem), use a [self-hosted runner](https://docs.github.com/en/actions/hosting-your-own-runners) inside that network: change `runs-on: ubuntu-latest` to `runs-on: self-hosted`. A self-hosted runner can also keep kane-cli and psql installed between runs.

---

## Not Postgres?

`psql` is used in three places. Swap each for your database's command-line client, keeping the output as JSON:

| Where | Postgres today | Change to, e.g. MySQL |
|---|---|---|
| `run_pipeline.sh` step 1 | `psql "$DB_URL" -Atc "SELECT 'reachable'"` | `mysql -h … -u … -e "SELECT 'reachable'"` |
| `run_pipeline.sh` `write_test_values` | `psql … -f config/test-values.sql` | `mysql … --batch --raw -N < config/test-values.sql` with `JSON_OBJECT(...)` |
| `db_check.py` `query()` | `psql … json_agg` | `mysql … --batch --raw -N -e "SELECT JSON_ARRAYAGG(JSON_OBJECT(...))"`, or a Python driver |

`test-values.sql` and the SQL in your check functions also move to that database's syntax. Nothing else changes.

---

## Checklist

- [ ] Staging API URL and spec reachable (`curl "$SPEC_URL"`)
- [ ] Read-only DB user; `default_transaction_read_only` is `on`
- [ ] Passwords and tokens only in the environment or CI secrets, never in git
- [ ] `test-values.sql` returns every value, none `null`
- [ ] `test-environment.md` lists the same variable names, plus the auth header
- [ ] One check function per endpoint in `db_check.py`, listed in `CHECKS`
- [ ] First `full` run reviewed: tests make sense, report is all MATCH or N/A
- [ ] Data is stable during runs (no loads or resets at the same time)
- [ ] CI: variables and secrets set, runner can reach the API and the DB
