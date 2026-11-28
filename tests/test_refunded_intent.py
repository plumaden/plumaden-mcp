"""`refunded` (an operator refund) is a terminal intent status for agents."""

from decimal import Decimal
from unittest.mock import MagicMock

import pytest
import responses

from plumaden_mcp.client import PlumadenClient
from plumaden_mcp.server import handle_check_payment

pytestmark = pytest.mark.unit

STATUS_URL = "https://api.example.com/api/v1/payment-intents/{}/"


@pytest.fixture
def client():
    return PlumadenClient(
        base_url="https://api.example.com/api/v1/",
        api_token="test-token",
        receipt_file=None,
    )


def poll(client, intent_id, status):
    responses.add(
        responses.GET,
        STATUS_URL.format(intent_id),
        json={"intent_id": intent_id, "status": status, "is_expired": True},
        status=200,
    )
    return client.check_intent_status(intent_id)


@responses.activate
def test_refunded_releases_the_pending_spend_without_recording_it(client):
    client._record_pending_payment(
        "premium-post", None, Decimal("5"), "USDC", intent_id="intent-r", decimals=6
    )
    assert "premium-post" in client._pending_payments

    result = poll(client, "intent-r", "refunded")

    assert result["status"] == "refunded"
    assert "premium-post" not in client._pending_payments
    # The money came back: nothing is recorded as durable spend.
    assert not any(p.get("intent_id") == "intent-r" for p in client._session_purchases)


@responses.activate
def test_settled_still_records_the_spend(client):
    client._record_pending_payment(
        "premium-post", None, Decimal("5"), "USDC", intent_id="intent-s", decimals=6
    )

    poll(client, "intent-s", "settled")

    assert "premium-post" not in client._pending_payments
    assert any(p.get("intent_id") == "intent-s" for p in client._session_purchases)


@pytest.mark.asyncio
async def test_check_payment_reports_refunded_as_terminal():
    mock_client = MagicMock()
    mock_client.trigger_intent_verification = MagicMock(return_value=None)
    mock_client.check_intent_status = MagicMock(
        return_value={"status": "refunded", "refunded": True, "is_expired": True}
    )

    result = await handle_check_payment(mock_client, {"intent_id": "intent-r"})

    data = result.structuredContent
    assert data["status"] == "refunded"
    assert data["is_complete"] is True
    assert data["next_action"] == "plumaden_purchase"
    assert "refunded" in result.content[0].text.lower()
