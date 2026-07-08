"""The proof: under a real race, a slot is booked at most once — now **async** (asyncio.gather over
the psycopg async pool, no threads). 50 coroutines fire their CAS `UPDATE`s concurrently on 50 pooled
connections; Postgres row-level locking serializes the same-slot racers → exactly one wins.

Run:  python cli.py test    (or:  python test_concurrency.py)
"""
import asyncio

import db
from booking_service import BookingService
from errors import SlotUnavailable

N = 50
TARGET_SLOT = 1


async def _race_to_book(i):
    svc = BookingService()
    patient_id = ((i - 1) % 3) + 1          # cycle the 3 seeded patients; keys stay unique per i
    try:
        await svc.book(TARGET_SLOT, patient_id, idempotency_key=f"race-{i}")
        return 1
    except SlotUnavailable:
        return 0


async def test_no_double_booking():
    db.init_db(seed=True)
    wins = sum(await asyncio.gather(*(_race_to_book(i) for i in range(1, N + 1))))

    conn = db.connect()
    booked = conn.execute("SELECT COUNT(*) AS c FROM appointments WHERE slot_id=%s AND status='booked'",
                          (TARGET_SLOT,)).fetchone()["c"]
    status = conn.execute("SELECT status FROM slots WHERE id=%s", (TARGET_SLOT,)).fetchone()["status"]
    conn.close()

    print(f"  {N} coroutines raced for slot {TARGET_SLOT} (Postgres row-level locking)")
    print(f"  winners: {wins}   losers: {N - wins}")
    print(f"  DB booked-appointments for slot: {booked}   slot.status: {status}")
    assert wins == 1, f"expected exactly 1 winner, got {wins}"
    assert booked == 1, f"DOUBLE-BOOKING! {booked} appointments on one slot"
    assert status == "booked"
    print("  ✅ exactly one booking. No double-booking under concurrency.\n")


async def test_idempotent_retry():
    """Concurrent identical requests (same idempotency_key) → exactly ONE appointment (no duplicate)."""
    db.init_db(seed=True)
    M, key = 20, "same-key-777"

    async def retry():
        try:
            return (await BookingService().book(2, patient_id=1, idempotency_key=key)).id
        except SlotUnavailable:
            return None

    ids = [r for r in await asyncio.gather(*(retry() for _ in range(M))) if r is not None]
    conn = db.connect()
    count = conn.execute("SELECT COUNT(*) AS c FROM appointments WHERE idempotency_key=%s", (key,)).fetchone()["c"]
    conn.close()

    print(f"  {M} concurrent identical requests (idempotency_key={key!r})")
    print(f"  appointments created: {count}   distinct ids booked: {set(ids)}")
    assert count == 1, f"idempotency broke: {count} rows"
    print("  ✅ exactly one appointment — retries can't double-book.\n")


async def test_one_hold_per_patient():
    """One patient fires many concurrent holds on different slots → at most ONE ends up held."""
    db.init_db(seed=True)
    M = 20

    async def grab(sid):
        try:
            await BookingService().hold(sid, patient_id=1)
            return sid
        except Exception:
            return None

    await asyncio.gather(*(grab(sid) for sid in range(1, M + 1)))
    conn = db.connect()
    held = conn.execute("SELECT COUNT(*) AS c FROM slots WHERE held_by=1 AND status='held'").fetchone()["c"]
    conn.close()

    print(f"  patient 1 fired {M} concurrent holds on different slots")
    print(f"  slots now held by patient 1: {held}")
    assert held == 1, f"hold-hoarding! patient holds {held} slots at once"
    print("  ✅ at most one hold per patient under concurrency.\n")


async def main():
    print("\n=== concurrency: no double-booking (Postgres row-level locks, asyncio) ===")
    await test_no_double_booking()
    print("=== idempotency: concurrent identical requests ===")
    await test_idempotent_retry()
    print("=== one hold per patient ===")
    await test_one_hold_per_patient()
    await db.close_pool()
    print("All concurrency guarantees hold. ✅")


if __name__ == "__main__":
    asyncio.run(main())
