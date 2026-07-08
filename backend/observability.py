"""Observability primitives for the booking system — structured event logs + metrics, plus a metrics
view derived from the append-only audit_log (the event backbone). On PostgreSQL. See
../05_hallucination_and_observability.md.

In production these map to your logger / StatsD / Prometheus / OpenTelemetry; here they're stdlib.
Run (needs Postgres):  DATABASE_URL=...  python observability.py
"""
import json
import sys
from collections import Counter

import db


def log_event(event: str, **fields):
    """Emit ONE structured JSON log line. PHI-safe: pass ids, not patient names/DOB. Include a
    correlation/trace id per call so a whole conversation is reconstructable across STT → LLM → tool → DB."""
    print(json.dumps({"event": event, **fields}, default=str), file=sys.stderr)


class Metrics:
    """Trivial in-process counters. In prod → StatsD/Prometheus/OTel with labels + histograms.
    Use for things the audit_log doesn't capture — notably CONTENTION (SlotUnavailable) and errors."""

    def __init__(self):
        self.counters = Counter()

    def incr(self, name: str, n: int = 1):
        self.counters[name] += n

    def snapshot(self) -> dict:
        return dict(self.counters)


def metrics_from_audit() -> dict:
    """Operational counts derived from the audit_log — every *successful* state change is recorded
    there, so happy-path metrics come for free. (Contention/errors aren't audited → count with Metrics.)"""
    conn = db.connect()
    rows = conn.execute("SELECT action, COUNT(*) AS c FROM audit_log GROUP BY action ORDER BY c DESC").fetchall()
    conn.close()
    return {r["action"]: r["c"] for r in rows}


def check_invariant() -> int:
    """The production guardrail: how many slots have more than one active booking? MUST be 0.
    Run continuously; any nonzero result is a Sev-1 (a double-booking slipped through)."""
    conn = db.connect()
    n = conn.execute("SELECT COUNT(*) AS c FROM (SELECT slot_id FROM appointments WHERE status='booked' "
                     "GROUP BY slot_id HAVING COUNT(*) > 1) t").fetchone()["c"]
    conn.close()
    return n


if __name__ == "__main__":
    import asyncio
    from booking_service import BookingService
    from errors import SlotUnavailable

    async def _demo():
        db.init_db(seed=True)
        svc = BookingService()
        m = Metrics()

        for i, sid in enumerate([1, 2, 3]):
            await svc.book(sid, patient_id=1, idempotency_key=f"o{i}")
            m.incr("bookings")
            log_event("appointment_booked", slot_id=sid, patient_id=1)   # structured log → stderr

        try:
            await svc.book(1, patient_id=2, idempotency_key="conflict")   # contention
        except SlotUnavailable:
            m.incr("book_conflicts")
            log_event("book_conflict", slot_id=1, patient_id=2)

        print("\nderived from audit_log :", metrics_from_audit())
        print("in-process counters    :", m.snapshot())
        print("double-booking invariant (must be 0):", check_invariant())
        await db.close_pool()

    asyncio.run(_demo())
