"""Time display: store UTC, show the patient's LOCAL time.

The DB always holds ISO-8601 UTC — the single source of truth. We convert to a target IANA timezone
ONLY at the edge (display / speech), using `zoneinfo`, which applies the correct DST rules for the
date automatically. Never store or compute in local time.

Three timezones to keep straight:
  • UTC            — storage / truth (slots.start_utc)
  • provider tz    — the clinic's local time (providers.timezone)
  • patient tz     — what we SHOW/SAY to the patient (patients.timezone)   ← this module

Run:  python localize.py
"""
from datetime import datetime
from zoneinfo import ZoneInfo

UTC = ZoneInfo("UTC")

# Spoken timezone names for TTS — keyed off the IANA zone (DST-independent, so "Eastern time" covers
# both EST and EDT). We SAY these instead of the %Z abbreviation, which TTS reads as letters ("E-D-T").
_SPOKEN_TZ = {
    "America/New_York": "Eastern time", "America/Chicago": "Central time",
    "America/Denver": "Mountain time",  "America/Phoenix": "Mountain time",
    "America/Los_Angeles": "Pacific time", "America/Anchorage": "Alaska time",
    "Pacific/Honolulu": "Hawaii time", "Europe/London": "UK time",
    "UTC": "Coordinated Universal Time",
}


def to_local(dt_or_iso, tz: str) -> datetime:
    """UTC datetime (from Postgres timestamptz) OR ISO-8601 string → aware datetime in `tz`."""
    dt = dt_or_iso if isinstance(dt_or_iso, datetime) else datetime.fromisoformat(dt_or_iso)
    if dt.tzinfo is None:                     # tolerate a naive value; treat as UTC
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(ZoneInfo(tz))


def fmt_local(dt_or_iso, tz: str) -> str:
    """Voice-friendly local time, spelled out for text-to-speech: full weekday and month, the clock
    time in numerals (TTS reads '9:00 AM' as 'nine AM'), and the timezone as spoken words so it's never
    read as letters. e.g. 'Wednesday, July 8 at 6:00 AM Pacific time'. The zone is looked up from the
    IANA name (DST-independent — 'Eastern time' covers EST/EDT); an unmapped zone falls back to %Z."""
    dt = to_local(dt_or_iso, tz)
    spoken_zone = _SPOKEN_TZ.get(tz) or dt.strftime("%Z")
    base = dt.strftime("%A, %B %d at %I:%M %p").replace(" 0", " ")   # strip leading zeros
    return f"{base} {spoken_zone}"


def local_to_utc(local_naive_iso: str, tz: str) -> str:
    """Inverse — rarely needed here because we act on slot_ids, not parsed local times. Interprets a
    naive 'YYYY-MM-DDTHH:MM' as wall-clock time in `tz` and returns UTC ISO. DST-ambiguous or
    nonexistent wall-clock times (the fall-back/spring-forward hours) should be confirmed with the
    user rather than guessed."""
    dt = datetime.fromisoformat(local_naive_iso).replace(tzinfo=ZoneInfo(tz))
    return dt.astimezone(UTC).replace(microsecond=0).isoformat()


if __name__ == "__main__":
    slot = "2026-07-08T20:00:00+00:00"        # 8:00 PM UTC, stored in the DB
    print(f"DB (UTC): {slot}\n")
    for tz in ["America/New_York", "America/Chicago", "America/Los_Angeles", "Europe/London", "UTC"]:
        print(f"  {tz:20} → {fmt_local(slot, tz)}")
    print(f"\nround-trip: 9:00 AM in LA on that day = "
          f"{local_to_utc('2026-07-08T09:00', 'America/Los_Angeles')} UTC")
