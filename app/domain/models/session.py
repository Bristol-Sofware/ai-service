"""Per-call session state held in the WebSocket handler."""
import asyncio
import time


class CallSession:
    """Audio buffer + conversation state for one active call."""

    __slots__ = (
        "call_id", "call_sid", "stream_sid",
        "pcm_buffer", "silence_ms",
        "conversation_history",
        "pending_hangup",
        "speaking",
        "speaking_since",
        "_utterance_lock",
    )

    def __init__(self, call_id: str, call_sid: str, stream_sid: str) -> None:
        self.call_id = call_id
        self.call_sid = call_sid
        self.stream_sid = stream_sid
        self.pcm_buffer = bytearray()
        self.silence_ms: float = 0.0
        self.conversation_history: list[dict] = []
        self.pending_hangup: bool = False
        self.speaking: bool = False
        self.speaking_since: float = 0.0
        self._utterance_lock = asyncio.Lock()
