"""Deterministic date/time resolver for the scheduling agent.

Turns a natural-language date phrase — 'today', 'this week', 'next Tuesday afternoon', 'July 20',
'between Jul 7 and Jul 20' — into a concrete **UTC window**, grounded in the CURRENT time and the
patient's timezone. An LLM doesn't reliably know "now" or do calendar math, so we don't let it: this
tool computes the window deterministically (see tools.resolve_dates). Best-effort NL coverage; a
production system might use a dedicated NLP-date service, but the same tool contract holds.

Run:  python daterange.py     (self-test with a fixed 'now')
"""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dateutil import parser as dtparser
from dateutil.relativedelta import relativedelta, MO, TU, WE, TH, FR, SA, SU

_UTC = ZoneInfo("UTC")
_WD = {"monday": MO, "mon": MO, "tuesday": TU, "tue": TU, "wednesday": WE, "wed": WE,
       "thursday": TH, "thu": TH, "friday": FR, "fri": FR, "saturday": SA, "sat": SA,
       "sunday": SU, "sun": SU}
_TOD = {"morning": (8, 12), "afternoon": (12, 17), "evening": (17, 21), "tonight": (17, 22), "night": (17, 22)}
_HORIZON_DAYS = 14                 # default look-ahead when the phrase is vague/unparseable


def resolve(expression: str, tz: str, now: datetime = None) -> dict:
    """Return {start_utc, end_utc, resolved, now_local} for `expression` in timezone `tz`."""
    z = ZoneInfo(tz)
    now = now.astimezone(z) if now else datetime.now(z)
    e = (expression or "").lower().strip()

    def midnight(d):
        return datetime(d.year, d.month, d.day, tzinfo=z)

    def day(d):
        s = midnight(d)
        return s, s + timedelta(days=1)

    tod = next((k for k in _TOD if k in e), None)      # morning/afternoon/evening modifier

    def tod_apply(start, end):
        if tod:
            h0, h1 = _TOD[tod]
            return start.replace(hour=h0, minute=0), start.replace(hour=h1, minute=0)
        return start, end

    def out(start, end, label):
        return {"start_utc": start.astimezone(_UTC).isoformat(),
                "end_utc": end.astimezone(_UTC).isoformat(),
                "resolved": label,
                "now_local": now.strftime("%A, %Y-%m-%d %H:%M %Z")}

    # explicit range: "between A and B", "A to B", "A through B", "A - B" (not the week/weekend words)
    if not any(k in e for k in ("this week", "next week", "weekend")):
        m = re.search(r"(?:between\s+)?(.+?)\s+(?:to|through|until|till|and|-|–|—)\s+(.+)", e)
        if m:
            a, b = _parse_one(m.group(1), now, z), _parse_one(m.group(2), now, z)
            if a and b:
                s, en = tod_apply(midnight(a), midnight(b) + timedelta(days=1))
                return out(s, en, f"{a:%Y-%m-%d} through {b:%Y-%m-%d}")

    if e in ("", "any", "anytime", "asap", "soon", "whenever", "next available"):
        return out(now, now + timedelta(days=_HORIZON_DAYS), f"next {_HORIZON_DAYS} days")
    if "today" in e or "tonight" in e:
        s, en = day(now)
        return out(*tod_apply(max(s, now), en), "today")
    if "tomorrow" in e:
        return out(*tod_apply(*day(now + timedelta(days=1))), "tomorrow")
    if "this weekend" in e or e == "weekend":
        sat = midnight(now + relativedelta(weekday=SA(+1)))
        return out(*tod_apply(sat, sat + timedelta(days=2)), "this weekend")
    if "next week" in e:
        nxt = now + relativedelta(weekday=MO(+1))
        mon = midnight(nxt if nxt.date() > now.date() else nxt + timedelta(days=7))
        return out(*tod_apply(mon, mon + timedelta(days=7)), "next week")
    if "this week" in e or e == "week":
        sun = midnight(now + relativedelta(weekday=SU(+1)))
        return out(*tod_apply(now, sun + timedelta(days=1)), "the rest of this week")
    m = re.search(r"(?:next|coming|in|within)\s+(\d+)\s+day", e) or re.search(r"\b(\d+)\s+day", e)
    if m:
        n = int(m.group(1))
        return out(now, now + timedelta(days=n), f"next {n} days")
    for name, wd in _WD.items():                       # a weekday name → next occurrence
        if re.search(rf"\b{name}\b", e):
            target = now + relativedelta(weekday=wd(+1))
            if "next" in e or target.date() == now.date():
                target = target + timedelta(days=7)
            return out(*tod_apply(*day(target)), target.strftime("%A %Y-%m-%d"))

    d = _parse_one(e, now, z)                           # explicit date ("July 20", "7/20", ISO)
    if d:
        return out(*tod_apply(*day(d)), d.strftime("%Y-%m-%d"))

    return out(now, now + timedelta(days=_HORIZON_DAYS),
               f"couldn't parse {expression!r}; defaulting to the next {_HORIZON_DAYS} days")


def _parse_one(text: str, now: datetime, z: ZoneInfo):
    """Parse one date-ish token via dateutil, anchored to `now` so missing year/day fill sensibly."""
    try:
        dt = dtparser.parse(text, fuzzy=True, default=now)
    except (ValueError, OverflowError, TypeError):
        return None
    return dt.astimezone(z) if dt.tzinfo else dt.replace(tzinfo=z)


if __name__ == "__main__":
    now = datetime(2026, 7, 7, 9, 0, tzinfo=ZoneInfo("America/New_York"))   # a fixed Tuesday
    print(f"(now = {now:%A %Y-%m-%d %H:%M %Z}, tz America/New_York)\n")
    for phrase in ["today", "tomorrow", "this week", "next week", "next Tuesday",
                   "friday afternoon", "between July 7 and July 20", "July 20", "in 3 days", "gibberish"]:
        r = resolve(phrase, "America/New_York", now=now)
        print(f"  {phrase:32} → {r['resolved']:22} [{r['start_utc']} .. {r['end_utc']}]")
