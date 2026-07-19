"""Voice orchestration for the BOOKING agent (OpenAI Agents SDK, in agent.py) over queues.

This is the seam from 06_voice_and_stt_tts.md §4: the agent's brain is a *text* orchestrator
(`Runner.run_streamed(orchestrator, user_text, …)` over the booking tools in tools.py). Voice is a
thin shell that swaps only the two ends of that line:

    STT end_of_turn text ──► Runner.run_streamed(orchestrator, text, ctx, session)
                                        │  identify_patient / search / book / cancel  + guardrail
                                        ▼
    Cartesia TTS  ◄── sentence_chunks(…) ◄── assistant text deltas

Everything below the seam — the tools, the emergency guardrail, the nurse handoff, the per-
conversation Session, the Postgres concurrency core — is reused from agent.py/tools.py unchanged.
The caller is identified in-conversation via the identify_patient tool (name + phone), so we start
with NO patient bound (BookingContext(service)) — exactly like agent.py's default CLI flow.

Mirrors starter/orchestrator.py (turn loop + barge-in + sentence chunking), but the token SOURCE is
the Agents-SDK streaming runner instead of a plain `llm.stream(messages)`. Heavy imports (agents,
psycopg, openai) are lazy so the transport/echo path boots without them.
"""
import asyncio
import os
import re
from time import perf_counter

from metrics import TurnMetrics

# Barge-in (cancel the agent when the user starts talking mid-reply) is OFF by default: on open
# speakers the mic hears the agent's own TTS and false-triggers it. Enable with HA_BARGE_IN=1
# (and use headphones so the mic can't pick up the agent).
BARGE_IN_ENABLED = os.environ.get("HA_BARGE_IN", "0") == "1"

# ── Sentence chunking (verbatim from starter/orchestrator.py) — flush a full sentence to TTS on a
#    real boundary so audio starts after sentence 1, but DON'T split on "Mr."/"Dr." abbreviations. ──
_ABBREV = {"mr", "mrs", "ms", "dr", "st", "sr", "jr", "vs", "approx", "e.g", "i.e", "no"}
_BOUNDARY = re.compile(r"[.!?;]+(\s|$)")

# Spoken while a tool (search/book/cancel) hits Postgres — covers the DB round-trip so first audio on
# a *tool* turn still feels instant (doc 06 §4). A complete sentence → sentence_chunks flushes it now.
FILLER = "Let me check that for you. "
GREETING = ("Hi, thanks for calling the clinic. I can help you book, reschedule, or cancel an "
            "appointment. To pull up your record, can I get your name and the phone number we have on file?")


def _next_sentence(buf: str):
    for m in _BOUNDARY.finditer(buf):
        head = buf[:m.end()]
        wm = re.search(r"(\w+)[.!?;]+\s*$", head)
        if wm and wm.group(1).lower() in _ABBREV:
            continue                            # "Mr." — not a real boundary, keep going
        return head, buf[m.end():]
    return None


async def sentence_chunks(token_stream):
    """Consume a token stream; yield complete sentences as soon as they form."""
    buf = ""
    async for token in token_stream:
        buf += token
        while (res := _next_sentence(buf)):
            sent, buf = res
            if sent.strip():
                yield sent.strip() + " "
    if buf.strip():
        yield buf.strip()


async def _static_stream(text: str):
    """Wrap a fixed string as a 'token stream' so deterministic lines reuse the TTS path."""
    yield text


def _drain(q: asyncio.Queue):
    try:
        while True:
            q.get_nowait()
    except asyncio.QueueEmpty:
        pass


