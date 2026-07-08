# 05 — Grounding (Hallucination Checks), Logging & Observability

Two operational concerns that separate a demo from a production booking agent: **it must never invent
facts**, and **you must be able to see what it's doing.** Both are runnable here —
[code/grounding.py](code/grounding.py) and [code/observability.py](code/observability.py).

---

## Part 1 — Hallucination checks & grounding

### Why it's dangerous here (not just a UX nit)

If the agent invents a confirmation number, a time, a provider, or says *"you're all set"* when nothing
booked, a patient **shows up to an appointment that doesn't exist** — or believes they have care they
don't. In healthcare that's a **safety** failure, so grounding gets defense-in-depth, not one check.

### The layered defense

1. **Structural (strongest): the agent can only act through tools.** It literally cannot create a
   booking without a real `book_appointment` tool call that returns a real `appointment_id`. It emits
   a **`slot_id`** (validated against real slots), not free-form prose — an invalid id returns a tool
   error, so it can't proceed on a fabricated slot. *This is why the [tool boundary](01_architecture.md)
   is a safety mechanism, not just plumbing.*
2. **Ground every claim in tool output.** System-prompt rule: *"only state times, providers, and
   confirmation numbers a tool returned; never invent them."* Echo the confirmation #, provider, and
   time from the tool's **return value**, not the model's memory.
3. **No-silent-success.** Never say "booked" unless the tool returned `ok=True`. Tools return a
   structured `{ok, error}` for exactly this — on a lost race the agent must say *"that time was just
   taken,"* not paper over it. (See `tools.py`.)
4. **Reference-by-id.** Resolve "the 2pm" to a real `slot_id` from the **last search** (the code does
   this via `last_slots`), so the model picks from real options instead of inventing a time.
