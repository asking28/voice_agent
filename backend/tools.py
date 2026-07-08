"""TOOLS — the OpenAI Agents SDK `@function_tool`s the agent acts through (agent is in agent.py).
Each is the ONLY way the agent can touch the system: the LLM supplies slot_id/reason, the shared
BookingContext supplies the patient_id — set once by identify_patient after the caller is verified
(name + phone), never passed by the model — so the model can only ever act for the verified patient.
Wraps the **async** BookingService — the tools are `async def` and `await` it (the SDK runs them on
the event loop). Mirrors Hippocratic's per-source query_<name> tools.

Needs `pip install openai-agents`. ⚠️ Verify import paths against your installed SDK version.
"""
import uuid
from dataclasses import dataclass

try:
    from agents import function_tool, RunContextWrapper
except ImportError as e:
    raise SystemExit("The agent layer needs the OpenAI Agents SDK:  pip install openai-agents") from e

from booking_service import BookingService
from errors import SlotUnavailable, SlotNotFound, AppointmentNotFound, BookingError
from localize import fmt_local
from daterange import resolve as _resolve_dates


@dataclass
class BookingContext:
    """Per-run context injected into every tool. The LLM never sees or sets patient_id directly — it
    starts as None and is set only by identify_patient once the caller is verified (name + phone), so
    the agent can only ever act for the verified patient."""
    service: BookingService
    patient_id: int | None = None      # None until identify_patient verifies the caller
    tz: str = "America/New_York"       # clinic default until identification sets the patient's tz


def _key() -> str:
    return f"sdk-{uuid.uuid4().hex[:8]}"


def _digits(s: str | None) -> str:
    """Reduce a phone string to its digits so '(212) 555-0101', '212-555-0101' and '2125550101' match."""
    return "".join(ch for ch in (s or "") if ch.isdigit())


def _require_patient(c: "BookingContext") -> dict | None:
    """Guard for patient-scoped tools: returns an error dict if no patient is verified yet (so the tool
    fails gracefully and the agent asks for name + phone), else None."""
    if c.patient_id is None:
        return {"ok": False, "error": "no_patient",
                "message": "No patient is identified yet. Ask the patient for their name and the phone "
                           "number on file, then call identify_patient before doing anything else."}
    return None


@function_tool
async def identify_patient(ctx: RunContextWrapper[BookingContext], name: str, phone: str) -> dict:
    """Identify and verify the patient before helping them. Ask for BOTH their name and the phone number
    on file, then call this once, early — before any appointment/booking tool. It activates the patient
    ONLY when the name matches a record AND that record's phone matches; otherwise it returns
    'unverified' and you should apologize and ask them to repeat both. Never ask for or mention an
    internal id."""
    c = ctx.context
    matches = await c.service.find_patients_by_name(name)
    verified = [m for m in matches if _digits(m.get("phone")) == _digits(phone)]
    if len(verified) != 1:
        # ONE generic message for "no name match" AND "phone mismatch" — never reveal which, so the
        # tool can't be used to enumerate who exists (anti-enumeration).
        return {"ok": False, "error": "unverified",
                "message": "I couldn't find a record matching that name and phone number. Could you "
                           "repeat your full name and the phone number on file?"}
    p = verified[0]
    c.patient_id = p["id"]                       # mutate the shared run context → persists across turns
    c.tz = p["timezone"] or "America/New_York"
    return {"ok": True, "patient": p["name"], "timezone": c.tz}   # deliberately no id / no dob in payload


@function_tool
async def list_specialties(ctx: RunContextWrapper[BookingContext]) -> dict:
    """List the specialties this clinic ACTUALLY offers (from the provider directory). Use this to
    answer 'what specialties are available?' — never guess or list specialties from general knowledge."""
    return {"specialties": await ctx.context.service.list_specialties()}


@function_tool
async def list_my_appointments(ctx: RunContextWrapper[BookingContext]) -> dict:
    """List THIS patient's booked appointments (appointment_id, provider, time). Use it to answer
    'show my appointments/slots', AND to find the appointment_id for cancel/reschedule when the patient
    says 'my appointment' — never ask the patient for an internal id."""
    c = ctx.context
    if (err := _require_patient(c)):
        return err
    appts = await c.service.list_appointments(c.patient_id, status="booked")
    return {"appointments": [{"appointment_id": a["id"], "provider": a["provider_name"],
                              "specialty": a["specialty"], "when": fmt_local(a["start_utc"], c.tz)}
                             for a in appts]}


@function_tool
async def get_my_care_team(ctx: RunContextWrapper[BookingContext]) -> dict:
    """Look up THIS patient's own doctor(s) so you can resolve vague references like 'my doctor', 'my
    cardiologist', or 'the doctor I saw last time'. Returns their primary provider (PCP) plus any
    providers they've seen in prior appointments. Call it before searching or booking 'with my doctor',
    then pass the chosen provider name to search_availability. If more than one provider fits, ask which."""
    c = ctx.context
    if (err := _require_patient(c)):
        return err
    team = await c.service.get_care_team(c.patient_id)
    primary = team["primary"]
    return {"primary_provider": ({"provider": primary["name"], "specialty": primary["specialty"]}
                                 if primary else None),
            "seen_before": [{"provider": r["name"], "specialty": r["specialty"]} for r in team["seen"]]}


@function_tool
def resolve_dates(ctx: RunContextWrapper[BookingContext], expression: str) -> dict:
    """Resolve a natural-language date/time phrase — 'today', 'this week', 'next Tuesday afternoon',
    'July 20', 'between Jul 7 and Jul 20' — into concrete ISO-8601 UTC bounds, using the CURRENT time
    and the patient's timezone. ALWAYS call this to turn a relative date into start_after/start_before
    for search_availability; never compute dates yourself. Returns {start_utc, end_utc, resolved}."""
    return _resolve_dates(expression, ctx.context.tz)


