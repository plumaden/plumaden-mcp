"""Tests for Plumaden API client."""

import base64
import json
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import requests
import responses

from plumaden_mcp.client import (
    PaymentJournalError,
    PlumadenClient,
    PostDetail,
    parse_asset_caps,
)
from plumaden_mcp.wallet import (
    ALGORAND_TESTNET_CAIP2,
    SignedPaymentHeader,
    TransactionResult,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def client():
    """Create test client."""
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
    """Create mock wallet."""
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
    wallet.create_v2_payment_signature_header.return_value = "v2_payment_signature"
    return wallet


class TestClientInit:
    """Tests for client initialization."""

    def test_base_url_normalized(self):
        """Test that base URL is normalized."""
        client = PlumadenClient(base_url="https://example.com/api/v1", receipt_file=None)
        assert client.base_url == "https://example.com/api/v1/"

    def test_auth_header_set(self):
        """Test that auth header is set when token provided."""
        client = PlumadenClient(
            base_url="https://example.com/api/v1/",
            api_token="my-token",
            receipt_file=None,
        )
        assert client.session.headers["Authorization"] == "Token my-token"

    def test_resolve_public_post_url(self, client):
        """Public post URLs should normalize to slugs."""
        assert client.resolve_post_slug("https://plumaden.io/posts/my-post/") == "my-post"

    def test_resolve_api_post_url(self, client):
        """API post URLs should normalize to slugs."""
        assert client.resolve_post_slug("https://plumaden.io/api/v1/posts/my-post/") == "my-post"


class TestClientInfrastructure:
    """Tests for HTTP and in-memory safety infrastructure."""

    def test_default_timeout_is_applied(self, client):
        """Client request helper should apply default timeout."""
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"results": []}

        with patch.object(client.session, "request", return_value=response) as req:
            client.list_posts()

        assert req.call_args.kwargs["timeout"] == client.request_timeout

    def test_cache_is_bounded(self):
        """Cache should evict older entries when max size is reached."""
        bounded_client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            cache_max_items=2,
            receipt_file=None,
        )
        for idx in range(3):
            bounded_client.cache_content(
                PostDetail(
                    id=idx,
                    slug=f"post-{idx}",
                    title=f"Post {idx}",
                    content_html="content",
                    teaser_html="teaser",
                    author_handle="alice",
                    is_premium=False,
                    can_view_full=True,
                )
            )

        stats = bounded_client.get_cache_stats()
        assert stats["cached_items"] == 2
        assert "post-0" not in stats["cached_slugs"]

    def test_status_handles_timeout(self, client):
        """Status output should report request errors."""
        with patch.object(
            client.session,
            "request",
            side_effect=requests.Timeout("timed out"),
        ):
            status = client.get_status()

        assert status["api_reachable"] is False
        assert "timed out" in status["api_error"]


class TestTribeSubscriptionPayments:
    @staticmethod
    def _intent() -> dict:
        return {
            "intent_id": "intent-1",
            "selected_amount": "5",
            "selected_asset": "USDC",
            "payment_info": {
                "address": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                "amount": "5",
                "asset": "USDC",
                "asset_id": 10458941,
                "network": "testnet",
                "micro_amount": 5_000_000,
                "memo_plain": "intent-memo",
            },
        }

    @responses.activate
    def test_create_subscription_intent_stores_access_token(self):
        base = "https://api.example.com/api/v1/"
        client = PlumadenClient(base_url=base, api_token="plm_test", receipt_file=None)
        responses.add(
            responses.POST,
            f"{base}tribes/builders/subscribe/",
            json={"intent_id": "intent-1", "intent_access_token": "signed-token"},
            status=201,
        )

        result = client.create_tribe_subscription_intent("builders", "USDC")

        assert result is not None
        assert client.get_intent_token("intent-1") == "signed-token"

    def test_auto_pay_records_before_submit_and_clears_after_verification(self, mock_wallet):
        client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            api_token="plm_test",
            wallet=mock_wallet,
            max_auto_pay={"USDC": "10"},
            max_session_spend={"USDC": "20"},
            receipt_file=None,
        )
        mock_wallet.get_asset_balance_units.return_value = 10_000_000
        mock_wallet.create_payment_transaction.return_value = TransactionResult(
            success=True,
            tx_id="SIGNED-TX",
            signed_txn_base64="signed-bytes",
        )
        mock_wallet.submit_signed_transaction.return_value = TransactionResult(
            success=True,
            tx_id="CHAIN-TX",
        )
        intent = self._intent()
        with patch.object(
            client,
            "trigger_intent_verification",
            return_value={"status": "paid"},
        ):
            result = client.pay_tribe_subscription_intent(
                "builders", intent, max_price=Decimal("6")
            )

        assert result["success"] is True
        assert result["tx_id"] == "CHAIN-TX"
        assert client.get_pending_payment("tribe:builders") is None
        assert client.get_session_spending()["totals_by_asset"]["USDC"] == 5.0
        mock_wallet.create_payment_transaction.assert_called_once_with(
            receiver=intent["payment_info"]["address"],
            amount_microalgos=5_000_000,
            asset_id=10458941,
            note=b"intent-memo",
        )

        replay = client.pay_tribe_subscription_intent("builders", intent, max_price=Decimal("6"))
        assert replay["success"] is True
        assert replay["status"] == "already_paid"
        mock_wallet.submit_signed_transaction.assert_called_once()

    def test_pending_subscription_reconciles_into_session_spend(self, mock_wallet):
        client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            api_token="plm_test",
            wallet=mock_wallet,
            max_auto_pay={"USDC": "10"},
            max_session_spend={"USDC": "10"},
            receipt_file=None,
        )
        mock_wallet.get_asset_balance_units.return_value = 10_000_000
        mock_wallet.create_payment_transaction.return_value = TransactionResult(
            success=True,
            tx_id="DEFERRED-TX",
            signed_txn_base64="signed-bytes",
        )
        mock_wallet.submit_signed_transaction.return_value = TransactionResult(
            success=True,
            tx_id="DEFERRED-TX",
        )
        with patch.object(
            client,
            "trigger_intent_verification",
            return_value={"status": "pending"},
        ):
            result = client.pay_tribe_subscription_intent(
                "builders", self._intent(), max_price=Decimal("6")
            )

        assert result["success"] is True
        pending = client.get_pending_payment("tribe:builders")
        assert pending is not None
        assert pending["intent_id"] == "intent-1"
        client._pending_payments["tribe:builders"]["timestamp"] = time.time() - 10_000

        refusal = client._validate_purchase_cap(Decimal("6"), "USDC", Decimal("10"))
        assert refusal is not None
        assert refusal[0] == "session_budget_exceeded"

        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"intent_id": "intent-1", "status": "paid"}
        with patch.object(client, "_request", return_value=response):
            client.check_intent_status("intent-1")
            client.check_intent_status("intent-1")

        assert client.get_pending_payment("tribe:builders") is None
        spending = client.get_session_spending()
        assert spending["totals_by_asset"]["USDC"] == 5.0
        assert spending["purchase_count"] == 1

    def test_parallel_subscription_auto_pay_submits_once(self, mock_wallet):
        client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            api_token="plm_test",
            wallet=mock_wallet,
            max_auto_pay={"USDC": "10"},
            max_session_spend={"USDC": "20"},
            receipt_file=None,
        )
        mock_wallet.get_asset_balance_units.return_value = 10_000_000

        def sign_once(**_kwargs):
            time.sleep(0.05)
            return TransactionResult(
                success=True,
                tx_id="SERIAL-TX",
                signed_txn_base64="signed-bytes",
            )

        mock_wallet.create_payment_transaction.side_effect = sign_once
        mock_wallet.submit_signed_transaction.return_value = TransactionResult(
            success=True,
            tx_id="SERIAL-TX",
        )
        with patch.object(
            client,
            "trigger_intent_verification",
            return_value={"status": "pending"},
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(
                    pool.map(
                        lambda _: client.pay_tribe_subscription_intent(
                            "builders", self._intent(), max_price=Decimal("6")
                        ),
                        range(2),
                    )
                )

        assert sum(result["success"] for result in results) == 1
        assert {result.get("error_code") for result in results} == {
            None,
            "pending_payment_unresolved",
        }
        mock_wallet.create_payment_transaction.assert_called_once()
        mock_wallet.submit_signed_transaction.assert_called_once()

    def test_auto_pay_refuses_subscription_intent_for_another_network(self, mock_wallet):
        client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            api_token="plm_test",
            wallet=mock_wallet,
            max_auto_pay={"ALGO": "10"},
            receipt_file=None,
        )
        intent = {
            "intent_id": "intent-mainnet",
            "selected_amount": "1",
            "selected_asset": "ALGO",
            "payment_info": {
                "address": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                "amount": "1",
                "asset": "ALGO",
                "asset_id": None,
                "network": "mainnet",
                "micro_amount": 1_000_000,
                "memo_plain": "intent-memo",
            },
        }

        result = client.pay_tribe_subscription_intent("builders", intent)

        assert result["success"] is False
        assert result["error_code"] == "network_mismatch"
        mock_wallet.create_payment_transaction.assert_not_called()

    def test_pending_payment_counts_against_session_budget(self):
        client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            max_auto_pay={"USDC": "10"},
            max_session_spend={"USDC": "8"},
            receipt_file=None,
        )
        client._record_pending_payment("first", "TX", Decimal("5"), "USDC")

        refusal = client._validate_purchase_cap(Decimal("4"), "USDC", Decimal("10"))

        assert refusal is not None
        assert refusal[0] == "session_budget_exceeded"

    def test_status_includes_receipt_count(self, client):
        """Status should expose in-memory receipt token count."""
        client.set_receipt_token("post-a", "token-a")
        status = client.get_status()
        assert status["stored_receipts"] == 1


