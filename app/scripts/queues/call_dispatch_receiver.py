"""
Standalone RabbitMQ consumer for call dispatch messages from the backend.

Run:
    python -m scripts.queues.call_dispatch_receiver

Consumes ivr.calls.dispatch, builds claim sessions in Redis, and initiates
Twilio outbound calls.  Pattern mirrors fbs-scribe-notes FaxReceiver /
WebhookMessageQueueConsumer — same setup_rabbitmq / process_message /
consumer_message / stop structure, same auto-reconnect on AMQP error.

Running standalone
------------------
This process replaces the CallDispatchConsumer that is normally embedded
inside FastAPI's lifespan.  Start it alongside the FastAPI app; they share
the same Redis session store so WebSocket handlers can read sessions written
here.

Concurrency
-----------
AI_MAX_CONCURRENT_CALLS is read from the environment.  The active-call counter
is local to this process — if you run multiple dispatcher processes, each
enforces the limit independently against ITS own calls.
"""

import sys
import os
from dotenv import load_dotenv

load_dotenv(override=True)

_APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

import asyncio
import json
import threading
import time
from datetime import datetime, timezone

import pika
import structlog

from config import settings
from infrastructure.rabbitmq.connection import (
    EXCHANGE,
    QUEUE_DISPATCH,
    ROUTING_KEY_DISPATCH,
    declare_topology,
)

logger = structlog.get_logger()


# ---------------------------------------------------------------------------
# Active-call counter (same design as infrastructure/rabbitmq/consumer.py)
# ---------------------------------------------------------------------------

class _ActiveCallCounter:
    def __init__(self) -> None:
        self._n    = 0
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


# ---------------------------------------------------------------------------
# Standalone dispatch consumer
# ---------------------------------------------------------------------------

