# 02 — System Design

Everything in [01](01_architecture.md) was the logical design. This is how it runs for **many
providers and many concurrent patients** — APIs, scaling, the read/write split, integration, and
failure handling. The framing that wins: **availability lookups are read-heavy and cacheable; booking
is a write that must be strongly consistent.** Design those two paths differently.

## Requirements

**Functional:** search availability (by specialty / provider / time), book, reschedule, cancel,
hold-to-confirm, waitlist with priority, reminders, sync to the EHR.
**Non-functional:**
- **Correctness (hard):** never double-book. Strong consistency on the write path.
- **Availability:** scheduling can't be down; degrade reads before writes.
- **Latency:** availability search fast (<~200ms); booking is a short transaction.
- **Scale:** many clinics × providers × patients; bursty (a reminder blast → everyone calls back).
- **Compliance:** PHI (HIPAA), full audit trail.

## Back-of-envelope (why the read/write split matters)

Say 5,000 providers × ~16 slots/day ≈ 80k new slots/day. Bookings maybe ~50k/day ≈ **<1 write/sec
average**, bursting to maybe 100s/sec after a reminder campaign. But *availability searches* — every
patient browsing, every agent turn — are easily **100–1000× the write rate**. So: **writes are low
volume but must be perfectly consistent; reads are high volume and tolerate slight staleness.** That
asymmetry drives the whole design.

## Component view

```
        patients (voice / app / web)
                  │
            ┌─────▼─────┐   stateless, autoscaled
            │  API / LB  │   (agent + tools run here or as a separate agent service)
            └─────┬─────┘
        ┌─────────┼──────────────────────────────┐
   read │         │ write                          │ async
        ▼         ▼                                ▼
 ┌────────────┐  ┌──────────────┐          ┌───────────────┐
 │ Availability│  │   Booking    │          │  Event bus /  │
 │  read cache │  │   service    │──emit──▶ │  queue (SQS/  │
 │  (Redis)    │  │ (txn, CAS)   │          │  Kafka)       │
 └─────┬───────┘  └──────┬───────┘          └───┬───────┬───┘
       │ miss            │ strong                │       │
       ▼                 ▼  consistency          ▼       ▼
 ┌───────────────────────────────┐        Reminders   EHR/FHIR sync
 │  Postgres primary  ─── replicas│        (SMS/call)  (Slot/Appointment
 │  (source of truth)  (read-only)│                     → Epic/Cerner)
 └───────────────────────────────┘
```

## API / tool contracts

The agent's tools ARE the API (also expose them as REST for apps):

| Op | Method | Notes |
|---|---|---|
| `GET /availability?specialty&provider&from&to` | read | served from cache; may be seconds stale |
| `POST /holds {slot_id}` | write | optional; TTL reservation, returns hold token |
| `POST /appointments {slot_id, Idempotency-Key}` | write | **strongly consistent**; idempotent (header) |
| `DELETE /appointments/{id}` | write | frees slot, triggers waitlist offer |
| `PUT /appointments/{id} {new_slot_id}` | write | atomic move |

**Idempotency-Key** on every write (like Stripe). A dropped voice call that retries `POST
/appointments` with the same key returns the original booking — no double-book.

## The two paths, designed differently

### Read path (availability) — optimize for throughput
- **Cache** availability per (provider, day) in Redis; invalidate on any booking/cancel for that provider. Stale-by-seconds is fine — the *booking* call re-checks under a lock, so a patient who clicks a just-taken slot simply gets "just taken, here are others."
- **Read replicas** for cache misses and analytics. Reads never hit the primary's write path.
- This is why a slightly-stale search is acceptable: **the write path is the source of correctness, not the read path.**

### Write path (booking) — optimize for correctness
- Goes to the **primary**, in a short transaction with the compare-and-swap + partial unique index (see [03](03_database_concurrency.md)). Strong consistency, no exceptions.
- Stateless app servers → the DB (or Redis, for cross-server locks) is where concurrency is resolved, not app memory. Any server can handle any request.
- **Hot-slot contention** ("everyone wants Monday 9am"): the row-level lock on that one slot serializes just those racers (milliseconds); other slots proceed in parallel. If a single slot is truly a thundering herd, the **hold** pattern + a short queue smooths it.

## Slot generation: materialize vs. compute

| | Materialized slots (this impl) | Computed on the fly (rules + exceptions) |
|---|---|---|
| Model | one row per bookable slot | availability *rules* + booked exceptions |
| Booking | trivial: flip a row's status | must derive free slots each query |
| Storage | more rows | compact |
| Best when | discrete fixed slots (clinics) | continuous/complex calendars |

Clinics book discrete slots, so **materialized** is simpler and makes the concurrency story clean
(you lock a row). Generate slots ahead (a nightly job from provider schedules).

## Async side-effects (don't block the booking)

Booking commits, then **emits an event**; reminders, EHR sync, and waitlist notifications happen
off the critical path via a queue. Keep the transaction tiny (just the slot + appointment); never do
a slow SMS/API call inside it. Consumers are idempotent (at-least-once delivery).

## EHR / FHIR integration (your Epic/Elation background)

Map to **FHIR `Slot`** (status `free`/`busy`) and **`Appointment`** (`proposed`/`booked`/`cancelled`).
The key question: **who owns the schedule?**
- **We're the source of truth**, push to the EHR → simplest consistency, EHR is a mirror.
- **EHR owns it**, we're a client → must reconcile (their slot got booked in Epic while we held it). Then you need conflict handling + periodic reconciliation, and the CAS/idempotency matters *more*, not less.
Either way, the booking transaction stays local and authoritative; EHR sync is async + reconciled.

## Reliability, time, security

- **Availability:** multi-AZ primary with failover + replicas; the write path can briefly pause, but must never *lose* or *duplicate* a booking (idempotency covers retries during failover).
- **Time zones / DST:** store **UTC everywhere**, convert only at display; be explicit about provider-local time and DST transitions (a whole class of scheduling bugs). The code stores ISO-8601 UTC.
- **PHI / HIPAA:** encrypt in transit + at rest, least-privilege, BAAs with vendors, no PHI in logs, and the append-only `audit_log`.
- **Observability:** booking success/failure rate, `SlotUnavailable` (contention) rate, write p95, cache hit rate, queue lag, reconciliation drift.

## Scaling summary (the soundbite)

> "Stateless app servers autoscale behind a load balancer. Availability is read-heavy → Redis cache
> + read replicas, staleness tolerated because booking re-checks under a lock. Booking is low-volume
> but must be exactly-once → primary Postgres, short transaction, compare-and-swap + partial unique
> index + idempotency keys. Side-effects (reminders, EHR sync) go async through a queue. Contention
> is per-slot row locks, so only racers for the *same* slot serialize."
