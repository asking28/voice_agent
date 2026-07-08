"""PostgreSQL layer — **async** psycopg3 pool for the request path, plus **sync** helpers for one-time
setup and ad-hoc test queries.

  • get_pool()  → AsyncConnectionPool (the service/agent path: `async with (await get_pool()).connection()`)
  • connect()   → a standalone SYNC connection (schema init/seed + test-verification queries)

Set DATABASE_URL (default: the local hippocratic_ai). Concurrency notes in ../03_database_concurrency.md.
"""
import os
from datetime import datetime, timezone, timedelta

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

# Load code/.env so DATABASE_URL / OPENAI_API_KEY don't need to be exported (shell env wins).
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

DSN = os.environ.get("DATABASE_URL", "postgresql://localhost:5432/hippocratic_ai")
SCHEMA = os.path.join(os.path.dirname(__file__), "schema.sql")

_pool: AsyncConnectionPool | None = None


async def get_pool() -> AsyncConnectionPool:
    """Shared async pool, opened lazily inside the running event loop. Connections are non-autocommit,
    so `async with pool.connection() as conn:` commits on success / rolls back on exception."""
    global _pool
    if _pool is None:
        _pool = AsyncConnectionPool(
            DSN, min_size=2, max_size=50, open=False,
            kwargs={"row_factory": dict_row, "autocommit": False, "prepare_threshold": None})
        await _pool.open()
    return _pool


async def close_pool():
    """Close the async pool (call in the finally of an async entrypoint)."""
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def connect(autocommit: bool = True) -> psycopg.Connection:
    """A standalone SYNC connection — for schema init/seed and ad-hoc test-verification queries."""
    return psycopg.connect(DSN, autocommit=autocommit, row_factory=dict_row)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def init_db(seed: bool = True):
    """(Re)create the schema (drop + create) and optionally seed demo data. Sync — a one-time bootstrap."""
    with connect(autocommit=True) as conn:
        with open(SCHEMA) as f:
            conn.execute(f.read())
        if seed:
            _seed(conn)


def _seed(conn):
    # Providers FIRST — patients.primary_provider_id references them. One provider per specialty; ids 1
    # (Primary Care) and 2 (Cardiology) are relied on by the eval/demo suites, new specialties take 3+.
    providers = [
        (1, 'Dr. Patel',    'Primary Care'),
        (2, 'Dr. Lee',      'Cardiology'),
        (3, 'Dr. Nguyen',   'Dermatology'),
        (4, 'Dr. Adeyemi',  'Pediatrics'),
        (5, 'Dr. Rossi',    'Orthopedics'),
        (6, 'Dr. Cohen',    'Neurology'),
        (7, 'Dr. Sharma',   'OB/GYN'),
        (8, 'Dr. Martinez', 'Psychiatry'),
    ]
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO providers(id,name,specialty) VALUES (%s,%s,%s)", providers)

    # Patients — full 10-digit phone numbers (555-01xx fiction range; area code matches the timezone:
    # 212=NYC, 310=LA, 312=Chicago). Each has a primary_provider_id (their PCP / "my doctor").
    # identify_patient verifies name + phone by comparing digits only (tools._digits).
    conn.execute("INSERT INTO patients(id,name,phone,timezone,primary_provider_id) VALUES "
                 "(1,'Mr. Johnson','(212) 555-0101','America/New_York',1),"     # PCP: Dr. Patel
                 "(2,'Ms. Alvarez','(310) 555-0102','America/Los_Angeles',2),"  # PCP: Dr. Lee
                 "(3,'Mr. Okafor','(312) 555-0103','America/Chicago',1)")       # PCP: Dr. Patel

    # Slots — each provider offers 4 morning (from 9am ET) + 4 afternoon (from 1pm ET) half-hour slots
    # per day for the next 7 days. Provider-OUTER ordering keeps provider 1's slots as the lowest ids:
    # the eval suite books slots 1,5,6,7,8,9,10 on provider 1, and slot 1 must be provider 1's for the
    # waitlist-offer test. (8 providers × 7 days × 2 blocks × 4 = 448 slots.)
    base = datetime.now(timezone.utc).replace(hour=13, minute=0, second=0, microsecond=0)  # 13:00 UTC = 9am ET
    rows, slot_id = [], 1
    for provider_id, _, _ in providers:
        for day in range(7):
            day_start = base + timedelta(days=day + 1)
            for block in (0, 4):                       # 13:00 (9am ET) and 17:00 (1pm ET)
                for i in range(4):                     # 4 half-hour slots per block
                    start = day_start + timedelta(hours=block, minutes=30 * i)
                    rows.append((slot_id, provider_id, start, start + timedelta(minutes=30)))
                    slot_id += 1
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO slots(id,provider_id,start_utc,end_utc,status,version) "
                        "VALUES (%s,%s,%s,%s,'available',0)", rows)

    # Prior (completed) appointments so "the doctor I saw last time" resolves from history. Each needs a
    # past-dated slot; those slots are booked+in the past, so they never surface in availability search.
    history = [(1, 2, 21), (2, 3, 14), (3, 6, 30)]     # (patient_id, provider_id, days_ago)
    past_slots, past_appts = [], []
    for patient_id, provider_id, days_ago in history:
        start = base - timedelta(days=days_ago)
        past_slots.append((slot_id, provider_id, start, start + timedelta(minutes=30)))
        past_appts.append((slot_id, patient_id))
        slot_id += 1
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO slots(id,provider_id,start_utc,end_utc,status,version) "
                        "VALUES (%s,%s,%s,%s,'booked',0)", past_slots)
        cur.executemany("INSERT INTO appointments(slot_id,patient_id,status,reason) "
                        "VALUES (%s,%s,'completed','prior visit')", past_appts)

    for t in ("patients", "providers", "slots"):       # explicit ids → bump the identity sequences
        conn.execute(f"SELECT setval(pg_get_serial_sequence('{t}','id'), (SELECT MAX(id) FROM {t}))")


if __name__ == "__main__":
    init_db()
    print(f"initialized + seeded Postgres at {DSN}")
