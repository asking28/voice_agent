"""Real-mode audio: mic capture (16 kHz mono int16 → Deepgram) and speaker playback
(Cartesia PCM). Imported lazily, only when a real audio provider is used.

Mic callback runs in a SEPARATE THREAD (sounddevice) — hand data to the asyncio loop with
call_soon_threadsafe; never do async work in the callback (doc 03 §5)."""
import asyncio

import config


def _mic_block_frames() -> int:
    return int(config.STT_SAMPLE_RATE * config.MIC_BLOCK_MS / 1000)


async def capture(mic_q: asyncio.Queue, stop: asyncio.Event):
    """Open the mic and stream raw int16 PCM bytes onto mic_q until `stop` is set."""
    import sounddevice as sd
    loop = asyncio.get_running_loop()

    def callback(indata, frames, time_, status):
        if status:
            print("mic status:", status)
        loop.call_soon_threadsafe(mic_q.put_nowait, bytes(indata))

    stream = sd.RawInputStream(
        samplerate=config.STT_SAMPLE_RATE, channels=config.STT_CHANNELS,
        dtype="int16", blocksize=_mic_block_frames(), callback=callback,
    )
    with stream:
        while not stop.is_set():
            await asyncio.sleep(0.1)


class Speaker:
    """Plays Cartesia PCM. flush() drops buffered audio instantly — used for barge-in."""

    def __init__(self):
        import sounddevice as sd
        self._sd = sd
        self.stream = sd.RawOutputStream(
            samplerate=config.TTS_SAMPLE_RATE, channels=1, dtype="int16",
        )
        self.stream.start()

    def write(self, pcm: bytes):
        self.stream.write(pcm)

    def flush(self):
        # barge-in: discard whatever is queued in the device buffer NOW, then resume.
        try:
            self.stream.abort()
            self.stream.start()
        except Exception:
            pass

    def close(self):
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass


async def speaker_task(audio_out: asyncio.Queue, speaker: "Speaker", stop: asyncio.Event):
    """Drain the audio_out queue → device. Cheap to keep running; barge-in clears the queue
    and calls speaker.flush() from the orchestrator."""
    while not stop.is_set():
        pcm = await audio_out.get()
        if pcm:
            await asyncio.to_thread(speaker.write, pcm)   # blocking write off the loop
