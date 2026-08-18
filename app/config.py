"""
Central configuration — reads from environment / .env file.
All OpenAI services (STT, LLM, TTS) share the same LLM_API_KEY.
"""
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def _env_int(key: str, default: int) -> int:
    return int(os.getenv(key, str(default)))


def _env_float(key: str, default: float) -> float:
    return float(os.getenv(key, str(default)))


@dataclass
class Settings:
    # ── Server ───────────────────────────────────────────────────────────
    HOST: str = field(default_factory=lambda: _env("HOST", "0.0.0.0"))
    PORT: int = field(default_factory=lambda: _env_int("PORT", 8001))
    PUBLIC_BASE_URL: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL"))

    # ── OpenAI (shared key for STT + LLM + TTS) ─────────────────────────
    LLM_API_KEY: str = field(default_factory=lambda: _env("LLM_API_KEY") or _env("OPENAI_API_KEY"))
    LLM_BASE_URL: str = field(default_factory=lambda: _env("LLM_BASE_URL", "https://api.openai.com/v1"))

    # ── Model selection ───────────────────────────────────────────────────
    STT_MODEL: str = field(default_factory=lambda: _env("STT_MODEL", "gpt-4o-mini-transcribe"))
    LLM_MODEL: str = field(default_factory=lambda: _env("LLM_MODEL", "gpt-4o-mini"))
    TTS_MODEL: str = field(default_factory=lambda: _env("TTS_MODEL", "gpt-4o-mini-tts"))
    TTS_VOICE: str = field(default_factory=lambda: _env("TTS_VOICE", "nova"))
    TTS_SPEED: float = field(default_factory=lambda: _env_float("TTS_SPEED", 0.9))

    # ── LLM generation ────────────────────────────────────────────────────
    LLM_MAX_TOKENS: int = field(default_factory=lambda: _env_int("LLM_MAX_TOKENS", 120))
    LLM_TEMPERATURE: float = field(default_factory=lambda: _env_float("LLM_TEMPERATURE", 0.4))

    # ── STT ───────────────────────────────────────────────────────────────
    WHISPER_LANGUAGE: str = field(default_factory=lambda: _env("WHISPER_LANGUAGE", "en"))

    # ── VAD / utterance segmentation ──────────────────────────────────────
    SILENCE_MS_TO_END_UTTERANCE: int = field(
        default_factory=lambda: _env_int("SILENCE_MS_TO_END_UTTERANCE", 500)
    )
    MIN_UTTERANCE_MS: int = field(
        default_factory=lambda: _env_int("MIN_UTTERANCE_MS", 250)
    )
    VAD_SILENCE_THRESHOLD: int = field(
        default_factory=lambda: _env_int("VAD_SILENCE_THRESHOLD", 500)
    )
    # Higher threshold used only for "are we being interrupted" detection so
    # IVR side-tones and low-level noise don't cancel our TTS mid-sentence.
    SPEECH_INTERRUPT_THRESHOLD: int = field(
        default_factory=lambda: _env_int("SPEECH_INTERRUPT_THRESHOLD", 1500)
    )

    # ── Twilio ────────────────────────────────────────────────────────────
    TWILIO_ACCOUNT_SID: str = field(default_factory=lambda: _env("TWILIO_ACCOUNT_SID"))
    TWILIO_AUTH_TOKEN: str = field(default_factory=lambda: _env("TWILIO_AUTH_TOKEN"))
    TWILIO_PHONE_NUMBER: str = field(default_factory=lambda: _env("TWILIO_PHONE_NUMBER"))
    TWILIO_SAMPLE_RATE: int = 8000

    # ── Redis ─────────────────────────────────────────────────────────────
    REDIS_URL: str = field(default_factory=lambda: _env("REDIS_URL"))
    SESSION_TTL_SECONDS: int = field(default_factory=lambda: _env_int("SESSION_TTL_SECONDS", 3600))

    # ── HTTP client pool ──────────────────────────────────────────────────
    HTTP_MAX_CONNECTIONS: int = field(default_factory=lambda: _env_int("HTTP_MAX_CONNECTIONS", 200))
    HTTP_KEEPALIVE_CONNECTIONS: int = field(default_factory=lambda: _env_int("HTTP_KEEPALIVE_CONNECTIONS", 50))

    # ── RabbitMQ ──────────────────────────────────────────────────────────
    RABBITMQ_HOST: str = field(default_factory=lambda: _env("RABBITMQ_HOST", "localhost"))
    RABBITMQ_PORT: int = field(default_factory=lambda: _env_int("RABBITMQ_PORT", 5672))
    RABBITMQ_USERNAME: str = field(default_factory=lambda: _env("RABBITMQ_USERNAME", "guest"))
    RABBITMQ_PASSWORD: str = field(default_factory=lambda: _env("RABBITMQ_PASSWORD", "guest"))
    RABBITMQ_VHOST: str = field(default_factory=lambda: _env("RABBITMQ_VHOST", "/"))

    # ── Concurrency / dialer limits ───────────────────────────────────────
    # How many calls the AI service processes concurrently.
    AI_MAX_CONCURRENT_CALLS: int = field(default_factory=lambda: _env_int("AI_MAX_CONCURRENT_CALLS", 10))
    # pika prefetch — keep at 1 so calls are dispatched one at a time per worker.
    RABBITMQ_PREFETCH: int = field(default_factory=lambda: _env_int("RABBITMQ_PREFETCH", 1))


settings = Settings()