class TestListPosts:
    """Tests for listing posts."""

    @responses.activate
    def test_list_posts_success(self, client):
        """Test successful post listing."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/",
            json={
                "results": [
                    {
                        "id": 1,
                        "slug": "test-post",
                        "title": "Test Post",
                        "teaser_html": "This is a teaser",
                        "author": {"handle": "alice"},
                        "is_premium": False,
                        "view_count": 100,
                    }
                ]
            },
            status=200,
        )

        posts = client.list_posts()

        assert len(posts) == 1
        assert posts[0].slug == "test-post"
        assert posts[0].title == "Test Post"
        assert posts[0].author_handle == "alice"

    @responses.activate
    def test_list_posts_with_pagination(self, client):
        """Test post listing with pagination."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/",
            json={"results": []},
            status=200,
        )

        client.list_posts(page=2, page_size=50)

        assert "page=2" in responses.calls[0].request.url
        assert "page_size=50" in responses.calls[0].request.url


class TestGetPost:
    """Tests for getting single post."""

    @responses.activate
    def test_get_free_post(self, client):
        """Test getting a free post."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/my-post/",
            json={
                "id": 1,
                "slug": "my-post",
                "title": "My Post",
                "content_html": "<p>Full content</p>",
                "content_text": "Full content",
                "teaser_html": "<p>Teaser</p>",
                "teaser_text": "Teaser",
                "author": {"handle": "bob"},
                "is_premium": False,
                "can_view_full": True,
            },
            status=200,
        )

        post = client.get_post("my-post")

        assert post is not None
        assert post.title == "My Post"
        assert post.can_view_full is True
        assert post.content_text == "Full content"
        assert post.teaser_text == "Teaser"

    @responses.activate
    def test_get_post_accepts_public_url(self, client):
        """Public post URLs should be accepted directly."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/my-post/",
            json={
                "id": 1,
                "slug": "my-post",
                "title": "My Post",
                "content_html": "<p>Full content</p>",
                "teaser_html": "<p>Teaser</p>",
                "author": {"handle": "bob"},
                "is_premium": False,
                "can_view_full": True,
            },
            status=200,
        )

        post = client.get_post("https://plumaden.io/posts/my-post/")

        assert post is not None
        assert post.slug == "my-post"

    @responses.activate
    def test_get_premium_post_returns_none(self, client):
        """Test that premium post without payment returns None."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium-post/",
            json={
                "error": "Payment required",
                "code": "payment_required",
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "5000000",
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
                },
            },
            status=402,
        )

        post = client.get_post("premium-post")
        assert post is None

    @responses.activate
    def test_get_nonexistent_post(self, client):
        """Test getting non-existent post."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/fake/",
            json={"error": "Not found"},
            status=404,
        )

        post = client.get_post("fake")
        assert post is None


class TestCheckPrice:
    """Tests for checking post price."""

    @responses.activate
    def test_check_price_premium(self, client):
        """Test checking price of premium post."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/premium-post/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "5000000",
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
                    "resource": "/api/v1/posts/premium-post/",
                    "description": "Access to premium content",
                    "decimals": 6,
                },
            },
            status=200,
        )

        requirements = client.check_price("premium-post")

        assert requirements is not None
        assert requirements.max_amount_required == 5000000
        assert requirements.asset == "ALGO"
        assert requirements.decimals == 6

    @responses.activate
    def test_check_price_premium_from_402_status(self, client):
        """Test parsing payment requirements when endpoint returns HTTP 402."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/premium-402/",
            json={
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "123456",
                    "asset": "USDC",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
                    "resource": "/api/v1/posts/premium-402/",
                    "description": "Access to premium content",
                    "assetId": 10458941,
                    "decimals": 6,
                },
            },
            status=402,
        )

        requirements = client.check_price("premium-402")
        assert requirements is not None
        assert requirements.asset == "USDC"
        assert requirements.asset_id == 10458941

    @responses.activate
    def test_check_price_free(self, client):
        """Test checking price of free post."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/free-post/",
            json={"requires_payment": False},
            status=200,
        )

        requirements = client.check_price("free-post")
        assert requirements is None

    @responses.activate
    def test_check_price_forwards_selected_asset(self, client):
        """Specific asset selection should be sent to the requirements endpoint."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/multi-price/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "1500000",
                    "asset": "USDC",
                    "assetId": 10458941,
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424123",
                    "resource": "/api/v1/posts/multi-price/",
                    "description": "Access to premium content",
                    "decimals": 6,
                },
            },
            status=200,
        )

        requirements = client.check_price("multi-price", asset="USDC")

        assert requirements is not None
        assert requirements.asset == "USDC"
        assert responses.calls[0].request.url.endswith(
            "/api/v1/x402/requirements/multi-price/?asset=USDC"
        )


