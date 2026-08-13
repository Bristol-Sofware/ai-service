"""
RabbitMQ connection factory for ai-service.

Mirrors the topology declared in healthcare-ivr-service-api so both
services agree on exchange/queue names without importing each other.
"""

import os
import time
import threading
import pika
import structlog

logger = structlog.get_logger()

RABBITMQ_HOST     = os.getenv("RABBITMQ_HOST", "localhost")
RABBITMQ_PORT     = int(os.getenv("RABBITMQ_PORT", "5672"))
RABBITMQ_USERNAME = os.getenv("RABBITMQ_USERNAME", "guest")
RABBITMQ_PASSWORD = os.getenv("RABBITMQ_PASSWORD", "guest")
RABBITMQ_VHOST    = os.getenv("RABBITMQ_VHOST", "/")

EXCHANGE     = "ivr.exchange"
DLX          = "ivr.dlx"

QUEUE_DISPATCH     = "ivr.calls.dispatch"
QUEUE_RESULTS      = "ivr.calls.results"
QUEUE_DISPATCH_DLQ = "ivr.calls.dispatch.dlq"
QUEUE_RESULTS_DLQ  = "ivr.calls.results.dlq"

ROUTING_KEY_DISPATCH = "call.dispatch"
ROUTING_KEY_RESULTS  = "call.results"


def _credentials() -> pika.PlainCredentials:
    return pika.PlainCredentials(RABBITMQ_USERNAME, RABBITMQ_PASSWORD)


def create_connection() -> pika.BlockingConnection:
    params = pika.ConnectionParameters(
        host=RABBITMQ_HOST,
        port=RABBITMQ_PORT,
        virtual_host=RABBITMQ_VHOST,
        credentials=_credentials(),
        heartbeat=600,
        blocked_connection_timeout=300,
    )
    return pika.BlockingConnection(params)


def declare_topology(channel: pika.adapters.blocking_connection.BlockingChannel) -> None:
    """Idempotently declare the shared topology."""
    channel.exchange_declare(exchange=DLX, exchange_type="direct", durable=True)
    channel.queue_declare(queue=QUEUE_DISPATCH_DLQ, durable=True)
    channel.queue_declare(queue=QUEUE_RESULTS_DLQ, durable=True)
    channel.queue_bind(exchange=DLX, queue=QUEUE_DISPATCH_DLQ, routing_key=ROUTING_KEY_DISPATCH)
    channel.queue_bind(exchange=DLX, queue=QUEUE_RESULTS_DLQ,  routing_key=ROUTING_KEY_RESULTS)

    channel.exchange_declare(exchange=EXCHANGE, exchange_type="direct", durable=True)

    dlx_args = {"x-dead-letter-exchange": DLX}
    channel.queue_declare(
        queue=QUEUE_DISPATCH,
        durable=True,
        arguments={**dlx_args, "x-dead-letter-routing-key": ROUTING_KEY_DISPATCH},
    )
    channel.queue_declare(
        queue=QUEUE_RESULTS,
        durable=True,
        arguments={**dlx_args, "x-dead-letter-routing-key": ROUTING_KEY_RESULTS},
    )
    channel.queue_bind(exchange=EXCHANGE, queue=QUEUE_DISPATCH, routing_key=ROUTING_KEY_DISPATCH)
    channel.queue_bind(exchange=EXCHANGE, queue=QUEUE_RESULTS,  routing_key=ROUTING_KEY_RESULTS)

    logger.info("rabbitmq.topology_declared")


class RabbitMQConnection:
    """Thread-safe BlockingConnection wrapper with auto-reconnect."""

    def __init__(self) -> None:
        self._lock       = threading.Lock()
        self._connection: pika.BlockingConnection | None = None
        self._channel:    pika.adapters.blocking_connection.BlockingChannel | None = None

    @property
    def channel(self) -> pika.adapters.blocking_connection.BlockingChannel:
        with self._lock:
            if not self._is_open():
                self._reconnect()
            return self._channel

    def connect(self) -> None:
        with self._lock:
            self._reconnect()

    def close(self) -> None:
        with self._lock:
            try:
                if self._channel and self._channel.is_open:
                    self._channel.close()
                if self._connection and self._connection.is_open:
                    self._connection.close()
            except Exception as exc:
                logger.warning("rabbitmq.close_error", error=str(exc))
            finally:
                self._channel    = None
                self._connection = None

    def _is_open(self) -> bool:
        return (
            self._connection is not None
            and self._connection.is_open
            and self._channel is not None
            and self._channel.is_open
        )

    def _reconnect(self, retries: int = 5, delay: float = 5.0) -> None:
        for attempt in range(1, retries + 1):
            try:
                self._connection = create_connection()
                self._channel    = self._connection.channel()
                self._channel.basic_qos(prefetch_count=1)
                declare_topology(self._channel)
                logger.info("rabbitmq.connected", attempt=attempt)
                return
            except Exception as exc:
                logger.error("rabbitmq.connect_failed", attempt=attempt, retries=retries, error=str(exc))
                if attempt < retries:
                    time.sleep(delay)
        raise RuntimeError("RabbitMQ: exhausted connection retries")
