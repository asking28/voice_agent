"""Deterministic escalation line for the appointment-booking agent — spoken verbatim when the emergency
guardrail trips (never depends on the LLM). The agents' own instructions live as editable markdown in
skill/ (orchestrator_skill.md, nurse_skill.md) and are loaded by agent.py."""

# Deterministic escalation line — spoken when the emergency guardrail trips (does NOT depend on the LLM).
ESCALATION_LINE = (
    "This sounds like it could be an emergency. Please hang up and call 911 or go to the nearest "
    "emergency room right now — I'm also alerting a nurse to reach you immediately."
)
