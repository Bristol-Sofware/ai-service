"""
Standalone RabbitMQ publisher for call results to the backend.

Run:
    python -m scripts.queues.call_result_sender

Pattern mirrors fbs-scribe-notes pcc_sender.py / Sender.

Use cases
---------
• Inject a synthetic result during development / testing.
• Re-publish a result that was lost due to a crash (recovery script).
• Integration tests that verify the backend CallResultConsumer logic.
"""

import sys
import os
from dotenv import load_dotenv

load_dotenv(override=True)

_APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

import json
import uuid
from datetime import datetime, timezone

import pika
import pika.exceptions
import structlog

from config import settings
from infrastructure.rabbitmq.connection import (
    EXCHANGE,
    ROUTING_KEY_RESULTS,
    declare_topology,
)

logger = structlog.get_logger()


class CallResultSender:
    """
    Standalone RabbitMQ publisher for call-result messages.

    Creates a fresh connection per send_result() call (mirrors pcc_sender.py).
    Thread-safe — instantiate once, call send_result() from any thread.
    """

    def __init__(self, rabbitmq_config: dict | None = None) -> None:
        self.rabbitmq_config = {
            "host":     settings.RABBITMQ_HOST,
            "port":     settings.RABBITMQ_PORT,
            "vhost":    settings.RABBITMQ_VHOST,
            "exchange": EXCHANGE,
            "username": settings.RABBITMQ_USERNAME,
            "password": settings.RABBITMQ_PASSWORD,
        }
        if rabbitmq_config:
            self.rabbitmq_config.update(rabbitmq_config)

    # ------------------------------------------------------------------
    # Connection factory
    # ------------------------------------------------------------------

    def setup_rabbitmq(
        self,
    ) -> tuple[pika.BlockingConnection, pika.adapters.blocking_connection.BlockingChannel]:
        """Open a fresh connection + channel with topology declared."""
        try:
            credentials = pika.PlainCredentials(
                self.rabbitmq_config["username"],
                self.rabbitmq_config["password"],
            )
            connection = pika.BlockingConnection(
                pika.ConnectionParameters(
                    host=self.rabbitmq_config["host"],
                    port=self.rabbitmq_config["port"],
                    virtual_host=self.rabbitmq_config["vhost"],
                    credentials=credentials,
                    heartbeat=600,
                    blocked_connection_timeout=300,
                )
            )
            channel = connection.channel()
            declare_topology(channel)
            return connection, channel
        except pika.exceptions.AMQPConnectionError as exc:
            logger.error("result_sender.connection_failed", error=str(exc))
            raise

    # ------------------------------------------------------------------
    # Publisher
    # ------------------------------------------------------------------

    def send_result(self, result: dict) -> bool:
        """
        Publish one call-result message to ivr.calls.results.

        Required keys in *result*
        -------------------------
        call_id          int
        batch_id         int
        organization_id  int
        call_status      str  — completed | failed | no_answer | busy | voicemail | cancelled

        Recommended keys
        ----------------
        provider_call_sid   str
        call_duration_seconds int
        recording_url       str
        primary_info        str
        collected_fields    dict  {field_key: value}
        call_overview_summary str
        transcript          list
        completed_at        str  ISO-8601

        Returns True on success, False on publish error.
        """
        message = {
            "message_id": result.get("message_id") or str(uuid.uuid4()),
            "event":      "call.result",
            **result,
        }

        body  = json.dumps(message, default=str).encode()
        props = pika.BasicProperties(
            delivery_mode=2,
            content_type="application/json",
            message_id=message["message_id"],
        )

        connection, channel = self.setup_rabbitmq()
        try:
            channel.basic_publish(
                exchange=self.rabbitmq_config["exchange"],
                routing_key=ROUTING_KEY_RESULTS,
                body=body,
                properties=props,
            )
            logger.info(
                "RESULT_SENT",
                call_id=result.get("call_id"),
                call_status=result.get("call_status"),
                message_id=message["message_id"],
            )
            return True
        except Exception as exc:
            logger.error(
                "result_sender.publish_failed",
                call_id=result.get("call_id"), error=str(exc),
            )
            return False
        finally:
            connection.close()


# ---------------------------------------------------------------------------
# Standalone entry point — inject a synthetic result for testing
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    sender = CallResultSender()

    test_result = {
        "call_id":         9999,
        "batch_id":        1,
        "organization_id": 1,
        "call_code":       "TEST-001",
        "call_status":     "completed",

        "provider_call_sid":       "CA" + "0" * 32,
        "call_duration_seconds":   180,
        "recording_url":           "",

        "primary_info":            "Active",
        "collected_fields":        {"claim_status": "Active"},
        "call_overview_summary":   "Claim is active and processing.",
        "transcript":              [],
        "completed_at":            datetime.now(timezone.utc).isoformat(),
    }

    ok = sender.send_result(test_result)
    print(f"Published: {ok}")
