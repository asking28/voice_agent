"""Shared contracts so providers and the orchestrator agree. Duck-typed on purpose —
swapping Deepgram↔mock or OpenAI↔Anthropic means writing one class, no orchestrator changes.

    STT  provider:  async run(events: Queue[STTEvent], stop: Event)
                    → pushes STTEvent(kind, text) onto `events` until `stop` is set.
                    kinds: "partial" | "final" | "end_of_turn" | "speech_started"
                    ("speech_started" is the barge-in trigger.)

    LLM  provider:  async stream(messages: list[dict]) -> AsyncIterator[str]
                    → yields response token strings.

    TTS  provider:  open(audio_out: Queue | None) -> TTSContext
    TTSContext:     async push(text)   – stream a sentence in (audio flows out)
                    async finish()      – no more input; wait for audio to drain
                    async close()       – barge-in: cancel synthesis NOW
"""
from dataclasses import dataclass
from typing import AsyncIterator, Optional, Protocol


@dataclass
class STTEvent:
    kind: str          # "partial" | "final" | "end_of_turn" | "speech_started"
    text: str = ""


class TTSContext(Protocol):
    async def push(self, text: str) -> None: ...
    async def finish(self) -> None: ...
    async def close(self) -> None: ...


class STTProvider(Protocol):
    async def run(self, events, stop) -> None: ...


class LLMProvider(Protocol):
    def stream(self, messages: list[dict]) -> AsyncIterator[str]: ...


class TTSProvider(Protocol):
    def open(self, audio_out: Optional[object]) -> TTSContext: ...
