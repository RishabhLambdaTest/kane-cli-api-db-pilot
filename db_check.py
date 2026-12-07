"""API-to-database check: the one step KaneCLI cannot do itself.

Usage: python3 db_check.py <DB_URL> <assurance.json> <out_dir> <pack.evidence>...

Reads every API call KaneCLI recorded in its sealed evidence pack (request URL, full
response, time of the call), rebuilds the expected answer from the database with its own
SQL, and compares every field. Writes <out_dir>/db-validation.json and
<out_dir>/db-validation-report.html. Exit 0 only when the verdict is VALIDATED.

DB_URL is a read-only Postgres URL (postgresql://user@host:5432/db); the password comes
from PGPASSWORD. Queries run through `psql`; nothing is ever written to the database.
For another API, change the SQL in the "Expected answer" section to fit your tables.

HOW IT WORKS
                                                          ┌──────────────────────────┐
  evidence pack (zip, written by kane-cli)                │ database (read-only)     │
  └─ tests/<test>/logs/N-actions.ndjson                   └────────────┬─────────────┘
       one line per action; the API call is                            │
       the line with "action_type": "api"                              │
            │                                                          │
            ▼                                                          ▼
  api_calls()  → for each call: URL asked, status, body   check_call() → same question,
            │                                                  asked of the DB with SQL
            └───────────────────────► compare field by field ◄─────────┘
                                             │
                                   MATCH / MISMATCH / N/A per call
                                             │
                     report() → reports/db-validation.json + db-validation-report.html

  Nothing is prepared in advance: the expected answer for every call is worked out from the
  database at check time, using the call's own URL (divisionId, marketCode, productCode, dates)
  and its own timestamp (to know what "today" was for the market when the call was made).

VERDICTS PER CALL
  MATCH     the API and the database agree on every field compared
  MISMATCH  at least one field differs (or the API answered something the DB cannot back up)
  N/A       nothing in the database to compare against, e.g. a 400 for a bad header or a
            badly formatted parameter: the API rejects it before it ever reads the database

OVERALL
  VALIDATED            no MISMATCH and at least one MATCH        → exit 0
  NOT VALIDATED        one or more MISMATCH                      → exit 1
  NOTHING TO VALIDATE  no call could be compared                 → exit 1
"""
import datetime as dt
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

# Only calls to this endpoint are checked; anything else in the evidence pack is ignored.
ENDPOINT = "/api/v1/availability/forward-look"


# ---------- database (read-only, through psql) ----------

