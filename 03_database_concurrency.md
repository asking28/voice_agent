# 03 — Database, Concurrency & Multiple Users ⭐

The core of the whole exercise. The invariant: **a slot is booked by at most one patient — ever, even
when many patients race for it at the same instant.** This doc is the concurrency menu, the
trade-offs, and exactly what the code does. Everything here is proven runnable in
[code/test_concurrency.py](code/test_concurrency.py) (50 threads → exactly 1 booking).

> **The code runs on PostgreSQL** (psycopg3 + a connection pool) — see §11. The concepts below are
> DB-agnostic; where earlier drafts referenced SQLite's `BEGIN IMMEDIATE` (a whole-DB write lock),
> Postgres uses **row-level locking** via the CAS `UPDATE` / `SELECT … FOR UPDATE`.

---

## 1. The bug we're preventing: check-then-act (TOCTOU)

The naive booking is a **read, then a write** — and that gap is a race:

```sql
-- Patient A's request                    -- Patient B's request (concurrent)
SELECT status FROM slots WHERE id=13;      SELECT status FROM slots WHERE id=13;
  → 'available'                              → 'available'      ← both saw available!
UPDATE slots SET status='booked'           UPDATE slots SET status='booked'
  WHERE id=13;                               WHERE id=13;
INSERT appointment (A, 13);                INSERT appointment (B, 13);   ← 💥 DOUBLE-BOOKED
```

Both transactions read "available," both proceed. Two patients, same slot, same doctor, same time.
In healthcare that's a real person showing up to a taken slot. **Every fix below closes that gap.**

---

## 2. Schema decisions that make correctness possible

```
slots(id, provider_id, start_utc, end_utc,
      status,               -- state machine: available → held → booked
      version,              -- optimistic-lock counter, bumped on every change
      held_by, held_until_utc,
      UNIQUE(provider_id, start_utc))   -- no two slots at the same instant for a provider

appointments(id, slot_id, patient_id, status, idempotency_key UNIQUE, ...)
  ── partial unique index ──
  CREATE UNIQUE INDEX uq_active_appt ON appointments(slot_id) WHERE status='booked';
```

Two schema choices doing heavy lifting:
- **`slots.status` is a state machine.** Booking is a *transition* (`available → booked`), which we can make atomic and conditional.
- **Partial unique index** = "at most one *booked* appointment per slot," while still keeping
  `cancelled` rows for audit (a plain `UNIQUE(slot_id)` would wrongly block re-booking a freed slot).
  This is the **hard, database-enforced backstop**: even a buggy service physically cannot create a
  second active booking. *Correctness must not depend on application code being bug-free.*

---

## 3. Concurrency-control strategies (the menu + trade-offs)

### A. Atomic compare-and-swap (what the code uses — the default answer)
Make the check and the act **one statement**. The `WHERE` re-evaluates against the latest committed
row under a row lock, so only one racer's `UPDATE` matches:

```sql
UPDATE slots SET status='booked', version=version+1
WHERE id=13 AND status='available';     -- ← the condition IS the check
-- rowcount == 1  → you won.   rowcount == 0 → someone beat you → SlotUnavailable
```
✅ Simple, one round-trip, no explicit locks to manage, works under Read Committed. **This is the
idiomatic solution** and what [`booking_service.book()`](code/booking_service.py) does.

### B. Optimistic locking (version / CAS with a version column)
Read the row + its `version`; update only if unchanged; retry on conflict:
```sql
UPDATE slots SET status='booked', version=version+1
WHERE id=13 AND version=:version_i_read;   -- rowcount 0 → someone changed it → reload & retry
```
✅ No locks held across think-time; great for **low contention**. ❌ Wasted work + retries under
**high contention** (many racers keep colliding). Best when conflicts are rare.

