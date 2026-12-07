# kane-cli API + database pilot

One command takes an API from its OpenAPI spec to tested, **database-verified** results, with no manual steps.
kane-cli designs and runs the tests. A small script (`db_check.py`) adds the database check that kane-cli does not have.

```
  database ──► test inputs ──► kane-cli designs + runs tests against the API ──► evidence pack
     │                                                                               │
     └──────────────────► db_check.py asks the DB the same questions ◄───────────────┘
                                        │
                           MATCH / MISMATCH per API call → VALIDATED or not
```

kane-cli only talks to the API. `db_check.py` only talks to the database. The **evidence pack** (a file kane-cli writes with every request and response) is the bridge between them.

---

## 1. What you need to install

| Tool | Why | macOS | Ubuntu / Debian |
|---|---|---|---|
| **PostgreSQL 16** | the demo database + `psql` | `brew install postgresql@16` | `sudo apt install postgresql postgresql-client` |
| **Python 3.9+** | demo API, DB setup, `db_check.py` (standard library only, no `pip install`) | preinstalled, or `brew install python` | `sudo apt install python3` |
| **Node.js 18+** | to install kane-cli | `brew install node` | [nodejs.org](https://nodejs.org) or `sudo apt install nodejs npm` |
| **kane-cli 0.10.4+** | designs and runs the tests | `npm install -g @testmuai/kane-cli` | same |
| **Google Chrome** | kane-cli's browser (runs headless) | [google.com/chrome](https://www.google.com/chrome/) | same |
| **jq, curl, rsync** | used inside the script | `brew install jq` (curl and rsync are built in) | `sudo apt install jq curl rsync` |
| **A TestMu AI account** | kane-cli login (username + access key) | | |

Check everything is there:

```bash
psql --version && python3 --version && node --version && kane-cli --version && jq --version
```

> On a Mac, Homebrew's `psql` may not be on your PATH. `config/pilot.env` adds `/opt/homebrew/opt/postgresql@16/bin` for the script, but for your own terminal run:
> `echo 'export PATH="/opt/homebrew/opt/postgresql@16/bin:$PATH"' >> ~/.zshrc && source ~/.zshrc`

---

## 2. One-time setup

**a. Get the code**

```bash
git clone https://github.com/RishabhLambdaTest/kane-cli-api-db-pilot.git
cd kane-cli-api-db-pilot
```

**b. Start Postgres**

```bash
brew services start postgresql@16          # macOS
sudo service postgresql start              # Ubuntu
```

**c. Create the demo database** (database `kane_pilot`, its tables, seed data, and a read-only login `pilot_reader`)

```bash
python3 mock-api/setup_db.py                              # macOS (Homebrew psql)
sudo -u postgres python3 mock-api/setup_db.py --psql psql # Ubuntu
```

You should see `created kane_pilot: 477 slots; read-only login pilot_reader`. Add `--reset` to rebuild it from scratch later.

**d. Check the read-only login works**

```bash
PGPASSWORD=pilot_reader psql postgresql://pilot_reader@localhost:5432/kane_pilot -Atc "SELECT COUNT(*) FROM slot"
```

Expected: `477`.

**e. Log in to kane-cli**

```bash
kane-cli login --username <your-username> --access-key <your-access-key>
kane-cli whoami
```

It asks you to pick a Test Manager project and folder (or pass `--project-id` and `--folder-id`). Your access key is on your TestMu AI account page.

---

## 3. Optional: try the API by hand

The script starts the demo API itself. To call it yourself (for example from Postman):

```bash
python3 mock-api/server.py --port 8085
```

In another terminal:

```bash
curl -s -H "X-LP-User-Id: 12345" \
  "http://127.0.0.1:8085/api/v1/availability/forward-look?divisionId=3&marketCode=BMT&productCode=KITCHEN" | jq
```

The `X-LP-User-Id` header is required; without it the API answers `400 / 1005`. **Stop the server (Ctrl-C) before running the pipeline**, which needs port 8085 free.

---

## 4. Run the pipeline end to end

```bash
./run_pipeline.sh full
```

This designs the tests from the spec, then runs them. It takes about 13 minutes and about 50 kane-cli credits. You will see each step as it happens:

| Step | Tool | What happens | Output (in `runs/<time>-full/`) |
|---|---|---|---|
| 1 | `psql` | Check the database is reachable (read-only). Start the demo API. | `reports/api.log` |
| 2 | `curl` | Download the API spec and point it at `API_URL` | `spec/openapi.json` |
| 3 | `psql` | Pick test inputs from the database (an active product with slots, an inactive one, a division that doesn't exist…) | `.testmuai/variables/assurance.json` |
| 4 | `kane-cli` | Read the spec, find the use-cases, approve them, design up to 6 tests per use-case | `.testmuai/tests/*_test.md` |
| 5 | `psql` | Refresh the inputs, so they match the database right now | `assurance.json` |
| 6 | `kane-cli` | Run every test against the API; seal every request and response in an evidence pack | `.testmuai/evidence/<id>.evidence` |
| 7 | `db_check.py` | For each recorded API call, ask the database the same question and compare field by field | `reports/db-validation-report.html` |

At the end it prints two things to open:

```
Evidence (kane-cli):   cd runs/<run> && kane-cli evidence serve .testmuai/evidence/<id>.evidence
API vs database:       runs/<run>/reports/db-validation-report.html
```

The script exits **0 only when all tests pass and the database check is VALIDATED**.

**Re-run without designing again** (no design credits, fresh inputs from the database):

```bash
./run_pipeline.sh run
```

This copies the tests from the newest `runs/*-full` folder, so run `full` once first.

**See a failure being caught:** start the run with a deliberate bug in the demo API (one extra opening on 14 Dec):

```bash
PILOT_BUG=stale_openings ./run_pipeline.sh run
```

The report then shows a MISMATCH and the verdict NOT VALIDATED.

---

## 5. How the database check works, in short

- `assurance.json` holds **inputs only**: which division, product and dates to test. It never holds expected answers.
- After the run, `db_check.py` opens the evidence pack. For every API call it reads the URL that was asked and the response that came back.
- It runs its own SQL for the same division, market, product and dates, and applies the slot rules (no advisor → `noAdvisor`; booked > capacity → `overCapacity`; booked = capacity → `full`; otherwise `open` with capacity − booked openings).
- Each call is marked **MATCH**, **MISMATCH**, or **N/A**. N/A means the API rejected the input before reading the database (bad header or format), so there is nothing to compare.

---

## 6. What each file does

```
kane-cli-api-db-pilot/
├── run_pipeline.sh            the one script: steps 1-7 above (plain kane-cli, psql, curl, jq)
├── db_check.py                step 7: API responses vs the database → db-validation-report.html
├── config/
│   ├── pilot.env              settings: API_URL, DB_URL, PGPASSWORD, PARALLEL, LOCAL_API…
│   ├── test-values.sql        steps 3 and 5: database → assurance.json
│   ├── test-environment.md    read by kane-cli with the spec: "use {{variables}}, no setup steps"
│   └── context.md             read by kane-cli on every test run: "call the API with the header"
├── mock-api/                  DEMO ONLY: stands in for the customer's API and database
│   ├── server.py              the forward-look API (reads the DB read-only)
│   ├── openapi.json           its spec
│   ├── setup_db.py            creates kane_pilot + the read-only pilot_reader
│   └── seed.py                the slot rows (fixed dates from 1 Nov 2026)
├── .github/workflows/
│   └── pipeline.yml           the same run on GitHub Actions
└── runs/                      one folder per run (not in git)
```

Every script has comments at the top explaining its part of the flow.

`config/test-environment.md` and `config/context.md` are instructions that kane-cli's AI reads, so edit them like prompts.

---

## 7. Run it on GitHub Actions

`.github/workflows/pipeline.yml` runs the same script on a fresh `ubuntu-latest` machine. It uses a Postgres 16 container that it fills with the demo database. Everything is installed on each run, because the machine starts empty.

1. **Settings → Secrets and variables → Actions**, add the secrets `LT_USERNAME` and `LT_ACCESS_KEY`:
   ```bash
   gh secret set LT_USERNAME   -R <owner>/<repo> -b <your-username>
   gh secret set LT_ACCESS_KEY -R <owner>/<repo>
   ```
2. Add the variables `KANE_PROJECT_ID` and `KANE_FOLDER_ID` (your Test Manager project and folder; `kane-cli config show` prints them):
   ```bash
   gh variable set KANE_PROJECT_ID -R <owner>/<repo> -b <project-id>
   gh variable set KANE_FOLDER_ID  -R <owner>/<repo> -b <folder-id>
   ```
3. Start it from **Actions → kane-cli API + DB pipeline → Run workflow** (choose `full` or `run`), or from the terminal:
   ```bash
   gh workflow run pipeline.yml -R <owner>/<repo> -f mode=full
   gh run watch -R <owner>/<repo>
   ```

**Results:** the run's summary page shows the test counts and the database verdict. The **pipeline-results** artifact holds the evidence pack and `db-validation-report.html`. `run` mode reuses the tests from the last `full` run (the **designed-tests** artifact).

---

## 8. Use it with another API and database

**Full step-by-step guide: [docs/INTEGRATE-YOUR-API.md](docs/INTEGRATE-YOUR-API.md)**. In short:

1. `config/pilot.env`: set `API_URL` to the real API, `SPEC_URL` to its OpenAPI spec (URL or file), `DB_URL` to a **read-only** user, and `LOCAL_API=0`. In CI, put the password in a `PGPASSWORD` secret, not in the file. Environment values override the file.
2. `config/test-values.sql`: one query per test value, written for your tables.
3. `config/test-environment.md`: list the same variable names.
4. `db_check.py`: change `SLOT_SQL` and `check_call()` ("expected answer from the database") to fit your tables and response.

For a database other than Postgres, swap the `psql` calls for that database's client.

---

## Troubleshooting

| You see | Fix |
|---|---|
| `zsh: command not found: run_pipeline.sh` | Run it with the path: `./run_pipeline.sh full` |
| `[FAILED] cannot reach DB_URL` | Postgres isn't running (`brew services start postgresql@16`) or the database wasn't created (step 2c) |
| `psql: command not found` | Add Homebrew's psql to PATH (see section 1) |
| `OSError: [Errno 48] Address already in use` | Something is already on port 8085, often a demo API you started by hand. Stop it: `lsof -ti :8085 \| xargs kill` |
| `400 / 1005 … X-LP-User-Id` | Add the header `X-LP-User-Id: 12345` to your request |
| `no full run yet` | Run `./run_pipeline.sh full` before `run` |
| kane-cli asks to log in | `kane-cli login --username … --access-key …`, then `kane-cli whoami` |
| "first open slot" tests find nothing | The seed data has fixed dates (Nov 2026 to Feb 2027). After that, change `WINDOW_START` in `mock-api/seed.py` and run `setup_db.py --reset` |
