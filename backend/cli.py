#!/usr/bin/env python3
"""CLI for the appointment agent (async end-to-end).

  python cli.py init [--no-seed]     create schema + tables (+ demo seed) in $DATABASE_URL
  python cli.py demo                 service-level end-to-end walkthrough (no LLM)
  python cli.py test                 the correctness suite (functional + concurrency)
  python cli.py chat [--patient N]   interactive conversation with the agent
                                     (needs OPENAI_API_KEY + `pip install openai-agents`)

DB target = $DATABASE_URL (default: postgresql://localhost:5432/hippocratic_ai).
"""
import argparse
import asyncio
import os
import sys

from dotenv import load_dotenv

# Read code/.env so OPENAI_API_KEY / DATABASE_URL work without exporting them.
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))


def cmd_init(args):
    import db
    db.init_db(seed=not args.no_seed)          # sync bootstrap
    print(f"✅ schema + tables created{' + seeded' if not args.no_seed else ''} at {db.DSN}")


def cmd_demo(args):
    import demo
    asyncio.run(demo.main())


def cmd_test(args):
    return asyncio.run(_run_tests())


async def _run_tests():
    import db
    import eval as eval_mod
    import test_concurrency as tc
    try:
        rc = await eval_mod.main()
        print("\n── concurrency (row-level locking, asyncio) ──")
        await tc.test_no_double_booking()
        await tc.test_idempotent_retry()
        await tc.test_one_hold_per_patient()
        return rc
    finally:
        await db.close_pool()


def cmd_chat(args):
    if not os.getenv("OPENAI_API_KEY"):
        sys.exit("Set OPENAI_API_KEY to chat with the agent (and `pip install openai-agents`).")
    asyncio.run(_chat(args))


async def _chat(args):
    import uuid
    import db
    from booking_service import BookingService
    from prompts import ESCALATION_LINE
    from tools import BookingContext
    from agent import orchestrator, make_session, stream_reply
    from agents import InputGuardrailTripwireTriggered

    if args.fresh:
        db.init_db(seed=True)
        print("(re-initialized + seeded the database)")

    # A conversation id is created at CLI start (or resumed via --conversation-id). It keys the
    # session — SQLite persistence — so we pass only the new user turn each turn.
    conversation_id = args.conversation_id or f"cli-{uuid.uuid4().hex[:12]}"
    svc = BookingService()
    if args.patient is None:
        ctx = BookingContext(service=svc)          # no patient yet — the agent identifies by name + phone
    else:
        ctx = BookingContext(service=svc, patient_id=args.patient, tz=await svc.patient_timezone(args.patient))
    session = make_session(conversation_id)

    who = f"patient {args.patient}" if args.patient is not None else "no patient yet — identify by name"
    print(f"💬 conversation_id = {conversation_id}   ({who}, {ctx.tz})")
    print("   streaming end-to-end: run_streamed → async tools → async psycopg pool. Type 'quit' to exit.\n")
    try:
        while True:
            try:
                u = (await asyncio.to_thread(input, "🧑 You: ")).strip()   # read off the event loop
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not u:
                continue
            if u.lower() in {"quit", "exit", "bye"}:
                break
            try:
                await stream_reply(orchestrator, u, context=ctx, session=session)   # streams tokens live
            except InputGuardrailTripwireTriggered:
                print(f"🤖 Agent: {ESCALATION_LINE}\n")
                continue
    finally:
        await db.close_pool()
    print(f"(saved. resume:  python cli.py chat --conversation-id {conversation_id})")


def main():
    p = argparse.ArgumentParser(prog="cli.py", description="Appointment agent CLI (async)")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="create schema + tables (+ demo seed)")
    pi.add_argument("--no-seed", action="store_true", help="create empty tables, no demo data")
    pi.set_defaults(func=cmd_init)

    sub.add_parser("demo", help="service-level demo (no LLM)").set_defaults(func=cmd_demo)
    sub.add_parser("test", help="functional + concurrency correctness suite").set_defaults(func=cmd_test)

    pc = sub.add_parser("chat", help="interactive agent (needs OPENAI_API_KEY)")
    pc.add_argument("--patient", type=int, default=None,
                    help="optionally pre-select a seeded patient (1/2/3); omit to identify by conversation")
    pc.add_argument("--conversation-id", help="resume an existing conversation id (default: create a new one)")
    pc.add_argument("--fresh", action="store_true", help="re-init + seed the DB before chatting")
    pc.set_defaults(func=cmd_chat)

    args = p.parse_args()
    sys.exit(args.func(args) or 0)


if __name__ == "__main__":
    main()
