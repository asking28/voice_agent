"""Optional Langfuse tracing for the booking agent — OFF unless Langfuse keys are set.

The OpenAI Agents SDK ships tracing that uploads every run to OpenAI's own backend
(api.openai.com/v1/traces/ingest). A Zero-Data-Retention PHI workload must not do that, so agent.py
disables SDK tracing by default (see the ZDR note there). This module is the alternative: route the SAME
agent / LLM / tool / handoff / guardrail spans to **Langfuse** — a self-hostable (or cloud) observability
store you control — and NEVER to OpenAI.

Enable it by setting LANGFUSE_PUBLIC_KEY + LANGFUSE_SECRET_KEY (and optionally LANGFUSE_HOST — defaults to
Langfuse Cloud; point it at your self-hosted URL otherwise). With the keys unset, setup_tracing() leaves the
ZDR-safe default in place: tracing fully disabled, nothing sent anywhere.

How it works when enabled:
  Langfuse()                            configures the GLOBAL OpenTelemetry tracer provider + an OTLP
                                        exporter that ships spans to your Langfuse project.
  OpenAIAgentsInstrumentor().instrument()  REPLACES the Agents SDK's default (OpenAI-bound) trace
                                        processors with an OpenInference → OpenTelemetry bridge
                                        (exclusive_processor=True), so spans land in the Langfuse provider
                                        above and NOTHING is sent to OpenAI — the ZDR guarantee.

One call at import time in agent.py covers every entry point (CLI, scripted demo, voice server) because they
all import agent.py. Buffered spans are flushed on process exit (atexit) so short CLI/demo runs aren't lost.
"""
import atexit
import os
import sys

_langfuse = None   # kept so we can flush on exit; None when tracing is disabled


def setup_tracing() -> bool:
    """Wire the agent's spans to Langfuse when LANGFUSE_PUBLIC_KEY + LANGFUSE_SECRET_KEY are set; otherwise
    keep the ZDR-safe default (SDK tracing disabled). Returns True iff Langfuse tracing was enabled.

    Import-safe and fail-open: any error in the observability wiring degrades to disabled tracing rather than
    breaking the agent — telemetry must never take the booking flow down."""
    global _langfuse
    from agents import set_tracing_disabled

    if not (os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")):
        set_tracing_disabled(True)                 # ZDR-safe default: no traces to OpenAI, none anywhere
        return False

    try:
        from langfuse import Langfuse
        from openinference.instrumentation.openai_agents import OpenAIAgentsInstrumentor

        # Host: LANGFUSE_HOST is canonical; also accept LANGFUSE_BASE_URL (used in this project's .env).
        host = (os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL")
                or "https://cloud.langfuse.com")

        # Configure the global OTel provider + OTLP exporter to Langfuse (reads keys from LANGFUSE_* env).
        _langfuse = Langfuse(host=host,
                             environment=os.getenv("LANGFUSE_ENVIRONMENT", "development"))

        set_tracing_disabled(False)                # we WANT SDK spans now — but routed to Langfuse, not OpenAI
        OpenAIAgentsInstrumentor().instrument()    # exclusive_processor=True → drops the OpenAI exporter (ZDR)

        atexit.register(flush)                     # short-lived runs must flush buffered spans before exit
        print(f"[tracing] Langfuse enabled → {host}", file=sys.stderr)
        return True
    except Exception as e:                         # never let observability wiring break the agent
        print(f"[tracing] Langfuse setup failed ({e!r}) — continuing with tracing disabled", file=sys.stderr)
        set_tracing_disabled(True)
        _langfuse = None
        return False


def flush() -> None:
    """Push any buffered spans to Langfuse now. Call after a batch of turns (e.g. end of a scripted run);
    also runs automatically on process exit. No-op when tracing is disabled."""
    if _langfuse is not None:
        try:
            _langfuse.flush()
        except Exception:
            pass


if __name__ == "__main__":
    # Quick self-check: with keys set it enables Langfuse (offline construction is fine); without, it disables.
    on = setup_tracing()
    print(f"tracing enabled: {on}")
    flush()
