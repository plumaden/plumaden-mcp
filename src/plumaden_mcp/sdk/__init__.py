"""
Plumaden x402 Python SDK.

Standalone client for interacting with Plumaden's x402 payment-protected API.

Usage::

    from plumaden_mcp.sdk import PlumadenClient, AlgorandWallet

    client = PlumadenClient(
        base_url="https://qa.plumaden.io/api/v1/",  # the testnet preview
        # network must match the site: "testnet" for qa.plumaden.io,
        # "mainnet" for plumaden.io.
        wallet=AlgorandWallet(mnemonic_phrase="your 25-word mnemonic", network="testnet"),
        max_auto_pay=Decimal("5.0"),
    )

    # Browse content
    posts = client.list_posts()
    results = client.search_posts("algorand smart contracts")

    # Read free content
    post = client.get_post("my-post-slug")

    # Purchase premium content (auto-pay with wallet)
    result = client.purchase("premium-post-slug")

    # Check wallet status
    info = client.get_wallet_info()
"""

from plumaden_mcp import __version__
from plumaden_mcp.client import (
    PaymentRequirements,
    PlumadenClient,
    PostDetail,
    PostSummary,
    PurchaseResult,
    parse_asset_caps,
)
from plumaden_mcp.wallet import (
    AlgorandWallet,
    SignedPaymentHeader,
    TransactionResult,
    WalletInfo,
    create_wallet_from_env,
)

__all__ = [
    "__version__",
    "PlumadenClient",
    "AlgorandWallet",
    "PostSummary",
    "PostDetail",
    "PaymentRequirements",
    "PurchaseResult",
    "SignedPaymentHeader",
    "WalletInfo",
    "TransactionResult",
    "create_wallet_from_env",
    "parse_asset_caps",
]
