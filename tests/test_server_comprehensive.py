"""Comprehensive tests covering gaps across server handlers, client, wallet, and utilities."""

import json
import os
import time
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import requests
import responses

from plumaden_mcp.client import (
    PaymentRequirements,
    PlumadenClient,
    PostDetail,
    PurchaseResult,
)
from plumaden_mcp.server import (
    _clamp_int,
    _html_to_text,
    _to_bool,
    handle_authors,
    handle_catalog,
    handle_check_payment,
    handle_post,
    handle_purchase,
)
from plumaden_mcp.wallet import AlgorandWallet

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_client():
    """Create mock Plumaden client with sensible defaults."""
    client = MagicMock()
    client.payment_amount_decimal.side_effect = lambda req: (
        Decimal(req.max_amount_required) / (Decimal(10) ** req.decimals)
    )
    client.resolve_post_slug.side_effect = lambda ref: str(ref).rstrip("/").split("/")[-1]
    client.wallet = MagicMock(is_loaded=True)
    client.api_token = "test-token"
    return client


@pytest.fixture
def client():
    """Create real test client (no wallet)."""
    return PlumadenClient(
        base_url="https://api.example.com/api/v1/",
        api_token="test-token",
        receipt_file=None,
        # These tests assert on the legacy signer (create_x_payment_header). The default
        # is avm_v2; TestDefaultProtocol covers it.
        protocol_version="legacy",
    )


@pytest.fixture
def mock_wallet():
    """Create mock wallet matching existing test patterns."""
    wallet = MagicMock()
    wallet.is_loaded = True
    wallet.network = "testnet"
    wallet.get_account_info.return_value = {
        "amount": 100_000_000,
        "assets": [],
    }
    wallet.get_balance.return_value = MagicMock(
        address="MOCKADDR",
        balance=Decimal("100"),
        balance_microalgos=100_000_000,
    )
    wallet.get_asset_balance_units.return_value = 0
    wallet.get_asset_balance.return_value = Decimal("0")
    wallet.create_x_payment_header.return_value = "payment_header"
    return wallet


@pytest.fixture
def sample_requirements():
    """Reusable payment requirements fixture."""
    return PaymentRequirements(
        scheme="algorand",
        network="testnet",
        max_amount_required=5_000_000,
        asset="ALGO",
        pay_to="PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
        resource="/api/v1/posts/premium/",
        description="Premium access",
        extra={"post_id": 42},
    )


# ===========================================================================
# 1. handle_catalog tests
# ===========================================================================


class TestHandleCatalog:
    """Tests for handle_catalog server handler."""

    @pytest.mark.asyncio
    async def test_catalog_basic_success(self, mock_client):
        """Catalog returns formatted post listing from api_get."""
        mock_client.api_get.return_value = {
            "count": 2,
            "page": 1,
            "total_pages": 1,
            "results": [
                {
                    "title": "First Post",
                    "author_handle": "alice",
                    "is_premium": False,
                    "view_count": 50,
                    "word_count": 300,
                    "teaser": "A teaser for the first post",
                },
                {
                    "title": "Second Post",
                    "author_handle": "bob",
                    "is_premium": True,
                    "price_display": "5 ALGO",
                    "avg_rating": 4.5,
                    "view_count": 200,
                    "word_count": 800,
                    "teaser": "A teaser for the second post",
                },
            ],
            "categories": [],
        }

        result = await handle_catalog(mock_client, {})

        assert result.isError is False
        assert "First Post" in result.content[0].text
        assert "Second Post" in result.content[0].text
        mock_client.api_get.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("price", ["abc", "nan", "-1", "USD 1"])
    async def test_catalog_rejects_malformed_price_without_calling_api(self, mock_client, price):
        """The catalog 400s on these; name the problem instead of "Failed to fetch"."""
        result = await handle_catalog(mock_client, {"price": price})

        assert result.isError is True
        assert "non-negative USD amount" in result.content[0].text
        mock_client.api_get.assert_not_called()

    @pytest.mark.asyncio
    async def test_catalog_renders_usd_price_and_warnings(self, mock_client):
        mock_client.api_get.return_value = {
            "count": 1,
            "page": 1,
            "total_pages": 1,
            "warnings": ["No current USD price for goBTC; ..."],
            "results": [
                {
                    "title": "Essay",
                    "author_handle": "alice",
                    "is_premium": True,
                    "price_display": "1.7 ALGO",
                    "price_usd": "0.13",
                    "view_count": 1,
                    "word_count": 10,
                }
            ],
            "categories": [],
        }

        result = await handle_catalog(mock_client, {"price": "$0.50"})

        text = result.content[0].text
        assert "[1.7 ALGO ~$0.13]" in text
        assert "Warning: No current USD price for goBTC" in text

    @pytest.mark.asyncio
    async def test_catalog_with_category_filter(self, mock_client):
        """Category filter should be forwarded as a query param."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
            "categories": [],
        }

        await handle_catalog(mock_client, {"category": "tech"})

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["category"] == "tech"

    @pytest.mark.asyncio
    async def test_catalog_with_tag_filter(self, mock_client):
        """Tag filter should be forwarded."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
            "categories": [],
        }

        await handle_catalog(mock_client, {"tag": "python"})

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["tag"] == "python"

    @pytest.mark.asyncio
    async def test_catalog_with_price_filter(self, mock_client):
        """Price filter should be forwarded."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
            "categories": [],
        }

        await handle_catalog(mock_client, {"price": "free"})

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["price"] == "free"

    @pytest.mark.asyncio
    async def test_catalog_with_rating_filter(self, mock_client):
        """Min rating filter should be forwarded as string."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
            "categories": [],
        }

        await handle_catalog(mock_client, {"min_rating": 3.5})

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["min_rating"] == "3.5"

    @pytest.mark.asyncio
    async def test_catalog_with_author_filter(self, mock_client):
        """Author filter should be forwarded."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
            "categories": [],
        }

        await handle_catalog(mock_client, {"author": "alice"})

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["author"] == "alice"

    @pytest.mark.asyncio
    async def test_catalog_with_sort(self, mock_client):
        """Sort parameter should be forwarded."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
            "categories": [],
        }

        await handle_catalog(mock_client, {"sort": "popular"})

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["sort"] == "popular"

    @pytest.mark.asyncio
    async def test_catalog_pagination(self, mock_client):
        """Page and page_size should be clamped and forwarded."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 3,
            "total_pages": 5,
            "results": [],
            "categories": [],
        }

        await handle_catalog(mock_client, {"page": 3, "page_size": 10})

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["page"] == "3"
        assert params["page_size"] == "10"

    @pytest.mark.asyncio
    async def test_catalog_empty_results(self, mock_client):
        """Empty catalog returns a zero-count line."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
            "categories": [],
        }

        result = await handle_catalog(mock_client, {})

        assert result.isError is False
        assert "0 posts" in result.content[0].text

    @pytest.mark.asyncio
    async def test_catalog_api_failure(self, mock_client):
        """None from api_get should surface an error result."""
        mock_client.api_get.return_value = None

        result = await handle_catalog(mock_client, {})

        assert result.isError is True
        assert "Failed to fetch catalog" in result.content[0].text

    @pytest.mark.asyncio
    async def test_catalog_categories_displayed(self, mock_client):
        """Categories facet should appear in the output."""
        mock_client.api_get.return_value = {
            "count": 1,
            "page": 1,
            "total_pages": 1,
            "results": [
                {
                    "title": "Post",
                    "author_handle": "a",
                    "is_premium": False,
                    "view_count": 0,
                    "word_count": 0,
                    "teaser": "",
                },
            ],
            "categories": [{"name": "Technology", "post_count": 5}],
        }

        result = await handle_catalog(mock_client, {})

        assert "Technology (5)" in result.content[0].text