class TestPurchase:
    """Tests for purchasing content."""

    def test_purchase_without_wallet(self, client):
        """Test purchase fails without wallet."""
        result = client.purchase("premium-post")

        assert not result.success
        assert "Wallet not configured" in result.error

    def test_purchase_invalid_max_price(self, client, mock_wallet):
        """Test purchase validates max_price input."""
        client.wallet = mock_wallet
        result = client.purchase("premium-post", max_price="invalid")

        assert not result.success
        assert "Invalid max_price" in result.error

    @responses.activate
    def test_purchase_requires_explicit_cap(self, client, mock_wallet):
        """Test purchase is denied when no max cap is configured."""
        client.wallet = mock_wallet

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/needs-cap/",
            json={"error": "Payment required"},
            status=402,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/needs-cap/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "5000000",
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/needs-cap/",
                    "description": "Premium content",
                },
            },
            status=200,
        )

        result = client.purchase("needs-cap")
        assert not result.success
        assert "no spending cap" in result.error

    @responses.activate
    def test_purchase_already_accessible(self, client, mock_wallet):
        """Test purchase when content already accessible."""
        client.wallet = mock_wallet

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/my-post/",
            json={
                "id": 1,
                "slug": "my-post",
                "title": "My Post",
                "content_html": "Content",
                "teaser_html": "Teaser",
                "author": {"handle": "alice"},
                "is_premium": False,
                "can_view_full": True,
            },
            status=200,
        )

        result = client.purchase("my-post")

        assert result.success
        assert result.amount_paid == Decimal("0")

    @responses.activate
    def test_purchase_exceeds_max_price(self, client, mock_wallet):
        """Test purchase fails when price exceeds max."""
        client.wallet = mock_wallet

        # First call returns 402
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/expensive/",
            json={"error": "Payment required"},
            status=402,
        )

        # Price check
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/expensive/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "50000000",  # 50 ALGO
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/expensive/",
                    "description": "Premium content",
                },
            },
            status=200,
        )

        result = client.purchase("expensive", max_price=Decimal("10"))

        assert not result.success
        assert "exceeds max" in result.error

    @responses.activate
    def test_purchase_success(self, client, mock_wallet):
        """Test successful purchase."""
        client.wallet = mock_wallet

        # Configure wallet mocks
        mock_wallet.get_account_info.return_value = {
            "amount": 100_000_000,
            "assets": [],
        }
        mock_wallet.create_x_payment_header.return_value = "base64_payment_header"

        # First request returns 402
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium/",
            json={"error": "Payment required"},
            status=402,
        )

        # Price check
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/premium/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "5000000",  # 5 ALGO
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/premium/",
                    "description": "Premium content",
                },
            },
            status=200,
        )

        # Payment request succeeds
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium/",
            json={
                "id": 1,
                "slug": "premium",
                "title": "Premium Post",
                "content_html": "Full premium content!",
                "teaser_html": "Teaser",
                "author": {"handle": "creator"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
            headers={"X-Payment-Response": json.dumps({"txId": "TX123"})},
        )

        result = client.purchase("premium", max_price=Decimal("10"))

        assert result.success
        assert result.post is not None
        assert result.post.title == "Premium Post"
        assert result.amount_paid == Decimal("5")
        assert result.tx_id == "TX123"
        assert result.asset == "ALGO"

    @responses.activate
    def test_purchase_asa_success_uses_asset_balance(self, client, mock_wallet):
        """Test ASA purchase checks asset holdings and succeeds."""
        client.wallet = mock_wallet
        mock_wallet.get_account_info.return_value = {
            "amount": 2_000_000,  # ALGO for fees
            "assets": [
                {"asset-id": 10458941, "amount": 2_000_000},  # 2 USDC
            ],
        }
        mock_wallet.get_asset_balance_units.return_value = 2_000_000
        mock_wallet.create_x_payment_header.return_value = "asa_header"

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
                    "maxAmountRequired": "1500000",  # 1.5 USDC
                    "asset": "USDC",
                    "assetId": 10458941,
                    "decimals": 6,
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/premium-usdc/",
                    "description": "Premium content",
                },
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium-usdc/",
            json={
                "id": 1,
                "slug": "premium-usdc",
                "title": "Premium USDC Post",
                "content_html": "USDC premium content",
                "teaser_html": "Teaser",
                "author": {"handle": "creator"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
        )

        result = client.purchase("premium-usdc", max_price=Decimal("2"))

        assert result.success
        assert result.amount_paid == Decimal("1.5")
        assert result.asset == "USDC"
        mock_wallet.get_asset_balance_units.assert_called_once_with(
            10458941,
            account_info=mock_wallet.get_account_info.return_value,
        )
        mock_wallet.create_x_payment_header.assert_called_once_with(
            receiver="PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
            amount_microalgos=1_500_000,
            asset_id=10458941,
            asset="USDC",
            resource_binding=None,
        )

    @responses.activate
    def test_purchase_asa_fails_with_insufficient_asset_balance(self, client, mock_wallet):
        """Test ASA purchase fails when wallet asset holdings are insufficient."""
        client.wallet = mock_wallet
        mock_wallet.get_account_info.return_value = {
            "amount": 2_000_000,
            "assets": [{"asset-id": 10458941, "amount": 100}],
        }
        mock_wallet.get_asset_balance_units.return_value = 100

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium-usdc-low/",
            json={"error": "Payment required"},
            status=402,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/premium-usdc-low/",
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
                    "resource": "/posts/premium-usdc-low/",
                    "description": "Premium content",
                },
            },
            status=200,
        )

        result = client.purchase("premium-usdc-low", max_price=Decimal("2"))
        assert not result.success
        assert "Insufficient USDC balance" in result.error

    @responses.activate
    def test_purchase_forwards_selected_asset_to_requirements_and_content(
        self,
        client,
        mock_wallet,
    ):
        """Explicit asset purchases should keep the asset selection across both calls."""
        client.wallet = mock_wallet
        mock_wallet.get_account_info.return_value = {
            "amount": 2_000_000,
            "assets": [{"asset-id": 10458941, "amount": 2_000_000}],
        }
        mock_wallet.get_asset_balance_units.return_value = 2_000_000
        mock_wallet.create_x_payment_header.return_value = "usdc_header"

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/multi-price/",
            json={"error": "Payment required"},
            status=402,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/multi-price/",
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
                    "resource": "/posts/multi-price/",
                    "description": "Premium content",
                },
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/multi-price/",
            json={
                "id": 1,
                "slug": "multi-price",
                "title": "Premium USDC Post",
                "content_html": "USDC premium content",
                "teaser_html": "Teaser",
                "author": {"handle": "creator"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
        )

        result = client.purchase("multi-price", asset="USDC", max_price=Decimal("2"))

        assert result.success
        assert responses.calls[1].request.url.endswith(
            "/api/v1/x402/requirements/multi-price/?asset=USDC"
        )
        assert responses.calls[2].request.url.endswith("/api/v1/posts/multi-price/?asset=USDC")
        mock_wallet.create_x_payment_header.assert_called_once_with(
            receiver="PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
            amount_microalgos=1_500_000,
            asset_id=10458941,
            asset="USDC",
            resource_binding=None,
        )


class TestPurchaseV2:
    """Tests for the AVM x402 v2 purchase path (PAYMENT-SIGNATURE header)."""

    def test_default_protocol_is_avm_v2(self):
        client = PlumadenClient(base_url="https://api.example.com/api/v1/", receipt_file=None)
        assert client.protocol_version == "avm_v2"

    def test_unknown_protocol_is_refused(self):
        with pytest.raises(ValueError, match="protocol_version"):
            PlumadenClient(
                base_url="https://api.example.com/api/v1/",
                receipt_file=None,
                protocol_version="v3",
            )

    @responses.activate
    def test_v2_client_sends_payment_signature_header(self, mock_wallet):
        """protocol_version='avm_v2' → wallet builds v2 header, client sends PAYMENT-SIGNATURE."""
        client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            wallet=mock_wallet,
            receipt_file=None,
            protocol_version="avm_v2",
        )

        # Initial GET returns 402 so get_post() doesn't short-circuit.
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
                    "maxAmountRequired": "5000000",
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "https://api.example.com/api/v1/posts/premium/",
                    "description": "Premium content",
                    "extra": {"resourceBinding": "abcd1234abcd1234abcd1234abcd1234"},
                },
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium/",
            json={
                "id": 1,
                "slug": "premium",
                "title": "Premium",
                "content_html": "Body",
                "teaser_html": "Teaser",
                "author": {"handle": "creator"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
            headers={
                "PAYMENT-RESPONSE": json.dumps({"txId": "V2_TX", "accessToken": "v2-receipt-token"})
            },
        )

        result = client.purchase("premium", max_price=Decimal("10"))

        assert result.success
        assert result.tx_id == "V2_TX"

        # Wallet got the v2 builder call (not the legacy one)
        mock_wallet.create_v2_payment_signature_header.assert_called_once_with(
            receiver="PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
            amount_microalgos=5_000_000,
            asset_id=None,
            asset="ALGO",
            resource_binding="abcd1234abcd1234abcd1234abcd1234",
            resource_url="https://api.example.com/api/v1/posts/premium/",
        )
        mock_wallet.create_x_payment_header.assert_not_called()

        # The outbound payment request carried PAYMENT-SIGNATURE, not X-Payment.
        purchase_call = responses.calls[2].request
        assert purchase_call.headers.get("PAYMENT-SIGNATURE") == "v2_payment_signature"
        assert purchase_call.headers.get("X-Payment") is None

    @responses.activate
    def test_v2_client_falls_back_to_legacy_receipt_header(self, mock_wallet):
        """When server only writes X-Payment-Response (legacy-only), v2 client still parses it."""
        client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            wallet=mock_wallet,
            receipt_file=None,
            protocol_version="avm_v2",
        )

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
                    "maxAmountRequired": "5000000",
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/premium/",
                    "description": "Premium content",
                },
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/premium/",
            json={
                "id": 1,
                "slug": "premium",
                "title": "Premium",
                "content_html": "Body",
                "teaser_html": "Teaser",
                "author": {"handle": "creator"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
            headers={
                "X-Payment-Response": json.dumps(
                    {"txId": "LEGACY_RECEIPT_TX", "accessToken": "legacy-receipt-token"}
                )
            },
        )

        result = client.purchase("premium", max_price=Decimal("10"))

        assert result.success
        assert result.tx_id == "LEGACY_RECEIPT_TX"

    def test_unknown_protocol_version_rejected_at_construction(self):
        with pytest.raises(ValueError):
            PlumadenClient(
                base_url="https://api.example.com/api/v1/",
                receipt_file=None,
                protocol_version="quantum",  # not a thing
            )


class TestSearch:
    """Tests for search functionality."""

    @responses.activate
    def test_search_posts(self, client):
        """Test searching posts."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/search/",
            json={
                "results": [
                    {
                        "id": 1,
                        "slug": "smart-contracts",
                        "title": "Smart Contracts 101",
                        "teaser_html": "Learn about smart contracts",
                        "author": {"handle": "expert"},
                        "is_premium": True,
                        "premium_amount": "5.0",
                        "premium_asset": "ALGO",
                    }
                ]
            },
            status=200,
        )

        posts = client.search_posts("smart contracts")

        assert len(posts) == 1
        assert posts[0].title == "Smart Contracts 101"
        assert posts[0].is_premium is True


class TestContentCache:
    """Tests for content caching functionality."""

    def test_cache_initially_empty(self, client):
        """Cache should be empty on initialization."""
        assert client.get_cache_stats()["cached_items"] == 0
        assert client.is_cached("any-slug") is False

    def test_cache_content_manually(self, client):
        """Test manually caching content."""
        post = PostDetail(
            id=1,
            slug="cached-post",
            title="Cached Post",
            content_html="Content",
            teaser_html="Teaser",
            author_handle="alice",
            is_premium=False,
            can_view_full=True,
        )

        client.cache_content(post)

        assert client.is_cached("cached-post") is True
        cached = client.get_cached_content("cached-post")
        assert cached.title == "Cached Post"

    def test_cache_stats(self, client):
        """Test cache statistics."""
        post1 = PostDetail(
            id=1,
            slug="post-1",
            title="Post 1",
            content_html="C1",
            teaser_html="T1",
            author_handle="a",
            is_premium=False,
            can_view_full=True,
        )
        post2 = PostDetail(
            id=2,
            slug="post-2",
            title="Post 2",
            content_html="C2",
            teaser_html="T2",
            author_handle="b",
            is_premium=False,
            can_view_full=True,
        )

        client.cache_content(post1)
        client.cache_content(post2)

        stats = client.get_cache_stats()
        assert stats["cached_items"] == 2
        assert "post-1" in stats["cached_slugs"]
        assert "post-2" in stats["cached_slugs"]

    def test_clear_cache(self, client):
        """Test clearing cache."""
        post = PostDetail(
            id=1,
            slug="to-clear",
            title="To Clear",
            content_html="C",
            teaser_html="T",
            author_handle="a",
            is_premium=False,
            can_view_full=True,
        )
        client.cache_content(post)
        assert client.is_cached("to-clear") is True

        client.clear_cache()

        assert client.is_cached("to-clear") is False
        assert client.get_cache_stats()["cached_items"] == 0

    @responses.activate
    def test_get_post_caches_result(self, client):
        """Test that get_post caches successful results."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/auto-cached/",
            json={
                "id": 1,
                "slug": "auto-cached",
                "title": "Auto Cached",
                "content_html": "Content",
                "teaser_html": "Teaser",
                "author": {"handle": "alice"},
                "is_premium": False,
                "can_view_full": True,
            },
            status=200,
        )

        # First call - fetches from API
        post = client.get_post("auto-cached")
        assert post.title == "Auto Cached"
        assert len(responses.calls) == 1

        # Second call - should use cache
        post2 = client.get_post("auto-cached")
        assert post2.title == "Auto Cached"
        # No new API call
        assert len(responses.calls) == 1

    @responses.activate
    def test_get_post_uses_receipt_token_header(self, client):
        """Receipt token should be forwarded for re-access."""
        client.set_receipt_token("receipt-post", "receipt-token-123")

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/receipt-post/",
            json={
                "id": 1,
                "slug": "receipt-post",
                "title": "Receipt Post",
                "content_html": "Content",
                "teaser_html": "Teaser",
                "author": {"handle": "alice"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
        )

        post = client.get_post("receipt-post")
        assert post is not None
        assert responses.calls[0].request.headers.get("X-Payment-Receipt") == "receipt-token-123"

    @responses.activate
    def test_get_post_clears_receipt_token_on_402(self, client):
        """Expired/invalid receipts should be dropped after 402."""
        client.set_receipt_token("expired", "stale-token")

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/expired/",
            json={"error": "Payment required"},
            status=402,
        )

        post = client.get_post("expired")
        assert post is None
        assert client.get_receipt_token("expired") is None

    @responses.activate
    def test_get_post_skip_cache(self, client):
        """Test bypassing cache with skip_cache parameter."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/fresh-fetch/",
            json={
                "id": 1,
                "slug": "fresh-fetch",
                "title": "Fresh Fetch",
                "content_html": "Content",
                "teaser_html": "Teaser",
                "author": {"handle": "alice"},
                "is_premium": False,
                "can_view_full": True,
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/fresh-fetch/",
            json={
                "id": 1,
                "slug": "fresh-fetch",
                "title": "Fresh Fetch Updated",
                "content_html": "Updated Content",
                "teaser_html": "Teaser",
                "author": {"handle": "alice"},
                "is_premium": False,
                "can_view_full": True,
            },
            status=200,
        )

        # First call
        post = client.get_post("fresh-fetch")
        assert post.title == "Fresh Fetch"

        # Second call with skip_cache
        post2 = client.get_post("fresh-fetch", skip_cache=True)
        assert post2.title == "Fresh Fetch Updated"
        assert len(responses.calls) == 2

    @responses.activate
    def test_purchase_caches_content(self, client, mock_wallet):
        """Test that purchase caches the purchased content."""
        client.wallet = mock_wallet
        mock_wallet.create_x_payment_header.return_value = "payment_header"

        # First request returns 402
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/purchased/",
            json={"error": "Payment required"},
            status=402,
        )

        # Price check
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/purchased/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "1000000",
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/purchased/",
                    "description": "Premium",
                },
            },
            status=200,
        )

        # Payment succeeds
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/purchased/",
            json={
                "id": 1,
                "slug": "purchased",
                "title": "Purchased Post",
                "content_html": "Premium content!",
                "teaser_html": "Teaser",
                "author": {"handle": "creator"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
        )

        # Purchase
        result = client.purchase("purchased", max_price=Decimal("2"))
        assert result.success

        # Content should now be cached
        assert client.is_cached("purchased") is True
        cached = client.get_cached_content("purchased")
        assert cached.title == "Purchased Post"


class TestSessionSpending:
    """Tests for session spending tracker."""

    def test_purchase_history_is_bounded(self):
        """Purchase history should evict oldest entries when full."""
        bounded_client = PlumadenClient(
            base_url="https://api.example.com/api/v1/",
            max_purchase_history=2,
            receipt_file=None,
        )
        bounded_client.record_purchase("a", Decimal("1"), "ALGO")
        bounded_client.record_purchase("b", Decimal("1"), "ALGO")
        bounded_client.record_purchase("c", Decimal("1"), "ALGO")

        spending = bounded_client.get_session_spending()
        assert spending["purchase_count"] == 2
        assert spending["purchases"][0]["slug"] == "b"
        assert spending["purchases"][1]["slug"] == "c"

    def test_initial_spending_zero(self, client):
        """Session spending should start at zero."""
        spending = client.get_session_spending()
        assert spending["total_spent"] == 0
        assert spending["purchase_count"] == 0
        assert spending["purchases"] == []

    def test_record_purchase(self, client):
        """Test recording a purchase."""
        client.record_purchase(
            slug="test-post",
            amount=Decimal("5.0"),
            asset="ALGO",
            tx_id="TX123",
        )

        spending = client.get_session_spending()
        assert spending["total_spent"] == 5.0
        assert spending["purchase_count"] == 1
        assert len(spending["purchases"]) == 1
        assert spending["purchases"][0]["slug"] == "test-post"
        assert spending["purchases"][0]["tx_id"] == "TX123"

    def test_multiple_purchases(self, client):
        """Test recording multiple purchases."""
        client.record_purchase("post-1", Decimal("1.5"), "ALGO", "TX1")
        client.record_purchase("post-2", Decimal("2.5"), "ALGO", "TX2")
        client.record_purchase("post-3", Decimal("3.0"), "USDC", "TX3")

        spending = client.get_session_spending()
        assert spending["total_spent"] == 7.0
        assert spending["totals_by_asset"]["ALGO"] == 4.0
        assert spending["totals_by_asset"]["USDC"] == 3.0
        assert spending["purchase_count"] == 3

    def test_reset_spending(self, client):
        """Test resetting session spending."""
        client.record_purchase("post-1", Decimal("5.0"), "ALGO", "TX1")
        assert client.get_session_spending()["total_spent"] == 5.0

        client.reset_session_spending()

        spending = client.get_session_spending()
        assert spending["total_spent"] == 0
        assert spending["purchase_count"] == 0

    @responses.activate
    def test_purchase_records_spending(self, client, mock_wallet):
        """Test that successful purchase records spending."""
        client.wallet = mock_wallet
        mock_wallet.create_x_payment_header.return_value = "payment_header"

        # First request returns 402
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/tracked/",
            json={"error": "Payment required"},
            status=402,
        )

        # Price check
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/tracked/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "2000000",  # 2 ALGO
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/tracked/",
                    "description": "Premium",
                },
            },
            status=200,
        )

        # Payment succeeds
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/tracked/",
            json={
                "id": 1,
                "slug": "tracked",
                "title": "Tracked Post",
                "content_html": "Content",
                "teaser_html": "Teaser",
                "author": {"handle": "creator"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
            headers={"X-Payment-Response": json.dumps({"txId": "TX456"})},
        )

        result = client.purchase("tracked", max_price=Decimal("5"))
        assert result.success

        # Spending should be recorded
        spending = client.get_session_spending()
        assert spending["total_spent"] == 2.0
        assert spending["totals_by_asset"]["ALGO"] == 2.0
        assert spending["purchase_count"] == 1
        assert spending["purchases"][0]["slug"] == "tracked"
        assert spending["purchases"][0]["tx_id"] == "TX456"


class TestWalletInfoWithSpending:
    """Tests for wallet info including spending data."""

    def test_wallet_info_includes_spending(self, client, mock_wallet):
        """Test that wallet info includes session spending."""
        client.wallet = mock_wallet
        mock_wallet.get_balance.return_value = MagicMock(
            address="TESTADDR123",
            balance=Decimal("50"),
            balance_microalgos=50_000_000,
        )

        # Record some spending
        client.record_purchase("post-1", Decimal("5.0"), "ALGO", "TX1")

        info = client.get_wallet_info()

        assert "session_spending" in info
        assert info["session_spending"]["total_spent"] == 5.0
        assert info["session_spending"]["purchase_count"] == 1

    def test_wallet_info_includes_cache(self, client, mock_wallet):
        """Test that wallet info includes cache stats."""
        client.wallet = mock_wallet
        mock_wallet.get_balance.return_value = MagicMock(
            address="TESTADDR123",
            balance=Decimal("50"),
            balance_microalgos=50_000_000,
        )

        # Cache some content
        post = PostDetail(
            id=1,
            slug="cached-item",
            title="Cached",
            content_html="C",
            teaser_html="T",
            author_handle="a",
            is_premium=False,
            can_view_full=True,
        )
        client.cache_content(post)

        info = client.get_wallet_info()

        assert "cache" in info
        assert info["cache"]["cached_items"] == 1
        assert "cached-item" in info["cache"]["cached_slugs"]

    def test_wallet_info_includes_receipt_summary(self, client, mock_wallet):
        """Wallet info should include in-memory receipt token summary."""
        client.wallet = mock_wallet
        mock_wallet.get_balance.return_value = MagicMock(
            address="TESTADDR123",
            balance=Decimal("50"),
            balance_microalgos=50_000_000,
        )
        client.set_receipt_token("a-post", "token-a")
        client.set_receipt_token("b-post", "token-b")

        info = client.get_wallet_info()

        assert "receipts" in info
        assert info["receipts"]["count"] == 2
        assert info["receipts"]["slugs"] == ["a-post", "b-post"]


class TestReceiptTokenLifecycle:
    """Tests for x402 receipt token behavior."""

    @responses.activate
    def test_purchase_stores_access_token(self, client, mock_wallet):
        """Successful purchases should cache receipt access tokens."""
        client.wallet = mock_wallet
        mock_wallet.create_x_payment_header.return_value = "payment_header"

        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/receipt-cached/",
            json={"error": "Payment required"},
            status=402,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/x402/requirements/receipt-cached/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "1000000",
                    "asset": "ALGO",
                    "payTo": "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424",
                    "resource": "/posts/receipt-cached/",
                    "description": "Premium",
                },
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/receipt-cached/",
            json={
                "id": 1,
                "slug": "receipt-cached",
                "title": "Receipt Cached Post",
                "content_html": "Premium content!",
                "teaser_html": "Teaser",
                "author": {"handle": "creator"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
            headers={
                "X-Payment-Response": json.dumps(
                    {"txId": "TX999", "accessToken": "receipt-token-xyz"}
                )
            },
        )

        result = client.purchase("receipt-cached", max_price=Decimal("2"))
        assert result.success
        assert client.get_receipt_token("receipt-cached") == "receipt-token-xyz"


VALID_PAYOUT = "PU3C2JRQCFXNAKRN63L3FSDR3PMPRHZGG7LS3WSYTW5EY2R6E2V3HKP424"
OTHER_VALID_PAYOUT = "G7GW7AGASEIY5PRMZQ3C3POZOKH44NSAST4MDQ3PR6YYJRNFDDMVFHK45Y"


@pytest.mark.unit
class TestPurchaseRequirementValidation:
    """F9: the client must sanity-check the server's payTo/decimals before paying."""

    BASE = "https://api.example.com/api/v1/"

    def _capped_client(self, mock_wallet, **kwargs):
        # Caps are per-asset; cover both assets these tests purchase in so the
        # cap gate doesn't refuse before requirement validation runs.
        client = PlumadenClient(
            base_url=self.BASE,
            max_auto_pay="ALGO:100,USDC:100",
            receipt_file=None,
            **kwargs,
        )
        client.wallet = mock_wallet
        return client

    def _mock_402(self, *, pay_to=VALID_PAYOUT, asset="ALGO", decimals=6, asset_id=None):
        responses.add(
            responses.GET, f"{self.BASE}posts/x/", json={"error": "Payment required"}, status=402
        )
        req = {
            "scheme": "algorand",
            "network": "testnet",
            "maxAmountRequired": "5000000",
            "asset": asset,
            "payTo": pay_to,
            "resource": "/posts/x/",
            "description": "Premium",
            "decimals": decimals,
        }
        if asset_id is not None:
            req["assetId"] = asset_id
        responses.add(
            responses.GET,
            f"{self.BASE}x402/requirements/x/",
            json={"requires_payment": True, "paymentRequirements": req},
            status=200,
        )

    @responses.activate
    def test_refuses_invalid_pay_to(self, mock_wallet):
        client = self._capped_client(mock_wallet)
        self._mock_402(pay_to="NOT-AN-ADDRESS")
        result = client.purchase("x")
        assert not result.success
        assert "invalid payout address" in result.error

    @responses.activate
    def test_refuses_spoofed_decimals(self, mock_wallet):
        client = self._capped_client(mock_wallet)
        self._mock_402(asset="ALGO", decimals=12)  # ALGO is 6
        result = client.purchase("x")
        assert not result.success
        assert "decimals" in result.error

    @responses.activate
    def test_refuses_spoofed_asset_id(self, mock_wallet):
        client = self._capped_client(mock_wallet)
        self._mock_402(
            asset="USDC", decimals=6, asset_id=999999
        )  # real testnet USDC id is 10458941
        result = client.purchase("x")
        assert not result.success
        assert "asset id" in result.error

    @responses.activate
    def test_refuses_payto_not_in_allowlist(self, mock_wallet):
        client = self._capped_client(mock_wallet, trusted_payout_addresses=[OTHER_VALID_PAYOUT])
        self._mock_402(pay_to=VALID_PAYOUT)  # valid, but not the allowlisted one
        result = client.purchase("x")
        assert not result.success
        assert "not in the trusted allowlist" in result.error

    @responses.activate
    def test_valid_requirements_pass_validation(self, mock_wallet):
        client = self._capped_client(mock_wallet, trusted_payout_addresses=[VALID_PAYOUT])
        self._mock_402(pay_to=VALID_PAYOUT)
        # confirm=False stops just after cap + requirements validation succeed.
        result = client.purchase("x", confirm=False)
        assert not result.success
        assert "Confirmation required" in result.error


