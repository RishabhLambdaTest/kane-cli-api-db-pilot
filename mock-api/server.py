"""Local mimic of the ORBT forward-look API, reading the central pilot database (read-only).

Usage: python3 app/server.py [--port 8085] [--db-url postgresql://pilot_reader@localhost:5432/kane_pilot]
Set PILOT_BUG=stale_openings to make the API drift from the DB on 2026-12-14
(used to prove the DB comparison catches a real mismatch).

DEMO ONLY. This stands in for the customer's real API so the pilot can run on one laptop.
For a real customer, set LOCAL_API=0 in config/pilot.env and API_URL to their server;
this file is then not used at all.

What a request goes through (forward_look below):
  1. X-LP-User-Id header present and a positive integer?        else 400 / 1005
  2. divisionId, marketCode, productCode present?                else 400 / 1002
  3. every parameter well formed (numbers, codes, dates)?        else 400 / 1001
  4. division exists? market exists for it?                      else 404 / 1004
  5. product exists and is active?                               else 400 / 1005
  6. read the slots for the date window and turn each row into status + openings
     (noAdvisor / overCapacity / full / open), grouped by day   → 200 with the JSON body
Steps 1-3 never touch the database, which is why db_check.py marks those answers N/A.

Endpoints: GET /api/v1/availability/forward-look · /v3/api-docs (the spec) · /health
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))


# Same tiny read-only psql helper as db_check.py: `?` placeholders, results back as JSON.
class Db:
    """Read-only queries through psql; `?` placeholders become quoted literals."""
    def __init__(self, url):
        self.url = url

    def rows(self, sql, *params):
        import shutil, subprocess
        parts = sql.split("?")
        lit = lambda v: str(v) if isinstance(v, int) else "'" + str(v).replace("'", "''") + "'"
        sql = parts[0] + "".join(lit(p) + rest for p, rest in zip(params, parts[1:]))
        psql = os.environ.get("PSQL_BIN") or shutil.which("psql") or "/opt/homebrew/opt/postgresql@16/bin/psql"
        r = subprocess.run([psql, self.url, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-c",
                            f"SELECT coalesce(json_agg(t), '[]'::json) FROM ({sql}) t"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        if r.returncode:
            raise RuntimeError(r.stderr.strip())
        return [tuple(d.values()) for d in json.loads(r.stdout.strip() or "[]")]

    def one(self, sql, *params):
        r = self.rows(sql, *params)
        return r[0] if r else None


def redact(url):
    return re.sub(r"://([^:@/]+):[^@]*@", r"://\1@", url)
CODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
BUG = os.environ.get("PILOT_BUG", "")
DB = None


class ApiError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


# The business rule: what a customer sees for one slot. db_check.py's SLOT_SQL writes the same
# rule in SQL, independently, so a bug here shows up as a MISMATCH there.
def slot_view(capacity, booked, advisor):
    if not advisor:
        return "noAdvisor", 0
    if booked > capacity:
        return "overCapacity", 0
    if booked == capacity:
        return "full", 0
    return "open", capacity - booked


def parse_int(name, raw, lo, hi):
    try:
        v = int(raw)
    except (TypeError, ValueError):
        raise ApiError(400, 1001, f"{raw} is not a valid value for {name}")
    if v < lo or v > hi:
        raise ApiError(400, 1001, f"{raw} is not a valid value for {name}")
    return v


def forward_look(headers, qs):
    uid = headers.get("X-LP-User-Id")
    if uid is None or not re.fullmatch(r"[0-9]+", uid.strip()) or int(uid) <= 0 or int(uid) > 2**63 - 1:
        raise ApiError(400, 1005, "Invalid request: X-LP-User-Id must contain one positive 64-bit integer")

    q = {k: v[0] for k, v in qs.items()}
    missing = [p for p in ("divisionId", "marketCode", "productCode") if not q.get(p)]
    if missing:
        raise ApiError(400, 1002, "Please provide the following required parameter(s): " + ", ".join(missing))

    division = parse_int("divisionId", q["divisionId"], 1, 32767)
    for p in ("marketCode", "productCode"):
        if len(q[p]) > 20 or not CODE_RE.match(q[p]):
            raise ApiError(400, 1001, f"{q[p]} is not a valid value for {p}")
    day_count = parse_int("dayCount", q["dayCount"], 1, 14) if "dayCount" in q else 12
    only_open = False
    if "onlyOpen" in q:
        if q["onlyOpen"].lower() not in ("true", "false"):
            raise ApiError(400, 1001, f"{q['onlyOpen']} is not a valid value for onlyOpen")
        only_open = q["onlyOpen"].lower() == "true"
    if "leadId" in q:
        parse_int("leadId", q["leadId"], 1, 2**31 - 1)

    if not DB.one("SELECT 1 FROM division WHERE division_id=?", division):
        raise ApiError(404, 1004, f"No results were found for the specified request: division {division}")
    mk = DB.one("SELECT time_zone FROM market WHERE division_id=? AND market_code=?", division, q["marketCode"])
    if not mk:
        raise ApiError(404, 1004, f"No results were found for the specified request: market {q['marketCode']}")
    pr = DB.one("SELECT active FROM product WHERE division_id=? AND product_code=?", division, q["productCode"])
    if not pr or not pr[0]:
        raise ApiError(400, 1005, "Invalid request: Unknown or inactive product for division")

    # "Today" in the market's own time zone; fromDate defaults to it. Window = dayCount days.
    market_today = dt.datetime.now(ZoneInfo(mk[0])).date()
    if "fromDate" in q:
        try:
            from_date = dt.date.fromisoformat(q["fromDate"])
        except ValueError:
            raise ApiError(400, 1001, f"{q['fromDate']} is not a valid value for fromDate")
    else:
        from_date = market_today
    to_date = from_date + dt.timedelta(days=day_count - 1)

    rows = DB.rows(
        "SELECT slot_date, slot_time, capacity, booked, advisor_assigned FROM slot"
        " WHERE division_id=? AND market_code=? AND product_code=? AND slot_date BETWEEN ? AND ?"
        " ORDER BY slot_date, slot_time",
        division, q["marketCode"], q["productCode"], from_date.isoformat(), to_date.isoformat())

    days = {}
    for d, t, cap, booked, adv in rows:
        d = str(d)
        status, openings = slot_view(cap, booked, adv)
        # Deliberate demo bug (PILOT_BUG=stale_openings): one extra opening on 14 Dec,
        # to show that db_check.py catches an API that disagrees with its database.
        if BUG == "stale_openings" and d == "2026-12-14" and status == "open":
            openings += 1
        days.setdefault(d, []).append({"slotTime": t, "status": status, "openings": openings})

    # Per day: openSlots counts open slots, totalSlots counts all; onlyOpen=true hides the rest.
    out_days = []
    for d, slots in days.items():
        open_n = sum(1 for s in slots if s["status"] == "open")
        shown = [s for s in slots if s["status"] == "open"] if only_open else slots
        out_days.append({"date": d, "openSlots": open_n, "totalSlots": len(slots), "slots": shown})

    return {
        "divisionId": division,
        "marketCode": q["marketCode"],
        "productCode": q["productCode"],
        "fromDate": from_date.isoformat(),
        "marketToday": market_today.isoformat(),
        "days": out_days,
        "asOf": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
    }


LANDING = b"""<!doctype html><html><head><title>ORBT Availability API (pilot)</title></head>
<body><h1>ORBT Availability API - local pilot</h1>
<p>GET /api/v1/availability/forward-look</p><p>GET /health</p></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, status, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, LANDING, "text/html")
        if u.path in ("/v3/api-docs", "/openapi.json"):
            with open(os.path.join(HERE, "openapi.json")) as fh:
                spec = json.load(fh)
            spec["servers"] = [{"url": f"http://{self.headers.get('Host', '127.0.0.1')}", "description": "Generated server url"}]
            return self._send(200, spec)
        if u.path == "/health":
            return self._send(200, {"status": "UP", "bug": BUG or None})
        if u.path == "/api/v1/availability/forward-look":
            try:
                return self._send(200, forward_look(self.headers, parse_qs(u.query, keep_blank_values=True)))
            except ApiError as e:
                return self._send(e.status, {"errors": [{"message": e.message, "code": e.code}]})
            except Exception as e:
                return self._send(500, {"errors": [{"message": f"Unexpected internal error: {e}", "code": 1000}]})
        if u.path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        self._send(404, {"errors": [{"message": f"No route {u.path}", "code": 1004}]})

    def log_message(self, fmt, *args):
        print("[api] " + fmt % args, flush=True)


def main():
    global DB
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8085)
    ap.add_argument("--db-url", default=os.environ.get("DB_URL", "postgresql://pilot_reader@localhost:5432/kane_pilot"))
    a = ap.parse_args()
    DB = Db(a.db_url)
    print(f"[api] serving forward-look on http://127.0.0.1:{a.port} db={redact(a.db_url)} bug={BUG or 'none'}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