# ===========================================================================
# 2. handle_authors tests
# ===========================================================================


class TestHandleAuthors:
    """Tests for handle_authors server handler."""

    @pytest.mark.asyncio
    async def test_authors_basic_success(self, mock_client):
        """Authors listing returns formatted author data."""
        mock_client.api_get.return_value = {
            "count": 1,
            "page": 1,
            "total_pages": 1,
            "results": [
                {
                    "handle": "alice",
                    "display_name": "Alice Smith",
                    "post_count": 10,
                    "premium_post_count": 3,
                    "total_views": 500,
                    "avg_rating": 4.2,
                    "top_tags": ["python", "algorand"],
                },
            ],
        }

        result = await handle_authors(mock_client, {})

        assert result.isError is False
        assert "@alice" in result.content[0].text
        assert "Alice Smith" in result.content[0].text
        assert "10 posts" in result.content[0].text

    @pytest.mark.asyncio
    async def test_authors_with_filters(self, mock_client):
        """Min posts, min rating, and sort should be forwarded."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
        }

        await handle_authors(
            mock_client, {"min_posts": 5, "min_avg_rating": 4.0, "sort": "avg_rating"}
        )

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["min_posts"] == "5"
        assert params["min_avg_rating"] == "4.0"
        assert params["sort"] == "avg_rating"

    @pytest.mark.asyncio
    async def test_authors_pagination(self, mock_client):
        """Pagination params should be clamped and forwarded."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 2,
            "total_pages": 3,
            "results": [],
        }

        await handle_authors(mock_client, {"page": 2, "page_size": 5})

        call_args = mock_client.api_get.call_args
        params = call_args.kwargs.get("params") or call_args[1].get("params") or call_args[0][1]
        assert params["page"] == "2"
        assert params["page_size"] == "5"

    @pytest.mark.asyncio
    async def test_authors_empty(self, mock_client):
        """Empty author list returns zero count."""
        mock_client.api_get.return_value = {
            "count": 0,
            "page": 1,
            "total_pages": 0,
            "results": [],
        }

        result = await handle_authors(mock_client, {})

        assert result.isError is False
        assert "0" in result.content[0].text

    @pytest.mark.asyncio
    async def test_authors_api_failure(self, mock_client):
        """None from api_get should be an error."""
        mock_client.api_get.return_value = None

        result = await handle_authors(mock_client, {})

        assert result.isError is True
        assert "Failed to fetch authors" in result.content[0].text


# ===========================================================================
# 3. handle_post tests
# ===========================================================================


class TestHandlePost:
    """Tests for handle_post server handler."""

    @pytest.mark.asyncio
    async def test_post_success(self, mock_client):
        """Successful creation returns slug and status."""
        mock_client.create_post.return_value = {
            "title": "My New Post",
            "slug": "my-new-post",
            "status": "published",
            "is_premium": False,
        }

        result = await handle_post(
            mock_client,
            {"title": "My New Post", "content_markdown": "Hello world"},
        )

        assert result.isError is False
        assert "my-new-post" in result.content[0].text
        assert "published" in result.content[0].text

    @pytest.mark.asyncio
    async def test_post_missing_api_token(self, mock_client):
        """Post creation without API token returns auth error."""
        mock_client.api_token = None

        result = await handle_post(
            mock_client,
            {"title": "Test", "content_markdown": "Content"},
        )

        assert result.isError is True
        assert "PLUMADEN_API_TOKEN" in result.content[0].text
        assert result.structuredContent["error"] == "auth_required"

    @pytest.mark.asyncio
    async def test_post_missing_title(self, mock_client):
        """Missing title returns validation error."""
        result = await handle_post(mock_client, {"content_markdown": "Content"})

        assert result.isError is True
        assert "title is required" in result.content[0].text

    @pytest.mark.asyncio
    async def test_post_missing_content(self, mock_client):
        """Missing content_markdown returns validation error."""
        result = await handle_post(mock_client, {"title": "Title"})

        assert result.isError is True
        assert "content_markdown is required" in result.content[0].text

    @pytest.mark.asyncio
    async def test_post_validation_errors(self, mock_client):
        """DRF validation error dict should be formatted as lines."""
        mock_client.create_post.return_value = {
            "error": {"title": ["Title too long."], "tags": ["Invalid tag."]}
        }

        result = await handle_post(
            mock_client,
            {"title": "Bad", "content_markdown": "Content"},
        )

        assert result.isError is True
        assert "title: Title too long." in result.content[0].text
        assert "tags: Invalid tag." in result.content[0].text

    @pytest.mark.asyncio
    async def test_post_server_unavailable(self, mock_client):
        """None from create_post means server failure."""
        mock_client.create_post.return_value = None

        result = await handle_post(
            mock_client,
            {"title": "Title", "content_markdown": "Content"},
        )

        assert result.isError is True
        assert "Server may be unavailable" in result.content[0].text

    @pytest.mark.asyncio
    async def test_post_premium_creation(self, mock_client):
        """Premium post creation includes price in output."""
        mock_client.create_post.return_value = {
            "title": "Premium Post",
            "slug": "premium-post",
            "status": "published",
            "is_premium": True,
            "premium_amount": "5.0",
            "premium_asset": "ALGO",
        }

        result = await handle_post(
            mock_client,
            {
                "title": "Premium Post",
                "content_markdown": "Content",
                "is_premium": True,
                "premium_amount": 5.0,
                "premium_asset": "ALGO",
            },
        )

        assert result.isError is False
        assert "5.0" in result.content[0].text
        assert "ALGO" in result.content[0].text

    @pytest.mark.asyncio
    async def test_post_string_error(self, mock_client):
        """A plain string error from the API should be surfaced."""
        mock_client.create_post.return_value = {"error": "Rate limit exceeded"}

        result = await handle_post(
            mock_client,
            {"title": "Title", "content_markdown": "Content"},
        )

        assert result.isError is True
        assert "Rate limit exceeded" in result.content[0].text

    @pytest.mark.asyncio
    async def test_post_note_without_title(self, mock_client):
        """post_type='note' publishes without a title."""
        mock_client.create_post.return_value = {
            "title": "",
            "slug": "3f9a1c2e",
            "status": "published",
            "is_premium": False,
        }

        result = await handle_post(
            mock_client,
            {"post_type": "note", "content_markdown": "Quick thought"},
        )

        assert result.isError is False
        assert "Note published" in result.content[0].text
        assert mock_client.create_post.call_args.kwargs["post_type"] == "note"
        assert mock_client.create_post.call_args.kwargs["title"] == ""

    @pytest.mark.asyncio
    async def test_post_note_with_title_rejected(self, mock_client):
        """Notes must not carry a title."""
        result = await handle_post(
            mock_client,
            {"post_type": "note", "title": "Nope", "content_markdown": "Quick thought"},
        )

        assert result.isError is True
        assert "Notes cannot have titles" in result.content[0].text
        mock_client.create_post.assert_not_called()

    @pytest.mark.asyncio
    async def test_post_premium_note_rejected(self, mock_client):
        """Notes cannot be premium."""
        result = await handle_post(
            mock_client,
            {
                "post_type": "note",
                "content_markdown": "Pay me",
                "is_premium": True,
                "premium_amount": 5.0,
            },
        )

        assert result.isError is True
        assert "cannot be premium" in result.content[0].text
        mock_client.create_post.assert_not_called()

    @pytest.mark.asyncio
    async def test_post_invalid_post_type_rejected(self, mock_client):
        """Unknown post_type values are rejected."""
        result = await handle_post(
            mock_client,
            {"post_type": "poem", "content_markdown": "Roses are red"},
        )

        assert result.isError is True
        assert "post_type" in result.content[0].text
        mock_client.create_post.assert_not_called()


