"""Per-call session state held in the WebSocket handler."""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from domain.models.claim_context import ClaimContext, IVRState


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
        "ivr_state",
        "claim_context",
        "template_fields",
        "started_at",
        "expected_claim_count",
        "collected_claims",
    )

    def __init__(self, call_id: str, call_sid: str, stream_sid: str) -> None:
        from domain.models.claim_context import IVRState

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
        self.ivr_state: IVRState = IVRState.INITIAL
        self.claim_context: ClaimContext | None = None
        self.template_fields: list = []
        self.started_at: float = time.monotonic()
        self.expected_claim_count: int = 0
        self.collected_claims: list[dict] = []
