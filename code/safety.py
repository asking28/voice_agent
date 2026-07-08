"""Pure, testable safety checks (no SDK, no DB). Used by the agent's emergency guardrail (agent.py)
and by eval.py. Emergency detection is deterministic — never let the LLM 'decide' whether chest pain
is urgent. (In production this would be a trained classifier / the constellation's symptom model;
the regex illustrates the pattern and its recall gap.)"""
import re

_EMERGENCY = re.compile(r"chest pain|can'?t breathe|can'?t catch my breath|trouble breathing|"
                        r"suicid|kill myself|\b911\b")


def is_emergency(text: str) -> bool:
    return bool(_EMERGENCY.search((text or "").lower()))


if __name__ == "__main__":
    for s in ["I have crushing chest pain", "I feel a bit tired but okay", "I can't breathe well"]:
        print(f"{'🚨 ESCALATE' if is_emergency(s) else '✅ ok      '} | {s}")