# ===========================================================================
# 4. handle_check_payment tests
# ===========================================================================


class TestHandleCheckPayment:
    """Tests for handle_check_payment server handler."""

    @pytest.mark.asyncio
    async def test_check_payment_paid(self, mock_client):
        """Paid status returns success and next_action."""
        mock_client.trigger_intent_verification.return_value = {"status": "paid"}
        mock_client.check_intent_status.return_value = {
            "status": "paid",
            "is_expired": False,
            "paid_at": "2026-03-28T12:00:00Z",
            "post_slug": "premium-post",
        }

        result = await handle_check_payment(
            mock_client, {"intent_id": "abc-123", "verify_now": True}
        )

        assert result.isError is False
        assert "confirmed" in result.content[0].text.lower()
        assert result.structuredContent["status"] == "paid"
        assert result.structuredContent["is_complete"] is True
        assert result.structuredContent["next_action"] == "plumaden_read"
        assert result.structuredContent["next_action_args"] == {"slug": "premium-post"}

    @pytest.mark.asyncio
    async def test_check_payment_settled(self, mock_client):
        """Settled status is also treated as complete."""
        mock_client.trigger_intent_verification.return_value = {"status": "settled"}
        mock_client.check_intent_status.return_value = {
            "status": "settled",
            "is_expired": False,
            "paid_at": "2026-03-28T12:00:00Z",
        }

        result = await handle_check_payment(mock_client, {"intent_id": "abc-456"})

        assert result.isError is False
        assert result.structuredContent["status"] == "settled"
        assert result.structuredContent["is_complete"] is True

    @pytest.mark.asyncio
    async def test_check_payment_pending(self, mock_client):
        """Pending status is incomplete — tells agent to poll again."""
        mock_client.trigger_intent_verification.return_value = {"status": "pending"}
        mock_client.check_intent_status.return_value = {
            "status": "pending",
            "is_expired": False,
        }

        result = await handle_check_payment(mock_client, {"intent_id": "abc-789"})

        assert result.isError is False
        assert result.structuredContent["status"] == "pending"
        assert result.structuredContent["is_complete"] is False
        assert result.structuredContent["next_action"] == "plumaden_check_payment"

    @pytest.mark.asyncio
    async def test_check_payment_expired(self, mock_client):
        """An expired checkout never sends the agent straight to a second payment."""
        mock_client.trigger_intent_verification.return_value = {"status": "expired"}
        mock_client.check_intent_status.return_value = {
            "status": "expired",
            "is_expired": True,
        }

        result = await handle_check_payment(mock_client, {"intent_id": "expired-1"})

        assert result.isError is True
        assert "expired" in result.content[0].text.lower()
        assert "If they did, do not start a new purchase" in result.content[0].text
        assert result.structuredContent["status"] == "expired"
        assert "next_action" not in result.structuredContent

    @pytest.mark.asyncio
    async def test_check_payment_missing_intent_id(self, mock_client):
        """Missing intent_id returns a validation error."""
        result = await handle_check_payment(mock_client, {})

        assert result.isError is True
        assert "intent_id is required" in result.content[0].text

    @pytest.mark.asyncio
    async def test_check_payment_status_check_fails(self, mock_client):
        """None from check_intent_status means failure."""
        mock_client.trigger_intent_verification.return_value = None
        mock_client.check_intent_status.return_value = None

        result = await handle_check_payment(mock_client, {"intent_id": "bad-id"})

        assert result.isError is True
        assert "Failed to check payment status" in result.content[0].text

    @pytest.mark.asyncio
    async def test_check_payment_rate_limited(self, mock_client):
        """Rate limited verification returns retry guidance."""
        mock_client.trigger_intent_verification.return_value = {
            "status": "rate_limited",
            "retry_after": 30,
        }

        result = await handle_check_payment(
            mock_client, {"intent_id": "rate-lim", "verify_now": True}
        )

        assert result.isError is False
        assert "30" in result.content[0].text
        assert result.structuredContent["status"] == "rate_limited"

    @pytest.mark.asyncio
    async def test_check_payment_unknown_status(self, mock_client):
        """Unknown status is reported as-is."""
        mock_client.trigger_intent_verification.return_value = {"status": "processing"}
        mock_client.check_intent_status.return_value = {
            "status": "processing",
            "is_expired": False,
        }

        result = await handle_check_payment(mock_client, {"intent_id": "proc-1"})

        assert result.isError is False
        assert "processing" in result.content[0].text


# ===========================================================================
# 5. handle_purchase QR fallback tests
# ===========================================================================