@function_tool
async def search_availability(ctx: RunContextWrapper[BookingContext], specialty: str | None = None,
                              provider: str | None = None, start_after: str | None = None,
                              start_before: str | None = None, limit: int = 5) -> dict:
    """Find bookable appointment slots. Filter by specialty (e.g. 'Cardiology', 'Primary Care'), by
    provider name (e.g. 'Dr. Lee' — call get_my_care_team first to resolve 'my doctor' to a name),
    and/or an ISO-8601 UTC time window. Returns slots with a patient-local 'when' and a 'slot_id'."""
    c = ctx.context
    slots = await c.service.search_availability(specialty=specialty, provider_name=provider,
                                                start_after=start_after, start_before=start_before, limit=limit)
    return {"slots": [{"slot_id": s.id, "provider": s.provider_name, "specialty": s.specialty,
                       "when": fmt_local(s.start_utc, c.tz)} for s in slots]}


@function_tool
async def suggest_alternatives(ctx: RunContextWrapper[BookingContext], specialty: str | None = None,
                               limit: int = 3) -> dict:
    """On demand: the SOONEST available alternatives (e.g. after a requested slot was taken). Decoupled
    from booking — call it only when the patient needs options (mirrors Hippocratic's suggest_followups)."""
    c = ctx.context
    slots = await c.service.search_availability(specialty=specialty, limit=limit)
    return {"alternatives": [{"slot_id": s.id, "provider": s.provider_name,
                              "when": fmt_local(s.start_utc, c.tz)} for s in slots]}


@function_tool
async def hold_slot(ctx: RunContextWrapper[BookingContext], slot_id: int, minutes: int = 5) -> dict:
    """Temporarily HOLD/reserve a slot for the patient (default 5 min) so they can confirm without
    losing it. Use when the patient asks to 'hold' or 'reserve' a time. They then confirm with
    book_appointment (their own held slot converts to a booking) or it auto-expires. One hold per
    patient — a new hold releases the previous one."""
    c = ctx.context
    if (err := _require_patient(c)):
        return err
    try:
        s = await c.service.hold(slot_id, c.patient_id, ttl_seconds=minutes * 60)
        return {"ok": True, "slot_id": s.id, "provider": s.provider_name,
                "when": fmt_local(s.start_utc, c.tz), "held_for_minutes": minutes}
    except SlotUnavailable:
        return {"ok": False, "error": "slot_taken", "message": "That time was just taken — offer another."}
    except (SlotNotFound, BookingError) as e:
        return {"ok": False, "error": "unavailable", "message": str(e)}


@function_tool
async def book_appointment(ctx: RunContextWrapper[BookingContext], slot_id: int, reason: str | None = None) -> dict:
    """Book a specific slot for the patient. Uses an idempotency key so a retry can't double-book."""
    c = ctx.context
    if (err := _require_patient(c)):
        return err
    try:
        a = await c.service.book(slot_id, c.patient_id, idempotency_key=_key(), reason=reason)
        return {"ok": True, "appointment_id": a.id, "provider": a.provider_name,
                "when": fmt_local(a.start_utc, c.tz)}
    except SlotUnavailable:
        return {"ok": False, "error": "slot_taken",
                "message": "That time was just taken. Call suggest_alternatives and offer another."}
    except (SlotNotFound, BookingError) as e:
        return {"ok": False, "error": "unavailable", "message": str(e)}


@function_tool
async def cancel_appointment(ctx: RunContextWrapper[BookingContext], appointment_id: int) -> dict:
    """Cancel an existing appointment by its confirmation/appointment id."""
    c = ctx.context
    if (err := _require_patient(c)):
        return err
    try:
        return {"ok": True, **await c.service.cancel(appointment_id, actor=f"patient:{c.patient_id}")}
    except AppointmentNotFound:
        return {"ok": False, "error": "not_found", "message": "I couldn't find that appointment."}


@function_tool
async def reschedule_appointment(ctx: RunContextWrapper[BookingContext], appointment_id: int,
                                 new_slot_id: int) -> dict:
    """Move an existing appointment to a new slot (books the new slot then frees the old — atomically)."""
    c = ctx.context
    if (err := _require_patient(c)):
        return err
    try:
        a = await c.service.reschedule(appointment_id, new_slot_id)
        return {"ok": True, "appointment_id": a.id, "provider": a.provider_name,
                "when": fmt_local(a.start_utc, c.tz)}
    except SlotUnavailable:
        return {"ok": False, "error": "slot_taken", "message": "That new time was just taken."}
    except (AppointmentNotFound, BookingError) as e:
        return {"ok": False, "error": "unavailable", "message": str(e)}


@function_tool
async def join_waitlist(ctx: RunContextWrapper[BookingContext], provider_id: int, priority: int = 0) -> dict:
    """Add the patient to a provider's priority waitlist (higher priority = more clinically urgent)."""
    c = ctx.context
    if (err := _require_patient(c)):
        return err
    wid = await c.service.add_to_waitlist(provider_id, c.patient_id, priority)
    return {"ok": True, "waitlist_id": wid, "priority": priority}


ALL_TOOLS = [identify_patient, list_specialties, list_my_appointments, get_my_care_team, resolve_dates,
             search_availability, suggest_alternatives, hold_slot, book_appointment,
             cancel_appointment, reschedule_appointment, join_waitlist]
