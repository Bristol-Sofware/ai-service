"""
CallDispatchConsumer — consumes call-dispatch messages from the backend.

The backend's APScheduler publishes one message per pending call to
ivr.calls.dispatch. This consumer:
  1. Validates and parses the dispatch message.
  2. Writes the session via asyncio.run_coroutine_threadsafe so the write goes
     through the exact same SessionStore (and same Redis connection / in-memory
     dict) that the WebSocket handler reads from. This eliminates the sync vs.
     async Redis split that caused claim_context_loaded=False.
  3. Initiates the outbound Twilio call.
  4. Increments the active-call counter so the concurrency limit is enforced.
  5. ACKs the message so pika delivers the next one.

Concurrency: AI_MAX_CONCURRENT_CALLS governs how many calls may be in-flight
at once. If the limit is reached the callback sleeps until a slot opens. With
pika prefetch_count=1, pika cannot deliver another message while the callback
is running, so blocking here is safe.
"""

import asyncio
import json
import threading
import time
from datetime import datetime, timezone

import pika
import structlog

from config import settings
from infrastructure.rabbitmq.connection import (
    RabbitMQConnection,
    QUEUE_DISPATCH,
)

logger = structlog.get_logger()


# ── Active-call counter ───────────────────────────────────────────────────────

class _ActiveCallCounter:
    """
    Thread-safe counter shared between the consumer thread and the async
    WebSocket handlers. Increment on call start; decrement in _finalize.
    """

    def __init__(self) -> None:
        self._n = 0
        self._lock = threading.Lock()

    def increment(self) -> None:
        with self._lock:
            self._n += 1

    def decrement(self) -> None:
        with self._lock:
            self._n = max(0, self._n - 1)

    def value(self) -> int:
        with self._lock:
            return self._n


active_calls = _ActiveCallCounter()


def _to_e164(phone: str) -> str:
    """Strip formatting characters and ensure E.164 (+XXXXXXXXXX) format."""
    import re
    digits = re.sub(r"[^\d+]", "", phone.strip())
    if not digits.startswith("+"):
        digits = "+" + digits
    return digits


# ── Dispatch consumer ─────────────────────────────────────────────────────────