class CallDispatchReceiver:
    """
    Standalone RabbitMQ consumer for call dispatch.

    Builds ClaimContext sessions in Redis and initiates Twilio calls,
    exactly like the FastAPI-embedded CallDispatchConsumer, but runs as
    a separate process.  Follows the FaxReceiver / pcc_consumer.py pattern.
    """

    def __init__(self) -> None:
        self.rabbitmq_config = {
            "host":     settings.RABBITMQ_HOST,
            "port":     settings.RABBITMQ_PORT,
            "vhost":    settings.RABBITMQ_VHOST,
            "exchange": EXCHANGE,
            "queue":    QUEUE_DISPATCH,
            "username": settings.RABBITMQ_USERNAME,
            "password": settings.RABBITMQ_PASSWORD,
        }
        self.running = True
        self.rabbitmq_connection = None
        self.rabbitmq_channel    = None

        # Dedicated event loop for async Redis calls (shares session_store).
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._loop.run_forever, daemon=True, name="dispatch-receiver-loop"
        )
        self._loop_thread.start()

        # Initialise shared Redis session store.
        from infrastructure.redis.session_store import store as session_store
        self._store = session_store
        asyncio.run_coroutine_threadsafe(
            self._store.startup(
                redis_url=settings.REDIS_URL,
                ttl=settings.SESSION_TTL_SECONDS,
            ),
            self._loop,
        ).result(timeout=15)

        logger.info(
            "dispatch_receiver.initialised",
            queue=QUEUE_DISPATCH,
            max_concurrent=settings.AI_MAX_CONCURRENT_CALLS,
        )
        self.setup_rabbitmq()

    # ------------------------------------------------------------------
    # Async bridge
    # ------------------------------------------------------------------

    def _run_async(self, coro, timeout: float = 10.0):
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    # ------------------------------------------------------------------
    # RabbitMQ lifecycle
    # ------------------------------------------------------------------

    def setup_rabbitmq(self) -> None:
        """Create a fresh BlockingConnection + channel and declare topology."""
        try:
            credentials = pika.PlainCredentials(
                self.rabbitmq_config["username"],
                self.rabbitmq_config["password"],
            )
            parameters = pika.ConnectionParameters(
                host=self.rabbitmq_config["host"],
                port=self.rabbitmq_config["port"],
                virtual_host=self.rabbitmq_config["vhost"],
                credentials=credentials,
                heartbeat=600,
                blocked_connection_timeout=300,
            )
            self.rabbitmq_connection = pika.BlockingConnection(parameters)
            self.rabbitmq_channel    = self.rabbitmq_connection.channel()
            self.rabbitmq_channel.basic_qos(prefetch_count=1)
            declare_topology(self.rabbitmq_channel)
            logger.info("dispatch_receiver.rabbitmq_connected")
        except Exception as exc:
            logger.error("dispatch_receiver.setup_failed", error=str(exc))
            time.sleep(5)
            self.setup_rabbitmq()

    def stop(self) -> None:
        """Graceful shutdown."""
        self.running = False
        if self.rabbitmq_channel and self.rabbitmq_channel.is_open:
            self.rabbitmq_channel.stop_consuming()
        if self.rabbitmq_connection and self.rabbitmq_connection.is_open:
            self.rabbitmq_connection.close()
        try:
            self._run_async(self._store.shutdown(), timeout=5)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        logger.info("dispatch_receiver.stopped")

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    def process_message(
        self,
        ch: pika.adapters.blocking_connection.BlockingChannel,
        method: pika.spec.Basic.Deliver,
        _properties: pika.spec.BasicProperties,
        body: bytes,
    ) -> None:
        """Callback: validate, build session, initiate Twilio call."""
        try:
            msg = json.loads(body.decode())
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.error("dispatch_receiver.malformed_message", error=str(exc))
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        call_id_raw = msg.get("call_id")
        if call_id_raw is None:
            logger.error("dispatch_receiver.missing_call_id", keys=list(msg.keys()))
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        call_id = str(call_id_raw)
        logger.info(
            "DISPATCH_RECEIVED",
            call_id=call_id,
            batch_id=msg.get("batch_id"),
            patient=msg.get("patient_name"),
            insurance=msg.get("insurance_name"),
            redelivered=method.redelivered,
        )

        # Block until a concurrency slot opens (safe with prefetch=1).
        _logged_wait = False
        while active_calls.value() >= settings.AI_MAX_CONCURRENT_CALLS:
            if not _logged_wait:
                logger.info(
                    "dispatch_receiver.concurrency_limit_reached",
                    active=active_calls.value(),
                    limit=settings.AI_MAX_CONCURRENT_CALLS,
                )
                _logged_wait = True
            time.sleep(1)

        # Build session and write to shared Redis store.
        try:
            session_data = self._build_session_data(msg)
            self._run_async(self._store.set(call_id, session_data))
            logger.info("dispatch_receiver.session_written", call_id=call_id)
        except Exception as exc:
            logger.error(
                "dispatch_receiver.session_write_failed",
                call_id=call_id, error=str(exc),
            )
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        # Initiate Twilio call.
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
                    "dispatch_receiver.fail_session_error",
                    call_id=call_id,
                    error=str(_fe),
                )
            logger.error("dispatch_receiver.twilio_initiation_failed", call_id=call_id)
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        # Write call SID + reverse-lookup index.
        try:
            self._run_async(self._store.update(call_id, {"call_sid": call_sid}))
            self._run_async(self._store.set_sid_index(call_sid, call_id))
        except Exception as exc:
            logger.warning(
                "dispatch_receiver.sid_update_warning",
                call_id=call_id, error=str(exc),
            )

        active_calls.increment()
        logger.info(
            "DISPATCH_PROCESSED",
            call_id=call_id,
            call_sid=call_sid,
            active_calls=active_calls.value(),
        )
        ch.basic_ack(delivery_tag=method.delivery_tag)

    # ------------------------------------------------------------------
    # Consume loop
    # ------------------------------------------------------------------

    def consumer_message(self) -> None:
        """Blocking consume loop with auto-reconnect (mirrors FaxReceiver)."""
        while self.running:
            try:
                if self.rabbitmq_channel is None or self.rabbitmq_channel.is_closed:
                    self.setup_rabbitmq()

                self.rabbitmq_channel.basic_consume(
                    queue=self.rabbitmq_config["queue"],
                    on_message_callback=self.process_message,
                    auto_ack=False,
                )
                logger.info("dispatch_receiver.consuming", queue=QUEUE_DISPATCH)
                self.rabbitmq_channel.start_consuming()

            except pika.exceptions.AMQPConnectionError as exc:
                logger.error(
                    "dispatch_receiver.connection_lost", error=str(exc)
                )
                time.sleep(5)
                self.setup_rabbitmq()
            except pika.exceptions.StreamLostError as exc:
                logger.error(
                    "dispatch_receiver.stream_lost", error=str(exc)
                )
                time.sleep(5)
                self.setup_rabbitmq()
            except Exception as exc:
                if self.running:
                    logger.error(
                        "dispatch_receiver.loop_error", error=str(exc)
                    )
                    time.sleep(5)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_session_data(self, msg: dict) -> dict:
        from domain.models.claim import ClaimStatusRequest
        from domain.models.claim_context import ClaimContext

        # Use `or ""` (not the dict.get default) so that JSON null values
        # are coerced to "" just like absent keys — the default only fires
        # when the key is missing, not when the value is null.
        req = ClaimStatusRequest(
            patient_name                         = msg.get("patient_name") or "",
            patient_date_of_birth                = msg.get("patient_date_of_birth") or "",
            patient_address                      = msg.get("patient_address") or "",
            insurance_name                       = msg.get("insurance_name") or "",
            insurance_phone_number               = msg.get("insurance_phone_number") or "",
            patient_primary_insurance_policy_id  = msg.get("patient_primary_insurance_policy_id") or "",
            provider_name                        = msg.get("provider_name") or "",
            provider_npi                         = msg.get("provider_npi") or "",
            provider_ptan                        = msg.get("provider_ptan") or "",
            provider_tax_id                      = msg.get("provider_tax_id") or "",
            provider_phone_number                = msg.get("provider_phone_number") or "",
            provider_practice_name               = msg.get("provider_practice_name") or "",
            provider_practice_address            = msg.get("provider_practice_address") or "",
            provider_practice_npi                = msg.get("provider_practice_npi") or "",
            procedure_date                       = msg.get("procedure_date") or "",
            claim_billed_amount                  = msg.get("claim_billed_amount") or "0",
            provider_callback_number             = msg.get("provider_callback_number") or "",
            call_id                              = str(msg.get("call_id") or ""),
        )
        ctx = ClaimContext.from_request(req)

        logger.info(
            "dispatch_receiver.session_built",
            call_id=str(msg.get("call_id")),
            patient=req.patient_name,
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
            logger.error("dispatch_receiver.missing_phone", call_id=call_id)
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
                recording_status_callback=(
                    f"{settings.PUBLIC_BASE_URL}/recordings/callback"
                ),
                recording_status_callback_method="POST",
            )
            logger.info(
                "dispatch_receiver.twilio_call_created",
                call_id=call_id,
                call_sid=call.sid,
                to=phone,
            )
            return call.sid
        except Exception as exc:
            logger.error(
                "dispatch_receiver.twilio_create_failed",
                call_id=call_id, error=str(exc),
            )
            return None


# ---------------------------------------------------------------------------
# Standalone entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    receiver = CallDispatchReceiver()
    try:
        receiver.consumer_message()
    except KeyboardInterrupt:
        print("\nShutting down CallDispatchReceiver …")
        receiver.stop()
