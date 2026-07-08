# Appointment Agent — Code (PostgreSQL)

A runnable appointment-booking system on **PostgreSQL** (psycopg3 + a connection pool), with the
no-double-booking guarantee proven under a real thread race, plus an OpenAI Agents SDK agent.

## Setup

```bash
uv sync                                # create .venv + install deps  (or: pip install -r requirements.txt)

# Postgres — pick ONE:
#  (a) local (Homebrew/native) — DATABASE_URL defaults to this:
createdb hippocratic_ai
#  (b) Docker (host port 5433, won't clash with a local Postgres):
docker compose up -d && export DATABASE_URL=postgresql://appt:appt@localhost:5433/hippocratic_ai

uv run python cli.py init              # create schema + tables + demo seed
```
`DATABASE_URL` defaults to `postgresql://localhost:5432/hippocratic_ai`; override it to point elsewhere.

## Run — the CLI

> Prefix with `uv run` (or `source .venv/bin/activate` once, then drop it).

```bash
uv run python cli.py init          # create schema + tables (+ demo seed)
uv run python cli.py demo          # search → book → race lost → cancel → waitlist-hold → audit (no LLM)
uv run python cli.py test          # 12 correctness checks + the concurrency suite
uv run python cli.py chat          # interactive agent (needs OPENAI_API_KEY);  --patient N · --conversation-id ID · --fresh
                                   #   history via a Session keyed by the id (persistent SQLite, full history)
```

Or run the modules directly:
```bash
python test_concurrency.py  # 50 threads → 1 booking (row-level locks); idempotency; one-hold
python eval.py              # functional + concurrency + throughput/latency
python grounding.py         # deterministic hallucination / grounding check
python judge.py             # LLM-as-judge faithfulness (real w/ key, else mock)
python observability.py     # structured logs + metrics + the double-booking invariant guardrail
python agent.py             # the agent as a scripted conversation (needs OPENAI_API_KEY)
```

## What each file is

| File | Role |
|---|---|
| **`cli.py`** | **Entry point** — `init` / `demo` / `test` / `chat`. |
| `pyproject.toml` | uv project + deps (psycopg, psycopg-pool, openai-agents, openai). `requirements.txt` = pip alternative. |
| `docker-compose.yml` | Postgres 16 (alternative to a local install; host port 5433). |
| `schema.sql` | Postgres tables + the **partial unique indexes** (`uq_active_appt`, `one_hold_per_patient`). |
| `db.py` | psycopg3 **connection pool**, DSN, schema init + seed. |
| `booking_service.py` | **The core.** search / hold / book / cancel / reschedule / waitlist + concurrency control. *Read `book()` first.* |
| `errors.py`, `models.py` | Typed errors + return dataclasses. |
| `localize.py` | UTC (`timestamptz`) → patient-local display via `zoneinfo` (DST-correct). |
| `safety.py` | Pure emergency detector (no SDK/DB) — used by the guardrail + eval. |
| `prompts.py` | Deterministic escalation line (spoken verbatim when the emergency guardrail trips). |
| **`tools.py`** | The agent's `@function_tool`s (per-source booking tools) + `BookingContext`. |
| **`agent.py`** | The agent: Hippocratic-style orchestrator + nurse handoff + emergency guardrail. Loads instructions from `skill/`. Needs the SDK + a key. |
| `skill/` | Agent instructions as editable markdown — `orchestrator_skill.md`, `nurse_skill.md` (loaded by `agent.py`). |
| `grounding.py` | Deterministic grounding check (agent claims must trace to tool outputs). |
| `judge.py` | LLM-as-judge faithfulness (real + no-key mock). |
| `observability.py` | Structured logs + metrics from audit_log + the double-booking invariant guardrail. |
| `demo.py` | Service-level end-to-end demo (no LLM). |
| `test_concurrency.py` | The proof: no double-booking under a real thread race. |
| `eval.py` | Functional + concurrency + performance harness. |

## The three things to be able to explain

1. **No double-booking** (`booking_service.book`): an atomic compare-and-swap `UPDATE … WHERE
   status='available'` — in Postgres this takes a **row-level lock**, so only same-slot racers
   serialize while different-slot bookings run in parallel — backed by a **partial unique index** as
   a hard DB guarantee. Proven in `test_concurrency.py` (50 threads → exactly 1 booking).
2. **Idempotency** (`idempotency_key`): a retried request returns the original booking; concurrent
   duplicates create exactly one appointment.
3. **The agent/tool safety boundary**: the LLM only acts through audited `@function_tool`s (`tools.py`),
   scoped to booking; emergencies trip a guardrail and clinical questions hand off to a nurse (`agent.py`).

Docs one level up: [`../01_architecture.md`](../01_architecture.md) ·
[`../02_system_design.md`](../02_system_design.md) ·
[`../03_database_concurrency.md`](../03_database_concurrency.md) ·
[`../04_evaluation.md`](../04_evaluation.md) ·
[`../05_hallucination_and_observability.md`](../05_hallucination_and_observability.md) ·
[`../06_voice_and_stt_tts.md`](../06_voice_and_stt_tts.md).