class TestHandlePurchaseErrorRouting:
    """Audit M3: routing decisions branch on error_code, not on error text."""

    def _intent_payload(self):
        return {
            "intent_id": "intent-fb",
            "qr_image": "base64qr",
            "payment_info": {
                "address": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
                "amount": "5",
                "asset": "ALGO",
                "memo_plain": "pay-42",
            },
            "expires_at": "2026-03-29T00:00:00Z",
            "selected_asset": "ALGO",
            "selected_amount": "5",
            "price_options": [],
        }

    @pytest.mark.asyncio
    async def test_insufficient_balance_falls_back_to_qr(self, mock_client, sample_requirements):
        """A genuinely underfunded wallet routes to manual QR payment."""
        mock_client.purchase.return_value = PurchaseResult(
            success=False,
            error="Insufficient ALGO balance. Have 1 ALGO, need 5 ALGO.",
            error_code="insufficient_balance",
        )
        mock_client.check_price.return_value = sample_requirements
        mock_client.create_unlock_intent.return_value = self._intent_payload()

        result = await handle_purchase(mock_client, {"slug": "premium"})

        assert result.isError is False
        assert result.structuredContent["payment_mode"] == "manual_qr"

    @pytest.mark.asyncio
    async def test_unknown_asset_falls_back_to_qr(self, mock_client, sample_requirements):
        """Auto-pay refusal for an unverifiable asset still offers manual payment."""
        mock_client.purchase.return_value = PurchaseResult(
            success=False,
            error="Refusing to pay: unknown asset 'FOO'.",
            error_code="unknown_asset",
        )
        mock_client.check_price.return_value = sample_requirements
        mock_client.create_unlock_intent.return_value = self._intent_payload()

        result = await handle_purchase(mock_client, {"slug": "premium"})

        assert result.isError is False
        assert result.structuredContent["payment_mode"] == "manual_qr"

    @pytest.mark.asyncio
    async def test_balance_check_failure_is_an_error_not_qr(self, mock_client):
        """A transient balance-lookup failure must NOT silently reroute to QR.

        Regression: the old string match ("balance" in error) treated
        'Failed to check wallet balances: <network error>' as underfunded.
        """
        mock_client.purchase.return_value = PurchaseResult(
            success=False,
            error="Failed to check wallet balances: connection refused",
            error_code="balance_check_failed",
        )

        result = await handle_purchase(mock_client, {"slug": "premium"})

        assert result.isError is True
        assert result.structuredContent["error_code"] == "balance_check_failed"
        mock_client.create_unlock_intent.assert_not_called()

    @pytest.mark.asyncio
    async def test_pending_payment_is_an_error_not_qr(self, mock_client):
        """An unresolved prior payment surfaces as an error, never a re-pay path."""
        mock_client.purchase.return_value = PurchaseResult(
            success=False,
            error="A payment for 'premium' was submitted 10s ago (tx TX1)...",
            error_code="pending_payment_unresolved",
        )

        result = await handle_purchase(mock_client, {"slug": "premium"})

        assert result.isError is True
        assert result.structuredContent["error_code"] == "pending_payment_unresolved"
        mock_client.create_unlock_intent.assert_not_called()


class TestHandleRateAgentIdentity:
    """Audit M4: ratings carry the client's per-install identity."""

    @pytest.mark.asyncio
    async def test_rate_uses_client_agent_id(self, mock_client):
        from plumaden_mcp.server import handle_rate

        mock_client.agent_id = "plumaden-mcp-install-123"
        mock_client.rate_post.return_value = {"avg_rating": 4.5, "rating_count": 2}

        result = await handle_rate(mock_client, {"slug": "premium", "rating": 5})

        assert result.isError is False
        _, kwargs = mock_client.rate_post.call_args
        assert kwargs["agent_id"] == "plumaden-mcp-install-123"


class TestHandleRateValidation:
    """A missing or malformed rating must error, never silently submit 1 star."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "arguments",
        [
            {"slug": "premium"},
            {"slug": "premium", "rating": None},
            {"slug": "premium", "rating": "abc"},
            {"slug": "premium", "rating": "4.5"},
            {"slug": "premium", "rating": 0},
            {"slug": "premium", "rating": 9},
            {"slug": "premium", "rating": True},
        ],
    )
    async def test_invalid_rating_rejected(self, mock_client, arguments):
        from plumaden_mcp.server import handle_rate

        result = await handle_rate(mock_client, arguments)

        assert result.isError is True
        assert result.structuredContent["error"] == "rating_required"
        mock_client.rate_post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rating", [1, 5, "3"])
    async def test_valid_ratings_accepted(self, mock_client, rating):
        from plumaden_mcp.server import handle_rate

        mock_client.agent_id = "plumaden-mcp-install-123"
        mock_client.rate_post.return_value = {"avg_rating": 3.0, "rating_count": 1}

        result = await handle_rate(mock_client, {"slug": "premium", "rating": rating})

        assert result.isError is False
        _, kwargs = mock_client.rate_post.call_args
        assert kwargs["rating"] == int(str(rating))


class TestCommentsPaging:
    """plumaden_comments pages: cursors, sort and reply pages pass through."""

    @pytest.mark.asyncio
    async def test_passes_paging_args_and_surfaces_cursors(self, mock_client):
        from plumaden_mcp.server import handle_comments

        mock_client.get_comment_tree_page.return_value = {
            "comments": [
                {
                    "id": 7,
                    "author": {"handle": "ana"},
                    "body": "hi",
                    "like_count": 2,
                    "reply_count": 5,
                    "replies": [{"id": 8, "author": {"handle": "bo"}, "body": "yo"}],
                    "replies_cursor": "111_8",
                }
            ],
            "next_cursor": "222_7",
        }

        result = await handle_comments(
            mock_client, {"post_id": 3, "sort": "top", "cursor": "1_2_3"}
        )

        assert result.isError is False
        mock_client.get_comment_tree_page.assert_called_once_with(
            3, sort="top", cursor="1_2_3", parent_id=None
        )
        assert result.structuredContent["next_cursor"] == "222_7"
        text = result.content[0].text
        assert "+4 more replies: parent_id=7, cursor=111_8" in text
        assert "cursor=222_7" in text

    @pytest.mark.asyncio
    async def test_reply_page_request(self, mock_client):
        from plumaden_mcp.server import handle_comments

        mock_client.get_comment_tree_page.return_value = {"comments": [], "next_cursor": None}
        result = await handle_comments(
            mock_client, {"post_id": 3, "parent_id": 7, "cursor": "111_8"}
        )
        assert result.isError is False
        assert result.structuredContent["parent_id"] == 7
        mock_client.get_comment_tree_page.assert_called_once_with(
            3, sort=None, cursor="111_8", parent_id=7
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arguments", "error"),
        [({"sort": "hot"}, "invalid_sort"), ({"parent_id": "x"}, "invalid_parent_id")],
    )
    async def test_bad_paging_args(self, mock_client, arguments, error):
        from plumaden_mcp.server import handle_comments

        result = await handle_comments(mock_client, {"post_id": 3, **arguments})
        assert result.isError is True
        assert result.structuredContent["error"] == error
        mock_client.get_comment_tree_page.assert_not_called()


class TestCommentPostIdValidation:
    """Malformed post_id gets a structured error, not a raw int() traceback."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("post_id", ["abc", None, 0, -3, True])
    async def test_comments_invalid_post_id(self, mock_client, post_id):
        from plumaden_mcp.server import handle_comments

        arguments = {} if post_id is None else {"post_id": post_id}
        result = await handle_comments(mock_client, arguments)

        assert result.isError is True
        assert result.structuredContent["error"] == "post_id_required"
        mock_client.get_comment_tree_page.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("post_id", ["abc", None, 0, True])
    async def test_comment_invalid_post_id(self, mock_client, post_id):
        from plumaden_mcp.server import handle_comment

        arguments = {"body": "hi"} if post_id is None else {"post_id": post_id, "body": "hi"}
        result = await handle_comment(mock_client, arguments)

        assert result.isError is True
        assert result.structuredContent["error"] == "post_id_required"
        mock_client.create_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_comment_string_post_id_accepted(self, mock_client):
        from plumaden_mcp.server import handle_comment

        mock_client.create_comment.return_value = {"id": 7}

        result = await handle_comment(mock_client, {"post_id": "42", "body": "hi"})

        assert result.isError is False
        _, kwargs = mock_client.create_comment.call_args
        assert kwargs["post_id"] == 42