### C. Pessimistic locking (`SELECT … FOR UPDATE`)
Lock the row up front; others **wait**:
```sql
BEGIN;
SELECT status FROM slots WHERE id=13 FOR UPDATE;   -- others block here
-- ... check, UPDATE, INSERT ...
COMMIT;                                             -- lock releases
```
✅ Simple mental model, no retry loop; good for **high contention** on a known row. ❌ Holds a lock
(watch lock duration, deadlocks, timeouts). *(In Postgres the CAS `UPDATE` already takes the row lock;
`SELECT … FOR UPDATE` is there for explicit pessimistic locking when you want it.)*

### D. Unique constraint / partial unique index (the backstop)
Let the DB enforce it regardless of app logic (§2). Two concurrent inserts → one succeeds, the other
gets a unique-violation you translate to `SlotUnavailable`. ✅ **Unbeatable guarantee**, defense in
depth. Use it *with* A/C, not instead of.

### E. Serializable isolation (+ retry)
Strongest isolation: the DB detects conflicting transactions and aborts one → you retry. ✅ Handles
invariants a single conditional update can't (see write-skew in §4). ❌ More aborts/retries, higher
cost. Reach for it when the invariant spans multiple rows.

### F. Distributed lock (Redis / Redlock) — usually NOT needed here
A cross-process lock (`SET key val NX PX ttl`). **You need this only when the resource isn't a single
DB row** (coordinating an external API, a non-transactional resource). Our invariant *is* a single
row + unique index, so **the database already serializes it — don't add a distributed lock you don't
need** (they bring lock-expiry and correctness caveats; see the Redlock debate). Good thing to say:
*"I wouldn't use a distributed lock here — the DB row lock + unique index already guarantee it."*

| Strategy | Best when | Cost | In this system |
|---|---|---|---|
| **A. Atomic CAS** | general default | tiny | ✅ primary mechanism |
| B. Optimistic + version | low contention | retries if hot | version column present |
| C. Pessimistic `FOR UPDATE` | high contention, known row | holds lock | available; code uses CAS (A) |
| D. Unique index | always (backstop) | ~none | ✅ partial unique index |
| E. Serializable | multi-row invariants | aborts/retries | for write-skew cases |
| F. Distributed lock | non-DB resources | expiry caveats | ❌ not needed |

---

## 4. Transactions & isolation levels (what booking actually needs)

