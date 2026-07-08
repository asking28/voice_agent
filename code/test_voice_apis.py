#!/usr/bin/env python3
"""Standalone smoke test for the Cartesia (TTS) + Deepgram (STT) APIs — STDLIB ONLY.

Round-trips one sentence:  text → Cartesia TTS → WAV → Deepgram STT → text, and checks the
transcript matches. No SDKs, no mic, no external audio file (uses urllib) — so it proves BOTH
API keys work end to end in ~2 seconds. (The SDK shapes churn; the REST endpoints are stable.)

Keys — from the environment, or a .env in the CWD / next to this file:
    CARTESIA_API_KEY   DEEPGRAM_API_KEY
Optional overrides (defaults mirror starter/config.py):
    CARTESIA_MODEL (sonic-3.5)   CARTESIA_VOICE_ID (set one from your Cartesia dashboard)
    CARTESIA_VERSION (2024-11-13)   DEEPGRAM_MODEL (nova-3)

Run:
    python3 test_voice_apis.py                     # full round-trip (Cartesia + Deepgram)
    python3 test_voice_apis.py --text "Hi there"   # custom sentence
    python3 test_voice_apis.py --audio sample.wav  # test Deepgram only, on your own WAV
    python3 test_voice_apis.py --no-play           # don't play the synthesized audio
"""
import argparse
import difflib
import json
import os
import subprocess
import urllib.error
import urllib.request

CARTESIA_URL = "https://api.cartesia.ai/tts/bytes"
DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"
TTS_SAMPLE_RATE = 44100                      # matches starter/config.py (pcm_s16le)

DEFAULTS = {
    "CARTESIA_MODEL": "sonic-3.5",
    # Public fallback voice so the test runs out-of-the-box; OVERRIDE with a voice id from your
    # Cartesia dashboard (config.py leaves this empty on purpose).
    "CARTESIA_VOICE_ID": "a0e99841-438c-4a64-b679-ae501e7d6091",
    "CARTESIA_VERSION": "2024-11-13",        # Cartesia-Version header (governs request schema)
    "DEEPGRAM_MODEL": "nova-3",
}


def load_env():
    """Load .env from the CWD and next to this file. Uses python-dotenv if installed, else a tiny
    stdlib KEY=VALUE parser — so `python3 test_voice_apis.py` works with zero pip installs."""
    paths = [os.path.join(os.getcwd(), ".env"),
             os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")]
    try:
        from dotenv import load_dotenv
        load_dotenv()                        # CWD upward
        for p in paths:
            if os.path.exists(p):
                load_dotenv(p, override=False)
        return
    except ImportError:
        pass
    for p in paths:                          # stdlib fallback: minimal .env parser
        if not os.path.exists(p):
            continue
        with open(p) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def cfg(key):
    return os.environ.get(key) or DEFAULTS.get(key, "")


def cartesia_tts(text, out_path):
    """text → Cartesia → WAV bytes (also written to out_path)."""
    key = os.environ.get("CARTESIA_API_KEY")
    if not key:
        raise SystemExit("❌ CARTESIA_API_KEY not set (env or .env).")
    voice = cfg("CARTESIA_VOICE_ID")
    body = json.dumps({
        "model_id": cfg("CARTESIA_MODEL"),
        "transcript": text,
        "voice": {"mode": "id", "id": voice},
        "output_format": {"container": "wav", "encoding": "pcm_s16le", "sample_rate": TTS_SAMPLE_RATE},
        "language": "en",
    }).encode()
    req = urllib.request.Request(CARTESIA_URL, data=body, method="POST", headers={
        "Cartesia-Version": cfg("CARTESIA_VERSION"),
        "X-API-Key": key,
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            audio = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:600]
        raise SystemExit(
            f"❌ Cartesia HTTP {e.code}: {detail}\n"
            f"   model={cfg('CARTESIA_MODEL')}  voice={voice or '<EMPTY — set CARTESIA_VOICE_ID>'}  "
            f"version={cfg('CARTESIA_VERSION')}\n"
            f"   → 401 = bad key; 'voice'/'not found' = set CARTESIA_VOICE_ID from your dashboard; "
            f"'version' = try CARTESIA_VERSION=2024-06-10.")
    with open(out_path, "wb") as f:
        f.write(audio)
    return audio


def deepgram_stt(wav_bytes):
    """WAV bytes → Deepgram → transcript string."""
    key = os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        raise SystemExit("❌ DEEPGRAM_API_KEY not set (env or .env).")
    url = f"{DEEPGRAM_URL}?model={cfg('DEEPGRAM_MODEL')}&smart_format=true&punctuate=true"
    req = urllib.request.Request(url, data=wav_bytes, method="POST", headers={
        "Authorization": f"Token {key}",
        "Content-Type": "audio/wav",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:600]
        raise SystemExit(f"❌ Deepgram HTTP {e.code}: {detail}\n   → 401 = bad key; 400 = audio format.")
    return data["results"]["channels"][0]["alternatives"][0]["transcript"]


def play(path):
    """Play the WAV with whatever's available (macOS afplay, Linux aplay, ffplay). Best-effort."""
    for cmd in (["afplay", path], ["aplay", path], ["ffplay", "-nodisp", "-autoexit", path]):
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except (FileNotFoundError, subprocess.CalledProcessError):
            continue
    return False


def words(s):
    return "".join(c if (c.isalnum() or c.isspace()) else " " for c in s.lower()).split()


def main():
    ap = argparse.ArgumentParser(description="Smoke-test Cartesia (TTS) + Deepgram (STT).")
    ap.add_argument("--text", default="The quick brown fox jumps over the lazy dog.")
    ap.add_argument("--audio", help="test Deepgram on this WAV instead of Cartesia's output")
    ap.add_argument("--out", default="cartesia_test.wav", help="where to write the synthesized WAV")
    ap.add_argument("--no-play", action="store_true", help="don't play the synthesized audio")
    args = ap.parse_args()
    load_env()

    # STT-only path: transcribe a file you already have (isolates Deepgram).
    if args.audio:
        print(f"🎧 Deepgram STT (model={cfg('DEEPGRAM_MODEL')}) on {args.audio} …")
        with open(args.audio, "rb") as f:
            transcript = deepgram_stt(f.read())
        print(f"📝 transcript: {transcript!r}")
        print("✅ Deepgram OK")
        return

    # Full round-trip.
    print(f"🗣️  Cartesia TTS  (model={cfg('CARTESIA_MODEL')}, voice={cfg('CARTESIA_VOICE_ID')[:8]}…)")
    print(f'    text: "{args.text}"')
    wav = cartesia_tts(args.text, args.out)
    print(f"✅ Cartesia OK → {args.out} ({len(wav):,} bytes)")

    if not args.no_play:
        print("🔊 playing…" if play(args.out) else "   (no audio player found — skipping playback)")

    print(f"🎧 Deepgram STT  (model={cfg('DEEPGRAM_MODEL')}) on the generated audio …")
    transcript = deepgram_stt(wav)
    print(f"📝 heard: {transcript!r}")

    ratio = difflib.SequenceMatcher(None, words(args.text), words(transcript)).ratio()
    print(f"🔁 round-trip word similarity: {ratio:.0%}")
    print("✅ BOTH APIs work — round-trip succeeded." if ratio >= 0.6 else
          "⚠️  Both responded, but the transcript differs a lot — check the voice/model/format.")


if __name__ == "__main__":
    main()
