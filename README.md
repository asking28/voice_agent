# Appointment Booking Agent — Design & Implementation

A patient-facing AI agent that **books, reschedules, and cancels medical appointments** over a
concurrent, multi-user backend — with the one invariant that must never break: **a slot is booked by
at most one patient.**

> **Why this exercise for Hippocratic:** appointment scheduling is one of their advertised
> patient-facing use cases, and a reported engineering-loop take-home was literally *"design an agent
> call-scheduling tool accounting for client priority."* The system-design meat here — **concurrency,
> multiple users, no double-booking** — is exactly what they'd probe. This folder covers architecture,
> system design, the database/concurrency core, and end-to-end evaluation, with **runnable code**.

## The four focus areas → where they live

| Focus | Doc |
|---|---|
| **1. Architecture** (agent + tools + service + data) | [01_architecture.md](01_architecture.md) |
| **2. System design** (APIs, scale, components, data flow) | [02_system_design.md](02_system_design.md) |
| **3. Database, concurrency, multiple users** ⭐ the core | [03_database_concurrency.md](03_database_concurrency.md) |
| **4. End-to-end evaluation** | [04_evaluation.md](04_evaluation.md) |
| **Hardening: hallucination checks + observability** | [05_hallucination_and_observability.md](05_hallucination_and_observability.md) |
| **Voice: STT & TTS** (how speech attaches to the agent) | [06_voice_and_stt_tts.md](06_voice_and_stt_tts.md) |
| **Runnable code** | [code/](code/) — `createdb hippocratic_ai` (or docker), then `python cli.py {init,demo,test,chat}`; modules incl. `test_concurrency.py` · `agent.py` (Agents SDK) |

## 60-second orientation

- **Shape:** a conversational agent (LLM + function-calling **tools**) sits in front of a **BookingService**, which owns all business logic and concurrency control over a relational DB. The LLM never touches SQL — it acts only through audited tools. (Add the voice pipeline from [`../starter`](../starter) for a phone-based version — the booking backend is identical; see [06_voice_and_stt_tts.md](06_voice_and_stt_tts.md) for how STT/TTS attach to this agent.)
- **The hard part** isn't the LLM — it's guaranteeing **no double-booking** when many patients hit the same popular slot at once, and staying correct through retries, cancellations, holds, and crashes.
- **How it's guaranteed** (three layers): an atomic compare-and-swap `UPDATE … WHERE status='available'` inside a transaction, backed by a **partial unique index**, plus **idempotency keys** for retry-safety. Proven under a 50-thread race in [code/test_concurrency.py](code/test_concurrency.py).

## Try it now (PostgreSQL)

```bash
cd code
pip install -r requirements.txt
createdb hippocratic_ai                 # local Postgres  (or: docker compose up -d)

python cli.py init          # create schema + tables + seed
python cli.py demo          # search → book → race lost → cancel → waitlist-hold → audit
python cli.py test          # 12 correctness checks + the concurrency suite (50-thread race)
python cli.py chat          # interactive agent (needs OPENAI_API_KEY)
```

## The one-liner for the interview

> "The agent is the easy part — it's an LLM with booking tools. The system is a **concurrency
> problem**: many patients racing for the same slot. I guarantee at-most-one-booking with an atomic
> compare-and-swap in a transaction, a partial unique index as a hard backstop, and idempotency keys
> so dropped calls can't double-book — then I prove it with a thread-stampede test."

## Stack note

Runs **end-to-end on PostgreSQL** (psycopg3 + a connection pool) with true row-level locking, so the
concurrency test is real and the guarantees are production-grade. The agent is the **OpenAI Agents
SDK** (`agent.py` orchestrator + `tools.py` function tools). Maps directly to a FastAPI service (+ Redis
for availability caching) and to **FHIR `Slot`/`Appointment`** resources for EHR integration
(Epic/Cerner scheduling). See [02_system_design.md](02_system_design.md).
