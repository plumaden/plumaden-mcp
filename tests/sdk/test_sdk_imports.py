"""Tests for the Plumaden SDK public API surface."""

import re
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


class TestSDKImports:
    """Verify all public exports are importable."""

    def test_import_plumaden_client(self):
        from plumaden_mcp.sdk import PlumadenClient

        assert PlumadenClient is not None

    def test_import_algorand_wallet(self):
        from plumaden_mcp.sdk import AlgorandWallet

        assert AlgorandWallet is not None

    def test_import_dataclasses(self):
        from plumaden_mcp.sdk import (
            PaymentRequirements,
            PostDetail,
            PostSummary,
            PurchaseResult,
            TransactionResult,
            WalletInfo,
        )

        assert all(
            cls is not None
            for cls in [
                PostSummary,
                PostDetail,
                PaymentRequirements,
                PurchaseResult,
                WalletInfo,
                TransactionResult,
            ]
        )

    def test_import_create_wallet_from_env(self):
        from plumaden_mcp.sdk import create_wallet_from_env

        assert callable(create_wallet_from_env)

    def test_version_string(self):
        from plumaden_mcp.sdk import __version__

        assert isinstance(__version__, str)
        # A PEP 440 release or pre-release (0.1.0, 0.1.0rc1). Which version is
        # pinned in one place, src/plumaden_mcp/__init__.py, not here.
        assert re.fullmatch(r"\d+\.\d+\.\d+((a|b|rc)\d+)?", __version__)

    def test_all_exports_match(self):
        import plumaden_mcp.sdk as sdk

        for name in sdk.__all__:
            assert hasattr(sdk, name), f"Missing export: {name}"


class TestSDKClientInstantiation:
    """Verify PlumadenClient works via the SDK import path."""

    def test_client_without_wallet(self):
        from plumaden_mcp.sdk import PlumadenClient

        client = PlumadenClient(base_url="https://example.com/api/v1/")
        assert client.base_url == "https://example.com/api/v1/"
        assert client.wallet is None

    def test_client_with_token(self):
        from plumaden_mcp.sdk import PlumadenClient

        client = PlumadenClient(
            base_url="https://example.com/api/v1/",
            api_token="plm_abc123",
        )
        assert "Bearer plm_abc123" in client.session.headers.get("Authorization", "")

    def test_client_with_mock_wallet(self):
        from plumaden_mcp.sdk import PlumadenClient

        wallet = MagicMock()
        wallet.is_loaded = True
        client = PlumadenClient(
            base_url="https://example.com/api/v1/",
            wallet=wallet,
            max_auto_pay=Decimal("10.0"),
        )
        assert client.wallet is wallet
        assert client.max_auto_pay == Decimal("10.0")
