#!/usr/bin/env python3
"""SDK smoke test for Cartesia (TTS) + Deepgram (STT) — run INSIDE the uv env that has the SDKs.

Same round-trip as test_voice_apis.py (text → TTS → WAV → STT → text), but through the OFFICIAL
SDKs (cartesia==3.3, deepgram-sdk==7.4) instead of raw REST — so it verifies the exact SDK call
shapes you'd use on build day. Both SDKs are Stainless-generated; the shapes below were confirmed
against the installed versions:
  • Cartesia:  client.tts.bytes(...) → ITERATOR of byte chunks (join them)
  • Deepgram7: DeepgramClient(api_key=...) then client.listen.v1.media.transcribe_file(request=bytes, …)

Run (must be `uv run` so the SDKs are importable):
    uv run python test_voice_apis_sdk.py
    uv run python test_voice_apis_sdk.py --text "Hello there"
    uv run python test_voice_apis_sdk.py --audio sample.wav   # Deepgram only, on your own WAV
    uv run python test_voice_apis_sdk.py --no-play

Keys from env or this dir's .env: CARTESIA_API_KEY, DEEPGRAM_API_KEY, CARTESIA_VOICE_ID.
"""
import argparse
import difflib
import os
import subprocess

try:                                              # load this dir's .env (keys live here)
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    load_dotenv()
except ImportError:
    pass

CARTESIA_MODEL = os.environ.get("CARTESIA_MODEL", "sonic-3.5")
CARTESIA_VOICE_ID = os.environ.get("CARTESIA_VOICE_ID", "a0e99841-438c-4a64-b679-ae501e7d6091")
DEEPGRAM_MODEL = os.environ.get("DEEPGRAM_MODEL", "nova-3")
TTS_SAMPLE_RATE = 44100


def _key(name):
    v = os.environ.get(name)
    if not v:
        raise SystemExit(f"❌ {name} not set (env or .env).")
    return v


def cartesia_tts(text, out_path):
    """text → Cartesia SDK → WAV bytes. `.generate()` (the current API; `.bytes()` is deprecated)
    returns a BinaryAPIResponse; `.read()` gives the raw audio bytes."""
    from cartesia import Cartesia
    client = Cartesia(api_key=_key("CARTESIA_API_KEY"))
    resp = client.tts.generate(
        model_id=CARTESIA_MODEL,
        transcript=text,
        voice={"mode": "id", "id": CARTESIA_VOICE_ID},
        output_format={"container": "wav", "encoding": "pcm_s16le", "sample_rate": TTS_SAMPLE_RATE},
        language="en",
    )
    audio = resp.read()
    with open(out_path, "wb") as f:
        f.write(audio)
    return audio


def deepgram_stt(wav_bytes):
    """WAV bytes → Deepgram v7 SDK → transcript."""
    from deepgram import DeepgramClient
    client = DeepgramClient(api_key=_key("DEEPGRAM_API_KEY"))
    resp = client.listen.v1.media.transcribe_file(
        request=wav_bytes,
        model=DEEPGRAM_MODEL,
        smart_format=True,
        punctuate=True,
    )
    try:                                          # pydantic model (attr access)
        return resp.results.channels[0].alternatives[0].transcript
    except AttributeError:                        # dict fallback
        d = resp if isinstance(resp, dict) else resp.model_dump()
        return d["results"]["channels"][0]["alternatives"][0]["transcript"]


def play(path):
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
    ap = argparse.ArgumentParser(description="SDK smoke-test: Cartesia (TTS) + Deepgram (STT).")
    ap.add_argument("--text", default="The quick brown fox jumps over the lazy dog.")
    ap.add_argument("--audio", help="test Deepgram on this WAV instead of Cartesia's output")
    ap.add_argument("--out", default="cartesia_sdk_test.wav")
    ap.add_argument("--no-play", action="store_true")
    args = ap.parse_args()

    if args.audio:
        print(f"🎧 Deepgram SDK STT (model={DEEPGRAM_MODEL}) on {args.audio} …")
        with open(args.audio, "rb") as f:
            print(f"📝 transcript: {deepgram_stt(f.read())!r}")
        print("✅ Deepgram SDK OK")
        return

    print(f"🗣️  Cartesia SDK TTS (model={CARTESIA_MODEL}, voice={CARTESIA_VOICE_ID[:8]}…)")
    print(f'    text: "{args.text}"')
    wav = cartesia_tts(args.text, args.out)
    print(f"✅ Cartesia SDK OK → {args.out} ({len(wav):,} bytes)")

    if not args.no_play:
        print("🔊 playing…" if play(args.out) else "   (no audio player found — skipping playback)")

    print(f"🎧 Deepgram SDK STT (model={DEEPGRAM_MODEL}) on the generated audio …")
    transcript = deepgram_stt(wav)
    print(f"📝 heard: {transcript!r}")

    ratio = difflib.SequenceMatcher(None, words(args.text), words(transcript)).ratio()
    print(f"🔁 round-trip word similarity: {ratio:.0%}")
    print("✅ BOTH SDKs work — round-trip succeeded." if ratio >= 0.6 else
          "⚠️  Both responded, but transcript differs a lot — check voice/model/format.")


if __name__ == "__main__":
    main()
