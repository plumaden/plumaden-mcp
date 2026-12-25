"""
Algorand wallet management for MCP server.

Handles wallet creation, loading, signing transactions, and balance checks.
"""

import base64
import json
import logging
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)

# Check for algosdk
try:
    from algosdk import account, encoding, mnemonic, transaction
    from algosdk.v2client import algod, indexer

    ALGOSDK_AVAILABLE = True
except ImportError:
    ALGOSDK_AVAILABLE = False
    logger.warning("py-algorand-sdk not installed. Wallet features disabled.")


# Algorand's network ids, with the whole genesis hash.
ALGORAND_MAINNET_CAIP2 = "algorand:wGHE2Pwdvd7S12BL5FaOP20EGYesN73ktiC1qzkkit8="
ALGORAND_TESTNET_CAIP2 = "algorand:SGO1GKSzyE7IEPItTxCByw9x8FmnrCDexi9/cOUJOiI="

# Lower-cased id -> network. Servers may give either form: the whole genesis hash, or its
# first 32 characters, the most a CAIP-2 reference may hold. This client sends the whole
# hash, because Plumaden servers older than the short form read a short id as testnet.
NETWORK_BY_CAIP2 = {
    network_id.lower(): network
    for network, whole in (
        ("mainnet", ALGORAND_MAINNET_CAIP2),
        ("testnet", ALGORAND_TESTNET_CAIP2),
    )
    for network_id in (whole, whole[: len("algorand:") + 32])
}

# Keyed by genesis hash, which is how a signed transaction names its network.
_INDEXER_URLS = {
    ALGORAND_MAINNET_CAIP2.removeprefix("algorand:"): "https://mainnet-idx.algonode.cloud",
    ALGORAND_TESTNET_CAIP2.removeprefix("algorand:"): "https://testnet-idx.algonode.cloud",
}


def normalize_network(network: str | None) -> str:
    """``"testnet"`` or ``"mainnet"`` from a name or CAIP-2 id; anything else raises.

    The wallet picks its algod node from this value and the client compares it
    with a 402's network, so both must agree on one spelling: ``Mainnet`` or the
    CAIP-2 mainnet id must not sign with testnet parameters.
    """
    value = str(network or "testnet").strip()
    name = NETWORK_BY_CAIP2.get(value.lower(), value.lower())
    if name not in {"mainnet", "testnet"}:
        raise ValueError(f"Unsupported Algorand network {value!r}: use 'testnet' or 'mainnet'")
    return name


def _legacy_network_to_caip2(network: str) -> str:
    return ALGORAND_MAINNET_CAIP2 if network == "mainnet" else ALGORAND_TESTNET_CAIP2


def is_valid_algorand_address(address: str) -> bool:
    """Whether ``address`` is a well-formed, checksum-valid Algorand address."""
    if not ALGOSDK_AVAILABLE or not address:
        return False
    try:
        return bool(encoding.is_valid_address(address))
    except Exception:
        return False


def signed_payment_lapsed(header_value: str) -> bool:
    """Whether the chain proves that a signed payment never landed and no longer can.

    ``header_value`` is a payment header made by :class:`AlgorandWallet`. One indexer
    answer has to show both facts: it has read past the transaction's last valid round,
    and it has no record of the transaction. Anything short of that proof is ``False``,
    because the caller pays again on ``True``.
    """
    if not ALGOSDK_AVAILABLE or not header_value:
        return False
    try:
        envelope = json.loads(base64.b64decode(header_value))
        if "transactions" in envelope:
            [signed] = envelope["transactions"]
        else:
            [signed] = envelope["payload"]["paymentGroup"]
        txn = encoding.msgpack_decode(signed).transaction
        url = _INDEXER_URLS.get(txn.genesis_hash)
        if url is None:
            return False
        answer = indexer.IndexerClient("", url).search_transactions(txid=txn.get_txid(), timeout=10)
        return bool(
            answer["transactions"] == [] and int(answer["current-round"]) > txn.last_valid_round
        )
    except Exception as exc:
        logger.warning("Could not check whether a held payment lapsed: %s", exc)
        return False


@dataclass
class WalletInfo:
    """Wallet information."""

    address: str
    balance: Decimal
    balance_microalgos: int


