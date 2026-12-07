#!/usr/bin/env bash
# API spec in, database-verified test results out. No questions, no approvals, no manual steps.
#
#   ./run_pipeline.sh full   design tests from the API spec with kane-cli, then run them
#   ./run_pipeline.sh run    re-run the tests from the last full run (no design)
#
# Settings: config/pilot.env. Each run gets its own folder under runs/.
#
# ─── THE FLOW ────────────────────────────────────────────────────────────────────────
#
#   1. psql        is the database reachable? (read-only user)
#                  + start the demo API if LOCAL_API=1
#   2. curl        download the API's OpenAPI spec            → spec/openapi.json
#   3. psql        pick test inputs from the DB               → .testmuai/variables/assurance.json
#   4. kane-cli    read spec → find use-cases → design tests  → .testmuai/tests/*_test.md
#                  (full mode only; "run" mode copies the tests from the last full run instead)
#   5. psql        refresh the inputs, so they match the DB right now
#   6. kane-cli    run every test against the API             → .testmuai/evidence/<id>.evidence
#                  (the evidence pack records every request and every response)
#   7. db_check.py open the evidence pack, ask the DB the same questions, compare
#                                                             → reports/db-validation-report.html
#
#   kane-cli only ever talks to the API. db_check.py only ever talks to the database.
#   The evidence pack file is the bridge between them.
#
# ─── FULL vs RUN ─────────────────────────────────────────────────────────────────────
#
#   full : steps 1-2-3-4-5-6-7   (designs new tests: about 13 min, about 50 kane-cli credits)
#   run  : steps 1-2-3*-5-6-7    (*step 3 copies the existing tests; no design credits)
#
# ─── WHAT ONE RUN LEAVES BEHIND ──────────────────────────────────────────────────────
#
#   runs/<date>-<mode>/
#     spec/                       the API spec + test-environment.md that kane-cli read
#     .testmuai/variables/        assurance.json: test inputs taken from the DB
#     .testmuai/tests/            the *_test.md files kane-cli designed
#     .testmuai/evidence/         sealed evidence packs (zip: requests, responses, screenshots)
#     reports/                    logs of each step + db-validation.json / .html
#
# Exit code: 0 only when every test passed AND the database check says VALIDATED.

# -u: fail on unset variables. pipefail: a failing command inside a pipe fails the pipe.
# (No -e: we want to reach the DB check and the report even when some tests fail.)
set -uo pipefail
MODE="${1:-full}"
[[ "$MODE" == "full" || "$MODE" == "run" ]] || { echo "usage: $0 full|run"; exit 2; }

# KIT = the folder this script lives in. Everything is found relative to it.
KIT="$(cd "$(dirname "$0")" && pwd)"
# Load settings. "set -a" exports every variable, so psql, python and kane-cli all see them
# (psql picks up PGPASSWORD from the environment, so the password never appears on a command line).
set -a; source "$KIT/config/pilot.env"; set +a
# A fresh folder for this run, e.g. runs/20261204-141646-full. Old runs are never touched.
RUN="$KIT/runs/$(date +%Y%m%d-%H%M%S)-$MODE"
mkdir -p "$RUN/reports" "$RUN/spec" "$RUN/.testmuai/variables"
cd "$RUN"

step() { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$1"; }
fail() { printf '\n[FAILED] %s\n' "$1"; exit 2; }
# Whatever happens (success, failure, Ctrl-C), stop the demo API when the script exits.
trap '[[ -n "${API_PID:-}" ]] && kill "$API_PID" 2>/dev/null' EXIT

# ── Step 1 ─ Database check ─────────────────────────────────────────────────────────
# A one-line query proves DB_URL and the password work before we spend any kane-cli credits.
step "1. Check the database (read-only)"
psql "$DB_URL" -X -Atc "SELECT 'reachable'" || fail "cannot reach DB_URL"

# Demo only: start our copy of the API (mock-api/server.py) in the background.
# It reads the same database. For a real customer API, set LOCAL_API=0 and API_URL to their server.
# The loop waits up to 10 s for /health to answer before moving on.
if [[ "$LOCAL_API" == "1" ]]; then
  step "   Start the demo API"
  python3 "$KIT/mock-api/server.py" --port "${API_URL##*:}" --db-url "$DB_URL" > reports/api.log 2>&1 &
  API_PID=$!
  for _ in $(seq 1 20); do curl -sf -o /dev/null "$API_URL/health" && break; sleep 0.5; done
fi

# ── Step 2 ─ API spec ───────────────────────────────────────────────────────────────
# Get the OpenAPI spec (SPEC_URL: a URL, or a local file path) and rewrite its "servers" entry to API_URL,
# so the tests kane-cli designs call the right host. test-environment.md is ingested with the spec
# (it tells kane-cli to use {{variables}}); context.md is read on every test run.
step "2. Get the API spec"
SPEC_URL="${SPEC_URL:-$API_URL/v3/api-docs}"
if [[ -f "$SPEC_URL" ]]; then cat "$SPEC_URL"; else curl -sf "$SPEC_URL"; fi \
  | jq --arg url "$API_URL" '.servers = [{url: $url}]' > spec/openapi.json || fail "cannot read the spec from $SPEC_URL"
cp "$KIT/config/test-environment.md" spec/
cp "$KIT/config/context.md" .testmuai/

# ── Test inputs from the database (used by steps 3 and 5) ──────────────────────────────
# Runs config/test-values.sql, which asks the DB for real values to test with
# (an active product with slots, an inactive product, a division that does not exist, ...)
# and prints them as JSON. kane-cli fills the {{placeholders}} in the tests from this file.
# Note: these are INPUTS only. No expected answers are stored anywhere; step 7 works those out live.
write_test_values() {
  psql "$DB_URL" -X -q -v ON_ERROR_STOP=1 -v user_id="$TEST_USER_ID" -f "$KIT/config/test-values.sql" \
    > .testmuai/variables/assurance.json || fail "cannot read test values from the database"
  # Optional: an API token from the environment (a CI secret), added as the secret variable {{api_token}}.
  if [[ -n "${API_TOKEN:-}" ]]; then
    jq --arg t "$API_TOKEN" '. + {api_token: {value: $t, secret: true, description: "Token for the Authorization header."}}' \
      .testmuai/variables/assurance.json > .testmuai/variables/tmp.json && mv .testmuai/variables/tmp.json .testmuai/variables/assurance.json
  fi
  # Print the values, with secrets masked.
  echo "      assurance.json: $(jq -c 'with_entries(.value |= (if .secret then "***" else .value end))' .testmuai/variables/assurance.json)"
}

if [[ "$MODE" == "full" ]]; then
  # ── Step 3 (full) ─ Inputs first, so kane-cli designs tests around real values ─────
  step "3. Write test values from the database into assurance.json"
  write_test_values

  # ── Step 4 (full) ─ kane-cli designs the tests ─────────────────────────────────────
  #   ingest   : load the spec + test-environment.md as sources
  #   extract  : find the use-cases in them (--mode override = kane-cli answers its own questions)
  #   approve  : approve every use-case found, so nobody has to click anything
  #   design   : for each use-case, write up to MAX_TESTS_PER_USECASE runnable *_test.md files
  step "4. kane-cli: design tests from the spec"
  kane-cli context ingest spec/openapi.json spec/test-environment.md --mode ci --local > reports/ingest.log 2>&1
  kane-cli context extract --mode override --json > reports/extract.ndjson 2>> reports/kane-cli.log || fail "extract did not finish (reports/extract.ndjson)"
  UCS="$(kane-cli context list --json --type usecase 2>/dev/null | jq -rR 'fromjson? | .id')"
  kane-cli context review --approve $UCS > reports/approve.log 2>&1 || fail "could not approve use-cases (reports/approve.log)"
  echo "      use-cases found and approved: $(echo $UCS)"
  for UC in $UCS; do
    kane-cli design tests --use-case "$UC" --max "$MAX_TESTS_PER_USECASE" --mode override --json \
      > "reports/design-$UC.ndjson" 2>> reports/kane-cli.log || fail "design of $UC did not finish (reports/design-$UC.ndjson)"
  done
  echo "      $(ls .testmuai/tests/*_test.md | wc -l | tr -d ' ') tests designed"
else
  # ── Step 3 (run) ─ No design: copy the tests from the newest runs/*-full folder ──────
  # The old evidence is left behind (--exclude evidence) so this run seals its own pack.
  step "3. Reuse the tests from the last full run"
  SRC="$(ls -d "$KIT"/runs/*-full 2>/dev/null | tail -1)"
  [[ -n "$SRC" ]] || fail "no full run yet: run '$0 full' first"
  rsync -a --exclude evidence "$SRC/.testmuai/" .testmuai/
  echo "      $(ls .testmuai/tests/*_test.md | wc -l | tr -d ' ') tests from $(basename "$SRC")"
fi

# ── Step 5 ─ Fresh inputs right before the run ──────────────────────────────────────────
# The DB may have changed since the tests were designed (dates move on, slots get booked),
# so the inputs are re-read now. The tests stay the same; only the values change.
step "5. Refresh assurance.json from the database for this run"
write_test_values

# ── Step 6 ─ kane-cli runs the tests ─────────────────────────────────────────────────────
# Runs every *_test.md as ONE execution, PARALLEL at a time, headless. Each API call kane-cli
# makes is recorded (request, status, headers, full response body, timestamp) in a sealed
# evidence pack: .testmuai/evidence/<execution_id>.evidence. That file is what step 7 checks.
# TESTS_OK keeps kane-cli's exit code (0 = all tests passed) for the final result.
step "6. kane-cli: run the tests"
kane-cli testrun run .testmuai/tests/*_test.md --headless --parallel "$PARALLEL" \
  --override-start-url "$API_URL" --name "api-db-pilot $(basename "$RUN")" < /dev/null > reports/testrun.ndjson 2>> reports/kane-cli.log
TESTS_OK=$?
grep -A1 '^coverage:' reports/kane-cli.log | sed 's/^/      /'
jq -r 'select(.type == "testrun_summary") | "      \(.totals.passed) passed, \(.totals.failed) failed, \(.totals.broken) broken of \(.totals.tests)"' reports/testrun.ndjson
# Find this run's evidence pack from the "testrun_done" event; fall back to any pack present.
EXEC="$(jq -r 'select(.type == "testrun_done") | .execution_id' reports/testrun.ndjson)"
PACKS=(.testmuai/evidence/"$EXEC".evidence)
[[ -f "${PACKS[0]}" ]] || PACKS=(.testmuai/evidence/*.evidence)
[[ -f "${PACKS[0]}" ]] || fail "kane-cli sealed no evidence pack (reports/testrun.ndjson)"

# ── Step 7 ─ The database check (the part kane-cli cannot do) ─────────────────────────────
# db_check.py opens the evidence pack, takes each recorded API call, asks the database the same
# question with its own SQL, and compares field by field → MATCH / MISMATCH per call.
# Verdict VALIDATED only if nothing differs. See db_check.py for the details.
step "7. Compare every API response with the database"
python3 "$KIT/db_check.py" "$DB_URL" .testmuai/variables/assurance.json reports "${PACKS[@]}"
DB_OK=$?

printf '\nEvidence (kane-cli):   cd %s && kane-cli evidence serve %s\n' "$RUN" "${PACKS[*]}"
printf 'API vs database:       %s/reports/db-validation-report.html\n' "$RUN"
# Final exit code: success only when the tests passed AND the database agreed with every answer.
[[ $TESTS_OK -eq 0 && $DB_OK -eq 0 ]]
