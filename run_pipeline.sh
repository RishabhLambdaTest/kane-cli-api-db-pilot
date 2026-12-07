#!/usr/bin/env bash
# API spec in, database-verified test results out. No questions, no approvals, no manual steps.
#
#   ./run_pipeline.sh full   design tests from the API spec with kane-cli, then run them
#   ./run_pipeline.sh run    re-run the tests from the last full run (no design)
#
# Settings: config/pilot.env. Each run gets its own folder under runs/.

set -uo pipefail
MODE="${1:-full}"
[[ "$MODE" == "full" || "$MODE" == "run" ]] || { echo "usage: $0 full|run"; exit 2; }

KIT="$(cd "$(dirname "$0")" && pwd)"
set -a; source "$KIT/config/pilot.env"; set +a
RUN="$KIT/runs/$(date +%Y%m%d-%H%M%S)-$MODE"
mkdir -p "$RUN/reports" "$RUN/spec" "$RUN/.testmuai/variables"
cd "$RUN"

step() { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$1"; }
fail() { printf '\n[FAILED] %s\n' "$1"; exit 2; }
trap '[[ -n "${API_PID:-}" ]] && kill "$API_PID" 2>/dev/null' EXIT

step "1. Check the database (read-only)"
psql "$DB_URL" -X -Atc "SELECT 'reachable'" || fail "cannot reach DB_URL"

if [[ "$LOCAL_API" == "1" ]]; then
  step "   Start the demo API"
  python3 "$KIT/mock-api/server.py" --port "${API_URL##*:}" --db-url "$DB_URL" > reports/api.log 2>&1 &
  API_PID=$!
  for _ in $(seq 1 20); do curl -sf -o /dev/null "$API_URL/health" && break; sleep 0.5; done
fi

step "2. Get the API spec"
curl -sf "$API_URL/v3/api-docs" | jq --arg url "$API_URL" '.servers = [{url: $url}]' > spec/openapi.json || fail "cannot read the spec"
cp "$KIT/config/test-environment.md" spec/
cp "$KIT/config/context.md" .testmuai/

write_test_values() {
  psql "$DB_URL" -X -q -v ON_ERROR_STOP=1 -v user_id="$TEST_USER_ID" -f "$KIT/config/test-values.sql" \
    > .testmuai/variables/assurance.json || fail "cannot read test values from the database"
  echo "      assurance.json: $(jq -c 'with_entries(.value |= .value)' .testmuai/variables/assurance.json)"
}

if [[ "$MODE" == "full" ]]; then
  step "3. Write test values from the database into assurance.json"
  write_test_values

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
  step "3. Reuse the tests from the last full run"
  SRC="$(ls -d "$KIT"/runs/*-full 2>/dev/null | tail -1)"
  [[ -n "$SRC" ]] || fail "no full run yet: run '$0 full' first"
  rsync -a --exclude evidence "$SRC/.testmuai/" .testmuai/
  echo "      $(ls .testmuai/tests/*_test.md | wc -l | tr -d ' ') tests from $(basename "$SRC")"
fi

step "5. Refresh assurance.json from the database for this run"
write_test_values

step "6. kane-cli: run the tests"
kane-cli testrun run .testmuai/tests/*_test.md --headless --parallel "$PARALLEL" \
  --override-start-url "$API_URL" --name "api-db-pilot $(basename "$RUN")" < /dev/null > reports/testrun.ndjson 2>> reports/kane-cli.log
TESTS_OK=$?
grep -A1 '^coverage:' reports/kane-cli.log | sed 's/^/      /'
jq -r 'select(.type == "testrun_summary") | "      \(.totals.passed) passed, \(.totals.failed) failed, \(.totals.broken) broken of \(.totals.tests)"' reports/testrun.ndjson
EXEC="$(jq -r 'select(.type == "testrun_done") | .execution_id' reports/testrun.ndjson)"
PACKS=(.testmuai/evidence/"$EXEC".evidence)
[[ -f "${PACKS[0]}" ]] || PACKS=(.testmuai/evidence/*.evidence)
[[ -f "${PACKS[0]}" ]] || fail "kane-cli sealed no evidence pack (reports/testrun.ndjson)"

step "7. Compare every API response with the database"
python3 "$KIT/db_check.py" "$DB_URL" .testmuai/variables/assurance.json reports "${PACKS[@]}"
DB_OK=$?

printf '\nEvidence (kane-cli):   cd %s && kane-cli evidence serve %s\n' "$RUN" "${PACKS[*]}"
printf 'API vs database:       %s/reports/db-validation-report.html\n' "$RUN"
[[ $TESTS_OK -eq 0 && $DB_OK -eq 0 ]]