@dataclass
class TransactionResult:
    """Result of a transaction."""

    success: bool
    tx_id: str | None = None
    error: str | None = None
    signed_txn_base64: str | None = None


class SignedPaymentHeader(str):
    """A payment-header value that also carries the signed transaction's id.

    Behaves exactly like the plain header string (so it can be sent as an
    HTTP header value unchanged), while letting callers record the tx id
    *before* submitting — the recovery anchor if the response is lost.
    """

    tx_id: str | None

    def __new__(cls, header: str, tx_id: str | None = None) -> "SignedPaymentHeader":
        obj = super().__new__(cls, header)
        obj.tx_id = tx_id
        return obj


class AlgorandWallet:
    """
    Algorand wallet for signing x402 payment transactions.

    Supports:
    - Loading wallet from mnemonic (env var or file)
    - Checking balance
    - Creating and signing payment transactions
    - Encoding transactions for X-PAYMENT header
    """

    def __init__(
        self,
        mnemonic_phrase: str | None = None,
        mnemonic_file: str | None = None,
        network: str = "testnet",
    ):
        """
        Initialize wallet.

        Args:
            mnemonic_phrase: 25-word Algorand mnemonic
            mnemonic_file: Path to file containing mnemonic
            network: "testnet" or "mainnet"
        """
        if not ALGOSDK_AVAILABLE:
            raise ImportError(
                "py-algorand-sdk is required. Install with: pip install py-algorand-sdk"
            )

        self.network = normalize_network(network)
        self._private_key: str | None = None
        self._address: str | None = None
        self._algod_client: algod.AlgodClient | None = None

        # Load mnemonic
        mnemonic_str = self._load_mnemonic(mnemonic_phrase, mnemonic_file)
        if mnemonic_str:
            try:
                self._private_key = mnemonic.to_private_key(mnemonic_str)
            except Exception:
                # algosdk's errors can quote the phrase (e.g. the word list),
                # and callers log the message: never let the mnemonic reach it.
                raise ValueError(
                    "Invalid wallet mnemonic: expected 25 words from the Algorand word list"
                ) from None
            self._address = account.address_from_private_key(self._private_key)

    def _load_mnemonic(
        self,
        mnemonic_phrase: str | None,
        mnemonic_file: str | None,
    ) -> str | None:
        """Load mnemonic from various sources."""
        # Priority: explicit param > file > env var
        if mnemonic_phrase:
            return mnemonic_phrase.strip()

        if mnemonic_file:
            path = Path(mnemonic_file).expanduser()
            if not path.exists():
                # A named key file that is missing is a misconfiguration; falling
                # back to another source would hide which wallet is in use.
                raise FileNotFoundError(f"Mnemonic file not found: {mnemonic_file}")
            if os.name == "posix" and path.stat().st_mode & 0o077:
                logger.warning(
                    "Mnemonic file %s is readable by other users; run: chmod 600 %s",
                    mnemonic_file,
                    mnemonic_file,
                )
            return path.read_text().strip()

        # Check environment variable
        env_mnemonic = os.environ.get("PLUMADEN_WALLET_MNEMONIC")
        if env_mnemonic:
            return env_mnemonic.strip()

        return None

    @property
    def address(self) -> str | None:
        """Get wallet address."""
        return self._address

    @property
    def is_loaded(self) -> bool:
        """Check if wallet is loaded."""
        return self._private_key is not None

    def _get_algod_client(self) -> algod.AlgodClient:
        """Get or create Algod client."""
        if self._algod_client is None:
            if self.network == "mainnet":
                url = "https://mainnet-api.algonode.cloud"
            else:
                url = "https://testnet-api.algonode.cloud"

            self._algod_client = algod.AlgodClient("", url)

        return self._algod_client

    def get_balance(self) -> WalletInfo:
        """
        Get wallet balance.

        Returns:
            WalletInfo with address and balance
        """
        if not self.is_loaded:
            raise ValueError("Wallet not loaded")

        info = self.get_account_info()
        balance_microalgos = info.get("amount", 0)
        assert self._address is not None

        return WalletInfo(
            address=self._address,
            balance=Decimal(balance_microalgos) / Decimal(1_000_000),
            balance_microalgos=balance_microalgos,
        )

    def get_account_info(self) -> dict[str, Any]:
        """
        Get raw account info from algod.

        Returns:
            Account info dictionary from algod
        """
        if not self.is_loaded:
            raise ValueError("Wallet not loaded")

        client = self._get_algod_client()
        assert self._address is not None
        return cast(dict[str, Any], client.account_info(self._address))

    def get_asset_balance_units(
        self,
        asset_id: int,
        account_info: dict | None = None,
    ) -> int:
        """
        Get ASA balance in base units.

        Args:
            asset_id: Algorand asset ID
            account_info: Optional pre-fetched account info
        """
        info = account_info if account_info is not None else self.get_account_info()
        for holding in info.get("assets", []):
            if holding.get("asset-id") == asset_id:
                return int(holding.get("amount", 0))
        return 0

    def get_asset_balance(
        self,
        asset_id: int,
        decimals: int = 6,
        account_info: dict | None = None,
    ) -> Decimal:
        """
        Get ASA balance in display units.

        Args:
            asset_id: Algorand asset ID
            decimals: Asset decimal places
            account_info: Optional pre-fetched account info
        """
        amount_units = self.get_asset_balance_units(asset_id, account_info=account_info)
        safe_decimals = max(int(decimals), 0)
        return Decimal(amount_units) / (Decimal(10) ** safe_decimals)

    def create_payment_transaction(
        self,
        receiver: str,
        amount_microalgos: int,
        asset_id: int | None = None,
        note: bytes | None = None,
    ) -> TransactionResult:
        """
        Create and sign a payment transaction.

        Args:
            receiver: Recipient address
            amount_microalgos: Amount in microalgos (or smallest unit for ASA)
            asset_id: Optional ASA ID (None for ALGO payment)
            note: Optional txn note bytes (used to carry the x402 resource
                binding token so the server can tie the signed payment to
                the specific resource being purchased)

        Returns:
            TransactionResult with signed transaction
        """
        if not self.is_loaded:
            return TransactionResult(success=False, error="Wallet not loaded")

        try:
            client = self._get_algod_client()
            params = client.suggested_params()
            assert self._address is not None
            assert self._private_key is not None
            txn: Any

            if asset_id is None:
                # ALGO payment
                txn = transaction.PaymentTxn(
                    sender=self._address,
                    sp=params,
                    receiver=receiver,
                    amt=amount_microalgos,
                    note=note,
                )
            else:
                # ASA transfer
                txn = transaction.AssetTransferTxn(
                    sender=self._address,
                    sp=params,
                    receiver=receiver,
                    amt=amount_microalgos,
                    index=asset_id,
                    note=note,
                )

            # Sign transaction
            signed_txn = txn.sign(self._private_key)

            # Encode for X-PAYMENT header
            txn_msgpack = encoding.msgpack_encode(signed_txn)
            if isinstance(txn_msgpack, bytes):
                txn_base64 = base64.b64encode(txn_msgpack).decode()
            else:
                # algosdk returns a base64 string for msgpack_encode.
                txn_base64 = txn_msgpack

            return TransactionResult(
                success=True,
                tx_id=signed_txn.get_txid(),
                signed_txn_base64=txn_base64,
            )

        except Exception as e:
            logger.exception("Failed to create payment transaction")
            return TransactionResult(success=False, error=str(e))

    def create_x_payment_header(
        self,
        receiver: str,
        amount_microalgos: int,
        asset_id: int | None = None,
        asset: str | None = None,
        resource_binding: str | None = None,
    ) -> SignedPaymentHeader | None:
        """
        Create a complete X-PAYMENT header value.

        Args:
            receiver: Recipient address
            amount_microalgos: Amount in microalgos
            asset_id: Optional ASA ID
            asset: Optional asset symbol for canonical requirement matching
            resource_binding: Optional x402 resource-binding token from
                requirements.extra.resourceBinding — copied into the txn
                note so the server can verify the payment was signed for
                the specific resource being purchased

        Returns:
            Base64-encoded X-PAYMENT header value, or None on failure
        """
        # Emit the v2 marker prefix so the note is accepted by both
        # Plumaden's self-hosted verifier (strips the prefix) and the
        # GoPlausible managed facilitator (which checks the marker).
        note = f"x402-payment-v2:{resource_binding}".encode() if resource_binding else None
        result = self.create_payment_transaction(receiver, amount_microalgos, asset_id, note=note)

        if not result.success:
            logger.error("Failed to create transaction: %s", result.error)
            return None

        payload = {
            "scheme": "algorand",
            "network": self.network,
            "transactions": [result.signed_txn_base64],
        }
        if asset:
            payload["asset"] = asset

        header = base64.b64encode(json.dumps(payload).encode()).decode()
        return SignedPaymentHeader(header, tx_id=result.tx_id)

    def submit_signed_transaction(self, signed_txn_base64: str) -> TransactionResult:
        """Broadcast a transaction that was signed by this wallet.

        Signing and submission are deliberately separate so the client can
        persist the transaction id before the network call.  That recovery
        anchor prevents an uncertain timeout from causing an automatic double
        payment on retry.
        """
        if not self.is_loaded:
            return TransactionResult(success=False, error="Wallet not loaded")
        try:
            signed_txn = encoding.msgpack_decode(signed_txn_base64)
            tx_id = self._get_algod_client().send_transaction(signed_txn)
            return TransactionResult(success=True, tx_id=tx_id)
        except Exception as exc:
            logger.exception("Failed to submit signed payment transaction")
            return TransactionResult(success=False, error=str(exc))

    def create_v2_payment_signature_header(
        self,
        receiver: str,
        amount_microalgos: int,
        asset_id: int | None = None,
        asset: str | None = None,
        resource_binding: str | None = None,
        resource_url: str | None = None,
    ) -> SignedPaymentHeader | None:
        """
        Create a base64-encoded PAYMENT-SIGNATURE header value (x402 v2).

        Wraps the same signed Algorand transaction the legacy
        `create_x_payment_header` produces in the canonical v2 envelope:

        ```json
        {
          "x402Version": 2,
          "scheme": "exact",
          "network": "algorand:<base64-genesis-hash>",
          "resource": {"url": "...", "description": "", "mimeType": "application/json"},
          "payload": {"paymentIndex": 0, "paymentGroup": ["<base64-msgpack>"]}
        }
        ```

        Use this together with the corresponding `X-Payment` header to
        send both flavors during the dual-stack transition, or use it
        alone against v2-only servers.

        Args:
            receiver: Recipient address
            amount_microalgos: Amount in base units (microalgos / smallest ASA unit)
            asset_id: Optional ASA ID (None for ALGO payment)
            asset: Optional asset symbol — included as a hint in `extra` so
                multi-price servers can confirm the choice
            resource_binding: x402 resource-binding token from
                `requirements.extra.resourceBinding`. Carried in the txn
                note as `x402-payment-v2:<binding>` per the resolved spec.
            resource_url: Optional resource URL for the v2 `resource` field

        Returns:
            Base64-encoded PAYMENT-SIGNATURE header value, or None on failure
        """
        note = f"x402-payment-v2:{resource_binding}".encode() if resource_binding else None
        result = self.create_payment_transaction(receiver, amount_microalgos, asset_id, note=note)

        if not result.success:
            logger.error("Failed to create v2 payment transaction: %s", result.error)
            return None

        body: dict[str, Any] = {
            "x402Version": 2,
            "scheme": "exact",
            "network": _legacy_network_to_caip2(self.network),
            "payload": {
                "paymentIndex": 0,
                "paymentGroup": [result.signed_txn_base64],
            },
        }
        if resource_url:
            body["resource"] = {
                "url": resource_url,
                "description": "",
                "mimeType": "application/json",
            }
        if asset:
            body["extra"] = {"asset": asset}

        header = base64.b64encode(json.dumps(body).encode()).decode()
        return SignedPaymentHeader(header, tx_id=result.tx_id)


def create_wallet_from_env(network: str = "testnet") -> AlgorandWallet:
    """
    Create wallet from environment variables.

    Looks for:
    - PLUMADEN_WALLET_MNEMONIC: 25-word mnemonic
    - PLUMADEN_WALLET_FILE: Path to file containing mnemonic
    - PLUMADEN_NETWORK: "testnet" or "mainnet" (default: testnet)
    """
    mnemonic_file = os.environ.get("PLUMADEN_WALLET_FILE")
    network = os.environ.get("PLUMADEN_NETWORK", network)

    return AlgorandWallet(
        mnemonic_file=mnemonic_file,
        network=network,
    )