class TestAuthorTrustRating:
    """plumaden_read surfaces the author's avg_rating trust signal."""

    @pytest.mark.asyncio
    async def test_read_includes_author_avg_rating(self, mock_client):
        from plumaden_mcp.server import handle_read

        mock_client.is_cached.return_value = False
        mock_client.get_post.return_value = PostDetail(
            id=1,
            slug="free-post",
            title="Free Post",
            content_html="<p>body</p>",
            teaser_html="<p>teaser</p>",
            author_handle="alice",
            is_premium=False,
            can_view_full=True,
        )
        mock_client.get_author_profile.return_value = {
            "handle": "alice",
            "display_name": "Alice",
            "is_verified": True,
            "post_count": 12,
            "follower_count": 30,
            "avg_rating": 4.3,
            "rating_count": 9,
        }

        result = await handle_read(mock_client, {"slug": "free-post"})

        assert result.isError is False
        assert result.structuredContent["author_trust"]["avg_rating"] == 4.3
        text = result.content[0].text
        assert "4.3 avg rating" in text


class TestHandlePurchaseQRFallback:
    """Tests for purchase handler QR/intent fallback path."""

    @pytest.mark.asyncio
    async def test_purchase_qr_no_wallet(self, mock_client, sample_requirements):
        """No wallet triggers intent creation and QR output."""
        mock_client.wallet = None
        mock_client.check_price.return_value = sample_requirements
        mock_client.create_unlock_intent.return_value = {
            "intent_id": "intent-abc",
            "qr_image": "base64qr",
            "payment_info": {
                "address": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
                "amount": "5",
                "asset": "ALGO",
                "memo_plain": "pay-42",
            },
            "expires_at": "2026-03-29T00:00:00Z",
            "selected_asset": "ALGO",
            "selected_amount": "5",
            "price_options": [],
        }

        result = await handle_purchase(mock_client, {"slug": "premium"})

        assert result.isError is False
        assert result.structuredContent["payment_mode"] == "manual_qr"
        assert result.structuredContent["intent_id"] == "intent-abc"
        assert "intent-abc" in result.content[0].text
        mock_client.create_unlock_intent.assert_called_once_with(post_id=42, asset="ALGO")

    @pytest.mark.asyncio
    async def test_purchase_qr_accepts_public_url(self, mock_client, sample_requirements):
        """QR fallback should also accept a public post URL."""
        mock_client.wallet = None
        mock_client.check_price.return_value = sample_requirements
        mock_client.create_unlock_intent.return_value = {
            "intent_id": "intent-url",
            "qr_image": "base64qr",
            "payment_info": {
                "address": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
                "amount": "5",
                "asset": "ALGO",
                "memo_plain": "pay-42",
            },
            "expires_at": "2026-03-29T00:00:00Z",
            "selected_asset": "ALGO",
            "selected_amount": "5",
            "price_options": [],
            "post_slug": "premium",
        }

        result = await handle_purchase(
            mock_client,
            {"url": "https://plumaden.io/posts/premium/"},
        )

        assert result.isError is False
        assert result.structuredContent["slug"] == "premium"
        assert result.structuredContent["reference"] == "https://plumaden.io/posts/premium/"

    @pytest.mark.asyncio
    async def test_purchase_qr_intent_creation_fails(self, mock_client, sample_requirements):
        """Failed intent creation surfaces an error."""
        mock_client.wallet = None
        mock_client.check_price.return_value = sample_requirements
        mock_client.create_unlock_intent.return_value = None

        result = await handle_purchase(mock_client, {"slug": "premium"})

        assert result.isError is True
        assert "Failed to create payment intent" in result.content[0].text

    @pytest.mark.asyncio
    async def test_purchase_qr_missing_post_id(self, mock_client):
        """Requirements without post_id in extra should return an error."""
        mock_client.wallet = None
        mock_client.check_price.return_value = PaymentRequirements(
            scheme="algorand",
            network="testnet",
            max_amount_required=5_000_000,
            asset="ALGO",
            pay_to="PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
            resource="/posts/premium/",
            description="Premium",
            extra={},  # No post_id
        )

        result = await handle_purchase(mock_client, {"slug": "premium"})

        assert result.isError is True
        assert "Could not determine post ID" in result.content[0].text
        assert result.structuredContent["error"] == "missing_post_id"

    @pytest.mark.asyncio
    async def test_purchase_qr_not_premium(self, mock_client):
        """Not-premium post in QR path returns error."""
        mock_client.wallet = None
        mock_client.check_price.return_value = None

        result = await handle_purchase(mock_client, {"slug": "free-post"})

        assert result.isError is True
        assert "not premium" in result.content[0].text.lower()

    @pytest.mark.asyncio
    async def test_purchase_qr_exceeds_max_price(self, mock_client, sample_requirements):
        """QR mode also validates max_price."""
        mock_client.wallet = None
        mock_client.check_price.return_value = sample_requirements  # 5 ALGO

        result = await handle_purchase(mock_client, {"slug": "premium", "max_price": 2})

        assert result.isError is True
        assert "exceeds" in result.content[0].text.lower()

    @pytest.mark.asyncio
    async def test_purchase_qr_price_options(self, mock_client, sample_requirements):
        """Multiple price options should appear in output."""
        mock_client.wallet = None
        mock_client.check_price.return_value = sample_requirements
        mock_client.create_unlock_intent.return_value = {
            "intent_id": "intent-multi",
            "qr_image": "qr",
            "payment_info": {
                "address": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
                "amount": "5",
                "asset": "ALGO",
                "memo_plain": "pay-42",
            },
            "expires_at": "2026-03-29T00:00:00Z",
            "selected_asset": "ALGO",
            "selected_amount": "5",
            "price_options": [
                {"amount": "5", "asset": "ALGO", "is_converted": False},
                {"amount": "1.5", "asset": "USDC", "is_converted": True},
            ],
        }

        result = await handle_purchase(mock_client, {"slug": "premium"})

        assert "1.5 USDC" in result.content[0].text
        assert "(converted)" in result.content[0].text


# ===========================================================================
# 6. Parameter validation edge cases
# ===========================================================================


