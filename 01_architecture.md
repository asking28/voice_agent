# 01 — Architecture

The design principle in one line: **the LLM handles language; a deterministic service handles
truth.** The agent understands the patient and decides *what* to do; the BookingService decides
whether it's *allowed* and makes it happen atomically. Keep those separate and the system is both
natural to talk to and impossible to corrupt.

## Layered architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  CONVERSATION LAYER                                                           │
│  voice (STT → LLM → TTS, see ../starter)  OR  text/chat                       │
│  • transcribes, speaks, turn-taking, barge-in                                 │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                 │ natural language
┌───────────────────────────────▼─────────────────────────────────────────────┐
│  AGENT / ORCHESTRATION   (agent.py)                                           │
│  • system prompt: booking-only, non-diagnostic, escalate clinical            │
│  • decides which TOOL to call; keeps conversation state                       │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                 │ structured tool calls  (the ONLY way to act)
┌───────────────────────────────▼─────────────────────────────────────────────┐
│  TOOL LAYER   (tools.py)   ← the safety & validation boundary                 │
│  search_availability · book · cancel · reschedule · add_to_waitlist          │
│  • validates args, injects the authenticated patient, formats results         │
│  • LLM may NEVER run arbitrary SQL — only these audited functions             │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                 │ typed calls
┌───────────────────────────────▼─────────────────────────────────────────────┐
│  BOOKING SERVICE   (booking_service.py)   ← owns all invariants               │
│  • business rules • transactions • CONCURRENCY CONTROL • idempotency • audit  │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                 │ SQL (transactions)
┌───────────────────────────────▼─────────────────────────────────────────────┐
│  DATA LAYER   (schema.sql)   ← source of truth, enforces the hard invariant   │
│  patients · providers · slots · appointments · waitlist · audit_log           │
│  partial unique index on appointments(slot_id) WHERE status='booked'          │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                 │ events
        ┌────────────────────────┼────────────────────────┐
        ▼                        ▼                        ▼
   Notifications           Waitlist engine          EHR / FHIR sync
   (SMS/call reminders)    (priority offers on      (Slot/Appointment →
                            cancellation)            Epic/Cerner)
```

## Component responsibilities

| Layer | Owns | Must NOT |
|---|---|---|
| **Conversation** | audio ↔ text, turn-taking, empathy | know booking rules |
| **Agent** | intent → tool choice, dialogue, staying in scope | touch the DB, invent confirmations |
| **Tools** | arg validation, auth (which patient), shaping results, audit-per-call | contain business rules |
| **Service** | invariants, transactions, **concurrency**, idempotency, waitlist | expose raw rows |
| **Data** | durable truth, referential integrity, the hard uniqueness guarantee | trust the app to be bug-free |

## Request flow — booking an appointment

```
Patient: "Book me a cardiologist this week."
  Agent → search_availability(specialty="Cardiology")        → [slots]
  Agent: "Dr. Lee has Wed 1:00pm or 1:30pm — which?"
Patient: "The first one."
  Agent → book_appointment(slot_id=13, idempotency_key=UUID)
            └─ Service.book():  BEGIN (transaction; CAS takes the row lock)
                                idempotency check (retry? → return original)
                                CAS: UPDATE slots SET status='booked' WHERE id=13 AND status='available'
                                     rowcount==1 ? proceed : SlotUnavailable   (row-level lock)
                                INSERT appointment  (partial unique index = backstop)
                                audit; COMMIT
  Agent: "You're booked with Dr. Lee, Wed 1:00pm. Confirmation #1."
  → emit event → send reminder, sync to EHR
