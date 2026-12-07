"""API-to-database check: the one step KaneCLI cannot do itself.

Usage: python3 db_check.py <DB_URL> <assurance.json> <out_dir> <pack.evidence>...

Reads every API call KaneCLI recorded in its sealed evidence pack (request URL, full
response, time of the call), rebuilds the expected answer from the database with its own
SQL, and compares every field. Writes <out_dir>/db-validation.json and
<out_dir>/db-validation-report.html. Exit 0 only when the verdict is VALIDATED.

DB_URL is a read-only Postgres URL (postgresql://user@host:5432/db); the password comes
from PGPASSWORD. Queries run through `psql`; nothing is ever written to the database.
For another API, change the SQL in the "Expected answer" section to fit your tables.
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

ENDPOINT = "/api/v1/availability/forward-look"


# ---------- database (read-only, through psql) ----------

def lit(v):
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def query(db_url, sql, *params):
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
    """Every API call in the pack: test title and status, request URL, response, call time."""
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
    q = {k: v[0] for k, v in parse_qs(urlparse(call["url"] or "").query, keep_blank_values=True).items()}
    body, status = call["response_body"], call["http_status"]
    res = {"verdict": "N/A", "reason": "", "checks": [], "sql": []}
    checks = res["checks"]

    def check(field, expected, actual):
        checks.append({"field": field, "db": expected, "api": actual, "ok": expected == actual})

    if status is None:
        res["reason"] = f"no response captured ({call.get('error') or 'request failed'})"
        return res
    try:
        division = int(q.get("divisionId", ""))
    except ValueError:
        division = None
    market, product = q.get("marketCode"), q.get("productCode")
    err = body["errors"][0] if isinstance(body, dict) and body.get("errors") else None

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

    if status != 200:
        res["reason"] = f"HTTP {status}: rejected as invalid input ({(err or {}).get('message', '')}); the database is not read"
        return res
    if not isinstance(body, dict):
        res["verdict"], res["reason"] = "MISMATCH", "HTTP 200 without a JSON body"
        return res

    mk = one(db, "SELECT time_zone FROM market WHERE division_id = ? AND market_code = ?", division, market)
    pr = one(db, "SELECT active FROM product WHERE division_id = ? AND product_code = ?", division, product)
    if not mk or not pr or not pr[0]:
        check("request served from the database", "not servable", "HTTP 200")
        res["verdict"], res["reason"] = "MISMATCH", "the API answered 200 for a request the database cannot serve"
        return res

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

    check("divisionId", division, body.get("divisionId"))
    check("marketCode", market, body.get("marketCode"))
    check("productCode", product, body.get("productCode"))
    check("fromDate", from_date.isoformat(), body.get("fromDate"))
    check("marketToday", market_today.isoformat(), body.get("marketToday"))

    params = (division, market, product, from_date.isoformat(), to_date.isoformat())
    res["sql"].append(SLOT_SQL.replace("?", "{}").format(*[lit(p) for p in params]))
    db_days = {}
    for d, t, st, op in query(db, SLOT_SQL, *params):
        db_days.setdefault(str(d), []).append({"slotTime": t, "status": st, "openings": op})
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
    db_name = re.sub(r"://([^:@/]+):[^@]*@", r"://\1@", db_url)
    rows = query(db_url, "SELECT slot_date, slot_time, capacity, booked, advisor_assigned FROM slot "
                         "ORDER BY division_id, market_code, product_code, slot_date, slot_time")
    checksum = hashlib.sha256("\n".join("|".join(map(str, r)) for r in rows).encode()).hexdigest()[:16]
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
    summary["verdict"] = ("NOT VALIDATED" if summary["mismatch"] else "VALIDATED" if summary["match"] else "NOTHING TO VALIDATE")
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