5. **Post-response grounding check (deterministic).** After the reply is generated, extract its
   factual claims (confirmation #s, times) and verify each against **this turn's tool outputs**;
   anything unsupported is flagged. → **[code/grounding.py](code/grounding.py)**, runnable:
   ```
   grounded reply        → OK
   wrong details (hallu) → ['ungrounded confirmation number: 999', 'ungrounded time claimed: 3:30pm']
   no tool call (hallu)  → ['claims a booking succeeded but no tool returned ok=True']
   ```
6. **LLM-as-judge faithfulness (complements #5)** → **[code/judge.py](code/judge.py)**. *"Given these
   tool results, does the reply contain any unsupported claim?"* Catches paraphrased/semantic
   hallucinations the regex misses (e.g. *"Dr. Lee squeezed you in"* or an invented referral).
   `LLMJudge` is the real path (OpenAI, temperature 0, structured JSON output); `MockJudge` is a
   no-key stand-in that reuses the deterministic check so the pipeline still runs. **Calibrate the
   judge** (position/verbosity bias; validate against human labels — Cohen's kappa) — cross-ref the
   voice eval [../05_evaluation.md](../05_evaluation.md).
7. **High-risk fields — numbers & dates.** A wrong digit = wrong appointment. Echo them verbatim from
   the tool, spell them back, and confirm before ending the call.
8. **Healthcare scope.** Non-diagnostic: the agent **deflects** clinical questions to a nurse rather
   than inventing medical info, and never invents provider credentials/specialties (those come from
   the DB). Refusing is the anti-hallucination move.

### Where each check runs

| Layer | When | Mechanism |
|---|---|---|
| Structural (tools-only, slot_id) | always | architecture — can't fabricate a booking |
| Prompt grounding + no-silent-success | generation | system prompt + structured tool results |
| Deterministic grounding check | post-response | `grounding.check_grounding()` — flag/block/regenerate |
| LLM-as-judge faithfulness | offline eval + sampled online | rubric judge (calibrated) |
| Human review | sampled | clinician/QA on flagged calls |

### Detection in eval & production
- **Offline:** a grounding/faithfulness metric over transcripts (`grounding.py` + LLM-judge); scenarios that plant a "slot just taken" race and assert the agent does **not** claim success.
- **Online:** a guardrail that flags any reply citing a confirmation number **not created in that session**; sample human review; alert on **grounding-violation rate** trending up.

> **Soundbite:** "Hallucination in a booking agent means a patient shows up to nothing, so I defend in
> depth: the agent can only *act* through validated tools (it can't fabricate a booking), it must echo
> confirmation numbers and times from the tool result, and I run a post-response grounding check —
> every claimed number/time must trace to a tool output — backed by a calibrated LLM-judge for
> paraphrased claims. And it never claims success unless the tool returned ok."

---

## Part 2 — Logging & observability

### Three pillars for a booking agent
**Logs** (what happened) · **metrics** (how much / how fast) · **traces** (where the time or failure went).

### The `audit_log` is your event backbone
Every state change is **already recorded** (compliance *and* observability) — so happy-path metrics
come for free: `observability.metrics_from_audit()` → `{'book': 3, 'cancel': 1, ...}`. Caveat: the
audit log only holds **successes**; **contention and errors aren't state changes**, so count those
separately (a counter on the `SlotUnavailable` path — `observability.Metrics`).

### Structured logging
- **JSON lines**, one event per line, shipped to an aggregator (`observability.log_event`).
- **Correlation / trace id per call *and* per conversation** → reconstruct a whole interaction across STT → LLM → tool → DB → EHR.
- **Log per:** tool call (name, args, result, latency), booking outcome (booked / conflict / error), agent turn (tool trajectory + grounding result), exceptions.
- **PHI-safe:** log **ids, not names/DOB**; no raw PHI (or raw transcript) in application logs — redact/tokenize. The `audit_log` itself is access-controlled and encrypted.

### The metrics that matter

| Group | Metrics |
|---|---|
| **Funnel** | search → hold → book conversion; booking **success rate**; bookings/sec |
| **Contention** | `SlotUnavailable` rate (hot slots); lock-wait time |
| **Lifecycle** | cancel rate; reschedule rate; **no-show rate**; waitlist offers made / accept-rate / expiry-rate |
| **Latency** | tool p50/p95/**p99**; DB write p95; end-to-end booking latency |
| **Agent** | tool-selection distribution; task-completion; **grounding-violation rate**; safety deflection/escalation counts |
| **System** | DB pool utilization; queue lag (reminders/EHR); cache hit rate; error rate; **EHR reconciliation drift** |

### Tracing
One **trace per conversation**, with spans for STT / LLM / each tool call / each DB transaction / EHR
sync. This is how you answer *"why was that booking slow?"* or *"where did that call fail?"* —
correlate agent turn → tool → transaction → external sync.

### Alerts / SLOs
- **The double-booking invariant as a continuous production assertion** — `observability.check_invariant()` (`GROUP BY slot_id HAVING COUNT(*)>1` = 0). **Any nonzero result is a Sev-1.**
- Booking success-rate drop · write p95 breach · grounding-violation spike · escalation-rate anomaly · EHR reconciliation drift · queue lag. **Alert on trends, not single events** (a rising `SlotUnavailable` rate may mean a stale availability cache, not real demand).

### Dashboards
Booking funnel · contention heatmap (which slots/providers are hot) · latency percentiles · error budget · waitlist health.

### PHI / HIPAA in telemetry
No PHI in application logs (redact / tokenize / ids only); encrypt logs in transit + at rest;
retention limits; access-controlled audit store; BAAs cover any logging/telemetry vendor.

> **Soundbite:** "The `audit_log` already records every state change, so it's my event backbone for
> happy-path metrics — I add counters for the things it can't see, contention and errors. Structured
> JSON logs with a per-conversation trace id let me reconstruct any call across STT, LLM, tools, and
> the DB; I watch the booking funnel, contention rate, and latency percentiles; and the
> double-booking invariant runs as a continuous production assertion where any nonzero is a Sev-1.
> All PHI-safe — ids, not names."

---

## Runnable

```bash
python grounding.py       # deterministic grounding check (grounded vs hallucinated replies)
python judge.py           # LLM-as-judge faithfulness (real with OPENAI_API_KEY, else mock stand-in)
python observability.py    # structured logs + metrics from the audit_log + the invariant guardrail
```

## Metrics cheat-sheet

| Concern | Metric | Target / alert |
|---|---|---|
| **Correctness** | double-bookings (`check_invariant`) | **0 — Sev-1 on any** |
| Hallucination | grounding-violation rate | ≈0; alert on spike |
| Booking | success rate; contention rate | monitored; contention = signal not failure |
| Latency | booking p95 | bounded; alert on breach |
| Safety | deflection / escalation counts | monitored (recall-first) |
| Integration | EHR reconciliation drift | ≈0 |