```

## Key design principles

1. **The LLM never touches truth-critical state directly.** It calls typed, audited **tools**. A booking agent that could emit arbitrary SQL is a security and safety disaster; tools are the allow-list of what it can do.
2. **The service owns invariants, not the agent or the DB alone.** Business rules live in one place; the DB provides a *hard* backstop (unique index) so correctness never depends on the app being bug-free.
3. **The database is the single source of truth.** No booking state in the LLM's memory or app RAM — those are caches. This is what makes horizontal scaling and crash-recovery tractable (see [02](02_system_design.md)).
4. **Every mutation is idempotent and audited.** Voice calls drop; networks retry. An `idempotency_key` makes "book" safe to repeat, and an append-only `audit_log` records every state change (healthcare compliance).
5. **Separation of NLU from booking logic.** Swap the agent (Agents SDK, `agent.py`) or add a voice front-end without touching the service. The hard engineering is independently testable from the model.
6. **Non-diagnostic scope, enforced.** The agent books; it does not advise. Clinical questions → nurse; emergencies → 911 + escalate. Same Hippocratic posture as the voice agent.

## Why agentic tools vs. a fixed IVR/flow?

| | Agent + tools | Fixed IVR / decision tree |
|---|---|---|
| Natural language ("next Tuesday afternoon, but not Dr. Lee") | ✅ handles it | ❌ rigid menus |
| Guardrails / determinism | needs explicit tool boundaries + validation | ✅ inherently constrained |
| Maintenance | prompt + tools | brittle branching |

**Answer for the interview:** agent for the *conversation* (flexibility, empathy), deterministic
tools + service for the *actions* (safety, correctness). You get both — the flexible front-end can't
do anything the tool layer doesn't explicitly allow.

## Agent implementation: OpenAI Agents SDK (Hippocratic-style orchestrator)

The agent layer is split into **[`code/tools.py`](code/tools.py)** (the `@function_tool`s) and
**[`code/agent.py`](code/agent.py)** (the orchestrator agent), on the **OpenAI Agents SDK**, built in
the same **orchestrator** style as Hippocratic's `agent_service`:

| Hippocratic `agent_service` | This booking agent |
|---|---|
| orchestrator agent | **Scheduling Coordinator** |
| per-source `query_<name>` `@function_tool`s | `search_availability` · `book_appointment` · `cancel_appointment` · `reschedule_appointment` · `join_waitlist` |
| `synthesize_sources` | orchestrator synthesizes the final confirmation from tool results |
| decoupled on-demand `suggest_followups` (no auto-pipeline) | `suggest_alternatives` — called only when a slot is taken |
| — *(healthcare addition)* | **nurse-escalation handoff** + **emergency input guardrail** |

- **Function tools** = the tool layer: each an `@function_tool` (type hints + docstring → auto JSON schema). They read the authenticated patient + tz from a shared **`RunContextWrapper[BookingContext]`** — the LLM supplies `slot_id`/`reason`, the *context* supplies `patient_id`, so the model can't book for someone else (**the auth boundary, preserved**).
- **Orchestrator `Agent`** = the agent layer: coordinates tools, hands off to the **Nurse Escalation** agent for clinical questions.
- **Emergency guardrail** = an `input_guardrail` that trips on emergency language *before the model runs* — a hard, deterministic stop (never let the LLM decide whether chest pain is urgent).
- **Service / DB / concurrency = unchanged.** Swapping the hand-rolled loop for the SDK touched **zero lines** of `booking_service.py` — the whole point of the clean split.
- **Conversation state = a Session keyed by a conversation id**, *not* fields on the agent. The orchestrator is a stateless singleton (shared across all callers); `skill.make_session(id)` builds a persistent **SQLite** session (full history), so each turn passes only the new user message — no manual threading. Swap SQLite for a Redis/Postgres `Session` in prod; a dropped voice call resumes by id on any worker. *(Two context-bounding shortcuts are unsafe here and were removed: OpenAI **compaction** needs `previous_response_id` — forbidden on Zero-Data-Retention orgs; naive item-count **truncation** can split a tool-call/output pair → the Responses API 400s. Bounding a long conversation needs pair-aware trimming.)*

Needs `pip install openai-agents` + `OPENAI_API_KEY`. (Verify SDK import paths against your installed version.)

## Where the code lives
Conversation → [`../starter`](../starter) (voice) · Agent → [`code/agent.py`](code/agent.py) · Tools →
[`code/tools.py`](code/tools.py) · Service → [`code/booking_service.py`](code/booking_service.py) ·
Data → [`code/schema.sql`](code/schema.sql).