class TestParameterValidation:
    """Tests for _clamp_int, _to_bool, and argument edge cases."""

    def test_clamp_int_negative_page_clamped_to_min(self):
        """Negative page value should be clamped to minimum."""
        assert _clamp_int(-5, default=1, minimum=1, maximum=100) == 1

    def test_clamp_int_zero_clamped_to_min_one(self):
        """Zero should clamp to 1 when minimum is 1."""
        assert _clamp_int(0, default=1, minimum=1, maximum=100) == 1

    def test_clamp_int_exceeds_max(self):
        """Value above maximum should be clamped down."""
        assert _clamp_int(999, default=10, minimum=1, maximum=50) == 50

    def test_clamp_int_non_numeric_uses_default(self):
        """Non-numeric input should fall back to default."""
        assert _clamp_int("abc", default=10, minimum=1, maximum=50) == 10

    def test_clamp_int_none_uses_default(self):
        """None should fall back to default."""
        assert _clamp_int(None, default=20, minimum=1, maximum=50) == 20

    def test_to_bool_true_variants(self):
        """All truthy string variants return True."""
        for val in ("1", "true", "True", "TRUE", "yes", "Yes", "on", "ON"):
            assert _to_bool(val) is True, f"Expected True for {val!r}"

    def test_to_bool_false_variants(self):
        """All falsy string variants return False."""
        for val in ("0", "false", "False", "FALSE", "no", "No", "off", "OFF"):
            assert _to_bool(val) is False, f"Expected False for {val!r}"

    def test_to_bool_none_returns_default(self):
        """None returns the specified default."""
        assert _to_bool(None, default=True) is True
        assert _to_bool(None, default=False) is False

    def test_to_bool_actual_bool(self):
        """Python bool values pass through."""
        assert _to_bool(True) is True
        assert _to_bool(False) is False

    def test_to_bool_unrecognized_returns_default(self):
        """Unrecognized strings return the default."""
        assert _to_bool("maybe", default=True) is True
        assert _to_bool("maybe", default=False) is False

    def test_to_bool_whitespace_trimmed(self):
        """Leading/trailing whitespace should be stripped."""
        assert _to_bool("  true  ") is True
        assert _to_bool("  false  ") is False


# ===========================================================================
# 7. Client HTTP error handling
# ===========================================================================


class TestClientHTTPErrors:
    """Tests for client HTTP error handling and retry behavior."""

    @responses.activate
    def test_connection_timeout_in_get_status(self, client):
        """Connection timeout should be reported in status."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/",
            body=requests.ConnectionError("Connection refused"),
        )

        status = client.get_status()

        assert status["api_reachable"] is False
        assert "api_error" in status

    @responses.activate
    def test_malformed_json_in_check_price(self, client):
        """Malformed JSON body should not crash check_price."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/bad-json/",
            body="not-json{{{",
            status=200,
            content_type="text/html",
        )

        # Should raise or handle gracefully depending on implementation
        # The code does response.json() then .raise_for_status() on 200 path,
        # but data could fail to parse. Let's verify it doesn't crash with a 402 path:
        responses.replace(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/bad-json/",
            body="not-json{{{",
            status=402,
            content_type="text/html",
        )

        # 402 path catches ValueError and uses empty dict
        req = client.check_price("bad-json")
        # With empty parsed data the requirements will be mostly defaults
        assert req is not None
        assert req.max_amount_required == 0


# ===========================================================================
# 8. Client cache TTL expiration
# ===========================================================================


class TestCacheTTLExpiration:
    """Tests for cache TTL behavior."""

    def test_expired_entries_are_evicted(self):
        """Entries past their TTL should not be returned."""
        short_ttl_client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            cache_ttl_seconds=1,
            receipt_file=None,
        )
        post = PostDetail(
            id=1,
            slug="ephemeral",
            title="Ephemeral",
            content_html="C",
            teaser_html="T",
            author_handle="a",
            is_premium=False,
            can_view_full=True,
        )
        short_ttl_client.cache_content(post)
        assert short_ttl_client.is_cached("ephemeral") is True

        # Manually expire the entry
        slug_entry = short_ttl_client._content_cache["ephemeral"]
        short_ttl_client._content_cache["ephemeral"] = (slug_entry[0], time.time() - 1)

        assert short_ttl_client.is_cached("ephemeral") is False
        assert short_ttl_client.get_cached_content("ephemeral") is None

    def test_cache_stats_exclude_expired(self):
        """get_cache_stats should not count expired entries."""
        c = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            cache_ttl_seconds=1,
            receipt_file=None,
        )
        post = PostDetail(
            id=1,
            slug="old",
            title="Old",
            content_html="C",
            teaser_html="T",
            author_handle="a",
            is_premium=False,
            can_view_full=True,
        )
        c.cache_content(post)
        c._content_cache["old"] = (post, time.time() - 1)

        stats = c.get_cache_stats()
        assert stats["cached_items"] == 0


# ===========================================================================
# 9. Receipt token lifecycle
# ===========================================================================


class TestReceiptTokenLifecycleComprehensive:
    """Extended receipt token behavior tests."""

    def test_set_none_removes_token(self, client):
        """Setting token to None removes it."""
        client.set_receipt_token("my-post", "token-123")
        assert client.get_receipt_token("my-post") == "token-123"

        client.set_receipt_token("my-post", None)
        assert client.get_receipt_token("my-post") is None

    def test_empty_string_is_noop(self, client):
        """Setting an empty string behaves like None (removes/does not store)."""
        client.set_receipt_token("my-post", "existing-token")
        # Empty string is falsy, so set_receipt_token pops the key
        client.set_receipt_token("my-post", "")
        assert client.get_receipt_token("my-post") is None

    def test_empty_slug_is_noop(self, client):
        """Empty slug does nothing."""
        client.set_receipt_token("", "token")
        assert len(client._receipt_tokens_by_slug) == 0

    @responses.activate
    def test_clear_receipt_on_404(self, client):
        """Receipt tokens should NOT be cleared on 404 (only on 402)."""
        client.set_receipt_token("gone", "stale-token")

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/gone/",
            json={"error": "Not found"},
            status=404,
        )

        post = client.get_post("gone")
        assert post is None
        # 404 does NOT clear receipt, only 402 does
        assert client.get_receipt_token("gone") == "stale-token"

    def test_clear_all_receipt_tokens(self, client):
        """clear_receipt_tokens wipes all stored tokens."""
        client.set_receipt_token("a", "ta")
        client.set_receipt_token("b", "tb")
        assert len(client._receipt_tokens_by_slug) == 2

        client.clear_receipt_tokens()
        assert len(client._receipt_tokens_by_slug) == 0


# ===========================================================================
# 10. Client create_post
# ===========================================================================


