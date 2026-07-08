# 06 — Voice: STT & TTS for the Booking Agent

The booking agent's brain is a **text** orchestrator: `Runner.run(orchestrator, user_text, …)` over the
10 booking tools (see [01_architecture.md](01_architecture.md)). Voice is a **thin, latency-critical
shell around that same agent** — STT turns speech into the `user_text` we already feed it; TTS turns the
agent's reply into audio. Nothing in the agent, tools, or service changes.

> **Mental model:** a voice agent is four concurrent streams (mic→STT, STT→LLM, LLM→TTS, TTS→speaker)
> glued by queues, with a controller that can cancel the downstream stages the instant the patient
> speaks. The **general** mechanics — streaming, endpointing, barge-in, the latency budget, audio
> formats, SDK version caveats — are covered cold in [`../03_voice_pipeline_deep_dive.md`](../03_voice_pipeline_deep_dive.md),
> and a **runnable** Deepgram+Cartesia pipeline lives in [`../starter/`](../starter/). **This doc is the
> part neither of those covers: how that pipeline bolts onto a _tool-calling Agents-SDK agent_, and the
> booking-specific concerns that follow.** Read `../03` first for the *why*; read this for the *seam*.

---

## 1. Where voice attaches

Today's chat loop in [code/cli.py](code/cli.py) (`_chat`) is pure text:

```
🧑 input()  ──►  await Runner.run(orchestrator, u, context=ctx, session=session)  ──►  print(final_output)
```

Voice replaces exactly the **two ends** of that line and leaves the middle untouched:

```
 mic ─► Deepgram STT ─► [end_of_turn text] ─► Runner.run_streamed(orchestrator, text, ctx, session)
                                                            │  (tools: search/book/cancel run here)
                                                            ▼
 speaker ◄─ Cartesia TTS ◄─ sentence_chunks(…) ◄─ assistant text deltas
```

| Text REPL (`_chat`) | Voice loop (`voice_cli.py`, sketched below) | What stays identical |
|---|---|---|
| `u = input("🧑 You: ")` | `text = await stt.next_end_of_turn()` | `BookingContext(service, patient_id, tz)` |
| `await Runner.run(orchestrator, u, …)` | `Runner.run_streamed(orchestrator, text, …)` | `orchestrator`, `ALL_TOOLS`, `emergency_guardrail`, nurse handoff |
| `print(result.final_output)` | `await speak(result.stream_events())` | `make_session(conversation_id)` (history) |

The agent's whole capability surface — the tools, the guardrail, the session, the Postgres concurrency
core — is **behind the seam** and is reused verbatim. Voice only changes how the turn *arrives* and how
the reply *leaves*.

---

## 2. STT — Deepgram (setup & functionality)

**Setup.** `pip install "deepgram-sdk>=7.0" sounddevice numpy`; set `DEEPGRAM_API_KEY`. Config lives in
[../starter/config.py](../starter/config.py): model `nova-3`, `linear16` **16 kHz mono int16**,
`endpointing=300` ms, `utterance_end_ms=1000`, `vad_events=True`, `interim_results=True`,
`smart_format=True`.

**Functionality — what STT does for us.** A streaming WebSocket connection returns interim and final
transcripts *while the patient is still talking*, and — critically — tells us **when the patient
stopped** so we know when to call the agent. The turn logic (verbatim from
[../starter/stt.py](../starter/stt.py), `on_message`):

```python
if getattr(msg, "is_final", False):
    segments.append(txt)                       # a stable segment; more may follow
else:
    emit(STTEvent("partial", txt))             # live caption; not a turn
if getattr(msg, "speech_final", False):
    utterance = " ".join(segments).strip(); segments.clear()
    if utterance:
        emit(STTEvent("end_of_turn", utterance))     # ← the text we hand to Runner.run
elif mtype == "UtteranceEnd":
    if segments:                               # no speech_final fired → noisy-room fallback
        utterance = " ".join(segments).strip(); segments.clear()
        emit(STTEvent("end_of_turn", utterance))
elif mtype == "SpeechStarted":
    emit(STTEvent("speech_started"))           # ← barge-in trigger (see §6)
```