class CallDispatchConsumer:
    """
    Blocking pika consumer that processes call-dispatch messages.

    _loop must be set before start() is called. main.py injects the running
    asyncio event loop so _run_async() can bridge the sync pika callback into
    the async SessionStore without needing a separate sync Redis client.
    """

    def __init__(self) -> None:
        self._conn = RabbitMQConnection()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Async bridge — runs a coroutine on the main event loop and blocks
    # the consumer thread until it completes.
    # ------------------------------------------------------------------

    def _run_async(self, coro, timeout: float = 10.0):
        if self._loop is None:
            raise RuntimeError("Consumer: event loop not injected — set _loop before start()")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        self._running = True
        self._conn.connect()
        logger.info("dispatch_consumer.started", has_loop=self._loop is not None)
        self._consume_loop()

    def stop(self) -> None:
        with self._lock:
            self._running = False
        try:
            ch = self._conn._channel
            if ch and ch.is_open:
                ch.stop_consuming()
        except Exception:
            pass
        self._conn.close()
        logger.info("dispatch_consumer.stopped")

    # ------------------------------------------------------------------
    # Consume loop with auto-reconnect
    # ------------------------------------------------------------------

    def _consume_loop(self) -> None:
        while self._running:
            try:
                channel = self._conn.channel
                channel.basic_consume(
                    queue=QUEUE_DISPATCH,
                    on_message_callback=self._on_message,
                    auto_ack=False,
                )
                logger.info("dispatch_consumer.consuming", queue=QUEUE_DISPATCH)
                channel.start_consuming()
            except pika.exceptions.AMQPConnectionError as exc:
                logger.error("dispatch_consumer.connection_lost", error=str(exc))
                time.sleep(5)
            except Exception as exc:
                if self._running:
                    logger.error("dispatch_consumer.loop_error", error=str(exc))
                    self._conn.close()  # force clean reconnect on next iteration
                    time.sleep(5)

    # ------------------------------------------------------------------
    # Message handler
    # ------------------------------------------------------------------

    def _on_message(
        self,
        ch: pika.adapters.blocking_connection.BlockingChannel,
        method: pika.spec.Basic.Deliver,
        _props: pika.spec.BasicProperties,
        body: bytes,
    ) -> None:
        try:
            msg = json.loads(body.decode())
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.error("dispatch_consumer.malformed_message", error=str(exc))
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        call_id_raw = msg.get("call_id")
        if call_id_raw is None:
            logger.error("dispatch_consumer.missing_call_id", msg_keys=list(msg.keys()))
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        call_id = str(call_id_raw)

        logger.info(
            "DISPATCH_RECEIVED",
            call_id=call_id,
            batch_id=msg.get("batch_id"),
            call_code=msg.get("call_code"),
            patient=msg.get("patient_name"),
            insurance=msg.get("insurance_name"),
            provider_npi=msg.get("provider_npi"),
            redelivered=method.redelivered,
        )

        # Block until a concurrency slot opens (safe with prefetch=1).
        _logged_wait = False
        while active_calls.value() >= settings.AI_MAX_CONCURRENT_CALLS:
            if not _logged_wait:
                logger.info(
                    "dispatch_consumer.concurrency_limit_reached",
                    active=active_calls.value(),
                    limit=settings.AI_MAX_CONCURRENT_CALLS,
                )
                _logged_wait = True
            time.sleep(1)

        # Build session data and write it through the shared SessionStore so
        # the WebSocket handler reads from the exact same backing store.
        try:
            session_data = self._build_session_data(msg)
        except Exception as exc:
            logger.error("dispatch_consumer.session_build_failed", call_id=call_id, error=str(exc))
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        try:
            from infrastructure.redis.session_store import store
            self._run_async(store.set(call_id, session_data))
            logger.info("dispatch_consumer.session_written", call_id=call_id)
        except Exception as exc:
            logger.error("dispatch_consumer.session_write_failed", call_id=call_id, error=str(exc))
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        # Initiate the Twilio call. Session is already in the store, so even
        # if Twilio connects very fast the WebSocket handler will find context.
        call_sid = self._initiate_twilio_call(call_id, msg)
        if call_sid is None:
            try:
                from services import claim_status_service
                self._run_async(
                    claim_status_service.fail_session(call_id, []),
                    timeout=15.0,
                )
            except Exception as _fe:
                logger.warning(
                    "dispatch_consumer.fail_session_error",
                    call_id=call_id,
                    error=str(_fe),
                )
            logger.error("dispatch_consumer.twilio_initiation_failed", call_id=call_id)
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        # Persist call SID into the session + write reverse lookup index.
        try:
            self._run_async(store.update(call_id, {"call_sid": call_sid}))
            self._run_async(store.set_sid_index(call_sid, call_id))
        except Exception as exc:
            logger.warning("dispatch_consumer.sid_update_failed", call_id=call_id, error=str(exc))

        active_calls.increment()
        logger.info(
            "DISPATCH_PROCESSED",
            call_id=call_id,
            call_sid=call_sid,
            active_calls=active_calls.value(),
        )
        ch.basic_ack(delivery_tag=method.delivery_tag)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_session_data(self, msg: dict) -> dict:
        """Convert a dispatch message into the SessionStore format."""
        from domain.models.claim import ClaimStatusRequest
        from domain.models.claim_context import ClaimContext

        # Use `or ""` (not the dict.get default) so that JSON null values
        # are coerced to "" just like absent keys — the default only fires
        # when the key is missing, not when the value is null.
        req = ClaimStatusRequest(
            patient_name=msg.get("patient_name") or "",
            patient_date_of_birth=msg.get("patient_date_of_birth") or "",
            patient_address=msg.get("patient_address") or "",
            insurance_name=msg.get("insurance_name") or "",
            insurance_phone_number=msg.get("insurance_phone_number") or "",
            patient_primary_insurance_policy_id=msg.get("patient_primary_insurance_policy_id") or "",
            provider_name=msg.get("provider_name") or "",
            provider_npi=msg.get("provider_npi") or "",
            provider_ptan=msg.get("provider_ptan") or "",
            provider_tax_id=msg.get("provider_tax_id") or "",
            provider_phone_number=msg.get("provider_phone_number") or "",
            provider_practice_name=msg.get("provider_practice_name") or "",
            provider_practice_address=msg.get("provider_practice_address") or "",
            provider_practice_npi=msg.get("provider_practice_npi") or "",
            procedure_date=msg.get("procedure_date") or "",
            claim_billed_amount=msg.get("claim_billed_amount") or "0",
            provider_callback_number=msg.get("provider_callback_number") or "",
            call_id=str(msg.get("call_id") or ""),
        )
        ctx = ClaimContext.from_request(req)

        logger.info(
            "dispatch_consumer.session_built",
            call_id=str(msg.get("call_id")),
            patient=req.patient_name,
            provider_npi=req.provider_npi,
            provider_tax_id=req.provider_tax_id,
            dos=req.procedure_date,
            insurance=req.insurance_name,
        )

        return {
            "claim_data":    req.model_dump(),
            "claim_context": ctx.model_dump(),
            "current_state": "initial",
            "call_sid":      None,
            "result_status": "pending",
            "result":        None,
            "dispatch": {
                "call_id":         msg.get("call_id"),
                "batch_id":        msg.get("batch_id"),
                "call_code":       msg.get("call_code"),
                "organization_id": msg.get("organization_id"),
                "template_id":     msg.get("template_id"),
                "template_fields": msg.get("template_fields", []),
                "started_at":      datetime.now(timezone.utc).isoformat(),
            },
        }

    def _initiate_twilio_call(self, call_id: str, msg: dict) -> str | None:
        from twilio.rest import Client as TwilioClient

        phone = msg.get("insurance_phone_number", "")
        if not phone:
            logger.error("dispatch_consumer.missing_phone_number", call_id=call_id)
            return None
        phone = _to_e164(phone)

        try:
            twiml_url = f"{settings.PUBLIC_BASE_URL}/twiml/{call_id}"
            client = TwilioClient(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            call = client.calls.create(
                to=phone,
                from_=settings.TWILIO_PHONE_NUMBER,
                url=twiml_url,
                status_callback=f"{settings.PUBLIC_BASE_URL}/calls/status/{call_id}",
                status_callback_method="POST",
                status_callback_event=["no-answer", "busy", "failed", "canceled"],
                record=True,
                recording_channels="mono",
                recording_status_callback=f"{settings.PUBLIC_BASE_URL}/recordings/callback",
                recording_status_callback_method="POST",
            )
            logger.info(
                "dispatch_consumer.twilio_call_created",
                call_id=call_id,
                call_sid=call.sid,
                to=phone,
            )
            return call.sid
        except Exception as exc:
            logger.error(
                "dispatch_consumer.twilio_create_failed",
                call_id=call_id,
                error=str(exc),
            )
            return None
