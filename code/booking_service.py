"""BookingService — business logic + concurrency control, **async** (psycopg3 async pool over Postgres).

The invariant that must never break: **a slot is booked by at most one patient.** Three defenses
(see ../03_database_concurrency.md):
  1. Atomic compare-and-swap: UPDATE … WHERE status='available' — Postgres row-locks that slot, so
     same-slot racers serialize while different-slot bookings proceed in parallel.
  2. Transaction: `async with pool.connection()` — commit on success, rollback on any exception.
  3. Partial unique index on appointments(slot_id) WHERE status='booked' — DB rejects a 2nd active
     booking even if app logic has a bug.
Plus idempotency keys so a retried request never double-books. All methods are coroutines — `await` them.
"""
from psycopg.errors import UniqueViolation

import db
from errors import SlotUnavailable, SlotNotFound, AppointmentNotFound
from models import Slot, Appointment

OFFER_TTL_SECONDS = 1800   # a freed slot is reserved (held) this long for the offered waitlist patient


class BookingService:
    async def _release_holds(self, conn, patient_id: int, except_slot_id: int = -1):
        """Release every slot this patient currently holds, except `except_slot_id`. Unconditional →
        enforces one-hold-per-patient with no racy count check (../03 §5, write-skew)."""
        await conn.execute(
            "UPDATE slots SET status='available', held_by=NULL, held_until_utc=NULL, version=version+1 "
            "WHERE held_by=%s AND status='held' AND id<>%s", (patient_id, except_slot_id))

    # ── reads (no lock; availability is read-heavy) ─────────────────────────────────────────────
    async def search_availability(self, specialty=None, provider_id=None, provider_name=None,
                                  start_after=None, start_before=None, limit=10):
        q = ["SELECT s.*, p.name AS provider_name, p.specialty",
             "FROM slots s JOIN providers p ON p.id = s.provider_id",
             "WHERE (s.status='available' OR (s.status='held' AND s.held_until_utc < now()))"]
        args = []
        if specialty:      q.append("AND p.specialty = %s");   args.append(specialty)
        if provider_id:    q.append("AND s.provider_id = %s"); args.append(provider_id)
        if provider_name:  q.append("AND p.name ILIKE %s");    args.append(f"%{provider_name}%")
        if start_after:    q.append("AND s.start_utc >= %s");  args.append(start_after)
        if start_before:   q.append("AND s.start_utc <= %s");  args.append(start_before)
        q.append("ORDER BY s.start_utc LIMIT %s");             args.append(limit)
        pool = await db.get_pool()
        async with pool.connection() as conn:
            rows = await (await conn.execute(" ".join(q), args)).fetchall()
        return [Slot(r["id"], r["provider_id"], r["provider_name"], r["specialty"],
                     r["start_utc"], r["end_utc"], r["status"]) for r in rows]

    async def patient_timezone(self, patient_id: int) -> str:
        pool = await db.get_pool()
        async with pool.connection() as conn:
            r = await (await conn.execute("SELECT timezone FROM patients WHERE id=%s", (patient_id,))).fetchone()
        return r["timezone"] if r and r["timezone"] else "America/New_York"

    async def find_patients_by_name(self, name_query: str) -> list:
        """Case-insensitive substring match on name → dict rows (id, name, phone, dob, timezone).
        Read-only; the identify_patient tool uses it to resolve + verify who the caller is."""
        pool = await db.get_pool()
        async with pool.connection() as conn:
            rows = await (await conn.execute(
                "SELECT id, name, phone, dob, timezone FROM patients WHERE name ILIKE %s ORDER BY name",
                (f"%{name_query}%",))).fetchall()
        return rows

    async def get_care_team(self, patient_id: int) -> dict:
        """The patient's providers, for resolving 'my doctor': their primary provider (PCP, if set) plus
        the distinct providers they've seen in prior/booked appointments. Read-only. Returns dict rows."""
        pool = await db.get_pool()
        async with pool.connection() as conn:
            primary = await (await conn.execute(
                "SELECT pr.id, pr.name, pr.specialty FROM patients pt "
                "JOIN providers pr ON pr.id = pt.primary_provider_id WHERE pt.id=%s", (patient_id,))).fetchone()
            seen = await (await conn.execute(
                "SELECT DISTINCT pr.id, pr.name, pr.specialty FROM appointments a "
                "JOIN slots s ON s.id = a.slot_id JOIN providers pr ON pr.id = s.provider_id "
                "WHERE a.patient_id=%s AND a.status IN ('booked','completed') ORDER BY pr.name",
                (patient_id,))).fetchall()
        return {"primary": primary, "seen": seen}

    async def list_specialties(self) -> list:
        pool = await db.get_pool()
        async with pool.connection() as conn:
            rows = await (await conn.execute("SELECT DISTINCT specialty FROM providers ORDER BY specialty")).fetchall()
        return [r["specialty"] for r in rows]

    async def list_appointments(self, patient_id: int, status: str = "booked"):
        q = ("SELECT a.id, a.status, a.reason, s.start_utc, p.name AS provider_name, p.specialty "
             "FROM appointments a JOIN slots s ON s.id=a.slot_id JOIN providers p ON p.id=s.provider_id "
             "WHERE a.patient_id=%s")
        args = [patient_id]
        if status:
            q += " AND a.status=%s"; args.append(status)
        q += " ORDER BY s.start_utc"
        pool = await db.get_pool()
        async with pool.connection() as conn:
            return await (await conn.execute(q, args)).fetchall()

    # ── hold ────────────────────────────────────────────────────────────────────────────────────
    async def hold(self, slot_id: int, patient_id: int, ttl_seconds: int = 120) -> Slot:
        pool = await db.get_pool()
        try:
            async with pool.connection() as conn:
                await self._release_holds(conn, patient_id, except_slot_id=slot_id)   # one hold per patient
                cur = await conn.execute(
                    "UPDATE slots SET status='held', held_by=%s, held_until_utc = now() + (%s * interval '1 second'), "
                    "version=version+1 "
                    "WHERE id=%s AND (status='available' OR (status='held' AND (held_by=%s OR held_until_utc < now())))",
                    (patient_id, ttl_seconds, slot_id, patient_id))
                if cur.rowcount != 1:
                    if not await self._slot_exists(conn, slot_id):
                        raise SlotNotFound(slot_id)
                    raise SlotUnavailable(slot_id)
                await self._audit(conn, f"patient:{patient_id}", "hold", "slot", slot_id, f"ttl={ttl_seconds}s")
                return await self._get_slot(conn, slot_id)
        except UniqueViolation as e:
            raise SlotUnavailable(slot_id) from e

    # ── book: the critical section ──────────────────────────────────────────────────────────────
    async def book(self, slot_id: int, patient_id: int, idempotency_key: str = None, reason: str = None) -> Appointment:
        pool = await db.get_pool()
        try:
            async with pool.connection() as conn:
                if idempotency_key:
                    prev = await (await conn.execute(
                        "SELECT * FROM appointments WHERE idempotency_key=%s", (idempotency_key,))).fetchone()
                    if prev:
                        appt = await self._appt_from_row(conn, prev); appt.replayed = True; return appt

                cur = await conn.execute(
                    "UPDATE slots SET status='booked', held_by=NULL, held_until_utc=NULL, version=version+1 "
                    "WHERE id=%s AND (status='available' OR (status='held' AND (held_by=%s OR held_until_utc < now())))",
                    (slot_id, patient_id))
                if cur.rowcount != 1:
                    if not await self._slot_exists(conn, slot_id):
                        raise SlotNotFound(slot_id)
                    raise SlotUnavailable(slot_id)      # ← the loser of the race lands here, cleanly
                appt_id = (await (await conn.execute(
                    "INSERT INTO appointments(slot_id, patient_id, status, reason, idempotency_key) "
                    "VALUES (%s,%s,'booked',%s,%s) RETURNING id",
                    (slot_id, patient_id, reason, idempotency_key))).fetchone())["id"]
                await self._audit(conn, f"patient:{patient_id}", "book", "appointment", appt_id, f"slot={slot_id}")
                return await self._get_appt(conn, appt_id)
        except UniqueViolation as e:
            raise SlotUnavailable(slot_id) from e       # partial unique index backstop

    # ── cancel ──────────────────────────────────────────────────────────────────────────────────
    async def cancel(self, appointment_id: int, actor: str = "patient"):
        pool = await db.get_pool()
        async with pool.connection() as conn:
            appt = await (await conn.execute(
                "SELECT * FROM appointments WHERE id=%s AND status='booked'", (appointment_id,))).fetchone()
            if not appt:
                raise AppointmentNotFound(appointment_id)
            await conn.execute("UPDATE appointments SET status='cancelled' WHERE id=%s", (appointment_id,))
            await conn.execute("UPDATE slots SET status='available', held_by=NULL, held_until_utc=NULL, "
                               "version=version+1 WHERE id=%s", (appt["slot_id"],))
            await self._audit(conn, actor, "cancel", "appointment", appointment_id, f"slot={appt['slot_id']}")
            offer = await self._peek_waitlist(conn, await self._slot_provider(conn, appt["slot_id"]))
            if offer:
                await conn.execute("UPDATE waitlist SET status='offered' WHERE id=%s", (offer["id"],))
                await self._release_holds(conn, offer["patient_id"], except_slot_id=appt["slot_id"])
                await conn.execute("UPDATE slots SET status='held', held_by=%s, "
                                   "held_until_utc = now() + (%s * interval '1 second'), version=version+1 "
                                   "WHERE id=%s", (offer["patient_id"], OFFER_TTL_SECONDS, appt["slot_id"]))
                await self._audit(conn, "system", "waitlist_offer", "slot", appt["slot_id"],
                                  f"held for patient={offer['patient_id']} priority={offer['priority']}")
            return {"cancelled": appointment_id, "freed_slot": appt["slot_id"],
                    "waitlist_offer": (dict(offer) if offer else None),
                    "held_for_offer": (offer["patient_id"] if offer else None)}

    # ── reschedule: book-new-then-free-old, atomically ─────────────────────────────────────────
    async def reschedule(self, appointment_id: int, new_slot_id: int) -> Appointment:
        pool = await db.get_pool()
        try:
            async with pool.connection() as conn:
                appt = await (await conn.execute(
                    "SELECT * FROM appointments WHERE id=%s AND status='booked'", (appointment_id,))).fetchone()
                if not appt:
                    raise AppointmentNotFound(appointment_id)
                old_slot = appt["slot_id"]
                if new_slot_id == old_slot:
                    a = await self._get_appt(conn, appointment_id); a.replayed = True; return a
                cur = await conn.execute(
                    "UPDATE slots SET status='booked', held_by=NULL, held_until_utc=NULL, version=version+1 "
                    "WHERE id=%s AND (status='available' OR (status='held' AND (held_by=%s OR held_until_utc < now())))",
                    (new_slot_id, appt["patient_id"]))
                if cur.rowcount != 1:
                    raise SlotUnavailable(new_slot_id)
                await conn.execute("UPDATE appointments SET slot_id=%s WHERE id=%s", (new_slot_id, appointment_id))
                await conn.execute("UPDATE slots SET status='available', held_by=NULL, held_until_utc=NULL, "
                                   "version=version+1 WHERE id=%s", (old_slot,))
                await self._audit(conn, f"patient:{appt['patient_id']}", "reschedule", "appointment",
                                  appointment_id, f"{old_slot}->{new_slot_id}")
                return await self._get_appt(conn, appointment_id)
        except UniqueViolation as e:
            raise SlotUnavailable(new_slot_id) from e

    async def add_to_waitlist(self, provider_id: int, patient_id: int, priority: int = 0, desired_window: str = None):
        pool = await db.get_pool()
        async with pool.connection() as conn:
            wid = (await (await conn.execute(
                "INSERT INTO waitlist(provider_id, patient_id, priority, desired_window, status) "
                "VALUES (%s,%s,%s,%s,'waiting') RETURNING id",
                (provider_id, patient_id, priority, desired_window))).fetchone())["id"]
            await self._audit(conn, f"patient:{patient_id}", "waitlist_add", "waitlist", wid, f"priority={priority}")
            return wid

    # ── helpers ─────────────────────────────────────────────────────────────────────────────────
    async def _peek_waitlist(self, conn, provider_id):
        return await (await conn.execute(
            "SELECT * FROM waitlist WHERE provider_id=%s AND status='waiting' "
            "ORDER BY priority DESC, created_utc ASC LIMIT 1", (provider_id,))).fetchone()

    async def _slot_exists(self, conn, slot_id):
        return (await (await conn.execute("SELECT 1 FROM slots WHERE id=%s", (slot_id,))).fetchone()) is not None

    async def _slot_provider(self, conn, slot_id):
        r = await (await conn.execute("SELECT provider_id FROM slots WHERE id=%s", (slot_id,))).fetchone()
        return r["provider_id"] if r else None

    async def _get_slot(self, conn, slot_id) -> Slot:
        r = await (await conn.execute(
            "SELECT s.*, p.name AS provider_name, p.specialty FROM slots s "
            "JOIN providers p ON p.id=s.provider_id WHERE s.id=%s", (slot_id,))).fetchone()
        if not r:
            raise SlotNotFound(slot_id)
        return Slot(r["id"], r["provider_id"], r["provider_name"], r["specialty"],
                    r["start_utc"], r["end_utc"], r["status"])

    async def _get_appt(self, conn, appt_id) -> Appointment:
        r = await (await conn.execute("SELECT * FROM appointments WHERE id=%s", (appt_id,))).fetchone()
        if not r:
            raise AppointmentNotFound(appt_id)
        return await self._appt_from_row(conn, r)

    async def _appt_from_row(self, conn, r) -> Appointment:
        s = await (await conn.execute(
            "SELECT s.start_utc, p.name AS provider_name FROM slots s "
            "JOIN providers p ON p.id=s.provider_id WHERE s.id=%s", (r["slot_id"],))).fetchone()
        return Appointment(r["id"], r["slot_id"], r["patient_id"], s["provider_name"], s["start_utc"],
                           r["status"], r["reason"], r["idempotency_key"])

    async def _audit(self, conn, actor, action, entity, entity_id, detail=None):
        await conn.execute("INSERT INTO audit_log(actor, action, entity, entity_id, detail) VALUES (%s,%s,%s,%s,%s)",
                           (actor, action, entity, entity_id, detail))