The three finality signals — `is_final` (segment stable) vs `speech_final` (endpointer saw silence) vs
`UtteranceEnd` (word-timing gap, noise-robust) — are the single most-asked STT detail; the theory is in
[`../03` §2](../03_voice_pipeline_deep_dive.md). What matters *here* is the mapping: **`end_of_turn.text`
is the `user_text` that becomes `Runner.run(orchestrator, text, …)`.** One STT end-of-turn = one agent turn.

**Booking-specific concerns:**
- **End-of-turn = "when do we call the agent."** Fire too early and you cut the patient off mid-sentence
  ("book me for next... Tuesday"); the endpointing/UtteranceEnd pair is the guard. In a *clinical*
  setting patients pause before sensitive disclosures, so semantic turn detection is the named upgrade
  (see `../03` §2) — but the booking path is mostly short, concrete utterances (dates, "yes", "cancel it").
- **Mis-transcription of dates and names is the high-risk failure.** "Fifteenth" vs "fiftieth", "Tuesday"
  vs "Thursday", a mangled provider name — STT *will* get these wrong sometimes. Three existing defenses
  contain it: (1) the agent must call **`resolve_dates`** ([code/tools.py](code/tools.py)) to turn any
  spoken date into exact UTC bounds rather than guessing; (2) every tool returns **structured, grounded**
  data (a real `slot_id`, a real `when`), so the agent can only speak what a tool returned (see
  [05_hallucination_and_observability.md](05_hallucination_and_observability.md)); (3) the agent should
  **read the appointment back** ("that's Dr. Lee, Tuesday July 14 at 2pm — shall I book it?") so a
  mis-heard slot is caught by the human before the write commits.

---

## 3. TTS — Cartesia (setup & functionality)

**Setup.** `pip install "cartesia[websockets]>=3.0"`; set `CARTESIA_API_KEY` and a `CARTESIA_VOICE_ID`
from the dashboard. Config: model `sonic-3.5`, output **44.1 kHz `pcm_s16le`, `container:"raw"`**.

**Functionality — input-streaming.** Cartesia's "context" lets us `push()` a sentence in and start
getting audio out *before the full reply exists*. We open one context per utterance and pump its audio
chunks onto the speaker queue (verbatim from [../starter/tts.py](../starter/tts.py)):

```python
async def _drain(self):
    async for response in self._ctx.receive():
        if getattr(response, "type", None) == "chunk" and response.audio:
            await self.audio_out.put(response.audio)   # bytes of PCM → speaker

async def push(self, text: str):        # called once per sentence as the agent emits them
    await self._ensure()
    await self._ctx.push(text)

async def finish(self):                 # signal no-more-input, let remaining audio drain
    await self._ctx.no_more_inputs()
    await self._pump

async def close(self):                  # BARGE-IN: cancel synthesis immediately (see §6)
    self._pump.cancel()
    await self._ws.close()
```

**Booking-specific concerns:**
- **Speak times in the patient's local timezone.** Tool results already carry a `when` rendered by
  `fmt_local(start_utc, ctx.tz)` ([code/tools.py](code/tools.py)) — Postgres stores UTC, the patient
  hears "Tuesday at 2 PM Eastern." Never read a raw UTC timestamp aloud.
- **Numbers and dates need clean pronunciation.** "2:00 PM", "July 14th", a confirmation like
  "appointment 4180" — keep the agent's confirmation phrasing simple (`smart_format` on the STT side and
  short, plainly-worded assistant sentences help both first-audio latency and intelligibility).

---

## 4. Bridging to the Agents SDK ⭐ (the crux)

This is the one part `../starter` does **not** do. Its "LLM" (`llm.stream(messages)`) is a plain token
stream with **no tool calls**. The booking agent is the opposite: most turns *are* a tool call
(`search_availability`, `book_appointment`, `cancel_appointment`) before there's anything to say. So we
swap the token source — and only the token source.

