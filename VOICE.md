# Voice front-end (browser ↔ WebSocket) for the booking agent

Adds an **end-to-end streaming voice** layer on top of the appointment-booking agent: a browser
streams mic audio over a WebSocket to a FastAPI server that runs **streaming STT → the booking agent
(`agent.py`, OpenAI Agents SDK) → streaming TTS** and streams audio back — with **barge-in**.

The agent, its tools, the emergency guardrail, the nurse handoff, the per-conversation Session, and
the Postgres concurrency core are reused **unchanged** (this is the seam described in
[`06_voice_and_stt_tts.md`](06_voice_and_stt_tts.md) §4). Voice only swaps the two ends of one line —
`input()` → Deepgram STT, `print(reply)` → Cartesia TTS.

```
browser mic ─WS(bin,16k)─► mic_q ─► DeepgramSTT ─► end_of_turn ─► Runner.run_streamed(orchestrator)
                                                                        │  identify / search / book  + guardrail
                                                                        ▼
browser playback ◄─WS(bin,44.1k)─ audio_out ◄─ Cartesia TTS ◄─ sentence_chunks(assistant deltas)
        ▲ barge-in: STT speech_started → cancel turn → drain audio_out → {"type":"flush"} ─────┘
```

## Where things live

`backend/` is the local `code/` booking agent (copied in) **plus** a thin voice layer:

| File | Role |
|---|---|
| `backend/server.py`  | **new** — FastAPI: `GET /` serves the client; `WS /ws` runs one call |
| `backend/voice.py`   | **new** — `VoiceOrchestrator`: the STT ↔ Agents-SDK-runner ↔ TTS seam, barge-in, tool-call filler, guardrail→escalation |
| `backend/stt.py`     | Deepgram streaming STT (from `starter/`, patched to accept a WS-fed `mic_q`) |
| `backend/tts.py` `config.py` `interfaces.py` `metrics.py` `audio_io.py` | streaming TTS + audio config (from `starter/`) |
| `backend/agent.py` `tools.py` `booking_service.py` `db.py` `skill/` … | the booking agent — **unchanged** from `code/` |
| `frontend/index.html`| **new** — single-file browser client (AudioWorklet 48→16 kHz Int16 uplink, 44.1 kHz jitter-buffered playback, `flush` = barge-in) |

The caller is identified in-conversation via the `identify_patient` tool (name + phone), so a call
always starts with **no patient bound** — the agent greets and asks who's calling. There is no default
patient by design.

## Run

**Transport self-test — no keys, no DB** (proves the WebSocket audio path end-to-end):
```bash
cd backend
python3 -m venv .venv && ./.venv/bin/pip install fastapi "uvicorn[standard]" python-dotenv
HA_MODE=echo ./.venv/bin/uvicorn server:app --port 8000
# open http://localhost:8000 → Start → you hear your own mic echoed back
```

**Full voice booking stack** (needs API keys + Postgres):
```bash
cd backend
pip install -r requirements.txt
cp .env.example .env        # set OPENAI / DEEPGRAM / CARTESIA_API_KEY + CARTESIA_VOICE_ID + DATABASE_URL
docker compose up -d && python cli.py init      # Postgres + schema + seed
uvicorn server:app --port 8000                  # http://localhost:8000 → Start → "I'm Mr. Johnson, 212-555-0101"
```
Browse to **`http://localhost:8000`** (localhost is a secure context → mic works, no TLS). The booking
CLI (`python cli.py chat|test|demo`) still works unchanged.

Env knobs: `HA_MODE` (`agent`|`echo`), `HA_STT`, `HA_TTS`; resume a call with
`?conversation_id=…` on the WS URL.

## Verified

- All backend modules byte-compile and import cleanly.
- `HA_MODE=echo` WebSocket binary round-trip passes; `GET /` serves the client; `/healthz` reports state.
- Full voice+booking E2E needs your OPENAI/DEEPGRAM/CARTESIA keys + a running Postgres — bring it up in
  milestone order (echo → real STT → real TTS → full stack + barge-in).

## Talking points

- **Reuse, not rewrite** — the agent/tools/guardrail/session/Postgres core are behind the seam.
- **Stream everything** — interim STT + end-of-turn, sentence-chunked deltas → TTS ⇒ sub-second first audio.
- **Tool-call latency** — a booking turn is a tool call first (DB round-trip before words); covered by a
  spoken **filler** the moment a tool starts (`voice.py`).
- **Barge-in without corruption** — interrupting cancels the *TTS reading-back*, never the committed
  write; idempotency keys make a re-asked "book it" safe.
- **Deterministic safety** — the emergency guardrail runs on the transcript before the model; the voice
  loop catches the tripwire and speaks the escalation line.
- Version caveats (pre-existing): Deepgram SDK v7 shape + Cartesia async API — verify with `pip show`;
  the `echo` path is unaffected.
