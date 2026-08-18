"""
AI service — result publisher unit tests.

Tests cover:
  - publish_result sends message with correct fields
  - message_id is generated if not provided
  - event field is always "call.result"
  - delivery_mode=2 (persistent)
  - Returns False and does not raise on publish error
"""

import json
import uuid
from unittest.mock import MagicMock


def _make_publisher():
    from infrastructure.rabbitmq.publisher import CallResultPublisher
    pub = CallResultPublisher.__new__(CallResultPublisher)
    pub._conn = MagicMock()
    mock_channel = MagicMock()
    pub._conn.channel = mock_channel
    return pub, mock_channel


class TestCallResultPublisher:
    def test_publish_sets_required_fields(self):
        pub, channel = _make_publisher()
        result = {
            "call_id": 391,
            "batch_id": 10,
            "organization_id": 5,
            "call_status": "completed",
        }
        ok = pub.publish_result(result)

        assert ok is True
        channel.basic_publish.assert_called_once()
        kwargs = channel.basic_publish.call_args[1]

        body = json.loads(kwargs["body"])
        assert body["event"] == "call.result"
        assert body["call_id"] == 391
        assert body["call_status"] == "completed"
        assert "message_id" in body

        assert kwargs["exchange"] == "ivr.exchange"
        assert kwargs["routing_key"] == "call.results"
        assert kwargs["properties"].delivery_mode == 2

    def test_publish_uses_provided_message_id(self):
        pub, channel = _make_publisher()
        mid = str(uuid.uuid4())
        pub.publish_result({"call_id": 1, "message_id": mid})
        kwargs = channel.basic_publish.call_args[1]
        body = json.loads(kwargs["body"])
        assert body["message_id"] == mid

    def test_publish_generates_message_id_if_absent(self):
        pub, channel = _make_publisher()
        pub.publish_result({"call_id": 1})
        kwargs = channel.basic_publish.call_args[1]
        body = json.loads(kwargs["body"])
        assert len(body["message_id"]) == 36  # UUID4 string

    def test_publish_returns_false_on_error(self):
        pub, channel = _make_publisher()
        channel.basic_publish.side_effect = Exception("AMQP channel closed")
        result = pub.publish_result({"call_id": 1})
        assert result is False

    def test_publish_collected_fields_preserved(self):
        pub, channel = _make_publisher()
        result = {
            "call_id": 391,
            "call_status": "completed",
            "collected_fields": {"claim_status": "paid", "claim_number": "12345"},
            "primary_info": "paid",
        }
        pub.publish_result(result)
        body = json.loads(channel.basic_publish.call_args[1]["body"])
        assert body["collected_fields"]["claim_status"] == "paid"
        assert body["primary_info"] == "paid"

    def test_context_manager_connects_and_closes(self):
        from infrastructure.rabbitmq.publisher import CallResultPublisher
        pub = CallResultPublisher.__new__(CallResultPublisher)
        pub._conn = MagicMock()
        pub._conn.channel = MagicMock()

        with pub as p:
            assert p is pub
        pub._conn.close.assert_called_once()