A transaction gives **atomicity** (slot flip + appointment insert succeed or fail together) and
**isolation** (concurrent txns don't corrupt each other). The isolation *level* decides which
anomalies are possible:

| Level | Prevents | Our take |
|---|---|---|
| **Read Committed** (PG default) | dirty reads | **Enough** — because our CAS `UPDATE`/`FOR UPDATE` re-checks + locks the row. The naive *separate* check-then-act still races here. |
| Repeatable Read (snapshot) | + non-repeatable reads | fine; conditional update still the mechanism |
| **Serializable** | + phantoms / **write skew** | needed only for multi-row invariants |

**Why Read Committed suffices for us:** an atomic `UPDATE … WHERE status='available'` doesn't rely on
an earlier read — the DB locks and re-evaluates the row at write time, so the second writer sees
`booked` and matches 0 rows. You do **not** need Serializable for single-row booking.

**When you DO need Serializable — write skew.** Suppose a rule: *"a patient may hold at most 2
appointments."* You `SELECT COUNT(*)=2?` then `INSERT`. Two concurrent requests both read count=1,
both insert → the patient now has 3. No single row conflicts, so row locks don't catch it — that's
**write skew**, and it needs `SERIALIZABLE` (or an explicit lock / a constraint). Great thing to
raise unprompted: *"single-slot booking is fine under Read Committed with a conditional update; a
per-patient count limit is write-skew and needs Serializable or a constraint."*

---

## 5. State machine: transitions, events & triggers

A slot's `status` is a **state machine**, and every booking operation is a *guarded transition* on it
— which is exactly what lets each one be an atomic compare-and-swap. Here's the whole machine: states,
the **event** (code path) that drives each edge, its **guard**, and the real-world **trigger**.

### Slot state machine

```
                          expires · TTL   (held_until_utc < now, lazy reclaim)
                   ┌───────────────────────────────────────────────┐
                   ▼                                                 │
 [generated] ──▶ AVAILABLE ──hold()──▶  HELD  ──book() [held_by=me]──▶ BOOKED
                   │   ▲                  ↺ hold() (same holder = extend)   │
   book() (direct) │   └────────────────── cancel() ─────────────────────┘
                   └──────────────────────▶ BOOKED
```

```mermaid
stateDiagram-v2
    [*] --> Available: generation job
    Available --> Held: hold()
    Available --> Booked: book() (direct)
    Held --> Booked: book() (held_by = me)
    Held --> Available: TTL expiry (lazy)
    Held --> Held: hold() (extend)
    Booked --> Available: cancel()
```

| From → To | Event (code) | Guard (the CAS condition) | Real-world trigger |
|---|---|---|---|
| ∅ → available | generation job | `UNIQUE(provider_id,start_utc)` | nightly job materializes slots from provider schedules |
| available → held | `hold()` | `status='available'` (or an expired hold) | agent reserves a slot the patient is seriously weighing |
| available → booked | `book()` | `status='available'` | patient confirms a slot **directly** (no hold) |
| held → booked | `book()` | `held_by = me` | holder confirms within the TTL |
| held → available | **TTL expiry** (lazy) | `held_until_utc < now` | patient didn't confirm in time (hung up / too slow) |
| held → held | `hold()` | `held_by = me` | holder **extends** the hold |
| booked → available | `cancel()` | appointment `booked → cancelled` | patient cancels, or a reschedule frees the old slot |

### What triggers book / hold / cancel

- **`hold()`** — *the patient hasn't committed, but you don't want to lose the slot during confirmation.* Fired when the agent reads details back, an **eligibility/insurance check** runs mid-flow, a popular slot might vanish during the call, or a freed slot is **offered to a waitlisted patient** (offer carries a TTL so it falls through to the next person if unanswered).
- **`book()`** — *the patient commits.* Fired by an explicit confirmation ("yes, book it"), by **confirming an existing hold**, or by a waitlisted patient **accepting an offer**.
- **`cancel()`** — *an existing booking is released.* Fired by the patient asking to cancel, by the **first half of a reschedule** (free the old slot), or by a **system/clinic action** (closure, provider out sick).

### Why the hold state works (the reserve pattern)

Real systems (OpenTable, Ticketmaster) don't book instantly — they **hold** with a TTL while the user
confirms, so the slot isn't lost mid-conversation but also isn't frozen forever.
- **Why not a DB lock:** a lock lives inside one transaction (microseconds) and can't survive across requests or human think-time — a *soft* hold (a `status` + a timestamp) can.
- **Lazy reclaim — no cleanup job:** booking/search treat `status='held' AND held_until_utc < now` as available, so an abandoned hold auto-reclaims. Confirming your *own* hold is allowed (`held_by=me`); confirming someone else's live hold is `SlotUnavailable`.
- **One hold per patient (no hoarding):** a new `hold()` **atomically releases the patient's other holds first** (newest-wins), backstopped by a partial unique index `one_hold_per_patient ON slots(held_by) WHERE status='held'`. It's the §4 write-skew case — the *unconditional* release makes it race-safe with no count check (an agent must not silently reserve five slots). Proven in `test_concurrency.py::test_one_hold_per_patient`.

| Mechanism | Timescale | Scope |
|---|---|---|
| DB row lock | microseconds | inside one transaction |
| **Hold** | **seconds–minutes** | across requests, survives disconnect |
| Booking | permanent | until cancel |

### Appointment lifecycle (the booking record)

The *appointment* has its own state machine — and rows are **kept for audit, never deleted**:

```
 book() ──▶ BOOKED ──┬── cancel() ───────▶ CANCELLED    (frees the slot)
                     ├── reschedule() ───▶ BOOKED        (moves slot_id; frees the old slot)
                     ├── visit attended ─▶ COMPLETED
                     └── patient missed ─▶ NOSHOW
```
A slot is freed **only** by `cancel()` / `reschedule()`. `completed` / `noshow` don't free it — the
time has already passed, so the slot stays historically `booked`.

---

## 6. Idempotency (retry-safety — critical for voice)

Networks retry; **voice calls drop and re-dial.** Without protection, a retried "book" double-books.
Fix: the client sends an **`idempotency_key`** (a UUID per intent). The service records it; a repeat
with the same key **returns the original appointment** instead of booking again.

```
book(slot=13, key="abc") → creates appointment #1
book(slot=13, key="abc") → returns appointment #1 (replayed=True), no new booking
```
Proven in [`test_concurrency.py::test_idempotent_retry`](code/test_concurrency.py) — 20 identical
requests → 1 appointment. This pairs with at-least-once event delivery (reminders/EHR consumers must
be idempotent too).

---

## 7. Multiple users at scale

- **Stateless app servers → the DB resolves concurrency, not app memory.** Any server handles any request; correctness lives in the row lock + unique index, so horizontal scaling is safe. Never keep "is this slot free?" in process RAM.
- **Contention is per-slot.** Row-level locks mean only patients racing for the *same* slot serialize (milliseconds); everyone booking *different* slots runs in parallel. This is why materialized slots + row locks scale well.
- **Hot slots** ("Monday 9am"): the losers get an instant `SlotUnavailable` and are offered alternatives — no pileup. If a single slot is a true thundering herd, the hold pattern + a small FIFO queue smooths it and makes ordering fair.
- **Connection pools:** each request borrows a pooled connection; size the pool to the DB's limits. The code uses a psycopg3 `ConnectionPool` (`db.get_pool()`).
- **Read/write split:** availability reads scale on cache + replicas; only the low-volume booking write hits the primary (see [02](02_system_design.md)).

---

## 8. Failure modes (what breaks, and the answer)

| Failure | Risk | Mitigation |
|---|---|---|
| Retry / double-submit | double-booking | **idempotency key** |
| Crash mid-transaction | partial write | **transaction** rolls back atomically; nothing half-committed |
| Crash after hold, before confirm | orphaned held slot | **TTL** → auto-reclaimed |
| Booking committed, reminder/EHR failed | inconsistent side-effects | side-effects **async + idempotent**, retried off the critical path |
| App-logic race bug | double-booking | **partial unique index** rejects it at the DB |
| Clock skew across servers | wrong hold expiry | hold TTLs from the **DB clock**, not app clocks |
| EHR booked the slot too | conflict | reconciliation + treat one system as source of truth ([02](02_system_design.md)) |

---

## 9. Time zones & DST (a whole bug class)

**Store UTC everywhere; convert to local only at the edge (display / speech).** The DB holds UTC
`timestamptz` in every timestamp — the single source of truth.

**Three timezones to keep straight:**
- **UTC** — storage / truth (`slots.start_utc`)
- **Provider tz** — the clinic's local time (`providers.timezone`)
- **Patient tz** — what you SHOW/SAY to the patient (`patients.timezone`)

**Displaying a slot in the patient's local time** (`code/localize.py`): convert the stored UTC to the
patient's IANA zone with `zoneinfo`, which applies the **correct DST rules for that date
automatically** — that's why you convert with a tz *database*, not a fixed offset. Always **spell out
the zone**, since in telehealth the patient and clinic may differ:

```
DB (one value):  2026-07-08T13:00:00+00:00        (UTC)
New York patient → "Wed, Jul 8 at 9:00 AM EDT"
LA patient       → "Wed, Jul 8 at 6:00 AM PDT"    ← same slot, different display
```

**Act on ids/UTC, display in local.** The agent references a real `slot_id` from search — never a
parsed free-form local time — so you avoid the error-prone "parse '9am' → which UTC?" step. If you
*must* parse local input, DST-ambiguous or nonexistent wall-clock times (the spring-forward /
fall-back hours occur twice or never) should be **confirmed with the user, not guessed.** Never do
arithmetic in local time.

`code/localize.py` provides `fmt_local(iso_utc, tz)` (display) and `local_to_utc()` (the rare
inverse); `tools.py` shows every time in the patient's zone; `db.py` seeds patients in NY / LA / Chicago.

---

## 10. Waitlist + priority (the "client priority" take-home angle)

When desired times are full, patients join a **priority waitlist**. On a cancellation, the freed slot
is offered to the **highest-priority, earliest-queued** waiter:

```sql
SELECT * FROM waitlist WHERE provider_id=? AND status='waiting'
ORDER BY priority DESC, created_utc ASC LIMIT 1;   -- priority first, then FIFO fairness
```
Priority encodes clinical urgency ("client priority"). What the code does: on cancel, the freed slot
is **held for the offered patient** (offer TTL) via the same CAS/held path — so a random racer can't
grab it before they respond, and if they don't, the hold **expires and falls through** to the next
waiter (lazy reclaim, no cleanup job). Design points to raise: **priority + FIFO tie-break**
(fairness), the **offer TTL**, and that the offer rides the **same atomic booking path** so it can't
double-book either. See `cancel()` (waitlist-hold handoff) and `add_to_waitlist()` in the code.

---

## 11. On PostgreSQL (and how it improved on the SQLite prototype)

**The code now runs end-to-end on PostgreSQL** (psycopg3 + a connection pool). An earlier draft used
SQLite; the migration touched only the data layer (`db.py`, `schema.sql`, and the query dialect in
`booking_service.py`) — the *algorithm* (compare-and-swap + partial unique index + idempotency) is
identical. What changed is **lock granularity, and therefore parallelism**:

| Earlier (SQLite prototype) | Now (PostgreSQL) |
|---|---|
| `BEGIN IMMEDIATE` = **whole-DB** write lock (single writer) | the CAS `UPDATE` takes a **row lock** on just that slot (or `SELECT … FOR UPDATE`) |
| different-slot bookings **serialize** (queue) | different-slot bookings run **in parallel** |
| `busy_timeout` (wait for the DB lock) | `lock_timeout` / `statement_timeout` |
| WAL (readers don't block the writer) | MVCC (default) |
| atomic `UPDATE … WHERE status='available'` | **identical** |
| partial unique index | **identical syntax** |
| `SELECT last_insert_rowid()` | `INSERT … RETURNING id` |
| times as ISO-8601 `TEXT` | native `timestamptz` (+ server-side `now()` for hold expiry → no clock skew) |

**Why the row-level locking matters:** only patients racing for the *same* slot contend (on that one
row); everyone booking *different* slots proceeds concurrently — that's what makes it scale. Correctness
was already guaranteed by the CAS + unique index (proven under a 50-thread race); Postgres adds the
**write parallelism** and production-grade durability. See `db.py` (the pool) and §7's failure table
(hold expiry now uses the DB clock via `now()`).

---

## 12. Interview talk track

1. **Name the bug:** "Booking is check-then-act — a TOCTOU race that double-books under concurrency."
2. **Give the default fix:** "Atomic compare-and-swap: `UPDATE … WHERE status='available'`, check rowcount. One statement, works under Read Committed."
3. **Add the backstop:** "Partial unique index on `(slot_id) WHERE status='booked'` so the DB rejects a double-booking even if my code has a bug."
4. **Retry-safety:** "Idempotency keys — voice calls drop and re-dial; a retried book returns the original."
5. **Show range:** optimistic vs pessimistic vs serializable, and *when* each; write-skew needs Serializable; distributed locks aren't needed when the invariant is one DB row.
6. **Scale:** "Row-level locks mean only same-slot racers serialize; reads scale on cache + replicas."
7. **Prove it:** "I have a 50-thread test that asserts exactly one booking." → run [code/test_concurrency.py](code/test_concurrency.py).