@pytest.mark.unit
class TestParseAssetCaps:
    """Cap settings parse into per-asset mappings and fail closed on garbage."""

    def test_bare_number_means_algo(self):
        assert parse_asset_caps("10.5") == {"ALGO": Decimal("10.5")}
        assert parse_asset_caps(Decimal("10")) == {"ALGO": Decimal("10")}
        assert parse_asset_caps(7) == {"ALGO": Decimal("7")}

    def test_per_asset_mapping_string(self):
        assert parse_asset_caps("ALGO:10, USDC:25") == {
            "ALGO": Decimal("10"),
            "USDC": Decimal("25"),
        }

    def test_dict_passthrough(self):
        assert parse_asset_caps({"USDC": "25"}) == {"USDC": Decimal("25")}

    def test_none_and_empty(self):
        assert parse_asset_caps(None) is None
        assert parse_asset_caps("") is None

    def test_malformed_raises(self):
        with pytest.raises(ValueError):
            parse_asset_caps("abc")
        with pytest.raises(ValueError):
            parse_asset_caps("ALGO:ten")
        with pytest.raises(ValueError):
            parse_asset_caps(":10")

    def test_negative_raises(self):
        with pytest.raises(ValueError):
            parse_asset_caps("ALGO:-1")


@pytest.mark.unit
class TestSpendGuardrails:
    """Audit C1/H1/H2/H3/M1: operator caps are hard ceilings, per asset,
    with a session budget, an unknown-asset refusal, and a network check."""

    BASE = "https://api.example.com/api/v1/"

    def _client(self, mock_wallet, **kwargs):
        kwargs.setdefault("receipt_file", None)
        client = PlumadenClient(base_url=self.BASE, **kwargs)
        client.wallet = mock_wallet
        return client

    def _mock_402(
        self,
        *,
        amount="50000000",
        asset="ALGO",
        decimals=6,
        asset_id=None,
        network="testnet",
    ):
        responses.add(
            responses.GET, f"{self.BASE}posts/x/", json={"error": "Payment required"}, status=402
        )
        req = {
            "scheme": "algorand",
            "network": network,
            "maxAmountRequired": amount,
            "asset": asset,
            "payTo": VALID_PAYOUT,
            "resource": "/posts/x/",
            "description": "Premium",
            "decimals": decimals,
        }
        if asset_id is not None:
            req["assetId"] = asset_id
        responses.add(
            responses.GET,
            f"{self.BASE}x402/requirements/x/",
            json={"requires_payment": True, "paymentRequirements": req},
            status=200,
        )

    @responses.activate
    def test_max_price_cannot_raise_operator_cap(self, mock_wallet):
        """C1: a tool-call max_price above PLUMADEN_MAX_AUTO_PAY must not win."""
        client = self._client(mock_wallet, max_auto_pay=Decimal("10"))
        self._mock_402(amount="50000000")  # 50 ALGO
        result = client.purchase("x", max_price=Decimal("1000"))
        assert not result.success
        assert "exceeds max 10" in result.error

    @responses.activate
    def test_max_price_can_tighten_operator_cap(self, mock_wallet):
        client = self._client(mock_wallet, max_auto_pay=Decimal("100"))
        self._mock_402(amount="50000000")  # 50 ALGO
        result = client.purchase("x", max_price=Decimal("10"))
        assert not result.success
        assert "exceeds max 10" in result.error

    @responses.activate
    def test_within_both_caps_passes(self, mock_wallet):
        client = self._client(mock_wallet, max_auto_pay=Decimal("100"))
        self._mock_402(amount="50000000")  # 50 ALGO
        result = client.purchase("x", max_price=Decimal("60"), confirm=False)
        assert "Confirmation required" in result.error

    @responses.activate
    def test_operator_cap_is_per_asset(self, mock_wallet):
        """H2: an ALGO-denominated cap must not admit purchases in other assets."""
        client = self._client(mock_wallet, max_auto_pay=Decimal("100"))  # ALGO only
        self._mock_402(amount="5000000", asset="USDC", asset_id=10458941)  # 5 USDC
        result = client.purchase("x", max_price=Decimal("10"))
        assert not result.success
        assert "no auto-pay cap configured for USDC" in result.error

    @responses.activate
    def test_per_asset_cap_allows_capped_asset(self, mock_wallet):
        client = self._client(mock_wallet, max_auto_pay="ALGO:10,USDC:25")
        self._mock_402(amount="5000000", asset="USDC", asset_id=10458941)  # 5 USDC
        result = client.purchase("x", confirm=False)
        assert "Confirmation required" in result.error

    @responses.activate
    def test_unknown_asset_refused(self, mock_wallet):
        """H1: assets outside KNOWN_ASSETS can't be sanity-checked — refuse."""
        client = self._client(mock_wallet, max_auto_pay="FOO:100")
        # "1.0 FOO" by spoofed decimals, actually 10^9 base units of real USDC.
        self._mock_402(amount="1000000000", asset="FOO", decimals=9, asset_id=10458941)
        result = client.purchase("x")
        assert not result.success
        assert "unknown asset" in result.error

    @responses.activate
    def test_unknown_asset_opt_in(self, mock_wallet):
        client = self._client(mock_wallet, max_auto_pay="FOO:100", allow_unknown_assets=True)
        self._mock_402(amount="5000000", asset="FOO", decimals=6, asset_id=424242)
        result = client.purchase("x", confirm=False)
        assert "Confirmation required" in result.error

    @responses.activate
    def test_session_budget_enforced(self, mock_wallet):
        """H3: cumulative session spending is bounded, not just each purchase."""
        client = self._client(mock_wallet, max_auto_pay="ALGO:100", max_session_spend="ALGO:6")
        client.record_purchase("earlier", Decimal("5"), "ALGO")
        self._mock_402(amount="2000000")  # 2 ALGO: 5 + 2 > 6
        result = client.purchase("x")
        assert not result.success
        assert "session budget exceeded" in result.error

    @responses.activate
    def test_session_budget_allows_within_budget(self, mock_wallet):
        client = self._client(mock_wallet, max_auto_pay="ALGO:100", max_session_spend="ALGO:10")
        client.record_purchase("earlier", Decimal("5"), "ALGO")
        self._mock_402(amount="2000000")  # 2 ALGO: 5 + 2 <= 10
        result = client.purchase("x", confirm=False)
        assert "Confirmation required" in result.error

    @responses.activate
    def test_network_mismatch_refused(self, mock_wallet):
        """M1: never sign for a 402 whose network differs from the wallet's."""
        mock_wallet.network = "mainnet"
        client = self._client(mock_wallet, max_auto_pay=Decimal("100"))
        self._mock_402(network="testnet")
        result = client.purchase("x")
        assert not result.success
        assert "network" in result.error

    @responses.activate
    @pytest.mark.parametrize(
        "network", [ALGORAND_TESTNET_CAIP2, "algorand:SGO1GKSzyE7IEPItTxCByw9x8FmnrCDe"]
    )
    def test_caip2_network_accepted(self, mock_wallet, network):
        client = self._client(mock_wallet, max_auto_pay=Decimal("100"))
        self._mock_402(network=network)
        result = client.purchase("x", confirm=False)
        assert "Confirmation required" in result.error


