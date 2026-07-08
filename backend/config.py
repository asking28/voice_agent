"""Central config. Loads .env if python-dotenv is installed; otherwise reads os.environ.
Mock mode requires none of these — everything has a default."""
import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # mock mode / bare stdlib is fine without dotenv


def env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


# ── API keys ──
CARTESIA_API_KEY = env("CARTESIA_API_KEY")
DEEPGRAM_API_KEY = env("DEEPGRAM_API_KEY")
OPENAI_API_KEY = env("OPENAI_API_KEY")
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")

# ── Model IDs (current as of mid-2026 — see docs, verify on your machine) ──
CARTESIA_MODEL = env("CARTESIA_MODEL", "sonic-3.5")
CARTESIA_VOICE_ID = env("CARTESIA_VOICE_ID", "")   # set from your Cartesia dashboard
DEEPGRAM_MODEL = env("DEEPGRAM_MODEL", "nova-3")
OPENAI_MODEL = env("OPENAI_MODEL", "gpt-4o-mini")
ANTHROPIC_MODEL = env("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")

# ── Audio formats (see doc 03 §6) ──
STT_SAMPLE_RATE = 16000        # mic capture → Deepgram (linear16, mono)
STT_CHANNELS = 1
MIC_BLOCK_MS = 30              # mic frame size in ms
TTS_SAMPLE_RATE = 44100        # Cartesia playback (pcm_s16le)
TTS_ENCODING = "pcm_s16le"
TTS_CONTAINER = "raw"

# ── Turn-taking / endpointing (Deepgram) ──
ENDPOINTING_MS = 300           # silence after speech → speech_final. Lower=snappier, clips slow talkers.
UTTERANCE_END_MS = 1000        # word-timing gap → UtteranceEnd (noise-robust turn end)

# ── Barge-in ──
BARGE_IN_MIN_MS = 200          # ignore blips shorter than this (cough/backchannel debounce)
