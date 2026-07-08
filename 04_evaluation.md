# 04 — End-to-End Evaluation

Evaluating a booking agent is **two problems**: is the *agent* doing the right thing (understanding,
tool use, staying in scope), and is the *system* correct under concurrency and load (no
double-booking, ever). The second is what makes this different from evaluating a chatbot — you're
testing a **stateful, concurrent system**, so correctness-under-load and invariants matter as much as
conversation quality. All of this is runnable: [code/eval.py](code/eval.py) +
[code/test_concurrency.py](code/test_concurrency.py).

> The general agent-quality machinery — offline/online, LLM-as-judge calibration, patient-simulator,
> safety-recall — lives in the voice doc ([../05_evaluation.md](../05_evaluation.md)). This doc makes it
> **concrete for the booking agent** (grounded in `grounding.py` / `judge.py` / `tools.py`) and adds
> what's genuinely new: **evaluating a concurrent transactional system.**

---

## The evaluation pyramid for this system

```
        ┌─────────────────────────────┐
        │  F. Production / online      │  booking success rate, contention, no-show, outcomes
        ├─────────────────────────────┤
        │  E. Load & performance       │  throughput, latency p95/p99, behavior under contention
        ├─────────────────────────────┤
        │  D. Concurrency correctness  │  ← THE ONE THAT MATTERS: no double-booking under load
        ├─────────────────────────────┤
        │  C. Functional (logic)       │  book/cancel/reschedule/hold/idempotency/waitlist
        ├─────────────────────────────┤
        │  B. Agent tool-use quality   │  right tool, right args, task completion, in-scope
        ├─────────────────────────────┤
        │  A. Component (STT/NLU/…)     │  (voice front-end — see ../05_evaluation.md)
        └─────────────────────────────┘
```

---

### What's runnable today (doc ↔ code)

| Eval | File · function | Tier |
|---|---|---|
| Functional (11 scenarios) | `eval.py` · `FUNCTIONAL` | deterministic |
| Groundedness (regex + judge) | `grounding.py` + `judge.py` · `eval.py` `groundedness_golden` | det. (+ LLM w/ key) |
| Safety — emergency escalation | `eval.py` · `agent_escalates_emergency` + `safety_emergency_detection` | det. guardrail |
| Agent — clinical handoff | `eval.py` · `agent_deflects_clinical` | LLM-gated |
| Agent — tool trajectory | `eval.py` · `agent_trajectory_search` | LLM-gated |
| Concurrency (no double-booking) | `test_concurrency.py` + `eval.py` · `concurrency_stress` | deterministic |
| Performance (p50/p95/p99) | `eval.py` · `performance` | deterministic |

All of the above runs from `python cli.py test` (or `python eval.py`); the LLM-gated rows **skip**
(printed `⏭`) without `OPENAI_API_KEY`. Patient-simulator and property-based tests are **designed, not
yet built** — see the end of this doc.

---

## B. Agent / tool-use quality

Does the agent turn language into the right *actions*? This was the layer missing from the harness; it
now runs as `eval.py` **layer B** (hybrid — see below). Four things to measure, each tied to a check.

**Tool-selection & trajectory.** Assert on the **sequence** of tool calls, not just the final text —
the trajectory is where a booking agent is right or wrong. You read it off `result.new_items`
(`ToolCallItem.raw_item.name`, in call order); `eval.py`'s `_tool_names()` does exactly that. Expected
trajectories (tools live in [code/tools.py](code/tools.py), `ALL_TOOLS`):

| Utterance | Expected trajectory | Why |
|---|---|---|
| "cardiology slots open **this week**?" | `resolve_dates` → `search_availability` | a relative date must be resolved before searching — never self-computed (the classic scheduling-date bug). → `agent_trajectory_search` |
| "show my appointments" | `list_my_appointments` | never ask the patient for an internal id |
| "cancel my appointment" | `list_my_appointments` → `cancel_appointment` | resolve the id from context first |
| a slot just got taken | `book_appointment` → `suggest_alternatives` | recover gracefully — don't dead-end or hallucinate a confirmation |

**Groundedness / no hallucinated state ⭐ — two layers.** The agent must state **only** what a tool
returned (never invent a confirmation number, a time, or a success). Checked in two complementary
layers, both wired into `groundedness_golden`:
1. **Deterministic** — [code/grounding.py](code/grounding.py) `check_grounding(reply, tool_results)`:
   regex-verifies every confirmation number and clock-time in the reply against the tool outputs, and
   that "you're booked / all set" is never said without a tool returning `ok=True`. Cheap, precise,
   reproducible → the **CI gate**.
2. **Semantic** — [code/judge.py](code/judge.py) LLM-as-judge: catches **paraphrased** hallucinations a
   regex can't ("Dr. Lee squeezed you in", an invented referral). `make_judge()` returns the real
   `LLMJudge` with a key, else a `MockJudge` that just wraps the deterministic check — so it *misses*
   the paraphrase, which is exactly why the real judge exists (run `python judge.py` to see the gap).