@pytest.mark.unit
class TestPendingPaymentSafety:
    """Audit M2: a lost payment response must not lead to a silent second payment."""

    BASE = "https://api.example.com/api/v1/"

    def _client(self, mock_wallet, **kwargs):
        kwargs.setdefault("receipt_file", None)
        kwargs.setdefault("max_auto_pay", "ALGO:100")
        # The journal is protocol-agnostic; these assert on the legacy signer.
        kwargs.setdefault("protocol_version", "legacy")
        client = PlumadenClient(base_url=self.BASE, **kwargs)
        client.wallet = mock_wallet
        return client

    def _mock_402_and_requirements(self):
        responses.add(
            responses.GET, f"{self.BASE}posts/x/", json={"error": "Payment required"}, status=402
        )
        responses.add(
            responses.GET,
            f"{self.BASE}x402/requirements/x/",
            json={
                "requires_payment": True,
                "paymentRequirements": {
                    "scheme": "algorand",
                    "network": "testnet",
                    "maxAmountRequired": "5000000",
                    "asset": "ALGO",
                    "payTo": VALID_PAYOUT,
                    "resource": "/posts/x/",
                    "description": "Premium",
                },
            },
            status=200,
        )

    @responses.activate
    def test_lost_v2_response_journals_the_payment_signature_for_replay(self, mock_wallet):
        """Under the avm_v2 default the journal keeps the PAYMENT-SIGNATURE header to replay."""
        mock_wallet.create_v2_payment_signature_header.return_value = SignedPaymentHeader(
            "v2hdr", tx_id="TX-LOST-V2"
        )
        client = self._client(mock_wallet, protocol_version="avm_v2")
        self._mock_402_and_requirements()
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            body=requests.ConnectionError("connection dropped"),
        )

        result = client.purchase("x")

        assert result.error_code == "payment_submit_uncertain"
        pending = client.get_pending_payment("x")
        assert pending is not None
        assert pending["tx_id"] == "TX-LOST-V2"
        assert pending["payment_header_name"] == "PAYMENT-SIGNATURE"
        assert pending["payment_header_value"] == "v2hdr"
        mock_wallet.create_x_payment_header.assert_not_called()

    @responses.activate
    def test_lost_response_records_pending_payment(self, mock_wallet):
        """A submit failure keeps the signed tx id on record instead of vanishing."""
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "hdr", tx_id="TX-LOST-1"
        )
        client = self._client(mock_wallet)
        self._mock_402_and_requirements()
        # The payment submission itself (second hit on posts/x/) dies mid-flight.
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            body=requests.ConnectionError("connection dropped"),
        )

        result = client.purchase("x")

        assert not result.success
        assert result.error_code == "payment_submit_uncertain"
        assert result.tx_id == "TX-LOST-1"
        pending = client.get_pending_payment("x")
        assert pending is not None
        assert pending["tx_id"] == "TX-LOST-1"

    @responses.activate
    def test_pending_record_blocks_repurchase(self, mock_wallet):
        """While a payment is unresolved, no second transaction is signed."""
        client = self._client(mock_wallet)
        client._record_pending_payment("x", "TX-PENDING", Decimal("5"), "ALGO")
        self._mock_402_and_requirements()

        result = client.purchase("x")

        assert not result.success
        assert result.error_code == "pending_payment_unresolved"
        assert "TX-PENDING" in result.error
        mock_wallet.create_x_payment_header.assert_not_called()

    @responses.activate
    def test_anonymous_access_without_receipt_keeps_recovery_anchor(self, mock_wallet):
        """Content alone is not durable anonymous re-access proof."""
        client = self._client(mock_wallet)
        client._record_pending_payment("x", "TX-SETTLED", Decimal("5"), "ALGO")
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json={
                "id": 1,
                "slug": "x",
                "title": "X",
                "content_html": "<p>full</p>",
                "teaser_html": "<p>t</p>",
                "author": {"handle": "a"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
        )

        result = client.purchase("x")

        assert result.success
        assert result.amount_paid == Decimal("0")
        assert client.get_pending_payment("x") is not None

    @responses.activate
    def test_stale_pending_record_never_allows_replacement_charge(self, mock_wallet):
        """Age alone is never evidence that the submitted payment failed."""
        client = self._client(mock_wallet)
        client._record_pending_payment("x", "TX-STALE", Decimal("5"), "ALGO")
        client._pending_payments["x"]["timestamp"] = time.time() - 10_000
        self._mock_402_and_requirements()

        result = client.purchase("x", confirm=False)

        assert result.error_code == "pending_payment_unresolved"
        assert client.get_pending_payment("x") is not None
        mock_wallet.create_x_payment_header.assert_not_called()

    @responses.activate
    def test_server_rejection_retains_signed_transaction(self, mock_wallet):
        """An HTTP rejection after submission cannot prove funds stayed put."""
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "hdr", tx_id="TX-REJECTED"
        )
        client = self._client(mock_wallet)
        self._mock_402_and_requirements()
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json={"error": "payment invalid"},
            status=402,
        )

        result = client.purchase("x")

        assert not result.success
        assert result.error_code == "pending_payment_unresolved"
        pending = client.get_pending_payment("x")
        assert pending is not None
        assert pending["tx_id"] == "TX-REJECTED"

    @responses.activate
    def test_payment_200_without_receipt_keeps_pending_for_replay(self, mock_wallet):
        """A proxy-stripped receipt must not orphan anonymous re-access."""
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "signed-header", tx_id="TX-NO-RECEIPT"
        )
        client = self._client(mock_wallet)
        self._mock_402_and_requirements()
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json={
                "id": 1,
                "slug": "x",
                "title": "X",
                "content_html": "<p>full</p>",
                "teaser_html": "<p>t</p>",
                "author": {"handle": "a"},
                "is_premium": True,
                "can_view_full": True,
            },
            status=200,
        )

        result = client.purchase("x")

        assert result.error_code == "payment_receipt_missing"
        assert client.get_pending_payment("x") is not None
        assert client.get_session_spending()["purchase_count"] == 0
        assert client.is_cached("x") is False

    def test_pending_payments_persist_to_disk(self, tmp_path):
        """Records survive a process crash (they're the recovery anchor)."""
        receipt_file = tmp_path / "receipts.json"
        client1 = PlumadenClient(base_url=self.BASE, receipt_file=str(receipt_file))
        client1._record_pending_payment("x", "TX-DISK", Decimal("5"), "ALGO")

        client2 = PlumadenClient(base_url=self.BASE, receipt_file=str(receipt_file))
        pending = client2.get_pending_payment("x")
        assert pending is not None
        assert pending["tx_id"] == "TX-DISK"

    @responses.activate
    def test_server_5xx_keeps_pending(self, mock_wallet):
        """A gateway 5xx is not a rejection — the payment may have settled."""
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "hdr", tx_id="TX-GATEWAY"
        )
        client = self._client(mock_wallet)
        self._mock_402_and_requirements()
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json={"error": "bad gateway"},
            status=502,
        )

        result = client.purchase("x")

        assert not result.success
        assert result.error_code == "payment_submit_uncertain"
        assert result.tx_id == "TX-GATEWAY"
        pending = client.get_pending_payment("x")
        assert pending is not None
        assert pending["tx_id"] == "TX-GATEWAY"

    @responses.activate
    def test_5xx_pending_blocks_immediate_repurchase(self, mock_wallet):
        """After a 5xx, a retried purchase must not sign a second payment."""
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "hdr", tx_id="TX-GATEWAY"
        )
        client = self._client(mock_wallet)
        self._mock_402_and_requirements()
        responses.add(
            responses.GET, f"{self.BASE}posts/x/", json={"error": "bad gateway"}, status=502
        )
        assert client.purchase("x").error_code == "payment_submit_uncertain"

        mock_wallet.create_x_payment_header.reset_mock()
        responses.add(
            responses.GET, f"{self.BASE}posts/x/", json={"error": "Payment required"}, status=402
        )

        result = client.purchase("x")

        assert result.error_code == "pending_payment_unresolved"
        mock_wallet.create_x_payment_header.assert_not_called()

    @responses.activate
    def test_refused_payment_can_be_bought_again_once_it_has_lapsed(self, mock_wallet, tmp_path):
        """A payment the server refused must not block the post, or the budget, for ever."""
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "first", tx_id="TX-REFUSED"
        )
        receipt_file = tmp_path / "receipts.json"
        client = self._client(
            mock_wallet, receipt_file=str(receipt_file), max_session_spend="ALGO:5"
        )
        self._mock_402_and_requirements()
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json={
                "error": "Daily spend cap exceeded for this API key.",
                "code": "api_key_spend_cap_exceeded",
            },
            status=402,
        )
        refused = client.purchase("x")
        assert refused.error_code == "pending_payment_unresolved"
        assert "Daily spend cap exceeded" in refused.error

        # The hold survives a restart, and holds while the signature still works.
        client = self._client(
            mock_wallet, receipt_file=str(receipt_file), max_session_spend="ALGO:5"
        )
        with patch("plumaden_mcp.client.signed_payment_lapsed", return_value=False) as lapsed:
            assert client.purchase("x").error_code == "pending_payment_unresolved"
        lapsed.assert_called_once_with("first")
        assert mock_wallet.create_x_payment_header.call_count == 1

        responses.reset()
        self._mock_402_and_requirements()
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json={
                "id": 1,
                "slug": "x",
                "title": "X",
                "content_html": "<p>full</p>",
                "teaser_html": "<p>t</p>",
                "author": {"handle": "a"},
                "is_premium": True,
                "can_view_full": True,
            },
            headers={
                "X-Payment-Response": json.dumps({"txId": "TX-SECOND", "accessToken": "receipt"})
            },
            status=200,
        )
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "second", tx_id="TX-SECOND"
        )
        with patch("plumaden_mcp.client.signed_payment_lapsed", return_value=True):
            bought = client.purchase("x")

        assert bought.success
        assert bought.tx_id == "TX-SECOND"
        assert client.get_pending_payment("x") is None
        assert client.get_session_spending()["totals_by_asset"]["ALGO"] == 5.0

    @responses.activate
    def test_lapsed_payment_for_one_post_frees_the_budget_for_another(self, mock_wallet):
        client = self._client(mock_wallet, max_session_spend="ALGO:5")
        client._record_pending_payment(
            "other",
            "TX-REFUSED",
            Decimal("5"),
            "ALGO",
            payment_header_name="X-Payment",
            payment_header_value="other-header",
            idempotency_key="key",
        )
        self._mock_402_and_requirements()

        with patch("plumaden_mcp.client.signed_payment_lapsed", return_value=False):
            assert client.purchase("x", confirm=False).error_code == "session_budget_exceeded"
        with patch("plumaden_mcp.client.signed_payment_lapsed", return_value=True):
            assert client.purchase("x", confirm=False).error_code == "confirmation_required"

        assert client.get_pending_payment("other") is None

    @responses.activate
    def test_an_intent_payment_is_never_released_as_lapsed(self, mock_wallet):
        """Only its intent's status settles it, whatever else the record carries."""
        client = self._client(mock_wallet)
        client._record_pending_payment(
            "tribe:builders",
            "TX-INTENT",
            Decimal("5"),
            "ALGO",
            intent_id="intent-1",
            payment_header_name="X-Payment",
            payment_header_value="intent-header",
        )
        self._mock_402_and_requirements()

        with patch("plumaden_mcp.client.signed_payment_lapsed", return_value=True):
            client.purchase("x", confirm=False)

        assert client.get_pending_payment("tribe:builders") is not None

    @responses.activate
    def test_journal_failure_before_submit_never_crosses_wire(self, mock_wallet, tmp_path):
        """Signing is harmless; submission waits for a durable pending anchor."""
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "signed-header", tx_id="TX-NOT-SUBMITTED"
        )
        client = PlumadenClient(
            base_url=self.BASE,
            wallet=mock_wallet,
            max_auto_pay="ALGO:100",
            receipt_file=str(tmp_path / "receipts.json"),
        )
        self._mock_402_and_requirements()

        with patch.object(
            client,
            "_atomic_write_json",
            side_effect=PaymentJournalError("disk unavailable"),
        ):
            result = client.purchase("x")

        assert result.error_code == "payment_journal_commit_failed"
        assert len(responses.calls) == 2  # access probe + requirements; no paid request
        assert client.get_pending_payment("x") is None

    @responses.activate
    def test_crash_after_http_success_replays_exact_transaction_after_restart(
        self, mock_wallet, tmp_path
    ):
        """Every finalization boundary is recoverable without a second signature."""
        receipt_file = tmp_path / "receipts.json"
        mock_wallet.create_x_payment_header.return_value = SignedPaymentHeader(
            "signed-header", tx_id="TX-CRASH-RECOVERY"
        )
        client1 = PlumadenClient(
            base_url=self.BASE,
            wallet=mock_wallet,
            max_auto_pay="ALGO:100",
            receipt_file=str(receipt_file),
            protocol_version="legacy",
        )
        self._mock_402_and_requirements()
        post_body = {
            "id": 1,
            "slug": "x",
            "title": "X",
            "content_html": "<p>full</p>",
            "teaser_html": "<p>t</p>",
            "author": {"handle": "a"},
            "is_premium": True,
            "can_view_full": True,
        }
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json=post_body,
            status=200,
            headers={
                "X-Payment-Response": json.dumps(
                    {
                        "txId": "TX-CRASH-RECOVERY",
                        "accessToken": "first-response-receipt",
                    }
                )
            },
        )

        real_save = client1._save_payment_journal
        save_count = 0

        def crash_on_final_commit():
            nonlocal save_count
            save_count += 1
            if save_count == 2:
                raise PaymentJournalError("simulated process crash")
            return real_save()

        with patch.object(client1, "_save_payment_journal", side_effect=crash_on_final_commit):
            first = client1.purchase("x")

        assert first.error_code == "payment_journal_commit_failed"
        persisted = json.loads((tmp_path / "payment_journal.json").read_text())
        pending = persisted["pending_payments"]["x"]
        assert pending["payment_header_value"] == "signed-header"
        assert pending["idempotency_key"].startswith("plumaden-mcp-")

        client2 = PlumadenClient(
            base_url=self.BASE,
            wallet=mock_wallet,
            max_auto_pay="ALGO:100",
            receipt_file=str(receipt_file),
            protocol_version="legacy",
        )
        mock_wallet.create_x_payment_header.reset_mock()
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json={"error": "Payment required"},
            status=402,
        )
        responses.add(
            responses.GET,
            f"{self.BASE}posts/x/",
            json=post_body,
            status=200,
            headers={
                "X-Payment-Response": json.dumps(
                    {
                        "txId": "TX-CRASH-RECOVERY",
                        "accessToken": "recovered-receipt",
                    }
                )
            },
        )

        recovered = client2.purchase("x")

        assert recovered.success is True
        mock_wallet.create_x_payment_header.assert_not_called()
        replay_request = responses.calls[-1].request
        assert replay_request.headers["X-Payment"] == "signed-header"
        assert replay_request.headers["Idempotency-Key"] == pending["idempotency_key"]
        final_journal = json.loads((tmp_path / "payment_journal.json").read_text())
        assert final_journal["pending_payments"] == {}
        assert final_journal["receipt_tokens_by_slug"]["x"] == "recovered-receipt"
        assert final_journal["session_spend"]["totals_by_asset"] == {"ALGO": "5"}
        assert len(final_journal["session_spend"]["purchases"]) == 1

    def test_corrupt_payment_journal_fails_closed_even_without_session_budget(
        self, mock_wallet, tmp_path
    ):
        journal_file = tmp_path / "payment_journal.json"
        journal_file.write_text("{broken")
        client = PlumadenClient(
            base_url=self.BASE,
            wallet=mock_wallet,
            max_auto_pay="ALGO:100",
            receipt_file=str(tmp_path / "receipts.json"),
        )

        refusal = client._validate_purchase_cap(Decimal("1"), "ALGO", None)

        assert refusal is not None
        assert refusal[0] == "payment_journal_unreadable"
        with pytest.raises(PaymentJournalError):
            client.reset_session_spending()
        assert journal_file.read_text() == "{broken"


