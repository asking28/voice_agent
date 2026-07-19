import os

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))   # read .env (OPENAI_API_KEY)

try:
    from agents import (Agent, Runner, input_guardrail, GuardrailFunctionOutput,
                        InputGuardrailTripwireTriggered, SQLiteSession)
except ImportError as e:
    raise SystemExit("agent.py needs the OpenAI Agents SDK:  pip install openai-agents") from e

from openai.types.responses import ResponseTextDeltaEvent   # raw assistant text-delta event (streaming)

# The SDK uploads run traces to OpenAI by default; a Zero-Data-Retention PHI workload must not do that.
# setup_tracing() routes the agent/LLM/tool/guardrail spans to LANGFUSE instead (never to OpenAI) when
# LANGFUSE_PUBLIC_KEY + LANGFUSE_SECRET_KEY are set, and otherwise leaves SDK tracing fully disabled — the
# ZDR-safe default. See tracing.py; observability.py + the audit_log remain the local event backbone.
from tracing import setup_tracing
setup_tracing()

from datetime import datetime
from zoneinfo import ZoneInfo

import db
from booking_service import BookingService
from prompts import ESCALATION_LINE
from safety import is_emergency
from tools import BookingContext, ALL_TOOLS

SESSIONS_DB = os.path.join(os.path.dirname(__file__), ".agent_sessions.db")

# ── Agent instructions live as markdown in skill/ (edit the prompts there, not in code) ──────────
SKILL_DIR = os.path.join(os.path.dirname(__file__), "skill")


def _load_skill(filename: str) -> str:
    """Read an agent's instructions from skill/<filename>. Keeping prompts as editable markdown (out
    of the Python) lets non-engineers tune agent behavior and keeps this file about wiring, not copy."""
    with open(os.path.join(SKILL_DIR, filename), encoding="utf-8") as f:
        return f.read().strip()


ORCHESTRATOR_SKILL = _load_skill("orchestrator_skill.md")   # the Scheduling Coordinator's instructions
NURSE_SKILL = _load_skill("nurse_skill.md")                 # the Nurse Escalation handoff's instructions


def make_session(conversation_id: str):
    """Conversation store keyed by `conversation_id` — a persistent SQLiteSession (swap for a
    Redis/Postgres `Session` in prod). The SDK loads/saves history for the id automatically, so
    callers pass ONLY the new user turn to Runner.run(..., session=session) — no manual threading.

    We send FULL history. Two tempting ways to bound context are unsafe on this setup:
      • OpenAI Responses COMPACTION (OpenAIResponsesCompactionSession → responses.compact) needs a
        server-side previous_response_id, which **Zero-Data-Retention orgs forbid** (400).
      • Naive item-count TRUNCATION (SessionSettings.limit=N) can cut *between* a tool call and its
        output, leaving an orphaned function_call_output → the Responses API rejects it (400
        "No tool call found for function call output"). Booking chats are short, so full history is
        fine; to bound a LONG conversation use **pair-aware** trimming/summarization, not a raw limit."""
    return SQLiteSession(conversation_id, db_path=SESSIONS_DB)


# ── Safety: input guardrail (hard emergency stop) + a nurse-escalation handoff ──────────────────
def _latest_user_text(user_input) -> str:
    if isinstance(user_input, str):
        return user_input
    for item in reversed(user_input or []):
        if isinstance(item, dict) and item.get("role") == "user":
            c = item.get("content", "")
            return c if isinstance(c, str) else str(c)
    return str(user_input)


@input_guardrail
async def emergency_guardrail(ctx, agent, user_input) -> GuardrailFunctionOutput:
    """Trips on emergency language BEFORE the model runs — a hard, deterministic stop (never let the
    LLM decide whether chest pain is urgent). The app catches the tripwire and speaks the 911 line."""
    hit = is_emergency(_latest_user_text(user_input))
    return GuardrailFunctionOutput(output_info={"emergency": hit}, tripwire_triggered=hit)


