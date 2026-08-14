"""
Audio conversion utilities.

Twilio Media Streams: 8 kHz mono 8-bit mu-law (G.711), base64-encoded.
OpenAI TTS output (pcm format): 24 kHz 16-bit mono PCM.
OpenAI STT input: WAV (any sample rate, mono recommended).
"""
import audioop
import base64
import io
import wave

import numpy as np

TWILIO_SAMPLE_RATE = 8000
TTS_SAMPLE_RATE = 24000
STT_SAMPLE_RATE = 8000   # send native 8kHz — no upsampling needed for gpt-4o-mini-transcribe


# ── Decoding inbound Twilio audio ────────────────────────────────────────────

def decode_twilio_chunk(b64_payload: str) -> bytes:
    return base64.b64decode(b64_payload)


def mulaw_to_pcm16(mulaw_bytes: bytes) -> bytes:
    return audioop.ulaw2lin(mulaw_bytes, 2)


def pcm16_to_mulaw(pcm_bytes: bytes) -> bytes:
    return audioop.lin2ulaw(pcm_bytes, 2)


def encode_mulaw_chunk(mulaw_bytes: bytes) -> str:
    return base64.b64encode(mulaw_bytes).decode("ascii")


# ── Resampling ────────────────────────────────────────────────────────────────

def resample_pcm16(pcm_bytes: bytes, from_rate: int, to_rate: int) -> bytes:
    """Integer downsampling uses box-filter averaging (anti-aliased)."""
    if from_rate == to_rate:
        return pcm_bytes
    if from_rate > to_rate and from_rate % to_rate == 0:
        factor = from_rate // to_rate
        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        trim = len(audio) - (len(audio) % factor)
        averaged = audio[:trim].reshape(-1, factor).mean(axis=1)
        return averaged.astype(np.int16).tobytes()
    converted, _ = audioop.ratecv(pcm_bytes, 2, 1, from_rate, to_rate, None)
    return converted


def pcm24k_to_mulaw8k(pcm24k: bytes) -> bytes:
    """
    24 kHz 16-bit PCM → 8 kHz mu-law in one pass.
    Box-filter 3:1 downsample with 2× gain to compensate for energy loss.
    Input length must be a multiple of 6 bytes (3 samples × 2 bytes/sample).
    """
    audio = np.frombuffer(pcm24k, dtype=np.int16).astype(np.float32)
    trim = len(audio) - (len(audio) % 3)
    audio8k = audio[:trim].reshape(-1, 3).mean(axis=1)
    audio8k = np.clip(audio8k * 2.0, -32768, 32767).astype(np.int16)
    return audioop.lin2ulaw(audio8k.tobytes(), 2)


# ── STT preparation ───────────────────────────────────────────────────────────

def pcm8k_to_wav(pcm_bytes: bytes, sample_rate: int = STT_SAMPLE_RATE) -> bytes:
    """Wrap raw 8 kHz 16-bit PCM in a WAV container (in-memory)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm_bytes)
    return buf.getvalue()


# ── VAD ───────────────────────────────────────────────────────────────────────

def is_silence(pcm_bytes: bytes, threshold: int = 500) -> bool:
    if not pcm_bytes:
        return True
    return audioop.rms(pcm_bytes, 2) < threshold


# ── Normalization / silence prefix ────────────────────────────────────────────

def normalize_pcm16(pcm_bytes: bytes, target_rms: int = 6000) -> bytes:
    if not pcm_bytes:
        return pcm_bytes
    rms = audioop.rms(pcm_bytes, 2)
    if rms == 0:
        return pcm_bytes
    gain = min(target_rms / rms, 4.0)
    audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    return np.clip(audio * gain, -32768, 32767).astype(np.int16).tobytes()


def pcm16_bytes_to_float32(pcm_bytes: bytes) -> np.ndarray:
    return np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0


def trim_trailing_silence(pcm: bytes, silence_ms: float, sample_rate: int = 8000) -> bytes:
    """
    Remove trailing silence from a PCM byte string.

    silence_ms is the accumulated silence at the end of the buffer
    (session.silence_ms). Returns pcm unchanged if silence_ms is zero
    or the trim would consume the entire buffer.
    """
    if silence_ms <= 0.0:
        return pcm
    trim_bytes = int(silence_ms / 1000.0 * sample_rate) * 2
    if trim_bytes >= len(pcm):
        return pcm
    return pcm[:-trim_bytes]