class TestSessionSpendPersistence:
    """The session budget is the wallet-drain backstop — it must survive restarts."""

    BASE = "https://api.example.com/v1/"

    def _client(self, receipt_file, **kwargs):
        return PlumadenClient(base_url=self.BASE, receipt_file=str(receipt_file), **kwargs)

    def test_spend_survives_restart(self, tmp_path):
        receipt_file = tmp_path / "receipts.json"
        client1 = self._client(receipt_file)
        client1.record_purchase("a", Decimal("4"), "ALGO", tx_id="TX1")

        client2 = self._client(receipt_file)
        spending = client2.get_session_spending()
        assert spending["totals_by_asset"]["ALGO"] == 4.0
        assert spending["purchase_count"] == 1
        assert spending["purchases"][0]["slug"] == "a"

    def test_restarted_budget_still_enforced(self, tmp_path):
        receipt_file = tmp_path / "receipts.json"
        client1 = self._client(receipt_file, max_session_spend="ALGO:10")
        client1.record_purchase("a", Decimal("8"), "ALGO")

        client2 = self._client(receipt_file, max_session_spend="ALGO:10")
        refusal = client2._validate_purchase_cap(Decimal("5"), "ALGO", Decimal("5"))
        assert refusal is not None
        assert refusal[0] == "session_budget_exceeded"

    def test_reset_clears_disk_record(self, tmp_path):
        receipt_file = tmp_path / "receipts.json"
        client1 = self._client(receipt_file)
        client1.record_purchase("a", Decimal("4"), "ALGO")
        client1.reset_session_spending()

        client2 = self._client(receipt_file)
        assert client2.get_session_spending()["purchase_count"] == 0
        assert client2.get_session_spending()["totals_by_asset"] == {}

    def test_no_receipt_file_means_no_persistence(self):
        client = PlumadenClient(base_url=self.BASE, receipt_file=None)
        client.record_purchase("a", Decimal("4"), "ALGO")
        assert client._spend_file is None

    def test_corrupt_spend_record_fails_closed_with_budget(self, tmp_path):
        """An unreadable spend record must block purchases, not reset to zero.

        Otherwise a crash during save (or a hand-truncated file) silently
        voids the restart-persistent budget.
        """
        receipt_file = tmp_path / "receipts.json"
        (tmp_path / "session_spend.json").write_text("{not json")

        client = self._client(receipt_file, max_session_spend="ALGO:10")
        refusal = client._validate_purchase_cap(Decimal("1"), "ALGO", Decimal("1"))

        assert refusal is not None
        assert refusal[0] == "payment_journal_unreadable"

    def test_corrupt_legacy_spend_record_blocks_even_without_budget(self, tmp_path):
        """Unknown legacy state cannot be migrated into a trustworthy journal."""
        receipt_file = tmp_path / "receipts.json"
        (tmp_path / "session_spend.json").write_text("{not json")

        client = self._client(receipt_file)
        refusal = client._validate_purchase_cap(Decimal("1"), "ALGO", Decimal("1"))

        assert refusal is not None
        assert refusal[0] == "payment_journal_unreadable"

    def test_reset_cannot_overwrite_corrupt_payment_state(self, tmp_path):
        """No in-process save may erase unknown pending transaction state."""
        receipt_file = tmp_path / "receipts.json"
        (tmp_path / "session_spend.json").write_text("{not json")

        client = self._client(receipt_file, max_session_spend="ALGO:10")
        with pytest.raises(PaymentJournalError):
            client.reset_session_spending()

        refusal = client._validate_purchase_cap(Decimal("1"), "ALGO", Decimal("1"))
        assert refusal is not None
        assert refusal[0] == "payment_journal_unreadable"
        assert (tmp_path / "session_spend.json").read_text() == "{not json"

    def test_spend_save_is_atomic(self, tmp_path):
        """Saves go through a temp file + rename; no .tmp litter remains."""
        receipt_file = tmp_path / "receipts.json"
        client = self._client(receipt_file)
        client.record_purchase("a", Decimal("4"), "ALGO")

        spend_file = tmp_path / "session_spend.json"
        assert spend_file.exists()
        assert not (tmp_path / "session_spend.json.tmp").exists()
        json.loads(spend_file.read_text())  # must be valid JSON


