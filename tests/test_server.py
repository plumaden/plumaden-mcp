"""Tests for MCP server."""

from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from plumaden_mcp.client import PaymentRequirements, PostDetail, PostSummary, PurchaseResult
from plumaden_mcp.server import (
    format_post_detail,
    format_post_list,
    handle_check_price,
    handle_list,
    handle_purchase,
    handle_read,
    handle_search,
    handle_status,
    handle_subscribe_tribe,
    handle_wallet_info,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def mock_client():
    """Create mock Plumaden client."""
    client = MagicMock()
    client.payment_amount_decimal.side_effect = lambda req: (
        Decimal(req.max_amount_required) / (Decimal(10) ** req.decimals)
    )
    client.resolve_post_slug.side_effect = lambda ref: str(ref).rstrip("/").split("/")[-1]
    client.wallet = MagicMock(is_loaded=True)
    return client


@pytest.fixture
def sample_post_summary():
    """Create sample post summary."""
    return PostSummary(
        id=1,
        slug="test-post",
        title="Test Post",
        teaser="This is a test post about testing...",
        author_handle="alice",
        is_premium=False,
        view_count=100,
        like_count=10,
    )


@pytest.fixture
def sample_premium_post_summary():
    """Create sample premium post summary."""
    return PostSummary(
        id=2,
        slug="premium-post",
        title="Premium Content",
        teaser="This is premium content...",
        author_handle="bob",
        is_premium=True,
        premium_amount=Decimal("5.0"),
        premium_asset="ALGO",
    )


@pytest.fixture
def sample_post_detail():
    """Create sample post detail."""
    return PostDetail(
        id=1,
        slug="test-post",
        title="Test Post",
        content_html="<p>Full content here</p>",
        teaser_html="<p>Teaser</p>",
        author_handle="alice",
        is_premium=False,
        can_view_full=True,
        tags=["testing", "python"],
        view_count=100,
        like_count=10,
    )


class TestFormatFunctions:
    """Tests for formatting functions."""

    def test_format_post_list_empty(self):
        """Test formatting empty list."""
        result = format_post_list([])
        assert result == "No posts found."

    def test_format_post_list_with_posts(self, sample_post_summary, sample_premium_post_summary):
        """Test formatting list with posts."""
        result = format_post_list([sample_post_summary, sample_premium_post_summary])

        assert "1. Test Post" in result
        assert "2. Premium Content" in result
        assert "[Premium: 5.0 ALGO]" in result
        assert "@alice" in result
        assert "@bob" in result

    def test_format_post_detail(self, sample_post_detail):
        """Test formatting post detail."""
        result = format_post_detail(sample_post_detail)

        assert "# Test Post" in result
        assert "@alice" in result
        assert "testing, python" in result
        assert "Full content here" in result

    def test_format_post_detail_strips_html(self):
        """Test that HTML tags are stripped."""
        post = PostDetail(
            id=1,
            slug="test",
            title="Test",
            content_html="<p><strong>Bold</strong> text</p>",
            teaser_html="",
            author_handle="test",
            is_premium=False,
            can_view_full=True,
        )

        result = format_post_detail(post)
        assert "<p>" not in result
        assert "<strong>" not in result
        assert "Bold text" in result


class TestHandleList:
    """Tests for list action handler."""

    @pytest.mark.asyncio
    async def test_handle_list_success(self, mock_client, sample_post_summary):
        """Test successful list handling."""
        mock_client.list_posts.return_value = [sample_post_summary]

        result = await handle_list(mock_client, {"page": 1, "limit": 10})

        assert len(result.content) == 1
        assert result.isError is False
        assert "Test Post" in result.content[0].text
        assert result.structuredContent["action"] == "list"
        assert result.structuredContent["count"] == 1
        mock_client.list_posts.assert_called_once_with(page=1, page_size=10, post_type=None)

    @pytest.mark.asyncio
    async def test_handle_list_empty(self, mock_client):
        """Test list with no posts."""
        mock_client.list_posts.return_value = []

        result = await handle_list(mock_client, {})

        assert "No posts found" in result.content[0].text


class TestHandleRead:
    """Tests for read action handler."""

    @pytest.mark.asyncio
    async def test_handle_read_success(self, mock_client, sample_post_detail):
        """Test successful read."""
        mock_client.get_post.return_value = sample_post_detail

        result = await handle_read(mock_client, {"slug": "test-post"})

        assert result.isError is False
        assert "Test Post" in result.content[0].text
        mock_client.get_post.assert_called_once_with("test-post")

    @pytest.mark.asyncio
    async def test_handle_read_missing_slug(self, mock_client):
        """Test read without slug."""
        result = await handle_read(mock_client, {})

        assert result.isError is True
        assert "slug or url is required" in result.content[0].text

    @pytest.mark.asyncio
    async def test_handle_read_accepts_url(self, mock_client, sample_post_detail):
        """Public post URLs should be accepted."""
        mock_client.get_post.return_value = sample_post_detail

        result = await handle_read(mock_client, {"url": "https://plumaden.io/posts/test-post/"})

        assert result.isError is False
        assert result.structuredContent["slug"] == "test-post"
        mock_client.get_post.assert_called_once_with("test-post")

    @pytest.mark.asyncio
    async def test_handle_read_premium_content(self, mock_client):
        """Test read of premium content."""
        mock_client.get_post.return_value = None
        mock_client.check_price.return_value = PaymentRequirements(
            scheme="algorand",
            network="testnet",
            max_amount_required=5_000_000,
            asset="ALGO",
            pay_to="PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
            resource="/posts/premium/",
            description="Premium access",
        )

        result = await handle_read(mock_client, {"slug": "premium"})

        assert result.isError is False
        assert "premium content" in result.content[0].text.lower()
        assert "5" in result.content[0].text  # Price
        assert "purchase" in result.content[0].text.lower()
        assert result.structuredContent["requires_payment"] is True
        assert result.structuredContent["payment"]["asset"] == "ALGO"


class TestHandleSearch:
    """Tests for search action handler."""

    @pytest.mark.asyncio
    async def test_handle_search_success(self, mock_client, sample_post_summary):
        """Test successful search."""
        mock_client.search_posts.return_value = [sample_post_summary]

        result = await handle_search(mock_client, {"query": "test"})

        assert result.isError is False
        assert "test" in result.content[0].text.lower()
        assert "Test Post" in result.content[0].text
        assert result.structuredContent["action"] == "search"
        assert result.structuredContent["semantic"] is True
        mock_client.search_posts.assert_called_once_with(query="test", semantic=True, limit=10)

    @pytest.mark.asyncio
    async def test_handle_search_no_query(self, mock_client):
        """Test search without query."""
        result = await handle_search(mock_client, {})

        assert result.isError is True
        assert "query is required" in result.content[0].text

    @pytest.mark.asyncio
    async def test_handle_search_no_results(self, mock_client):
        """Test search with no results."""
        mock_client.search_posts.return_value = []

        result = await handle_search(mock_client, {"query": "nonexistent"})

        assert result.isError is False
        assert "No results" in result.content[0].text
        assert result.structuredContent["count"] == 0

    @pytest.mark.asyncio
    async def test_handle_search_semantic_flag_false(self, mock_client, sample_post_summary):
        """Semantic=false should be forwarded to client search."""
        mock_client.search_posts.return_value = [sample_post_summary]

        result = await handle_search(
            mock_client,
            {"query": "keyword-only", "semantic": False, "limit": 3},
        )

        assert result.isError is False
        assert result.structuredContent["semantic"] is False
        mock_client.search_posts.assert_called_once_with(
            query="keyword-only",
            semantic=False,
            limit=3,
        )


class TestHandleCheckPrice:
    """Tests for check_price action handler."""

    @pytest.mark.asyncio
    async def test_handle_check_price_premium(self, mock_client):
        """Test checking price of premium content."""
        mock_client.check_price.return_value = PaymentRequirements(
            scheme="algorand",
            network="testnet",
            max_amount_required=5_000_000,
            asset="ALGO",
            pay_to="PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
            resource="/posts/premium/",
            description="Access to premium article",
        )
        mock_client.get_wallet_info.return_value = {"balance": 100.0}

        result = await handle_check_price(mock_client, {"slug": "premium"})

        assert result.isError is False
        assert "5" in result.content[0].text  # 5 ALGO
        assert "ALGO" in result.content[0].text
        assert "100" in result.content[0].text  # Balance
        assert "Base units" in result.content[0].text

    @pytest.mark.asyncio
    async def test_handle_check_price_free(self, mock_client):
        """Test checking price of free content."""
        mock_client.check_price.return_value = None

        result = await handle_check_price(mock_client, {"slug": "free-post"})

        assert result.isError is False
        assert "free" in result.content[0].text.lower()


class TestHandlePurchase:
    """Tests for purchase action handler."""

    @pytest.mark.asyncio
    async def test_handle_purchase_success(self, mock_client, sample_post_detail):
        """Test successful purchase."""
        mock_client.purchase.return_value = PurchaseResult(
            success=True,
            post=sample_post_detail,
            tx_id="TX123456",
            amount_paid=Decimal("5.0"),
        )

        result = await handle_purchase(mock_client, {"slug": "premium", "max_price": 10})

        assert result.isError is False
        assert "successful" in result.content[0].text.lower()
        assert "5.0" in result.content[0].text  # Amount paid
        assert "TX123456" in result.content[0].text
        assert "Test Post" in result.content[0].text
        assert result.structuredContent["success"] is True
        assert result.structuredContent["post"]["slug"] == "test-post"

    @pytest.mark.asyncio
    async def test_handle_purchase_failure(self, mock_client):
        """Test failed purchase (non-balance error returns immediately)."""
        mock_client.purchase.return_value = PurchaseResult(
            success=False,
            error="Post not found or not premium",
        )

        result = await handle_purchase(mock_client, {"slug": "expensive"})

        assert result.isError is True
        assert "failed" in result.content[0].text.lower()
        assert "Post not found or not premium" in result.content[0].text

    @pytest.mark.asyncio
    async def test_handle_purchase_missing_slug(self, mock_client):
        """Test purchase without slug."""
        result = await handle_purchase(mock_client, {})

        assert result.isError is True
        assert "slug or url is required" in result.content[0].text


class TestHandleSubscribeTribe:
    @pytest.mark.asyncio
    async def test_wallet_subscription_submits_and_returns_poll_action(self, mock_client):
        mock_client.api_token = "plm_test"
        mock_client.create_tribe_subscription_intent.return_value = {
            "intent_id": "intent-1",
            "selected_amount": "0.001",
            "selected_asset": "goBTC",
            "payment_info": {"address": "PAYTO", "memo_plain": "memo"},
        }
        mock_client.pay_tribe_subscription_intent.return_value = {
            "success": True,
            "intent_id": "intent-1",
            "tx_id": "TX123",
            "status": "submitted",
            "amount": "0.001",
            "asset": "goBTC",
        }

        result = await handle_subscribe_tribe(
            mock_client,
            {"slug": "builders", "asset": "goBTC", "max_price": "0.002"},
        )

        assert result.isError is False
        assert result.structuredContent["payment_mode"] == "wallet"
        assert result.structuredContent["tx_id"] == "TX123"
        assert result.structuredContent["next_action"] == "plumaden_check_payment"

    @pytest.mark.asyncio
    async def test_subscription_without_wallet_returns_qr(self, mock_client):
        mock_client.api_token = "plm_test"
        mock_client.wallet = None
        mock_client.create_tribe_subscription_intent.return_value = {
            "intent_id": "intent-2",
            "selected_amount": "5",
            "selected_asset": "USDC",
            "expires_at": "2026-08-01T12:00:00Z",
            "qr_image": "base64-png",
            "payment_info": {"address": "PAYTO", "memo_plain": "memo"},
        }

        result = await handle_subscribe_tribe(mock_client, {"slug": "writers"})

        assert result.isError is False
        assert result.structuredContent["payment_mode"] == "manual_qr"
        assert result.structuredContent["qr_image"] == "base64-png"


class TestHandleWalletInfo:
    """Tests for wallet_info action handler."""

    @pytest.mark.asyncio
    async def test_handle_wallet_info_success(self, mock_client):
        """Test getting wallet info."""
        mock_client.get_wallet_info.return_value = {
            "address": "ABCD1234",
            "balance": 50.5,
            "balance_microalgos": 50_500_000,
            "network": "testnet",
        }

        result = await handle_wallet_info(mock_client)

        assert result.isError is False
        assert "ABCD1234" in result.content[0].text
        assert "50.5" in result.content[0].text
        assert "testnet" in result.content[0].text
        assert result.structuredContent["action"] == "wallet_info"

    @pytest.mark.asyncio
    async def test_handle_wallet_info_no_wallet(self, mock_client):
        """Test wallet info when no wallet configured."""
        mock_client.get_wallet_info.return_value = None

        result = await handle_wallet_info(mock_client)

        assert result.isError is True
        assert "No wallet configured" in result.content[0].text


class TestHandleStatus:
    """Tests for status action handler."""

    @pytest.mark.asyncio
    async def test_handle_status(self, mock_client):
        """Status should include reachability and config details."""
        mock_client.get_status.return_value = {
            "base_url": "https://api.example.com/api/v1/",
            "api_reachable": True,
            "wallet_loaded": True,
            "has_api_token": True,
            "request_timeout": 10.0,
            "api_status_code": 200,
            "stored_receipts": 2,
        }

        result = await handle_status(mock_client)

        assert result.isError is False
        assert "API base URL" in result.content[0].text
        assert "API reachable: True" in result.content[0].text
        assert "API status code: 200" in result.content[0].text
        assert "Stored receipt tokens: 2" in result.content[0].text
        assert result.structuredContent["status"]["stored_receipts"] == 2


class TestStructuredErrors:
    """Tests for structured error semantics."""

    @pytest.mark.asyncio
    async def test_purchase_invalid_max_price(self, mock_client):
        """Invalid max_price should return an MCP error result."""
        result = await handle_purchase(
            mock_client,
            {"slug": "premium", "max_price": "invalid"},
        )

        assert result.isError is True
        assert "max_price must be a valid number" in result.content[0].text
        assert result.structuredContent["error"] == "invalid_max_price"