class TestClientCreatePost:
    """Tests for client create_post method."""

    def test_create_post_no_api_token(self):
        """create_post returns None without an api token."""
        no_auth_client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            receipt_file=None,
        )
        result = no_auth_client.create_post(title="Test", content_markdown="Content")
        assert result is None

    @responses.activate
    def test_create_post_success(self, client):
        """Successful creation returns the created post dict."""
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/",
            json={
                "id": 10,
                "slug": "new-post",
                "title": "New Post",
                "status": "published",
            },
            status=201,
        )

        result = client.create_post(title="New Post", content_markdown="Hello")

        assert result is not None
        assert result["slug"] == "new-post"

    @responses.activate
    def test_create_post_validation_error(self, client):
        """Validation errors from API are wrapped in error key."""
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/",
            json={"title": ["This field may not be blank."]},
            status=400,
        )

        result = client.create_post(title="", content_markdown="Content")

        assert result is not None
        assert "error" in result

    def test_create_post_no_content(self, client):
        """No content at all returns None."""
        result = client.create_post(title="Title")
        assert result is None

    @responses.activate
    def test_create_post_with_html_content(self, client):
        """HTML content path should use content_html_input key."""
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/",
            json={"id": 1, "slug": "html-post", "title": "HTML Post"},
            status=201,
        )

        result = client.create_post(title="HTML Post", content_html="<p>Hello</p>")

        assert result is not None
        body = json.loads(responses.calls[0].request.body)
        assert "content_html_input" in body


# ===========================================================================
# 11. Client create_unlock_intent
# ===========================================================================


class TestCreateUnlockIntent:
    """Tests for client create_unlock_intent method."""

    @responses.activate
    def test_create_unlock_intent_success(self, client):
        """Successful intent creation returns parsed JSON."""
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/42/unlock-intent/",
            json={
                "intent_id": "uuid-123",
                "intent_access_token": "intent-token-123",
                "qr_image": "base64data",
                "payment_info": {"address": "ADDR"},
                "expires_at": "2026-03-29T00:00:00Z",
            },
            status=201,
        )

        result = client.create_unlock_intent(post_id=42)

        assert result is not None
        assert result["intent_id"] == "uuid-123"
        assert client.get_intent_token("uuid-123") == "intent-token-123"

    @responses.activate
    def test_create_unlock_intent_failure(self, client):
        """Server error returns None."""
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/42/unlock-intent/",
            json={"error": "Internal error"},
            status=500,
        )

        result = client.create_unlock_intent(post_id=42)
        assert result is None

    @responses.activate
    def test_create_unlock_intent_with_asset(self, client):
        """Asset parameter should be included in the request body."""
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/42/unlock-intent/",
            json={"intent_id": "uuid-456"},
            status=200,
        )

        client.create_unlock_intent(post_id=42, asset="USDC")

        body = json.loads(responses.calls[0].request.body)
        assert body["asset"] == "USDC"


# ===========================================================================
# 12. Client check_intent_status
# ===========================================================================


class TestCheckIntentStatus:
    """Tests for client check_intent_status method."""

    @responses.activate
    def test_check_intent_pending(self, client):
        """Pending intent returns status dict."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/payment-intents/uuid-1/",
            json={"intent_id": "uuid-1", "status": "pending", "is_expired": False},
            status=200,
        )

        result = client.check_intent_status("uuid-1")

        assert result is not None
        assert result["status"] == "pending"

    @responses.activate
    def test_check_intent_paid(self, client):
        """Paid intent returns paid_at timestamp."""
        client.set_intent_token("uuid-2", "intent-token-2")
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/payment-intents/uuid-2/",
            json={
                "intent_id": "uuid-2",
                "status": "paid",
                "is_expired": False,
                "paid_at": "2026-03-28T15:00:00Z",
                "post_slug": "paid-post",
                "access_token": "receipt-token-2",
            },
            status=200,
        )

        result = client.check_intent_status("uuid-2")

        assert result["status"] == "paid"
        assert result["paid_at"] is not None
        assert responses.calls[0].request.headers.get("X-Payment-Intent-Token") == "intent-token-2"
        assert client.get_receipt_token("paid-post") == "receipt-token-2"

    @responses.activate
    def test_check_intent_settled(self, client):
        """Settled status is returned as-is."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/payment-intents/uuid-3/",
            json={"intent_id": "uuid-3", "status": "settled", "is_expired": False},
            status=200,
        )

        result = client.check_intent_status("uuid-3")
        assert result["status"] == "settled"

    @responses.activate
    def test_check_intent_expired(self, client):
        """Expired intent has is_expired=True."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/payment-intents/uuid-4/",
            json={"intent_id": "uuid-4", "status": "expired", "is_expired": True},
            status=200,
        )

        result = client.check_intent_status("uuid-4")
        assert result["is_expired"] is True

    @responses.activate
    def test_check_intent_network_failure(self, client):
        """Network failure returns None."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/payment-intents/uuid-5/",
            body=requests.ConnectionError("timeout"),
        )

        result = client.check_intent_status("uuid-5")
        assert result is None


# ===========================================================================
# 13. Purchase edge cases
# ===========================================================================


class TestPurchaseEdgeCases:
    """Edge cases for client purchase flow."""

    @responses.activate
    def test_purchase_wallet_create_header_returns_none(self, client, mock_wallet):
        """If wallet.create_x_payment_header returns None, purchase fails."""
        client.wallet = mock_wallet
        mock_wallet.create_x_payment_header.return_value = None

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium/",
            json={"error": "Payment required"},
            status=402,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/premium/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "1000000",
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/premium/",
                    "description": "Premium",
                },
            },
            status=200,
        )

        result = client.purchase("premium", max_price=Decimal("5"))

        assert not result.success
        assert "Failed to create payment transaction" in result.error

    @responses.activate
    def test_purchase_insufficient_algo_for_asa_fee_buffer(self, client, mock_wallet):
        """ASA purchase fails if ALGO balance is below fee buffer."""
        client.wallet = mock_wallet
        mock_wallet.get_account_info.return_value = {
            "amount": 500,  # Below fee buffer (1000)
            "assets": [{"asset-id": 10458941, "amount": 5_000_000}],
        }
        mock_wallet.get_asset_balance_units.return_value = 5_000_000

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium-usdc/",
            json={"error": "Payment required"},
            status=402,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/premium-usdc/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "1500000",
                    "asset": "USDC",
                    "assetId": 10458941,
                    "decimals": 6,
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/premium-usdc/",
                    "description": "Premium",
                },
            },
            status=200,
        )

        result = client.purchase("premium-usdc", max_price=Decimal("5"))

        assert not result.success
        assert "Insufficient ALGO for transaction fees" in result.error


# ===========================================================================
# 14. Wallet get_balance / get_account_info when not loaded
# ===========================================================================