@pytest.mark.unit
class TestManualCheckoutRecovery:
    """Manual payment-intent creation is retryable across client restarts."""

    BASE = "https://api.example.com/api/v1/"

    @responses.activate
    def test_restart_reuses_checkout_key_and_recovers_intent_token(self, tmp_path):
        receipt_file = tmp_path / "receipts.json"
        endpoint = f"{self.BASE}posts/42/unlock-intent/"
        intent_payload = {
            "intent_id": "50dc43a0-fae7-4112-b42c-b449b787d89f",
            "intent_access_token": "private-intent-token",
        }
        responses.add(responses.POST, endpoint, json=intent_payload, status=201)

        first_client = PlumadenClient(base_url=self.BASE, receipt_file=str(receipt_file))
        with patch.object(
            first_client,
            "set_intent_token",
            side_effect=PaymentJournalError("simulated crash before token commit"),
        ):
            assert first_client.create_unlock_intent(42, "ALGO") is None

        first_key = responses.calls[0].request.headers["Idempotency-Key"]
        persisted_after_crash = json.loads((tmp_path / "payment_journal.json").read_text())
        assert list(persisted_after_crash["manual_checkout_keys"].values()) == [first_key]
        assert persisted_after_crash["intent_tokens_by_id"] == {}

        responses.add(responses.POST, endpoint, json=intent_payload, status=200)
        restarted_client = PlumadenClient(base_url=self.BASE, receipt_file=str(receipt_file))

        recovered = restarted_client.create_unlock_intent(42, "ALGO")

        assert recovered == intent_payload
        assert responses.calls[1].request.headers["Idempotency-Key"] == first_key
        assert (
            restarted_client.get_intent_token(intent_payload["intent_id"]) == "private-intent-token"
        )

    @responses.activate
    def test_checkout_key_commit_failure_prevents_network_request(self, tmp_path):
        client = PlumadenClient(
            base_url=self.BASE,
            receipt_file=str(tmp_path / "receipts.json"),
        )
        with patch.object(
            client,
            "_save_payment_journal",
            side_effect=PaymentJournalError("disk unavailable"),
        ):
            result = client.create_unlock_intent(42, "ALGO")

        assert result is None
        assert len(responses.calls) == 0


