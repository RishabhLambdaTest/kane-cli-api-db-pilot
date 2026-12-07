"""Create and seed the pilot availability DB (deterministic, fixed dates).

Usage: python3 app/seed.py [db_path]

setup_db.py imports kitchen_rows() and bath_rows() from here to fill the Postgres slot table.
Dates are FIXED (from 2026-11-01), so results are repeatable. The special days below give the
tests every case to find: a day with no slots, full days, an all-open day, overbooking
(booked > capacity) and a slot with no advisor.
"""
import datetime as dt
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", "db", "availability.db")

WINDOW_START = dt.date(2026, 11, 1)
WINDOW_DAYS = 120
TIMES = ["10:00", "14:00", "18:00"]

NO_SLOT_DAYS = {"2026-12-13"}
FULL_DAYS = {"2026-12-12", "2026-12-17"}
OPEN_DAYS = {"2026-12-15"}
SPECIAL = {
    ("2026-12-10", "10:00"): (2, 2, 1),
    ("2026-12-11", "18:00"): (1, 2, 1),
    ("2026-12-16", "14:00"): (2, 0, 0),
}


def kitchen_rows():
    rows = []
    for i in range(WINDOW_DAYS):
        d = (WINDOW_START + dt.timedelta(days=i)).isoformat()
        if d in NO_SLOT_DAYS:
            continue
        for j, t in enumerate(TIMES):
            capacity = 1 + (i + j) % 3
            if d in FULL_DAYS:
                booked = capacity
            elif d in OPEN_DAYS:
                booked = 0
            else:
                booked = capacity if (i * 3 + j) % 4 == 0 else (i + j) % capacity
            advisor = 1
            if (d, t) in SPECIAL:
                capacity, booked, advisor = SPECIAL[(d, t)]
            rows.append((3, "BMT", "KITCHEN", d, t, capacity, booked, advisor))
    return rows


def bath_rows():
    rows = []
    for i in range(0, WINDOW_DAYS, 2):
        d = (WINDOW_START + dt.timedelta(days=i)).isoformat()
        rows.append((3, "BMT", "D3_BATH", d, "09:00", 2, i % 3, 1))
        rows.append((3, "BMT", "D3_BATH", d, "13:00", 1, 1, 1))
    return rows


def main():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    with open(os.path.join(HERE, "schema.sql")) as f:
        con.executescript(f.read())
    con.executemany("INSERT INTO division VALUES (?, ?)", [(1, "Milwaukee"), (3, "Beaumont")])
    con.executemany("INSERT INTO market VALUES (?, ?, ?)",
                    [(1, "MKE", "America/Chicago"), (3, "BMT", "America/Chicago")])
    con.executemany("INSERT INTO product VALUES (?, ?, ?)", [
        (1, "WINDOWS", 1), (3, "KITCHEN", 1), (3, "D3_BATH", 1), (3, "ROOFING", 0)])
    con.executemany(
        "INSERT INTO slot (division_id, market_code, product_code, slot_date, slot_time,"
        " capacity, booked, advisor_assigned) VALUES (?,?,?,?,?,?,?,?)",
        kitchen_rows() + bath_rows())
    con.commit()
    n = con.execute("SELECT COUNT(*) FROM slot").fetchone()[0]
    con.close()
    print(f"seeded {DB_PATH} with {n} slots")


if __name__ == "__main__":
    main()