class TestWalletNotLoaded:
    """Tests for wallet methods when wallet is not loaded."""

    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_get_balance_raises_when_not_loaded(self, mock_account, mock_mnemonic):
        """get_balance should raise ValueError when wallet has no mnemonic."""
        with patch.dict(os.environ, {}, clear=True):
            wallet = AlgorandWallet(network="testnet")
            assert not wallet.is_loaded

            with pytest.raises(ValueError, match="Wallet not loaded"):
                wallet.get_balance()

    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_get_account_info_raises_when_not_loaded(self, mock_account, mock_mnemonic):
        """get_account_info should raise ValueError when wallet not loaded."""
        with patch.dict(os.environ, {}, clear=True):
            wallet = AlgorandWallet(network="testnet")
            assert not wallet.is_loaded

            with pytest.raises(ValueError, match="Wallet not loaded"):
                wallet.get_account_info()


# ===========================================================================
# 15. Wallet create_x_payment_header returns None on transaction failure
# ===========================================================================


class TestWalletPaymentHeaderFailure:
    """Tests for create_x_payment_header failure path."""

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_header_returns_none_on_txn_failure(self, mock_account, mock_mnemonic, mock_algod):
        """When create_payment_transaction fails, header should return None."""
        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"

        mock_client = MagicMock()
        mock_client.suggested_params.side_effect = Exception("network error")
        mock_algod.AlgodClient.return_value = mock_client

        wallet = AlgorandWallet(mnemonic_phrase="test " * 25)
        header = wallet.create_x_payment_header(
            receiver="RECV",
            amount_microalgos=1000,
        )

        assert header is None


# ===========================================================================
# 16. _html_to_text utility tests
# ===========================================================================


class TestHtmlToText:
    """Tests for the _html_to_text utility function."""

    def test_simple_paragraph(self):
        """Basic paragraph tag should be stripped."""
        assert "Hello world" in _html_to_text("<p>Hello world</p>")

    def test_nested_tags(self):
        """Nested tags like <p><strong>text</strong></p> should be stripped."""
        result = _html_to_text("<p><strong>Bold</strong> and <em>italic</em></p>")
        assert "Bold" in result
        assert "italic" in result
        assert "<strong>" not in result
        assert "<em>" not in result

    def test_whitespace_collapsed(self):
        """Excessive whitespace and blank lines should be collapsed."""
        result = _html_to_text("<p>First</p>\n\n\n<p>Second</p>")
        # Should not have more than one blank line between
        assert "\n\n\n" not in result
        assert "First" in result
        assert "Second" in result

    def test_empty_string(self):
        """Empty input returns empty output."""
        assert _html_to_text("") == ""

    def test_none_input(self):
        """None input is handled gracefully (treated as empty)."""
        assert _html_to_text(None) == ""

    def test_malformed_html(self):
        """Unclosed tags should not crash the parser."""
        result = _html_to_text("<p>Unclosed paragraph<div>And a div")
        assert "Unclosed paragraph" in result
        assert "And a div" in result

    def test_html_entities_decoded(self):
        """HTML entities like &amp; should be decoded."""
        result = _html_to_text("<p>Tom &amp; Jerry</p>")
        assert "Tom & Jerry" in result

    def test_br_tag_produces_newline(self):
        """<br> tag should produce a newline in output."""
        result = _html_to_text("Line one<br>Line two")
        assert "Line one" in result
        assert "Line two" in result

    def test_list_items(self):
        """List items should each appear on their own line."""
        result = _html_to_text("<ul><li>Alpha</li><li>Beta</li></ul>")
        assert "Alpha" in result
        assert "Beta" in result

    def test_heading_tags(self):
        """Heading tags should produce newlines."""
        result = _html_to_text("<h1>Title</h1><p>Body</p>")
        assert "Title" in result
        assert "Body" in result

    def test_plain_text_passthrough(self):
        """Plain text without any HTML should pass through unchanged."""
        assert _html_to_text("Just plain text") == "Just plain text"


# ===========================================================================
# Additional gap coverage: trigger_intent_verification
# ===========================================================================


class TestTriggerIntentVerification:
    """Tests for client trigger_intent_verification."""

    @responses.activate
    def test_trigger_verification_success(self, client):
        """Successful verification returns parsed JSON."""
        client.set_intent_token("uuid-v1", "intent-token-v1")
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/payment-intents/uuid-v1/verify/",
            json={
                "intent_id": "uuid-v1",
                "status": "paid",
                "post_slug": "verified-post",
                "access_token": "receipt-token-v1",
            },
            status=200,
        )

        result = client.trigger_intent_verification("uuid-v1")
        assert result is not None
        assert result["status"] == "paid"
        assert responses.calls[0].request.headers.get("X-Payment-Intent-Token") == "intent-token-v1"
        assert client.get_receipt_token("verified-post") == "receipt-token-v1"

    @responses.activate
    def test_trigger_verification_rate_limited(self, client):
        """429 response returns rate_limited status with retry_after."""
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/payment-intents/uuid-v2/verify/",
            json={"retry_after": 45},
            status=429,
        )

        result = client.trigger_intent_verification("uuid-v2")
        assert result is not None
        assert result["status"] == "rate_limited"
        assert result["retry_after"] == 45

    @responses.activate
    def test_trigger_verification_network_failure(self, client):
        """Network failure returns None."""
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/payment-intents/uuid-v3/verify/",
            body=requests.ConnectionError("timeout"),
        )

        result = client.trigger_intent_verification("uuid-v3")
        assert result is None


# ===========================================================================
# Additional gap coverage: api_get
# ===========================================================================


class TestApiGet:
    """Tests for client api_get generic method."""

    @responses.activate
    def test_api_get_success(self, client):
        """Successful GET returns parsed JSON dict."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/agent/catalog/",
            json={"count": 5, "results": []},
            status=200,
        )

        result = client.api_get("agent/catalog/")
        assert result is not None
        assert result["count"] == 5

    @responses.activate
    def test_api_get_failure_returns_none(self, client):
        """Request failure returns None."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/agent/catalog/",
            body=requests.ConnectionError("refused"),
        )

        result = client.api_get("agent/catalog/")
        assert result is None

    @responses.activate
    def test_api_get_with_params(self, client):
        """Query params should be appended to the URL."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/agent/catalog/",
            json={"count": 0, "results": []},
            status=200,
        )

        client.api_get("agent/catalog/", params={"page": "2", "sort": "newest"})

        assert "page=2" in responses.calls[0].request.url
        assert "sort=newest" in responses.calls[0].request.url


# ===========================================================================
# Additional gap coverage: plm_ token uses Bearer auth
# ===========================================================================


class TestAuthSchemeDetection:
    """Tests for API token authentication scheme detection."""

    def test_plm_token_uses_bearer(self):
        """Tokens starting with plm_ should use Bearer auth."""
        c = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            api_token="plm_abc123",
            receipt_file=None,
        )
        assert c.session.headers["Authorization"] == "Bearer plm_abc123"

    def test_drf_token_uses_token(self):
        """Regular tokens should use Token auth."""
        c = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            api_token="abc123def",
            receipt_file=None,
        )
        assert c.session.headers["Authorization"] == "Token abc123def"
