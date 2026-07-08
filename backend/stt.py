"""STT providers: Deepgram (streaming) + Mock (stdin).

Contract:  async run(events: Queue[STTEvent], stop: Event)
  emits STTEvent("partial"/"final"/"end_of_turn"/"speech_started").
  end_of_turn.text = the full user utterance → orchestrator starts the LLM.
  speech_started   = barge-in trigger.

TURN LOGIC (Deepgram, doc 03 §2): fire end_of_turn on `speech_final=true`; ALSO fire on an
`UtteranceEnd` with no preceding speech_final (noisy rooms). Concatenate `is_final` segments."""
import asyncio
import sys

import config
from interfaces import STTEvent


class MockSTT:
    """No mic, no key. Type as the patient. Type WHILE the agent is speaking to interrupt
    (barge-in) — the Enter keypress emits speech_started, which cancels the agent's turn."""

    async def run(self, events: asyncio.Queue, stop: asyncio.Event):
        print("\n🎤 Type as the patient, press Enter. Type while the agent is talking to "
              "interrupt it. Type 'quit' to end.\n")
        while not stop.is_set():
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:                      # EOF (Ctrl-D / piped input exhausted)
                await events.put(STTEvent("eof"))    # let queued turns drain, then end
                break
            text = line.strip()
            if not text:
                continue
            if text.lower() in {"quit", "exit", "bye"}:
                await events.put(STTEvent("eof"))
                break
            await events.put(STTEvent("speech_started"))   # → barge-in if agent talking
            await events.put(STTEvent("final", text))
            await events.put(STTEvent("end_of_turn", text))


class DeepgramSTT:
    """Streaming STT via Deepgram.

    ⚠️ VERSION-SENSITIVE. Targets deepgram-sdk **v7** (client.listen.v1.connect / EventType /
    conn.send_media). Run `pip show deepgram-sdk`:
      • v7:  the shape below.
      • v3/v4:  use `deepgram.listen.live.v("1")` + LiveOptions + LiveTranscriptionEvents,
                and `connection.send(bytes)` instead of `send_media`.
    Reconcile method names against your installed version on the day (your AI assistant can do
    this in 2 min). The MOCK path always works, so you're never blocked."""

    def __init__(self, mic_q: asyncio.Queue | None = None):
        # The server injects a mic_q it fills from the WebSocket; the CLI leaves it None and we
        # capture the local mic ourselves. Same provider, two transports — no orchestrator change.
        self._external_mic_q = mic_q

    async def run(self, events: asyncio.Queue, stop: asyncio.Event):
        from deepgram import DeepgramClient          # lazy import
        from deepgram.core.events import EventType

        loop = asyncio.get_running_loop()
        client = DeepgramClient(api_key=config.DEEPGRAM_API_KEY)
        segments: list[str] = []                     # is_final segments since last turn

        def emit(ev: STTEvent):
            loop.call_soon_threadsafe(events.put_nowait, ev)   # cross thread → loop

        def on_message(msg):
            mtype = getattr(msg, "type", "")
            if mtype == "Results":
                alt = msg.channel.alternatives[0]
                txt = alt.transcript
                if not txt:
                    return
                if getattr(msg, "is_final", False):
                    segments.append(txt)
                else:
                    emit(STTEvent("partial", txt))
                if getattr(msg, "speech_final", False):
                    utterance = " ".join(segments).strip(); segments.clear()
                    if utterance:
                        emit(STTEvent("end_of_turn", utterance))
            elif mtype == "UtteranceEnd":
                if segments:                          # no speech_final fired → noisy-room fallback
                    utterance = " ".join(segments).strip(); segments.clear()
                    emit(STTEvent("end_of_turn", utterance))
            elif mtype == "SpeechStarted":
                emit(STTEvent("speech_started"))      # barge-in

        # --- open live connection (deepgram-sdk v7.4) ---
        # In this SDK, `connect(...)` is a @contextmanager that YIELDS the V1SocketClient — so we must
        # enter it (`with ... as conn`) and register handlers on the yielded `conn`. And the sync
        # `start_listening()` BLOCKS (it runs the recv loop inline), so we run it in a background thread;
        # it emits MESSAGE events that on_message hands to the loop via call_soon_threadsafe. One worker
        # thread is held per active call for the duration of the call.
        listener = None
        try:
            with client.listen.v1.connect(
                model=config.DEEPGRAM_MODEL, language="en",
                encoding="linear16", sample_rate=config.STT_SAMPLE_RATE, channels=config.STT_CHANNELS,
                interim_results=True, utterance_end_ms=config.UTTERANCE_END_MS,
                vad_events=True, endpointing=config.ENDPOINTING_MS, smart_format=True,
            ) as conn:
                conn.on(EventType.MESSAGE, on_message)
                conn.on(EventType.ERROR, lambda e: print("Deepgram error:", e))
                listener = asyncio.create_task(asyncio.to_thread(conn.start_listening))

                cap = None
                if self._external_mic_q is not None:
                    mic_q = self._external_mic_q      # frames arrive from the WS receiver (server)
                else:
                    import audio_io                   # lazy: the server never imports sounddevice
                    mic_q = asyncio.Queue()
                    cap = asyncio.create_task(audio_io.capture(mic_q, stop))
                try:
                    while not stop.is_set():
                        chunk = await mic_q.get()
                        if chunk is None:             # sentinel → uplink ended; unblock this get()
                            break
                        try:
                            await asyncio.to_thread(conn.send_media, chunk)   # don't block the event loop
                        except Exception as e:        # socket closed under us (idle/close) — end cleanly
                            print("Deepgram send ended:", repr(e))
                            break
                finally:
                    if cap is not None:
                        cap.cancel()
            # context-manager exit closes the socket → the start_listening thread returns
        finally:
            if listener is not None:
                await asyncio.gather(listener, return_exceptions=True)   # reap the listener thread


def make_stt(name: str, mic_q: asyncio.Queue | None = None):
    if name == "deepgram":
        return DeepgramSTT(mic_q=mic_q)              # server passes an injected mic_q; CLI passes None
    return {"mock": MockSTT}[name]()
