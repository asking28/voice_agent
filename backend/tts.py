"""TTS providers: Cartesia (required) + Mock.

TTSContext contract (what voice.py / the orchestrator drives):
    await push(text)   – synthesize a sentence; raw PCM bytes stream out to the audio_out queue
    await finish()     – no more input for this turn
    await close()      – BARGE-IN: stop emitting audio for this turn

IMPLEMENTATION (cartesia 3.3.x, resource-based SDK): we synthesize **one sentence per push** via the
streaming one-shot endpoint `client.tts.bytes(...)` → `AsyncIterator[bytes]` of raw PCM. The
orchestrator already chunks the LLM output into sentences, so per-sentence synthesis still gives low
first-audio latency, and it sidesteps the version-churny websocket-context API. Barge-in works by
cancelling the turn task (aborts the in-flight HTTP request) + `close()` flipping a stop flag.
"""
import asyncio

import config


class CartesiaContext:
    """One agent turn. Each push(sentence) streams that sentence's audio onto audio_out."""

    def __init__(self, client, audio_out: asyncio.Queue):
        self.client = client
        self.audio_out = audio_out
        self._closed = False

    async def push(self, text: str):
        if self._closed or not text.strip():
            return
        if not config.CARTESIA_VOICE_ID:
            raise RuntimeError("CARTESIA_VOICE_ID is not set — add it to backend/.env "
                               "(pick a voice id from the Cartesia dashboard).")
        # bytes(...) → AsyncIterator[bytes] of raw PCM chunks (container=raw, pcm_s16le, 44.1k).
        stream = await self.client.tts.bytes(
            model_id=config.CARTESIA_MODEL,
            transcript=text,
            voice={"mode": "id", "id": config.CARTESIA_VOICE_ID},
            output_format={
                "container": config.TTS_CONTAINER,       # "raw"
                "encoding": config.TTS_ENCODING,         # "pcm_s16le"
                "sample_rate": config.TTS_SAMPLE_RATE,   # 44100
            },
            language="en",
        )
        async for chunk in stream:                       # raw PCM bytes → speaker / WebSocket
            if self._closed:
                break
            if chunk:
                await self.audio_out.put(chunk)

    async def finish(self):
        pass                                             # nothing is buffered across sentences

    async def close(self):                               # barge-in: stop emitting this turn's audio
        self._closed = True


class CartesiaTTS:
    def __init__(self):
        from cartesia import AsyncCartesia  # lazy
        self.client = AsyncCartesia(api_key=config.CARTESIA_API_KEY)

    def open(self, audio_out: asyncio.Queue) -> CartesiaContext:
        return CartesiaContext(self.client, audio_out)


# ── Mock: prints what it "speaks", sleeps to simulate speaking time (interruptible). ──
class MockTTSContext:
    def __init__(self):
        self._closed = False

    async def push(self, text: str):
        if self._closed or not text.strip():
            return
        # Simulate speaking time. This await is where barge-in cancellation lands.
        await asyncio.sleep(min(1.2, 0.25 + 0.03 * len(text)))

    async def finish(self):
        pass

    async def close(self):
        self._closed = True


class MockTTS:
    def open(self, audio_out=None) -> MockTTSContext:
        return MockTTSContext()


def make_tts(name: str):
    return {"cartesia": CartesiaTTS, "mock": MockTTS}[name]()