@pytest.mark.unit
class TestAgentIdentity:
    """Audit M4: anonymous engagement uses a per-install identity, not a shared one."""

    BASE = "https://api.example.com/api/v1/"

    def test_agent_id_is_generated_and_prefixed(self):
        client = PlumadenClient(base_url=self.BASE, receipt_file=None)
        assert client.agent_id.startswith("plumaden-mcp-")
        assert len(client.agent_id) > len("plumaden-mcp-")

    def test_agent_id_persists_across_instances(self, tmp_path):
        receipt_file = tmp_path / "receipts.json"
        first = PlumadenClient(base_url=self.BASE, receipt_file=str(receipt_file))
        second = PlumadenClient(base_url=self.BASE, receipt_file=str(receipt_file))
        assert first.agent_id == second.agent_id

    def test_agent_id_differs_per_install(self, tmp_path):
        install_a = PlumadenClient(
            base_url=self.BASE, receipt_file=str(tmp_path / "a" / "receipts.json")
        )
        install_b = PlumadenClient(
            base_url=self.BASE, receipt_file=str(tmp_path / "b" / "receipts.json")
        )
        assert install_a.agent_id != install_b.agent_id


@pytest.mark.unit
def test_receipt_cache_written_owner_only(tmp_path):
    """F11: the receipt-token cache must be private (0600), not world-readable."""
    import stat

    receipt_file = tmp_path / "receipts.json"
    client = PlumadenClient(
        base_url="https://api.example.com/api/v1/", receipt_file=str(receipt_file)
    )
    client._receipt_tokens_by_slug["some-post"] = "a-bearer-receipt-token"
    client._save_receipts()

    assert receipt_file.exists()
    mode = stat.S_IMODE(receipt_file.stat().st_mode)
    assert mode == 0o600, f"expected 0600, got {oct(mode)}"


@pytest.mark.unit
def test_atomic_state_temp_file_is_created_owner_only(tmp_path):
    """Sensitive signed bytes are never briefly created with umask permissions."""
    import os
    import stat

    state_dir = tmp_path / "state"  # created by the write, so made owner-only
    target = state_dir / "payment_journal.json"
    real_open = os.open
    create_modes = []

    def recording_open(path, flags, mode=None):
        if mode is not None:
            create_modes.append(mode)
            return real_open(path, flags, mode)
        return real_open(path, flags)

    with patch("plumaden_mcp.client.os.open", side_effect=recording_open):
        PlumadenClient._atomic_write_json(target, {"secret": "signed-transaction"})

    assert create_modes == [0o600]
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700


@pytest.mark.unit
@responses.activate
def test_author_profile_includes_rating_signals():
    """The trust dict carries avg_rating/rating_count from the users API."""
    base = "https://api.example.com/api/v1/"
    client = PlumadenClient(base_url=base, receipt_file=None)
    responses.add(
        responses.GET,
        f"{base}users/alice/",
        json={
            "handle": "alice",
            "display_name": "Alice",
            "is_verified": True,
            "post_count": 12,
            "follower_count": 30,
            "following_count": 2,
            "avg_rating": 4.3,
            "rating_count": 9,
        },
        status=200,
    )

    trust = client.get_author_profile("alice")

    assert trust is not None
    assert trust["avg_rating"] == 4.3
    assert trust["rating_count"] == 9


class TestPaymentReceiptHeaders:
    """The client reads both the Plumaden receipt and the spec v2 SettlementResponse."""

    @staticmethod
    def _response(headers: dict) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response.headers.update(headers)
        return response

    def test_spec_settlement_response_is_base64_decoded(self):
        settlement = {
            "success": True,
            "transaction": "SPEC_TX",
            "network": "algorand:x",
            "payer": "P",
        }
        response = self._response(
            {"PAYMENT-RESPONSE": base64.b64encode(json.dumps(settlement).encode()).decode()}
        )

        assert PlumadenClient._payment_receipt_from_response(response) == ("SPEC_TX", None)

    def test_plumaden_receipt_wins_for_access_token(self):
        settlement = {
            "success": True,
            "transaction": "SPEC_TX",
            "network": "algorand:x",
            "payer": "P",
        }
        response = self._response(
            {
                "PAYMENT-RESPONSE": base64.b64encode(json.dumps(settlement).encode()).decode(),
                "X-Payment-Response": json.dumps({"txId": "SPEC_TX", "accessToken": "tok"}),
            }
        )

        assert PlumadenClient._payment_receipt_from_response(response) == ("SPEC_TX", "tok")

    def test_garbage_header_is_ignored(self):
        response = self._response({"PAYMENT-RESPONSE": "not json or base64!"})

        assert PlumadenClient._payment_receipt_from_response(response) == (None, None)


class TestCommentTreePage:
    """get_comment_tree_page maps paging args to the tree endpoint's query."""

    def _response(self, body, cursor=None):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = body
        response.headers = {"X-Next-Cursor": cursor} if cursor else {}
        return response

    @pytest.mark.parametrize(
        ("kwargs", "params"),
        [
            ({}, {"post": "5"}),
            ({"sort": "top", "cursor": "1_2_3"}, {"post": "5", "sort": "top", "after": "1_2_3"}),
            ({"parent_id": 9, "sort": "top", "cursor": "4_9"}, {"parent": "9", "after": "4_9"}),
        ],
    )
    def test_query_params(self, client, kwargs, params):
        response = self._response([{"id": 1}], cursor="7_1")
        with patch.object(client, "_request", return_value=response) as request:
            page = client.get_comment_tree_page(5, **kwargs)
        request.assert_called_once_with("GET", "comments/tree/", params=params)
        assert page == {"comments": [{"id": 1}], "next_cursor": "7_1"}

    def test_get_comment_tree_still_returns_a_list(self, client):
        with patch.object(client, "_request", return_value=self._response([{"id": 1}])):
            assert client.get_comment_tree(5) == [{"id": 1}]
        with patch.object(client, "_request", side_effect=requests.ConnectionError):
            assert client.get_comment_tree(5) is None