def lit(v):
    """Turn a Python value into a safe SQL literal: numbers as-is, text quoted with ' doubled."""
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def query(db_url, sql, *params):
    """Run one read-only SELECT through the psql command and return the rows as tuples.

    `?` in the SQL is replaced, in order, by the params (quoted by lit()). psql wraps the result
    in json_agg so it comes back as one JSON array, which is easy to parse reliably. The password
    comes from PGPASSWORD in the environment, never from the command line.
    """
    parts = sql.split("?")
    sql = parts[0] + "".join(lit(p) + rest for p, rest in zip(params, parts[1:]))
    psql = os.environ.get("PSQL_BIN") or shutil.which("psql") or "/opt/homebrew/opt/postgresql@16/bin/psql"
    r = subprocess.run([psql, db_url, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-c",
                        f"SELECT coalesce(json_agg(t), '[]'::json) FROM ({sql}) t"],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    if r.returncode:
        sys.exit(f"database query failed: {r.stderr.strip()}")
    return [tuple(d.values()) for d in json.loads(r.stdout.strip() or "[]")]


def one(db_url, sql, *params):
    rows = query(db_url, sql, *params)
    return rows[0] if rows else None


# ---------- KaneCLI evidence pack ----------

def api_calls(pack):
    """Every API call in the pack: test title and status, request URL, response, call time.

    The .evidence file is a zip. For each test folder in it:
      tests/<id>/test.md               → the test title (its "# " heading)
      tests/<id>/result.yaml           → passed / failed
      tests/<id>/logs/N-actions.ndjson → every action kane-cli took, one JSON object per line.
    An API call is a line with "action_type": "api". Its "output_value" is a JSON string holding
    status, headers, time, request_sent {method, url, headers} and response_body.
    """
    z = zipfile.ZipFile(pack)
    names = z.namelist()
    calls = []
    for tid in sorted({n.split("/")[1] for n in names if n.startswith("tests/") and n.count("/") >= 2}):
        md = z.read(f"tests/{tid}/test.md").decode() if f"tests/{tid}/test.md" in names else ""
        title = next((l[2:].strip() for l in md.splitlines() if l.startswith("# ")), tid)
        res = z.read(f"tests/{tid}/result.yaml").decode() if f"tests/{tid}/result.yaml" in names else ""
        m = re.search(r"^status:\s*(\S+)", res, re.M)
        status = m.group(1) if m else None
        for n in sorted(x for x in names if re.match(rf"tests/{re.escape(tid)}/logs/\d+-actions\.ndjson$", x)):
            for line in z.read(n).decode(errors="replace").splitlines():
                try:
                    a = json.loads(line)
                except ValueError:
                    continue
                if a.get("action_type") != "api":
                    continue
                out = a.get("output_value")
                out = json.loads(out) if isinstance(out, str) else (out or {})
                req = out.get("request_sent") or {}
                calls.append({"test": title, "test_status": status, "url": req.get("url"),
                              "method": req.get("method"), "http_status": out.get("status"),
                              "response_body": out.get("response_body"), "called_at": a.get("timestamp"),
                              "error": req.get("error") or a.get("error")})
    return calls


# ---------- expected answer from the database, compared field by field ----------

# The expected answer, built from the raw slot rows with the same business rules the API uses:
#   no advisor assigned     → noAdvisor,    0 openings
#   booked > capacity       → overCapacity, 0 openings
#   booked = capacity       → full,         0 openings
#   otherwise               → open,         capacity - booked openings
# The ? marks are filled from the URL recorded in the evidence pack, so the database is asked
# exactly the question the API was asked.
SLOT_SQL = """SELECT slot_date, slot_time,
  CASE WHEN NOT advisor_assigned THEN 'noAdvisor'
       WHEN booked > capacity      THEN 'overCapacity'
       WHEN booked = capacity      THEN 'full'
       ELSE 'open' END AS status,
  CASE WHEN advisor_assigned AND booked < capacity THEN capacity - booked ELSE 0 END AS openings
FROM slot
WHERE division_id = ? AND market_code = ? AND product_code = ? AND slot_date BETWEEN ? AND ?
ORDER BY slot_date, slot_time"""


def check_call(db, call):
    """Work out from the database what this one API call should have returned, and compare.

    Three paths, depending on what the API answered:
      A. 400/404 with code 1004 or 1005  → was that error right? Check the division, market and
                                            product really are missing / inactive in the DB.
      B. any other non-200 (bad header, bad format, missing parameter) → N/A: the API rejected
                                            the input before reading the DB, nothing to compare.
      C. 200 with a body                 → rebuild the whole answer from the slot table and compare
                                            every day and every slot, field by field.
    """
    # The question the API was asked, taken from the recorded URL, e.g. divisionId=3&marketCode=BMT
    q = {k: v[0] for k, v in parse_qs(urlparse(call["url"] or "").query, keep_blank_values=True).items()}
    body, status = call["response_body"], call["http_status"]
    res = {"verdict": "N/A", "reason": "", "checks": [], "sql": []}
    checks = res["checks"]

    def check(field, expected, actual):
        checks.append({"field": field, "db": expected, "api": actual, "ok": expected == actual})

    # No response at all (timeout, connection refused): nothing to compare.
    if status is None:
        res["reason"] = f"no response captured ({call.get('error') or 'request failed'})"
        return res
    try:
        division = int(q.get("divisionId", ""))
    except ValueError:
        division = None
    market, product = q.get("marketCode"), q.get("productCode")
    err = body["errors"][0] if isinstance(body, dict) and body.get("errors") else None

    # ── Path A: the API said "not found" or "inactive product". Does the database agree? ──
    # (A 1005 about the X-LP-User-Id header is a header problem, not data, so it goes to path B.)
    if status in (400, 404) and err and err.get("code") in (1004, 1005) and "X-LP-User-Id" not in (err.get("message") or ""):
        div_ok = division is not None and one(db, "SELECT 1 FROM division WHERE division_id = ?", division)
        mk_ok = div_ok and one(db, "SELECT 1 FROM market WHERE division_id = ? AND market_code = ?", division, market)
        pr = mk_ok and one(db, "SELECT active FROM product WHERE division_id = ? AND product_code = ?", division, product)
        res["sql"] = ["SELECT 1 FROM division WHERE division_id = ?", "SELECT 1 FROM market WHERE division_id = ? AND market_code = ?",
                      "SELECT active FROM product WHERE division_id = ? AND product_code = ?"]
        if not div_ok:
            exp, why = (404, 1004), f"division {division} is not in the database"
        elif not mk_ok:
            exp, why = (404, 1004), f"market {market} is not in the database for division {division}"
        elif not pr or not pr[0]:
            exp, why = (400, 1005), f"product {product} is {'inactive' if pr else 'not configured'} for division {division}"
        else:
            exp, why = (200, None), "division, market and an active product all exist: a 200 was expected"
        check("http status", exp[0], status)
        check("error code", exp[1], err.get("code"))
        res["verdict"] = "MATCH" if all(c["ok"] for c in checks) else "MISMATCH"
        res["reason"] = why
        return res

    # ── Path B: input rejected before the database was read → N/A ──
    if status != 200:
        res["reason"] = f"HTTP {status}: rejected as invalid input ({(err or {}).get('message', '')}); the database is not read"
        return res
    if not isinstance(body, dict):
        res["verdict"], res["reason"] = "MISMATCH", "HTTP 200 without a JSON body"
        return res

    # ── Path C: a 200 answer. First, should the API have been able to answer at all? ──
    mk = one(db, "SELECT time_zone FROM market WHERE division_id = ? AND market_code = ?", division, market)
    pr = one(db, "SELECT active FROM product WHERE division_id = ? AND product_code = ?", division, product)
    if not mk or not pr or not pr[0]:
        check("request served from the database", "not servable", "HTTP 200")
        res["verdict"], res["reason"] = "MISMATCH", "the API answered 200 for a request the database cannot serve"
        return res

    # Which dates should the answer cover? Use the moment the call was MADE (from the evidence),
    # not now, converted to the market's time zone: that gives the "today" the API saw.
    # fromDate defaults to that day; the window is dayCount days long (12 by default).
    at = dt.datetime.now(dt.timezone.utc)
    if call.get("called_at"):
        try:
            at = dt.datetime.fromisoformat(call["called_at"].replace("Z", "+00:00"))
        except ValueError:
            pass
    market_today = at.astimezone(ZoneInfo(mk[0])).date()
    from_date = dt.date.fromisoformat(q["fromDate"]) if q.get("fromDate") else market_today
    to_date = from_date + dt.timedelta(days=int(q.get("dayCount") or 12) - 1)
    only_open = (q.get("onlyOpen") or "false").lower() == "true"

    # Header fields of the answer: echoed parameters and the dates.
    check("divisionId", division, body.get("divisionId"))
    check("marketCode", market, body.get("marketCode"))
    check("productCode", product, body.get("productCode"))
    check("fromDate", from_date.isoformat(), body.get("fromDate"))
    check("marketToday", market_today.isoformat(), body.get("marketToday"))

    # Run SLOT_SQL for the same product and date window, and group the rows by day.
    params = (division, market, product, from_date.isoformat(), to_date.isoformat())
    res["sql"].append(SLOT_SQL.replace("?", "{}").format(*[lit(p) for p in params]))
    db_days = {}
    for d, t, st, op in query(db, SLOT_SQL, *params):
        db_days.setdefault(str(d), []).append({"slotTime": t, "status": st, "openings": op})
    # Compare day by day, then slot by slot:
    #   the set of days · totalSlots · openSlots · the slot times · each slot's status and openings
    # (with onlyOpen=true the API lists only open slots, so only those are expected).
    api_days = {d.get("date"): d for d in body.get("days") or []}
    check("days returned", sorted(db_days), sorted(api_days))
    for d in sorted(set(db_days) & set(api_days)):
        dbs, apid = db_days[d], api_days[d]
        check(f"{d} totalSlots", len(dbs), apid.get("totalSlots"))
        check(f"{d} openSlots", sum(1 for s in dbs if s["status"] == "open"), apid.get("openSlots"))
        want = [s for s in dbs if s["status"] == "open"] if only_open else dbs
        got = {s.get("slotTime"): s for s in apid.get("slots") or []}
        check(f"{d} slot times", [s["slotTime"] for s in want], sorted(got))
        for s in want:
            if s["slotTime"] in got:
                check(f"{d} {s['slotTime']} status", s["status"], got[s["slotTime"]].get("status"))
                check(f"{d} {s['slotTime']} openings", s["openings"], got[s["slotTime"]].get("openings"))
    bad = sum(1 for c in checks if not c["ok"])
    res["verdict"] = "MISMATCH" if bad else "MATCH"
    res["reason"] = f"{len(checks)} fields compared" + (f", {bad} differ" if bad else ", all equal")
    return res


# ---------- report ----------
# Writes reports/db-validation-report.html: verdict and counts at the top, then one card per API
# call (mismatches first) with the field-by-field table, the SQL used, and the raw API response.

CSS = """:root{--bg:#f7f8fa;--card:#fff;--ink:#1d2430;--mute:#667085;--line:#e4e7ec;--ok:#067647;--okbg:#ecfdf3;--bad:#b42318;--badbg:#fef3f2;--nabg:#f2f4f7}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:28px 0 10px}
.sub{color:var(--mute);margin-bottom:16px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.kpi,.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}.card{margin-bottom:10px}
.kpi b{display:block;font-size:22px}.kpi span{color:var(--mute);font-size:12px;text-transform:uppercase}
.pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600}.ok{color:var(--ok);background:var(--okbg)}
.bad{color:var(--bad);background:var(--badbg)}.na{background:var(--nabg);color:var(--mute)}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mute)}tr.diff td{background:var(--badbg)}code,pre{font:12px ui-monospace,Menlo,monospace}
pre{background:var(--nabg);padding:10px;border-radius:8px;overflow:auto;max-height:320px;white-space:pre-wrap}
details summary{cursor:pointer;color:#3538cd;margin:4px 0}.head{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}.url{word-break:break-all}"""


def e(v):
    return html.escape("" if v is None else str(v))


def report(out_dir, summary, results, values):
    k = {"MATCH": "ok", "MISMATCH": "bad"}
    s = summary
    o = [f"<h1>API-to-database report</h1><div class=sub>Database <code>{e(s['db'])}</code> · {e(s['slots'])} slots, checksum "
         f"<code>{e(s['checksum'])}</code>, read-only · checked {e(s['checked_at'])}</div><div class=grid>",
         f"<div class=kpi><span>Verdict</span><b><span class='pill {'ok' if s['verdict'] == 'VALIDATED' else 'bad'}'>{e(s['verdict'])}</span></b></div>",
         f"<div class=kpi><span>API calls</span><b>{s['calls']}</b></div><div class=kpi><span>Match the database</span><b>{s['match']}</b></div>",
         f"<div class=kpi><span>Differ</span><b>{s['mismatch']}</b></div><div class=kpi><span>Not database-backed</span><b>{s['not_db_backed']}</b></div>",
         f"<div class=kpi><span>Fields compared</span><b>{s['fields_compared']}</b></div></div>"]
    if values:
        o.append("<h2>assurance.json for this run, from the database</h2><div class=card><table><tr><th>Variable</th><th>Value</th></tr>")
        o += [f"<tr><td>{e(n)}</td><td>{e('***' if v.get('secret') else v.get('value'))}</td></tr>" for n, v in values.items()]
        o.append("</table></div>")
    o.append("<h2>Every API call</h2>")
    for r in sorted(results, key=lambda r: {"MISMATCH": 0, "MATCH": 1}.get(r["verdict"], 2)):
        o.append(f"<div class=card><div class=head><div><b>{e(r['test'])}</b> <span class=sub>(test {e(r['test_status'])})</span>"
                 f"<div class=url><code>{e(r['method'])} {e(r['url'])}</code> → HTTP {e(r['http_status'])}</div></div>"
                 f"<span class='pill {k.get(r['verdict'], 'na')}'>{e(r['verdict'])}</span></div><p>{e(r['reason'])}</p>")
        if r["checks"]:
            rows = [c for c in r["checks"] if not c["ok"]] + [c for c in r["checks"] if c["ok"]]
            o.append(f"<details {'open' if any(not c['ok'] for c in rows) else ''}><summary>{len(rows)} fields compared</summary>"
                     "<table><tr><th>Field</th><th>Database</th><th>API response</th><th></th></tr>")
            o += [f"<tr class={'diff' if not c['ok'] else ''}><td>{e(c['field'])}</td><td><code>{e(c['db'])}</code></td>"
                  f"<td><code>{e(c['api'])}</code></td><td>{'✔' if c['ok'] else '✘'}</td></tr>" for c in rows]
            o.append("</table></details>")
        if r["sql"]:
            o.append(f"<details><summary>SQL used</summary><pre>{e(chr(10).join(r['sql']))}</pre></details>")
        o.append(f"<details><summary>API response</summary><pre>{e(json.dumps(r['response_body'], indent=2))}</pre></details></div>")
    with open(os.path.join(out_dir, "db-validation-report.html"), "w") as fh:
        fh.write(f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                 f"<title>API-to-database report</title><style>{CSS}</style></head><body><main>{''.join(o)}</main></body></html>")


def main(db_url, values_path, out_dir, *packs):
    """Check every recorded API call in every pack, then write the JSON and HTML reports."""
    # Hide the password if one was put in the URL, before it is printed in the report.
    db_name = re.sub(r"://([^:@/]+):[^@]*@", r"://\1@", db_url)
    # Fingerprint of the slot table (row count + checksum) at check time. If the data changes
    # between two runs, the checksum changes too, which explains why results might differ.
    rows = query(db_url, "SELECT slot_date, slot_time, capacity, booked, advisor_assigned FROM slot "
                         "ORDER BY division_id, market_code, product_code, slot_date, slot_time")
    checksum = hashlib.sha256("\n".join("|".join(map(str, r)) for r in rows).encode()).hexdigest()[:16]
    # The core loop: every API call, one at a time → check_call() → MATCH / MISMATCH / N/A.
    results = []
    for pack in packs:
        for c in api_calls(pack):
            if ENDPOINT in (c["url"] or ""):
                results.append({**c, **check_call(db_url, c)})
    summary = {"db": db_name, "slots": len(rows), "checksum": checksum,
               "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
               "packs": [os.path.abspath(p) for p in packs], "calls": len(results),
               "match": sum(r["verdict"] == "MATCH" for r in results),
               "mismatch": sum(r["verdict"] == "MISMATCH" for r in results),
               "not_db_backed": sum(r["verdict"] == "N/A" for r in results),
               "fields_compared": sum(len(r["checks"]) for r in results)}
    # Any mismatch fails the whole check; otherwise at least one match is needed to pass.
    summary["verdict"] = ("NOT VALIDATED" if summary["mismatch"] else "VALIDATED" if summary["match"] else "NOTHING TO VALIDATE")
    # assurance.json is only shown in the report (which inputs this run used); it is not compared.
    values = {}
    if os.path.exists(values_path):
        with open(values_path) as fh:
            values = json.load(fh)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "db-validation.json"), "w") as fh:
        json.dump({"summary": summary, "results": results}, fh, indent=2, default=str)
    report(out_dir, summary, results, values)
    print(f"      {summary['verdict']}: {summary['match']} match, {summary['mismatch']} differ, "
          f"{summary['not_db_backed']} not database-backed, {summary['fields_compared']} fields compared")
    return 0 if summary["verdict"] == "VALIDATED" else 1


if __name__ == "__main__":
    if len(sys.argv) < 5:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(*sys.argv[1:]))
