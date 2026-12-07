"""One-time setup of the central pilot database on a Postgres server.

Usage: python3 mock-api/setup_db.py [--psql PATH] [--admin-db postgres] [--reset]

Creates database kane_pilot, its tables and seed data, and a read-only login
pilot_reader (SELECT only, read-only transactions) that the API and the pipeline use.
This stands in for the customer's existing database: the pipeline never creates,
seeds or writes to it, it only reads.

Run once on a laptop (README), or on every CI run against the empty Postgres container
(.github/workflows/pipeline.yml). Connects as an admin user to build things; afterwards
everything else (API, pipeline, db_check.py) connects only as the read-only pilot_reader.

Tables:  division → market → product (active or not) → slot (date, time, capacity, booked,
advisor_assigned). Slot rows come from seed.py: about 120 days from 1 Nov 2026 with a few
special days (full, no slots, over capacity, no advisor) so every status shows up in tests.
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import seed  # noqa: E402  (reuses the same deterministic rows as the SQLite seed)

DB = "kane_pilot"
READER = "pilot_reader"
READER_PASSWORD = "pilot_reader"

SCHEMA = """
CREATE TABLE division (
  division_id   INTEGER PRIMARY KEY,
  name          TEXT NOT NULL
);
CREATE TABLE market (
  division_id   INTEGER NOT NULL REFERENCES division(division_id),
  market_code   TEXT    NOT NULL,
  time_zone     TEXT    NOT NULL,
  PRIMARY KEY (division_id, market_code)
);
CREATE TABLE product (
  division_id   INTEGER NOT NULL REFERENCES division(division_id),
  product_code  TEXT    NOT NULL,
  active        BOOLEAN NOT NULL DEFAULT TRUE,
  PRIMARY KEY (division_id, product_code)
);
CREATE TABLE slot (
  slot_id          SERIAL PRIMARY KEY,
  division_id      INTEGER NOT NULL,
  market_code      TEXT    NOT NULL,
  product_code     TEXT    NOT NULL,
  slot_date        DATE    NOT NULL,
  slot_time        TEXT    NOT NULL,
  capacity         INTEGER NOT NULL,
  booked           INTEGER NOT NULL DEFAULT 0,
  advisor_assigned BOOLEAN NOT NULL DEFAULT TRUE,
  UNIQUE (division_id, market_code, product_code, slot_date, slot_time)
);
CREATE INDEX idx_slot_lookup ON slot (division_id, market_code, product_code, slot_date);
"""


def lit(v):
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, int):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def psql(bin_, db, sql):
    r = subprocess.run([bin_, "-v", "ON_ERROR_STOP=1", "-q", "-d", db], input=sql, text=True,
                       capture_output=True)
    if r.returncode:
        sys.exit(f"psql failed on {db}: {r.stderr.strip()}")
    return r.stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--psql", default="/opt/homebrew/opt/postgresql@16/bin/psql")
    ap.add_argument("--admin-db", default="postgres")
    ap.add_argument("--reset", action="store_true", help="drop and recreate kane_pilot")
    a = ap.parse_args()

    exists = subprocess.run([a.psql, "-d", a.admin_db, "-Atc", f"SELECT 1 FROM pg_database WHERE datname='{DB}'"],
                            capture_output=True, text=True).stdout.strip() == "1"
    if exists and not a.reset:
        print(f"database {DB} already exists; nothing to do (pass --reset to rebuild it)")
        return 0
    if exists:
        psql(a.psql, a.admin_db, f"DROP DATABASE {DB} WITH (FORCE);")
    psql(a.psql, a.admin_db, f"""
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{READER}') THEN
    CREATE ROLE {READER} LOGIN PASSWORD '{READER_PASSWORD}';
  END IF;
END $$;
CREATE DATABASE {DB};
""")
    rows = [(d, m, p, dt, t, c, b, bool(adv)) for (d, m, p, dt, t, c, b, adv) in seed.kitchen_rows() + seed.bath_rows()]
    inserts = ",\n".join("(" + ", ".join(lit(v) for v in r) + ")" for r in rows)
    psql(a.psql, DB, SCHEMA + f"""
INSERT INTO division VALUES (1, 'Milwaukee'), (3, 'Beaumont');
INSERT INTO market VALUES (1, 'MKE', 'America/Chicago'), (3, 'BMT', 'America/Chicago');
INSERT INTO product VALUES (1, 'WINDOWS', TRUE), (3, 'KITCHEN', TRUE), (3, 'D3_BATH', TRUE), (3, 'ROOFING', FALSE);
INSERT INTO slot (division_id, market_code, product_code, slot_date, slot_time, capacity, booked, advisor_assigned) VALUES
{inserts};
-- Lock it down: pilot_reader may connect and SELECT, nothing else, and every
-- transaction it opens is read-only even if someone tries to write.
REVOKE ALL ON DATABASE {DB} FROM PUBLIC;
GRANT CONNECT ON DATABASE {DB} TO {READER};
GRANT USAGE ON SCHEMA public TO {READER};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {READER};
ALTER ROLE {READER} SET default_transaction_read_only = on;
""")
    n = psql(a.psql, DB, "\\pset tuples_only on\nSELECT COUNT(*) FROM slot;").strip()
    print(f"created {DB}: {n} slots; read-only login {READER}")
    print(f"DB_URL=postgresql://{READER}@localhost:5432/{DB}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