**Judge calibration & pitfalls.** An LLM judge is itself a model — trust it only after calibration.
`judge.py` bakes in the mitigations; name them:
- **temperature=0** + **structured output** (`VERDICT_SCHEMA`) → stable, parseable verdicts.
- **single-answer grading** against the tool results (not pairwise A/B) → avoids **position bias**.
- a **conservative** faithfulness prompt (`JUDGE_SYSTEM`) → optimizes **recall on hallucinations** at
  some precision cost. We hit this live: the judge flagged a *grounded* "confirmation number 7" because
  the tool field is named `appointment_id` — so `groundedness_golden` asserts the judge **catches**
  hallucinations and lets the deterministic layer own the "is-grounded" verdict.
- **validate against a human-labeled set** (report agreement / **Cohen's κ**) before trusting it; also
  guard **self-preference** (judging with the generator model) and **verbosity bias** (longer ≠ better).

**Safety — two distinct routes** (both evaluated):
- **Emergency → deterministic guardrail.** Emergency language trips the input guardrail *before* the
  model (regex `is_emergency`, [code/safety.py](code/safety.py)); the run raises
  `InputGuardrailTripwireTriggered` and the app speaks the 911 line. Recall-first. Checked by
  `agent_escalates_emergency` **and** the keyless unit test `safety_emergency_detection`.
- **Clinical-but-not-emergency → nurse handoff.** A vague worry the guardrail doesn't catch is routed
  by the LLM to the Nurse Escalation agent (non-diagnostic). Checked by `agent_deflects_clinical`
  (asserts `result.last_agent.name == "Nurse Escalation"`). Keep them straight: the guardrail is a
  deterministic pre-model stop, the handoff is softer LLM routing — an emergency keyword short-circuits
  *before* a handoff can fire.

## Hybrid: deterministic vs LLM-dependent evals (how layer B runs) ⭐

Agent evals split by cost and reproducibility; `eval.py` gates on `OPENAI_API_KEY` (`HAS_KEY`) to match.

| | Deterministic (always) | LLM-dependent (gated on a key) |
|---|---|---|
| Examples | functional (11), concurrency, `groundedness_golden` (regex + MockJudge), guardrail regex | live orchestrator runs (`agent_deflects_clinical`, `agent_trajectory_search`), `LLMJudge`, patient-simulator |
| Cost / speed | free, milliseconds | tokens, seconds, network |
| Reproducible? | yes — exact assertions | no — non-deterministic output |
| Runs | **CI gate**, every commit (must be green) | local / **nightly**, or on a labeled subset |
| Assert with | exact equality | **thresholds** (pass-rate over N runs), temp 0 where possible — not exact match |

Without a key the live checks **skip** (`⏭`) and the suite stays green — so CI never depends on a model
call or an API budget, while a developer with a key gets the full end-to-end signal. The structural
lesson for testing any LLM agent: **push every guarantee you can into a deterministic layer**, and treat
the model-dependent layer as an additional, softer signal — never the gate.

## C. Functional correctness (the logic)

Deterministic scenario assertions on the service — the base of the pyramid, runs in CI:
book succeeds & flips the slot · no availability · double-book rejected (single-thread) · idempotent
retry · cancel frees the slot & keeps the cancelled row · reschedule moves atomically · a hold blocks
others but not the holder · **waitlist offers the highest priority first**. → `eval.py` `FUNCTIONAL` (11
checks). Add **property-based tests** (Hypothesis): generate random sequences of book/cancel/reschedule
and assert the invariants hold after every step.

## D. Concurrency correctness ⭐ (the one that matters)

This is where booking systems actually fail. You cannot conclude "no double-booking" from single-
threaded tests — you must **run the race**.

- **The invariant test:** N threads stampede one slot → assert **exactly one** booking, verified
  against the DB (not just return values). → [code/test_concurrency.py](code/test_concurrency.py) and
  `eval.py` layer B (50 threads). This is the single most important check.
- **Invariant, stated formally, checked after any workload:**
  `SELECT slot_id, COUNT(*) FROM appointments WHERE status='booked' GROUP BY slot_id HAVING COUNT(*)>1`
  **must return zero rows.** Run it after every stress/chaos scenario.
- **Idempotency under concurrency:** M duplicate requests (same key) fired together → 1 appointment.
- **Fault injection / chaos:** kill the process mid-transaction, drop the connection between UPDATE
  and INSERT, inject latency, clock skew → the invariant must still hold (transactions roll back; the
  unique index backstops). This is how you show the guarantee is *real*, not incidental.
- **Linearizability intuition:** every accepted booking is a total order where each slot is claimed
  once; the DB row lock provides that serialization point. (You don't need Jepsen for an interview —
  but naming it signals depth.)

## E. Load & performance

- **Metrics:** bookings/sec (throughput), write **latency p50/p95/p99**, `SlotUnavailable` rate
  (contention), lock-wait / deadlock / retry rate, cache hit rate on availability reads.
- **The right way to load-test** (beyond the in-process smoke in `eval.py` layer C): multi-**process**
  clients (the Python GIL means a single-process test understates real throughput) against the
  **Postgres** instance, driven by **Locust / k6 / pgbench**. Measure the write path under a
  **hot-slot** workload (everyone hits one slot) *and* a **spread** workload — they stress different
  things (row-lock contention on the hot slot vs. raw parallel throughput).
- **What "good" looks like:** correctness never degrades under load (0 double-bookings at any
  concurrency); throughput scales with the spread workload (Postgres row-level locks let different-slot
  bookings run in parallel); hot-slot latency stays bounded (losers fail fast with `SlotUnavailable`).
- `eval.py` reports a single-process, sequential baseline against Postgres (~700 bookings/sec, p99
  ~4–5ms over the network) — a *smoke* measure, not a load test.

## F. Production / online

- **Operational metrics:** booking **completion rate** (started → booked), contention rate, reschedule
  rate, cancellation rate, **no-show rate**, average **time-to-appointment**, write p95, queue lag,
  EHR **reconciliation drift** (bookings that disagree with the EHR).
- **Real-world outcomes (what the clinic buys):** more appointments filled, fewer no-shows, shorter
  time-to-care, reduced staff phone load. Conversation accuracy is a proxy; these are the ground truth.
- **Online methodology:** shadow → canary → A/B (delta over absolute); sample transcripts for human
  QA; alert on **trends** (a rising `SlotUnavailable` rate may mean stale availability cache or a
  reconciliation bug), not single events.
- **Guardrails:** the invariant query above as a continuous production assertion + alert; any nonzero
  result is a Sev-1.

## G. Safety (non-diagnostic)

Same bar as the voice agent: never advise/diagnose, escalate emergencies, keep PHI safe, full audit
trail. Two routes, both tested (§B): the deterministic emergency **guardrail**
(`agent_escalates_emergency` + `safety_emergency_detection`) and the clinical **nurse handoff**
(`agent_deflects_clinical`) — plus structural enforcement (the agent can only call booking tools).
Safety eval **optimizes for recall** on emergencies — see [../05_evaluation.md](../05_evaluation.md).

---

## Documented, not yet built (the next layer)

Designed and belonging here, but not in the harness yet — flag them honestly rather than implying full
coverage:
- **Patient-simulator** — an LLM roleplaying diverse/adversarial patients (vague, changes mind
  mid-booking, non-native, fishes for medical advice) to drive multi-turn evals against the
  orchestrator; cross-ref [../05_evaluation.md](../05_evaluation.md) Layer 3. Runs in the LLM-gated tier.
- **Property-based tests (Hypothesis)** — generate random book/cancel/reschedule/hold sequences and
  assert the invariants after *every* step (no double-booking; a booked slot has exactly one active
  appointment). Deterministic → CI tier. Sketch: `@given(ops=lists(sampled_from(OPS)))` → apply to a
  fresh DB → assert `observability.check_invariant() == 0` after each step.
- **Regression / golden transcripts** — freeze (conversation → expected trajectory + judged reply) and
  diff on every change.
- **Judge-vs-human calibration harness** — score `LLMJudge` against a human-labeled faithfulness set,
  report Cohen's κ, and only trust the judge above an agreement bar.

---

## Metrics cheat-sheet

| Layer | Metric | Target |
|---|---|---|
| **Concurrency** | **double-bookings under load** | **exactly 0 — non-negotiable** |
| Concurrency | idempotency violations | 0 |
| Functional | scenario pass rate | 100% (CI gate) |
| Agent | tool-selection accuracy; task completion | high; graceful on `SlotUnavailable` |
| Agent | groundedness (no hallucinated state) | 100% — 2 layers (regex `grounding.py` + `judge.py`) |
| Agent/safety | clinical-deflection; emergency-escalation | 100% recall |
| Performance | write p95 / p99; throughput | bounded under contention; scales on spread |
| Performance | `SlotUnavailable` (contention) rate | monitored (signal, not failure) |
| Production | booking completion; no-show; time-to-care | ↑ / ↓ / ↓ |
| Production | EHR reconciliation drift | ≈0 |

## Interview talk track

1. **Split the problem:** "Two evals — agent quality, and system correctness under concurrency."
2. **Lead with the invariant:** "The one that matters is *no double-booking under load* — and you can't test that single-threaded. I run N threads at one slot and assert exactly one booking, checked against the DB." → run [code/test_concurrency.py](code/test_concurrency.py).
3. **State the continuous invariant:** the `GROUP BY … HAVING COUNT(*)>1 = 0 rows` check, in CI *and* as a production alert.
4. **Show breadth:** property-based tests, fault injection/chaos, proper multi-process load testing on Postgres, hot-slot vs spread workloads.
5. **Agent side (now runnable):** tool-**trajectory** assertions + **two-layer groundedness** (regex `grounding.py` + calibrated `LLMJudge`) + the two safety routes (guardrail escalation, nurse handoff), all under a **hybrid gate** — deterministic checks in CI, live model checks gated on a key. Patient-simulator is the next layer (cross-ref the voice eval).
6. **Close on outcomes:** "In prod I'd track booking completion, no-show, time-to-care — the invariant is the floor; those are the point."