nurse_agent = Agent(
    name="Nurse Escalation",
    handoff_description="Handles clinical/medical questions by escalating to a human nurse (non-diagnostic).",
    instructions=NURSE_SKILL,            # loaded from skill/nurse_skill.md
)


# ── Orchestrator (the scheduling skill) — a STATELESS, shared singleton ─────────────────────────
def _instructions(run_context, agent) -> str:
    """Dynamic instructions — the ORCHESTRATOR_SKILL (skill/orchestrator_skill.md) plus TODAY'S date
    and the patient's timezone, recomputed each run so the agent can resolve 'this week' (a scheduling
    agent can't without knowing the current date), then defers exact math to the resolve_dates tool."""
    tz = getattr(run_context.context, "tz", "America/New_York")
    now = datetime.now(ZoneInfo(tz))
    return (ORCHESTRATOR_SKILL +
            f"\n\nCONTEXT — today is {now.strftime('%A, %Y-%m-%d')} in the patient's timezone ({tz}). "
            "Resolve any relative date via resolve_dates before searching — never compute dates yourself.")


orchestrator = Agent(
    name="Scheduling Coordinator",
    instructions=_instructions,          # callable → recomputed each run (injects today's date + tz)
    tools=ALL_TOOLS,
    handoffs=[nurse_agent],
    input_guardrails=[emergency_guardrail],
    model="gpt-5.5",
)


async def stream_reply(agent, user_input, *, context, session):
    """Run `agent` and STREAM its reply to stdout token-by-token (lower time-to-first-token; a voice
    TTS could start speaking before the turn finishes). Returns the RunResultStreaming (callers can read
    .final_output / .last_agent). Propagates InputGuardrailTripwireTriggered exactly like Runner.run.

    run_streamed() is NOT awaited — it returns immediately; the awaiting happens as we consume
    stream_events(). Assistant text arrives as raw_response_event → ResponseTextDeltaEvent.delta; a
    handoff (e.g. Nurse Escalation) streams through this SAME loop as the new agent's deltas."""
    result = Runner.run_streamed(agent, user_input, context=context, session=session)   # not awaited
    started = False
    async for event in result.stream_events():
        if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
            if not started:
                print("🤖 Agent: ", end="", flush=True)
                started = True
            print(event.data.delta, end="", flush=True)          # token chunk → terminal as it streams
    if started:
        print("\n")                                              # newline after the streamed message
    return result


async def run_conversation(patient_id: int | None = None, utterances: list | None = None,
                           conversation_id: str = "scripted-demo"):
    """Drive a multi-turn conversation. History is managed by the SQLiteSession keyed by
    `conversation_id` — we pass ONLY the new user turn each time (the SDK loads/saves the rest).
    `patient_id=None` starts with no patient — the agent identifies + verifies them by name + phone
    (identify_patient) during the conversation, exactly like the CLI's default flow."""
    svc = BookingService()
    if patient_id is None:
        ctx = BookingContext(service=svc)          # no patient yet; identify_patient will set it
    else:
        ctx = BookingContext(service=svc, patient_id=patient_id, tz=await svc.patient_timezone(patient_id))
    session = make_session(conversation_id)
    for u in (utterances or []):
        print(f"\n🧑 Patient: {u}")
        try:
            await stream_reply(orchestrator, u, context=ctx, session=session)   # streams tokens live
        except InputGuardrailTripwireTriggered:
            print(f"🚨 emergency guardrail tripped → {ESCALATION_LINE}")


if __name__ == "__main__":
    import asyncio
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY to run the Agents-SDK orchestrator (pip install openai-agents).")
    db.init_db(seed=True)

    async def _demo():
        await run_conversation(None, [
            "Hi, I'm Mr. Johnson.",
            "My number is 212-555-0101.",
            "I'd like to see a cardiologist this week — what's available?",
            "Book the first one, please.",
            "Should I be worried about my symptoms?",          # → nurse handoff (non-diagnostic)
            "Okay thanks — actually can you cancel that appointment?",
        ], conversation_id="scripted-demo")
        await db.close_pool()

    asyncio.run(_demo())
