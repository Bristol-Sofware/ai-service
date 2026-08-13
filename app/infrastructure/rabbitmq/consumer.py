"""
CallJobConsumer — consumes call-dispatch jobs from healthcare-ivr-service-api.

For each message it:
1. Places an outbound Twilio call.
2. Waits for the AI WebSocket session to complete (the existing pipeline).
3. Publishes the call result back via CallResultPublisher.

Run as a background thread or standalone process alongside the FastAPI server.

    python -m infrastructure.rabbitmq.consumer

Integration note
----------------
The existing outbound-call flow lives in app/services/outbound_service.py and
app/api/routes/calls.py.  This consumer calls OutboundCallService directly so
the queue and the REST API share the same dispatch logic.
"""

import json
import time
import threading

import pika
import structlog

from infrastructure.rabbitmq.connection import (
    RabbitMQConnection,
    QUEUE_DISPATCH,
)
from infrastructure.rabbitmq.publisher import CallResultPublisher

logger = structlog.get_logger()


class CallJobConsumer:
    """
    Blocking RabbitMQ consumer.  Spin up in its own thread at startup.

    Usage
    -----
    consumer = CallJobConsumer()
    t = threading.Thread(target=consumer.start, daemon=True)
    t.start()
    # later:
    consumer.stop()
    """

    def __init__(self) -> None:
        self._conn      = RabbitMQConnection()
        self._publisher = CallResultPublisher()
        self._running   = False
        self._lock      = threading.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        self._running = True
        self._conn.connect()
        self._publisher.connect()
        logger.info("rabbitmq.consumer_started", queue=QUEUE_DISPATCH)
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
        self._publisher.close()
        self._conn.close()
        logger.info("rabbitmq.consumer_stopped")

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
                logger.info("rabbitmq.consuming", queue=QUEUE_DISPATCH)
                channel.start_consuming()
            except pika.exceptions.AMQPConnectionError as exc:
                logger.error("rabbitmq.connection_lost", error=str(exc))
                time.sleep(5)
            except Exception as exc:
                if self._running:
                    logger.error("rabbitmq.consumer_error", error=str(exc))
                    time.sleep(5)

    # ------------------------------------------------------------------
    # Message handler
    # ------------------------------------------------------------------

    def _on_message(
        self,
        ch: pika.adapters.blocking_connection.BlockingChannel,
        method: pika.spec.Basic.Deliver,
        _properties: pika.spec.BasicProperties,
        body: bytes,
    ) -> None:
        try:
            data = json.loads(body.decode())
        except json.JSONDecodeError as exc:
            logger.error("rabbitmq.malformed_message", error=str(exc))
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        call_id   = data.get("call_id")
        call_code = data.get("call_code")
        batch_id  = data.get("batch_id")

        logger.info(
            "rabbitmq.call_job_received",
            call_id=call_id,
            call_code=call_code,
            batch_id=batch_id,
        )

        try:
            result = self._process_call_job(data)
        except Exception as exc:
            logger.error("rabbitmq.call_job_error", call_id=call_id, error=str(exc))
            result = {
                "call_status":  "failed",
                "error_message": str(exc),
            }

        # Publish result back regardless of outcome so the management
        # service can always mark the call as finished.
        self._publisher.publish_result(
            call_id               = call_id,
            call_code             = call_code,
            batch_id              = batch_id,
            call_status           = result.get("call_status", "failed"),
            call_duration_seconds = result.get("call_duration_seconds"),
            provider_call_sid     = result.get("provider_call_sid"),
            recording_url         = result.get("recording_url"),
            primary_info          = result.get("primary_info"),
            call_overview_summary = result.get("call_overview_summary"),
            collected_fields      = result.get("collected_fields", []),
            error_message         = result.get("error_message"),
        )

        ch.basic_ack(delivery_tag=method.delivery_tag)

    # ------------------------------------------------------------------
    # Call dispatch logic
    # ------------------------------------------------------------------

    def _process_call_job(self, data: dict) -> dict:
        """
        Place the outbound call and return its result dict.

        Delegates to OutboundCallService which handles Twilio + the AI
        WebSocket pipeline. The service returns a dict matching the
        publisher's keyword arguments.

        If OutboundCallService is not yet wired up, the stub below shows
        the expected return shape so you can integrate incrementally.
        """
        from services.outbound_service import OutboundCallService

        service = OutboundCallService()
        return service.place_call(
            insurance_phone_number           = data["insurance_phone_number"],
            patient_name                     = data["patient_name"],
            patient_date_of_birth            = data["patient_date_of_birth"],
            patient_address                  = data.get("patient_address", ""),
            insurance_name                   = data["insurance_name"],
            insurance_phone_number_param     = data["insurance_phone_number"],
            patient_primary_insurance_policy_id = data["patient_primary_insurance_policy_id"],
            provider_name                    = data["provider_name"],
            provider_npi                     = data["provider_npi"],
            provider_ptan                    = data.get("provider_ptan", ""),
            provider_tax_id                  = data["provider_tax_id"],
            provider_phone_number            = data.get("provider_phone_number", ""),
            provider_practice_name           = data.get("provider_practice_name", ""),
            provider_practice_address        = data.get("provider_practice_address", ""),
            provider_practice_npi            = data.get("provider_practice_npi", ""),
            procedure_date                   = data["procedure_date"],
            claim_billed_amount              = data.get("claim_billed_amount", ""),
            provider_callback_number         = data.get("provider_callback_number", ""),
            # Pass IDs through so the service can attach session metadata
            call_id                          = data["call_id"],
            batch_id                         = data["batch_id"],
        )


# ---------------------------------------------------------------------------
# Standalone entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    consumer = CallJobConsumer()
    try:
        consumer.start()
    except KeyboardInterrupt:
        consumer.stop()