class VoiceOrchestrator:
    """Ties STT → (booking agent) → TTS with turn management + barge-in. One instance per call.

    The event loop NEVER blocks on an agent turn: each turn is its own cancellable asyncio task, so a
    `speech_started` event can cancel it (barge-in) while the loop keeps consuming STT events."""

    def __init__(self, stt, tts, audio_out: asyncio.Queue, speaker=None,
                 conversation_id: str = "voice-demo"):
        self.stt, self.tts = stt, tts
        self.audio_out = audio_out
        self.speaker = speaker                        # RemoteSpeaker (server) — flush() on barge-in
        self.conversation_id = conversation_id

        self.agent_speaking = False
        self.audio_active = False                     # True only while TTS audio is actually flowing
        self.turn_task: asyncio.Task | None = None
        self.tts_ctx = None
        self.idle = asyncio.Event(); self.idle.set()

        # Lazily initialized in _ensure_agent (keeps agents/psycopg/openai off the import path).
        self._agent = None
        self._session = None
        self._ctx = None
        self._Runner = None
        self._Tripwire = None
        self._DeltaEvent = None

    async def _ensure_agent(self):
        if self._agent is not None:
            return
        from agents import Runner, InputGuardrailTripwireTriggered
        from openai.types.responses import ResponseTextDeltaEvent
        from agent import orchestrator, make_session
        from booking_service import BookingService
        from tools import BookingContext

        svc = BookingService()
        # Start with NO patient bound. The orchestrator verifies the caller in-conversation via the
        # identify_patient tool (name + phone) and sets ctx.patient_id itself — there is no default
        # patient by design (see agent.py / tools.py).
        self._ctx = BookingContext(service=svc)
        self._session = make_session(self.conversation_id)
        self._agent = orchestrator
        self._Runner = Runner
        self._Tripwire = InputGuardrailTripwireTriggered
        self._DeltaEvent = ResponseTextDeltaEvent

    # ── main loop ──
    async def run(self, stop: asyncio.Event):
        await self._ensure_agent()
        events: asyncio.Queue = asyncio.Queue()
        stt_task = asyncio.create_task(self.stt.run(events, stop))

        await self._speak(_static_stream(GREETING))          # agent greets first
        try:
            while not stop.is_set():
                ev = await events.get()
                if ev.kind == "eof":
                    await self._cancel_turn()
                    break
                if ev.kind == "speech_started":
                    # Barge-in disabled by default (set HA_BARGE_IN=1 to enable). When on, only interrupt
                    # while the agent is ACTUALLY speaking (audio flowing), never during its think phase.
                    if BARGE_IN_ENABLED and self.audio_active:
                        await self._barge_in()
                elif ev.kind == "end_of_turn":
                    await self._on_user_turn(ev.text)
                # "partial"/"final" ignored here; the client could show live captions
        finally:
            stt_task.cancel()

    # ── a user finished talking ──
    async def _on_user_turn(self, text: str):
        if not text:
            return
        await self._cancel_turn()                            # new input supersedes any in-flight reply
        print(f"\n🧑 Patient: {text}")
        self._caption("patient", text)
        self.turn_task = asyncio.create_task(self._run_turn(text))

    async def _run_turn(self, text: str):
        m = TurnMetrics(t_start=perf_counter())
        try:
            # run_streamed is NOT awaited — it returns immediately; awaiting happens as we consume events.
            result = self._Runner.run_streamed(
                self._agent, text, context=self._ctx, session=self._session)
            await self._speak(self._timed(self._agent_text_stream(result), m), metrics=m)
        except asyncio.CancelledError:
            raise                                            # barge-in — let it cancel cleanly
        except self._Tripwire:
            # Emergency guardrail tripped BEFORE the model ran → speak the escalation line, deterministically.
            from prompts import ESCALATION_LINE
            print("🚨 emergency guardrail tripped → escalating")
            await self._speak(_static_stream(ESCALATION_LINE), note="ESCALATION")
        except Exception as e:                               # tool/DB/model error — stay on the call
            print("voice turn error:", repr(e))
            await self._speak(_static_stream("Sorry, I ran into a problem on my end. Could you say that again?"))
        finally:
            self.agent_speaking = False

    async def _timed(self, gen, m: TurnMetrics):
        async for tok in gen:
            m.mark_first_token()
            yield tok

    async def _agent_text_stream(self, result):
        """Adapt a RunResultStreaming into the plain token stream sentence_chunks() expects: yield
        assistant text deltas, and inject a spoken FILLER the moment a tool starts (before any text)."""
        got_text = False
        fillered = False
        async for event in result.stream_events():
            et = getattr(event, "type", None)
            if et == "raw_response_event" and isinstance(getattr(event, "data", None), self._DeltaEvent):
                got_text = True
                yield event.data.delta                       # assistant text only — never speak tool JSON
            elif et == "run_item_stream_event" and getattr(getattr(event, "item", None), "type", None) == "tool_call_item":
                if not got_text and not fillered:
                    fillered = True
                    yield FILLER                             # cover the Postgres round-trip with cover speech

    # ── speak a response (agent stream or a static line) ──
    async def _speak(self, token_stream, note: str = "", metrics: TurnMetrics = None):
        self.tts_ctx = self.tts.open(self.audio_out)
        self.agent_speaking = True
        self.idle.clear()
        try:
            async for sentence in sentence_chunks(token_stream):
                if metrics:
                    metrics.mark_first_audio()
                s = sentence.strip()
                print(f"🤖 Agent: {s}")
                self._caption("agent", s)
                self.audio_active = True                     # real audio now flowing → arm barge-in
                await self.tts_ctx.push(sentence)            # ← barge-in cancellation lands in here
            await self.tts_ctx.finish()
            if metrics:
                metrics.mark_done()
                print(metrics.report())
        except asyncio.CancelledError:
            # BARGE-IN: stop TTS synthesis, drop buffered audio, tell the client to flush, re-raise.
            await self.tts_ctx.close()
            _drain(self.audio_out)
            if self.speaker:
                self.speaker.flush()
            raise
        except Exception:
            await self.tts_ctx.close()                       # guardrail tripwire / error bubbling up — clean up
            _drain(self.audio_out)
            raise
        finally:
            self.agent_speaking = False
            self.audio_active = False
            self.tts_ctx = None
            self.idle.set()

    def _caption(self, who: str, text: str):
        cap = getattr(self.speaker, "caption", None)         # RemoteSpeaker (server) forwards to the client UI
        if cap and text:
            try:
                cap(who, text)
            except Exception:
                pass

    async def _barge_in(self):
        print("   ⏸️  [barge-in: patient interrupted — cancelling agent + TTS]")
        await self._cancel_turn()

    async def _cancel_turn(self):
        if self.turn_task and not self.turn_task.done():
            self.turn_task.cancel()
            try:
                await self.turn_task
            except asyncio.CancelledError:
                pass
        self.turn_task = None