**Use the streaming runner.** `Runner.run` (what `_chat` calls today) returns only after the whole turn —
including every tool call — is done, which is fine for text but too slow for voice. `Runner.run_streamed`
instead returns a `RunResultStreaming` **synchronously** (note: *not* awaited), and you iterate its
events. Take the **assistant text deltas** and feed them into the *same* abbreviation-safe
`sentence_chunks()` the starter already uses, then push each sentence to Cartesia:

```python
# voice_cli.py — SKETCH (documented, not in the repo). Reuses starter/orchestrator.py::sentence_chunks
# and starter/tts.py::CartesiaContext unchanged.
from openai.types.responses import ResponseTextDeltaEvent   # ⚠️ verify path vs installed SDK

async def agent_text_stream(result):
    """Adapt a RunResultStreaming into the token stream sentence_chunks() expects."""
    async for event in result.stream_events():
        if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
            yield event.data.delta                       # assistant text only
        elif event.type == "run_item_stream_event" and event.item.type == "tool_call_item":
            pass  # a tool is being called — see "filler" below; do NOT speak tool JSON

async def voice_turn(text, ctx, session, tts, audio_out):
    result = Runner.run_streamed(orchestrator, text, context=ctx, session=session)   # ← no await
    await speak(agent_text_stream(result), tts, audio_out)   # speak() == starter's _speak sentence loop
```

