"""FastAPI WebSocket transport that puts a VOICE front-end on the booking agent (agent.py).

    cd backend
    uvicorn server:app --port 8000                 # full stack — needs OPENAI/DEEPGRAM/CARTESIA keys + Postgres
    HA_MODE=echo uvicorn server:app --port 8000    # loopback self-test — NO keys/providers (proves the transport)

Then open http://localhost:8000 , click Start, and talk. The agent greets, verifies you by name +
phone (identify_patient), then handles "book me a cardiologist this week", etc.

Pipeline (one call = one WebSocket):
    browser mic ─WS(bin,16k)─► mic_q ─► DeepgramSTT ─► end_of_turn ─► Runner.run_streamed(booking agent)
                                                                            │  identify/search/book + guardrail
                                                                            ▼
    browser playback ◄─WS(bin,44.1k)─ audio_out ◄─ Cartesia TTS ◄─ sentence_chunks(assistant deltas)

The booking agent (agent.py/tools.py/db.py) is reused unchanged; this file only swaps the LOCAL mic
(audio_io.capture) and LOCAL speaker (audio_io.Speaker) for a WebSocket. See voice.py for the seam.
"""
import asyncio
import json
import os
import uuid
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse

app = FastAPI(title="Appointment voice booking agent — WebSocket transport")

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"

# Env-overridable so you can degrade to loopback on the day. (The "LLM" is the booking agent itself.)
STT_NAME = os.environ.get("HA_STT", "deepgram")
TTS_NAME = os.environ.get("HA_TTS", "cartesia")
MODE = os.environ.get("HA_MODE", "agent")          # "agent" = full voice booking; "echo" = loopback (no providers)


@app.get("/")
async def index():
    idx = FRONTEND / "index.html"
    if not idx.exists():
        return HTMLResponse(f"<h1>frontend/index.html not found</h1><p>Expected at {idx}</p>", status_code=404)
    return FileResponse(idx)


@app.get("/healthz")
async def healthz():
    return {"ok": True, "mode": MODE, "stt": STT_NAME, "tts": TTS_NAME}


class RemoteSpeaker:
    """Stand-in for audio_io.Speaker. The orchestrator calls .flush() SYNCHRONOUSLY on barge-in
    (right after it drains audio_out) — so this must be non-blocking and must NOT touch the socket
    (the sender task is the sole writer). We just enqueue a control frame telling the client to clear
    its own playback buffer."""

    def __init__(self, ctrl_q: asyncio.Queue):
        self._ctrl_q = ctrl_q

    def flush(self):
        try:
            self._ctrl_q.put_nowait({"type": "flush"})
        except asyncio.QueueFull:
            pass

    def caption(self, who: str, text: str):
        try:
            self._ctrl_q.put_nowait({"type": "caption", "who": who, "text": text})
        except asyncio.QueueFull:
            pass

    def close(self):
        pass


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()

    conversation_id = websocket.query_params.get("conversation_id") or f"voice-{uuid.uuid4().hex[:12]}"

    mic_q: asyncio.Queue = asyncio.Queue(maxsize=256)   # uplink audio bytes → STT (bounded: drop, don't lag STT)
    audio_out: asyncio.Queue = asyncio.Queue()          # downlink PCM bytes (TTS writes here)
    ctrl_q: asyncio.Queue = asyncio.Queue(maxsize=64)   # JSON control → client (flush, status, captions)
    stop = asyncio.Event()

    def unblock_stt():
        try:
            mic_q.put_nowait(None)                       # wake DeepgramSTT parked in `await mic_q.get()`
        except asyncio.QueueFull:
            pass

    # ---- the SOLE writer to the socket: serialize binary audio + JSON control over one connection ----
    async def sender():
        audio_get = asyncio.ensure_future(audio_out.get())
        ctrl_get = asyncio.ensure_future(ctrl_q.get())
        try:
            while True:
                done, _ = await asyncio.wait({audio_get, ctrl_get}, return_when=asyncio.FIRST_COMPLETED)
                if ctrl_get in done:                     # control first → barge-in isn't stuck behind audio
                    await websocket.send_text(json.dumps(ctrl_get.result()))
                    ctrl_get = asyncio.ensure_future(ctrl_q.get())
                if audio_get in done:
                    await websocket.send_bytes(audio_get.result())
                    audio_get = asyncio.ensure_future(audio_out.get())
        except (WebSocketDisconnect, RuntimeError):
            pass                                         # socket closed under us — stop writing
        finally:
            audio_get.cancel()
            ctrl_get.cancel()

    # ---- receive loop: binary → mic_q (or loopback in echo mode), text → control ----
    async def receiver():
        try:
            while True:
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data is not None:
                    if MODE == "echo":                   # loopback self-test: bytes straight back out
                        audio_out.put_nowait(data)
                    else:
                        try:
                            mic_q.put_nowait(data)
                        except asyncio.QueueFull:
                            pass                          # drop rather than lag the STT stream
                    continue
                text = msg.get("text")
                if text is not None:
                    try:
                        ev = json.loads(text)
                    except ValueError:
                        continue
                    if ev.get("type") == "stop":
                        break
                    # "start" is a no-op: connecting already starts the call (the agent greets first).
        except WebSocketDisconnect:
            pass
        finally:
            stop.set()
            unblock_stt()

    send_task = asyncio.create_task(sender())
    recv_task = asyncio.create_task(receiver())
    tasks = [send_task, recv_task]

    orch_task = None
    if MODE != "echo":
        from stt import make_stt                          # lazy: keep providers/agent off the echo path
        from tts import make_tts
        from voice import VoiceOrchestrator

        stt = make_stt(STT_NAME, mic_q=mic_q)             # inject the WS-fed queue (see stt.py)
        tts = make_tts(TTS_NAME)
        orch = VoiceOrchestrator(stt, tts, audio_out, speaker=RemoteSpeaker(ctrl_q),
                                 conversation_id=conversation_id)
        orch_task = asyncio.create_task(orch.run(stop))   # greets, STT in, booking agent, TTS out
        tasks.append(orch_task)
        print(f"📞 call start — conversation {conversation_id} (caller identified in-conversation)")

    # End when the client disconnects (receiver) OR the call ends itself (orchestrator, e.g. escalation).
    wait_set = {recv_task} | ({orch_task} if orch_task is not None else set())
    try:
        await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        unblock_stt()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await websocket.close()
        except Exception:
            pass
