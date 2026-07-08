"""Per-turn latency instrumentation (see doc 06_latency.md).

t_start = the moment the user stopped talking (t=0). We stamp the first LLM token (TTFT) and the
first audio-out (time-to-first-audio), then the turn end. In mock mode the numbers are simulated
(small); in real-provider mode they are your ACTUAL latencies — quote them in the demo."""
from dataclasses import dataclass
from time import perf_counter
from typing import Optional


@dataclass
class TurnMetrics:
    t_start: float                                   # user stopped talking → t=0
    t_first_token: Optional[float] = None            # first LLM token (→ TTFT)
    t_first_audio: Optional[float] = None            # first audio chunk sent (→ time-to-first-audio)
    t_done: Optional[float] = None                   # full reply finished

    def mark_first_token(self):
        if self.t_first_token is None:
            self.t_first_token = perf_counter()

    def mark_first_audio(self):
        if self.t_first_audio is None:
            self.t_first_audio = perf_counter()

    def mark_done(self):
        self.t_done = perf_counter()

    def _ms(self, t) -> Optional[int]:
        return None if t is None else int((t - self.t_start) * 1000)

    def report(self) -> str:
        ttft, fa, total = self._ms(self.t_first_token), self._ms(self.t_first_audio), self._ms(self.t_done)
        parts = [
            f"TTFT {ttft}ms" if ttft is not None else None,
            f"first-audio {fa}ms" if fa is not None else None,
            f"turn {total}ms" if total is not None else None,
        ]
        return "   ⏱️  " + " · ".join(p for p in parts if p)
