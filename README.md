# kane-cli API + database pilot

One command takes an API from its OpenAPI spec to tested, database-verified results, with no manual steps.
kane-cli designs and runs the tests. The script adds the database part kane-cli does not have.

```
kane-cli-pilot/
├── run_pipeline.sh            the one script (plain kane-cli and psql commands)
├── db_check.py                API responses vs the database → db-validation-report.html
├── config/
│   ├── pilot.env              API URL, database URL, settings
│   ├── test-values.sql        database → assurance.json (one psql query)
│   ├── test-environment.md    ingested with the spec: use {{variables}}, no setup steps
│   └── context.md             read by every test run
├── mock-api/                  demo only: our copy of the forward-look API + Postgres setup
└── runs/<time>-<mode>/        one folder per run: .testmuai, .context, spec, reports
```

## Run

```bash
./run_pipeline.sh full
```

Designs the tests from the spec, then runs them. About 13 minutes and about 50 kane-cli credits.

```bash
./run_pipeline.sh run
```

Re-runs the tests from the last `full` run, with fresh values from the database. No design, no design credits.

## What the script does

| Step | Command | |
|---|---|---|
| 1 | `psql "$DB_URL"` | Check the database is reachable, read-only |
| 2 | `curl $API_URL/v3/api-docs` | Get the spec, point it at the API URL |
| 3 | `psql -f config/test-values.sql` | Write test values from the database into `assurance.json` |
| 4 | `kane-cli context ingest` / `context extract` / `context review --approve` / `design tests` | Design the tests (`full` only). kane-cli answers its own questions (`--mode override`) |
| 5 | `psql -f config/test-values.sql` | Refresh `assurance.json` from the database for this run |
| 6 | `kane-cli testrun run` | Run the tests; kane-cli seals the evidence pack |
| 7 | `python3 db_check.py` | Compare every API response with the database |

## Results

- **Evidence:** kane-cli's own evidence pack. Open it with the `kane-cli evidence serve …` command the script prints. The run is also in Test Manager.
- **API vs database:** `runs/<run>/reports/db-validation-report.html`

The script exits 0 only when all tests pass and the database check is VALIDATED.

## For another API and database

1. `config/pilot.env`: set `API_URL`, `DB_URL` (a read-only user) and `LOCAL_API=0`. Put the password in `PGPASSWORD` as a CI secret, not in the file.
2. `config/test-values.sql`: one query per test value, written for your tables.
3. `config/test-environment.md`: list the same variable names.
4. `db_check.py`: change the SQL in the "Expected answer" section to your tables.

## Run in GitHub Actions

`.github/workflows/pipeline.yml` runs the same script on `ubuntu-latest` with a Postgres 16 service holding the demo database.

1. Add repository secrets `LT_USERNAME` and `LT_ACCESS_KEY` (your TestMu AI credentials for kane-cli).
2. Repository variables `KANE_PROJECT_ID` and `KANE_FOLDER_ID` select the Test Manager project and folder.
3. Actions → **kane-cli API + DB pipeline** → **Run workflow**, choose `full` or `run`.

Results: the job summary shows tests and the DB verdict; the **pipeline-results** artifact has the evidence pack and `db-validation-report.html`. `run` mode reuses the tests from the last `full` run (the **designed-tests** artifact).

## One-time setup of the demo database

```bash
brew install postgresql@16
```

```bash
brew services start postgresql@16
```

```bash
python3 mock-api/setup_db.py
```
