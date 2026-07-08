"""End-to-end demo of the booking MECHANICS through the **async** service (no LLM) — on PostgreSQL.

Shows: search → book → a second patient losing the race for the same slot → cancel → the freed slot
being HELD for the highest-priority waitlisted patient → the audit trail.

For the conversational AGENT demo, run `python cli.py chat` (needs OPENAI_API_KEY + openai-agents).
Run:  python cli.py demo   (or python demo.py)
"""
import asyncio

import db
from booking_service import BookingService
from errors import SlotUnavailable
from localize import fmt_local


async def main():
    db.init_db(seed=True)
    svc = BookingService()
    await svc.add_to_waitlist(provider_id=2, patient_id=3, priority=9)   # Mr. Okafor waits for cardiology
    print("(seeded: Mr. Okafor is on the cardiology waitlist, priority 9)")
    print("(times shown in Mr. Johnson's LOCAL timezone, America/New_York; Postgres stores UTC)\n")

    slots = await svc.search_availability(specialty="Cardiology", limit=3)
    print("Cardiology openings:")
    for s in slots:
        print(f"   slot {s.id}: {s.provider_name} — {fmt_local(s.start_utc, 'America/New_York')}")
    target = slots[0].id

    appt = await svc.book(target, patient_id=1, idempotency_key="demo-1", reason="follow-up")
    print(f"\n✅ Mr. Johnson booked slot {target} → appointment #{appt.id} with {appt.provider_name}"
          f" on {fmt_local(appt.start_utc, 'America/New_York')}")

    try:
        await svc.book(target, patient_id=2, idempotency_key="demo-2")
        print("❌ DOUBLE-BOOKING!")
    except SlotUnavailable:
        print(f"🚫 Ms. Alvarez tried slot {target} → SlotUnavailable (Postgres row lock; no double-booking)")

    r = await svc.cancel(appt.id)
    print(f"\n↩️  Mr. Johnson cancelled appointment #{appt.id}; freed slot {r['freed_slot']}")
    if r["waitlist_offer"]:
        print(f"   → freed slot HELD for waitlisted patient {r['held_for_offer']} "
              f"(priority {r['waitlist_offer']['priority']}) so a racer can't grab it first")

    print("\nAudit trail:")
    conn = db.connect()
    for row in conn.execute("SELECT actor, action, entity, entity_id, detail FROM audit_log ORDER BY id").fetchall():
        print(f"   {row['actor']:<12} {row['action']:<15} {row['entity']}:{row['entity_id']}  {row['detail'] or ''}")
    conn.close()
    print("\n(appointment kept as 'cancelled' for audit — not deleted.)")
    await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