**The insight the general doc doesn't have — tool turns are slower to first audio.** On a chat-only turn
("what specialties do you have?") the model streams text immediately → sub-second first audio. On a
**tool turn** ("book the first one"), the model must emit the tool call → the tool hits Postgres → the
result comes back → *then* the model composes the spoken confirmation. First audio is delayed by a whole
tool round-trip. Two fixes, both interview-worthy:
1. **Speak a filler/backchannel** the moment you see a `tool_call_item` — "Let me check that for you…" /
   "One moment while I book that." This covers the DB round-trip with natural conversational cover, the
   same way a human receptionist says "let me pull that up." (The starter's `_static_stream()` helper is
   exactly how you'd voice a fixed filler line through the same TTS path.)
2. **Keep confirmations short** in the system prompt so the *post-tool* sentence itself is fast to
   synthesize.

⚠️ **Verify against your installed `openai-agents`** (this targets 0.18.x, like [code/agent.py](code/agent.py)):
the event names (`raw_response_event`, `run_item_stream_event`), the delta type
(`ResponseTextDeltaEvent.delta`), and that `run_streamed` is sync while `run` is async. Same spirit as
[`../03` §7](../03_voice_pipeline_deep_dive.md)'s SDK caveats — reconcile names on the day; the mock/text
path always works so you're never blocked.

---

## 5. Barge-in during a booking

Barge-in is the #1 naturalness feature: if the patient interrupts, the agent must stop *now*. The
mechanism is reused wholesale from the starter — each agent turn is a **separate cancellable asyncio
task**; the STT `speech_started` event cancels it, and the cancellation cascade lives in one place
([../starter/orchestrator.py](../starter/orchestrator.py), `_speak`'s `except`):

```python
except asyncio.CancelledError:
    # BARGE-IN: stop TTS synthesis, drop buffered audio, record partial, re-raise.
    await self.tts_ctx.close()          # cancel Cartesia synthesis + close the WS
    _drain(self.audio_out)              # clear anything queued for the speaker
    if self.speaker:
        self.speaker.flush()            # abort()+start() → drop the device buffer instantly
    ...
    raise
```

(The 5-step detect→stop→cancel-TTS→cancel-LLM→reset theory and the echo/backchannel gotchas are in
[`../03` §3](../03_voice_pipeline_deep_dive.md) — don't re-derive them.)

**The booking-specific nuance ⭐ — cancelling _speech_ must never cancel a committed _write_.** By the
time the agent is *speaking a confirmation*, `book_appointment` has already run: the Postgres
compare-and-swap either committed or it didn't (see [03_database_concurrency.md](03_database_concurrency.md)).
Barge-in cancels the **TTS task**, i.e. the *reading-back*, not the transaction — the appointment is
already durable (or already failed) before a single word is synthesized. And because every booking carries
an **idempotency key** ([03 §6](03_database_concurrency.md)), if the interruption leaves the patient
unsure ("wait — did that go through?") and they re-ask, the retried "book slot X" **returns the original
appointment instead of double-booking.** Voice makes interruptions and re-asks routine; the concurrency
core is what makes them safe.

---

## 6. Latency budget for a booking turn

"Why does it start talking so fast?" — stream everything and chunk LLM output into sentences (`../03` §1,
§4). For *this* agent the budget has **two shapes**, and naming both signals you understand the tool-call
cost:

| Stage | Chat turn (no tool) | Tool turn (search/book) |
|---|---|---|
| STT end-of-turn after silence | ~300 ms (`endpointing`) | ~300 ms |
| Agent time-to-first-**token** | model TTFT | model TTFT **+ tool round-trip** (Postgres p99 ~4–5 ms + model re-entry) |
| sentence-chunk → first `push()` | first sentence | first sentence *after* the tool result |
| Cartesia first audio | ~200–400 ms | ~200–400 ms |
| **Perceived first audio** | **sub-second** | **longer → cover with a spoken filler (§4)** |

Instrument it with the starter's [../starter/metrics.py](../starter/metrics.py) `TurnMetrics` (stamps
TTFT and time-to-first-audio from *t=0 = patient stopped talking*). In a demo, quote the real numbers and
point out that the filler on tool turns is a *product* decision, not a hack — it's how you keep the
conversation feeling responsive while a real transaction happens underneath.

---

## 7. Call-drops, retries, and idempotency (why voice needs the concurrency core)

Voice calls **drop and re-dial**; networks retry mid-request. Two existing mechanisms make that safe with
no voice-specific code:

- **Session resumes by `conversation_id`.** History lives in a `SQLiteSession` keyed by the id
  ([code/agent.py](code/agent.py) `make_session`), not in process memory. A dropped call that re-dials
  with the same id **resumes the conversation** on any worker — the agent still knows the patient was
  mid-booking. ([01_architecture.md](01_architecture.md) notes this is why you'd swap SQLite for
  Redis/Postgres in prod.)
- **Idempotency keys survive the retry.** A "book slot X" that gets re-sent after a drop returns the
  original appointment rather than booking twice ([03 §6](03_database_concurrency.md)). This is *the*
  reason the concurrency chapter calls idempotency "critical for voice."

> The soundbite: "The voice layer is stateless and disposable — all the durable state (conversation
> history by id, the booking itself by idempotency key) lives below the seam, so a dropped call is a
> non-event: re-dial, resume, and a re-heard 'yes' can't double-book."

---

## 8. Safety & PHI in the voice path

- **The emergency guardrail runs on the transcript, before the model.** `emergency_guardrail`
  ([code/agent.py](code/agent.py)) is an `@input_guardrail` — it fires on the STT `end_of_turn` text
  *before* the LLM runs, and the voice loop catches `InputGuardrailTripwireTriggered` and immediately
  **speaks** the 911/escalation line (the same way `_chat` prints it today). Deterministic, never
  "let the model decide whether chest pain is urgent." This is the voice analogue of the starter's
  `check_red_flags` (which runs *before* the LLM in [../starter/orchestrator.py](../starter/orchestrator.py)).
- **PHI-safe observability.** Log ids, not spoken names/DOB; keep **one trace per conversation** with
  spans across STT → LLM → each tool → each DB write, so a whole call is reconstructable
  ([05_hallucination_and_observability.md](05_hallucination_and_observability.md)). Note the ZDR
  posture already baked into `agent.py`: tracing to OpenAI is disabled (`set_tracing_disabled`) because
  a Zero-Data-Retention org rejects it — voice audio and transcripts are PHI, so observability goes to
  *your* store, not the vendor's.

---

## 9. Cascaded pipeline vs. speech-to-speech (Realtime)

We use a **cascaded** pipeline (STT → LLM → TTS). The alternative is a single **speech-to-speech** model
(e.g. OpenAI Realtime) that ingests audio and emits audio directly. The trade-off, in six lines:

| | Cascaded (STT→LLM→TTS) — *this build* | Speech-to-speech (Realtime) |
|---|---|---|
| Latency | good (streamed), tool turns need filler | lowest (no STT/TTS hops) |
| Tool-calling | **native & explicit** — the whole booking-tool + guardrail architecture | supported but newer/looser; grounding is harder |
| Control | swap Deepgram/Cartesia independently; tune endpointing, pick a voice | one vendor, less knob-level control |
| Grounding/audit | text transcript at every hop → easy to log, judge, guardrail | audio-native → grounding & PHI logging are harder |
| Cost | pay per component (often cheaper) | single stream, premium |

For a **booking** agent whose correctness depends on explicit tools, structured results, and a hard
emergency guardrail, cascaded is the right default; name Realtime as the latency-optimized option you'd
evaluate once tool-calling and grounding on it are proven.

---

## 10. Setup guide (copy-paste)

The runnable pipeline is [`../starter`](../starter/); the booking agent would grow a `voice_cli.py`
mirroring `_chat` with STT-in/TTS-out (sketched in §4 — **documented, not built**). To exercise the voice
stack today:

```bash
# 1. deps (voice stack lives in ../starter)
cd "../starter" && pip install -r requirements.txt

# 2. keys (mock mode needs none; real mode needs these)
export DEEPGRAM_API_KEY=...        # STT
export CARTESIA_API_KEY=...        # TTS  (+ set CARTESIA_VOICE_ID)
export OPENAI_API_KEY=...          # LLM  (also the booking agent's key)

# 3. run the voice agent (mic → Deepgram → LLM → Cartesia → speaker)
python main.py                                   # bare = full real stack (deepgram/openai/cartesia)
#   real LLM + safety, but typed I/O (no mic/TTS keys):  python main.py --stt mock --tts mock --llm openai
#   fully offline, no keys/mic (type as the patient):    python main.py --mock
```

To wire it to the **booking** agent, the only change from `../starter` is §4: replace `llm.stream(...)`
with `Runner.run_streamed(orchestrator, text, context=ctx, session=session)` and feed
`agent_text_stream(result)` into the existing `sentence_chunks()` → Cartesia path; construct `ctx` and
`session` exactly as [code/cli.py](code/cli.py)'s `_chat` does. Audio formats, endpointing, and barge-in
carry over unchanged from [../starter/config.py](../starter/config.py).

---

## 11. Questions to prepare for

**STT / turn-taking**
- *How do you know the patient stopped talking?* → `speech_final` (endpointer saw ~300 ms silence) is the
  primary end-of-turn; **also** fire on `UtteranceEnd` (word-timing gap, noise-robust) when no
  `speech_final` arrived; concatenate `is_final` segments as the utterance. Semantic turn detection is the
  clinical upgrade (patients pause before disclosing).
- *Streaming vs turn-based STT?* → Turn-based waits for the full utterance before doing anything (adds the
  whole recording duration to latency); streaming emits interims + an end-of-turn event so the agent
  starts with ~0 added delay. `../03` §1.
- *What if two people talk / it's noisy?* → VAD + `UtteranceEnd` fallback for turn-end; diarization if you
  must separate speakers; debounce short blips so a cough isn't a turn.

**Latency**
- *How do you get sub-second responses?* → Stream everything; chunk LLM tokens into sentences and push each
  to TTS immediately (audio starts after sentence 1, not the whole reply).
- *What's different about a booking turn?* ⭐ → It's usually a **tool call first**, so first audio is delayed
  by a Postgres round-trip; cover it with a spoken filler ("let me check that…") and keep the confirmation
  sentence short. (This is the tool-calling wrinkle the generic voice answer misses.)
- *Walk the latency budget.* → §6 table: endpointing (~300 ms) → model TTFT (+ tool round-trip on tool
  turns) → first sentence → Cartesia first audio (~200–400 ms).

**Barge-in**
- *How do you handle interruptions?* → Each turn is a cancellable asyncio task; `speech_started` cancels
  it; the handler closes the Cartesia context, drains the audio queue, and `speaker.flush()`
  (abort+start) drops the device buffer — all in one place. Echo/backchannel gotchas: AEC or duck the
  mic, debounce.
- *Does barge-in risk corrupting a booking?* ⭐ → No — the DB write already committed (or failed) before the
  confirmation is spoken; barge-in cancels the *reading-back*, not the transaction, and the idempotency key
  makes a re-asked "book it" safe.

**Reliability & safety**
- *The call drops mid-booking — what happens?* → Session resumes by `conversation_id` on re-dial; the
  idempotency key means the retried booking returns the original appointment, never a double-book.
- *STT mishears a date or a name — how do you stay safe?* → `resolve_dates` for any spoken date, structured
  grounded tool results (no invented confirmations), and a spoken **read-back** before the write commits.
- *Emergency mid-call?* → The deterministic `emergency_guardrail` runs on the transcript *before* the LLM
  and speaks the escalation line immediately — the model never adjudicates urgency.
- *PHI in the voice path?* → ids not names in logs, one trace per conversation across STT→LLM→tool→DB,
  vendor tracing disabled (ZDR); audio/transcripts are PHI.

**Architecture**
- *Cascaded vs speech-to-speech?* → §9 — cascaded gives explicit tool-calling, independent
  provider/voice choice, and text-at-every-hop grounding/audit, which a booking agent needs; Realtime is
  the latency play once tool-calling + grounding are proven on it.
- *Why Deepgram + Cartesia over a managed all-in-one (e.g. OpenAI's own STT/TTS)?* → best-of-breed latency,
  voice quality, and independent control (swap either, tune endpointing per clinical context); the seam is
  a clean protocol so any provider drops in.
- *How would you evaluate the voice front-end?* → Component STT (WER on clinical vocabulary/dates),
  turn-taking correctness, barge-in latency — layered on top of the agent/system evals in
  [04_evaluation.md](04_evaluation.md) (layer A cross-refs the voice eval methodology in
  [`../05_evaluation.md`](../05_evaluation.md)).

---

## Interview talk track

1. **Frame it as a seam, not a rewrite:** "Voice swaps the two ends of one line —
   `input()`→Deepgram, `print(final_output)`→Cartesia — and reuses the agent, tools, guardrail, session,
   and Postgres core unchanged."
2. **Stream both ends:** interim STT + an end-of-turn event, and sentence-chunked LLM→TTS, so first audio
   lands sub-second.
3. **Name the tool-call cost ⭐:** "A booking turn is a tool call first, so first audio waits on a DB
   round-trip — I cover it with a spoken filler and short confirmations." (This is the detail that shows
   you've actually thought about *this* agent, not voice in general.)
4. **Barge-in without corruption:** cancel the TTS task, flush the speaker — but the booking already
   committed, so an interruption or a re-heard "yes" is safe because of idempotency.
5. **Dropped calls are non-events:** session-by-id resumes, idempotency-key de-dups.
6. **Safety is deterministic and PHI-aware:** the emergency guardrail runs on the transcript before the
   model; observability (ids, one trace per call) goes to your store, not the vendor (ZDR).

> "The hard part of a voice booking agent isn't the speech — Deepgram and Cartesia are a solved,
> swappable pipeline. It's that voice makes interruptions, retries, and dropped calls the *norm*, and the
> booking has to stay correct through all of them. That's exactly what the idempotency keys,
> session-by-id, and the atomic compare-and-swap in the concurrency core already guarantee — voice just
> proves why they were non-negotiable."
