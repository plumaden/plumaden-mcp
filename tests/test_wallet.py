"""Tests for Algorand wallet."""

import base64
import json
import os
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit


class TestAlgorandWallet:
    """Tests for AlgorandWallet class."""

    def test_wallet_init_without_mnemonic(self):
        """Test wallet initialization without mnemonic."""
        from plumaden_mcp.wallet import AlgorandWallet

        # Clear any env var
        with patch.dict(os.environ, {}, clear=True):
            wallet = AlgorandWallet(network="testnet")
            assert wallet.network == "testnet"
            assert not wallet.is_loaded

    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_wallet_init_with_mnemonic(self, mock_account, mock_mnemonic):
        """Test wallet initialization with mnemonic."""
        from plumaden_mcp.wallet import AlgorandWallet

        mock_mnemonic.to_private_key.return_value = "mock_private_key"
        mock_account.address_from_private_key.return_value = "MOCKADDRESS123"

        wallet = AlgorandWallet(
            mnemonic_phrase="abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon invest",
            network="testnet",
        )

        assert wallet.is_loaded
        assert wallet.address == "MOCKADDRESS123"

    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_wallet_loads_from_env(self, mock_account, mock_mnemonic):
        """Test wallet loads mnemonic from environment."""
        from plumaden_mcp.wallet import AlgorandWallet

        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "ENVADDR"

        test_mnemonic = "test " * 25
        with patch.dict(os.environ, {"PLUMADEN_WALLET_MNEMONIC": test_mnemonic}):
            wallet = AlgorandWallet()
            assert wallet.is_loaded
            assert wallet.address == "ENVADDR"


class TestWalletTransactions:
    """Tests for wallet transaction creation."""

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.encoding")
    @patch("plumaden_mcp.wallet.transaction")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_create_payment_transaction(
        self, mock_account, mock_mnemonic, mock_transaction, mock_encoding, mock_algod
    ):
        """Test creating a payment transaction."""
        from plumaden_mcp.wallet import AlgorandWallet

        # Configure mocks
        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"
        mock_encoding.msgpack_encode.return_value = b"encoded_txn"

        # Mock transaction
        mock_signed = MagicMock()
        mock_signed.get_txid.return_value = "TXID123"
        mock_txn = MagicMock()
        mock_txn.sign.return_value = mock_signed
        mock_transaction.PaymentTxn.return_value = mock_txn

        # Mock algod client
        mock_client = MagicMock()
        mock_client.suggested_params.return_value = MagicMock()
        mock_algod.AlgodClient.return_value = mock_client

        wallet = AlgorandWallet(mnemonic_phrase="test " * 25)
        result = wallet.create_payment_transaction(
            receiver="RECEIVER123",
            amount_microalgos=5_000_000,
        )

        assert result.success
        assert result.tx_id == "TXID123"
        assert result.signed_txn_base64 is not None

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.encoding")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_submit_signed_transaction_records_chain_txid(
        self, mock_account, mock_mnemonic, mock_encoding, mock_algod
    ):
        from plumaden_mcp.wallet import AlgorandWallet

        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"
        signed = MagicMock()
        mock_encoding.msgpack_decode.return_value = signed
        algod_client = mock_algod.AlgodClient.return_value
        algod_client.send_transaction.return_value = "TXID123"
        wallet = AlgorandWallet(mnemonic_phrase="test " * 25)

        result = wallet.submit_signed_transaction("encoded-signed-transaction")

        assert result.success is True
        assert result.tx_id == "TXID123"
        algod_client.send_transaction.assert_called_once_with(signed)

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.encoding")
    @patch("plumaden_mcp.wallet.transaction")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_create_x_payment_header(
        self, mock_account, mock_mnemonic, mock_transaction, mock_encoding, mock_algod
    ):
        """Test creating X-PAYMENT header."""
        from plumaden_mcp.wallet import AlgorandWallet

        # Configure mocks
        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"
        mock_encoding.msgpack_encode.return_value = b"encoded_txn"

        # Mock transaction
        mock_signed = MagicMock()
        mock_signed.get_txid.return_value = "TXID123"
        mock_txn = MagicMock()
        mock_txn.sign.return_value = mock_signed
        mock_transaction.PaymentTxn.return_value = mock_txn

        # Mock algod client
        mock_client = MagicMock()
        mock_client.suggested_params.return_value = MagicMock()
        mock_algod.AlgodClient.return_value = mock_client

        wallet = AlgorandWallet(mnemonic_phrase="test " * 25)
        header = wallet.create_x_payment_header(
            receiver="RECEIVER123",
            amount_microalgos=5_000_000,
        )

        assert header is not None
        # Header should be base64 encoded
        decoded = json.loads(base64.b64decode(header))
        assert decoded["scheme"] == "algorand"
        assert decoded["network"] == "testnet"
        assert len(decoded["transactions"]) == 1

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.encoding")
    @patch("plumaden_mcp.wallet.transaction")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_create_x_payment_header_includes_asset(
        self, mock_account, mock_mnemonic, mock_transaction, mock_encoding, mock_algod
    ):
        """Asset metadata should be embedded for multi-price x402 flows."""
        from plumaden_mcp.wallet import AlgorandWallet

        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"
        mock_encoding.msgpack_encode.return_value = b"encoded_txn"

        mock_signed = MagicMock()
        mock_signed.get_txid.return_value = "TXID123"
        mock_txn = MagicMock()
        mock_txn.sign.return_value = mock_signed
        mock_transaction.AssetTransferTxn.return_value = mock_txn

        mock_client = MagicMock()
        mock_client.suggested_params.return_value = MagicMock()
        mock_algod.AlgodClient.return_value = mock_client

        wallet = AlgorandWallet(mnemonic_phrase="test " * 25)
        header = wallet.create_x_payment_header(
            receiver="RECEIVER123",
            amount_microalgos=1_500_000,
            asset_id=31566704,
            asset="USDC",
        )

        decoded = json.loads(base64.b64decode(header))
        assert decoded["asset"] == "USDC"

    def test_wallet_not_loaded_error(self):
        """Test error when wallet not loaded."""
        from plumaden_mcp.wallet import AlgorandWallet

        with patch.dict(os.environ, {}, clear=True):
            wallet = AlgorandWallet()  # No mnemonic
            result = wallet.create_payment_transaction("RECV", 1000)

            assert not result.success
            assert "not loaded" in result.error

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.encoding")
    @patch("plumaden_mcp.wallet.transaction")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_create_v2_payment_signature_header(
        self, mock_account, mock_mnemonic, mock_transaction, mock_encoding, mock_algod
    ):
        """v2 header value carries x402Version=2, CAIP-2 network, paymentGroup."""
        from plumaden_mcp.wallet import (
            ALGORAND_TESTNET_CAIP2,
            AlgorandWallet,
        )

        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"
        mock_encoding.msgpack_encode.return_value = b"encoded_txn"

        mock_signed = MagicMock()
        mock_signed.get_txid.return_value = "TXID123"
        mock_txn = MagicMock()
        mock_txn.sign.return_value = mock_signed
        mock_transaction.PaymentTxn.return_value = mock_txn

        mock_client = MagicMock()
        mock_client.suggested_params.return_value = MagicMock()
        mock_algod.AlgodClient.return_value = mock_client

        wallet = AlgorandWallet(mnemonic_phrase="test " * 25, network="testnet")
        header = wallet.create_v2_payment_signature_header(
            receiver="RECEIVER123",
            amount_microalgos=5_000_000,
            resource_binding="deadbeef" * 4,
            resource_url="https://example.com/api/v1/posts/sample/",
            asset="ALGO",
        )

        assert header is not None
        decoded = json.loads(base64.b64decode(header))
        assert decoded["x402Version"] == 2
        assert decoded["scheme"] == "exact"
        assert decoded["network"] == ALGORAND_TESTNET_CAIP2
        assert decoded["payload"]["paymentIndex"] == 0
        assert len(decoded["payload"]["paymentGroup"]) == 1
        assert decoded["resource"]["url"] == "https://example.com/api/v1/posts/sample/"
        assert decoded["extra"]["asset"] == "ALGO"

        # The signed txn note should carry the prefixed binding token.
        _, txn_kwargs = mock_transaction.PaymentTxn.call_args
        assert txn_kwargs["note"] == b"x402-payment-v2:deadbeefdeadbeefdeadbeefdeadbeef"

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.encoding")
    @patch("plumaden_mcp.wallet.transaction")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_resource_binding_is_copied_into_txn_note(
        self, mock_account, mock_mnemonic, mock_transaction, mock_encoding, mock_algod
    ):
        """The x402 resource binding must land in txn.note so the server can verify."""
        from plumaden_mcp.wallet import AlgorandWallet

        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"
        mock_encoding.msgpack_encode.return_value = b"encoded_txn"

        mock_signed = MagicMock()
        mock_signed.get_txid.return_value = "TXID123"
        mock_txn = MagicMock()
        mock_txn.sign.return_value = mock_signed
        mock_transaction.PaymentTxn.return_value = mock_txn

        mock_client = MagicMock()
        mock_client.suggested_params.return_value = MagicMock()
        mock_algod.AlgodClient.return_value = mock_client

        wallet = AlgorandWallet(mnemonic_phrase="test " * 25)
        wallet.create_x_payment_header(
            receiver="RECEIVER123",
            amount_microalgos=5_000_000,
            resource_binding="deadbeef12345678deadbeef12345678",
        )

        _, kwargs = mock_transaction.PaymentTxn.call_args
        # Marker prefix is included so the note is accepted by both
        # Plumaden's verifier and GoPlausible's facilitator.
        assert kwargs["note"] == b"x402-payment-v2:deadbeef12345678deadbeef12345678"


class TestWalletBalances:
    """Tests for wallet balance helper methods."""

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_get_asset_balance_units_and_decimal(self, mock_account, mock_mnemonic, mock_algod):
        """Wallet should expose ASA balances in base and display units."""
        from plumaden_mcp.wallet import AlgorandWallet

        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"

        mock_client = MagicMock()
        mock_client.account_info.return_value = {
            "amount": 10_000_000,
            "assets": [
                {"asset-id": 31566704, "amount": 1_234_567},
            ],
        }
        mock_algod.AlgodClient.return_value = mock_client

        wallet = AlgorandWallet(mnemonic_phrase="test " * 25)
        units = wallet.get_asset_balance_units(31566704)
        display = wallet.get_asset_balance(31566704, decimals=6)

        assert units == 1_234_567
        assert display == Decimal("1.234567")

    @patch("plumaden_mcp.wallet.algod")
    @patch("plumaden_mcp.wallet.mnemonic")
    @patch("plumaden_mcp.wallet.account")
    def test_get_asset_balance_units_returns_zero_when_missing(
        self, mock_account, mock_mnemonic, mock_algod
    ):
        """Missing asset holding should return zero balance."""
        from plumaden_mcp.wallet import AlgorandWallet

        mock_mnemonic.to_private_key.return_value = "mock_key"
        mock_account.address_from_private_key.return_value = "SENDER"

        mock_client = MagicMock()
        mock_client.account_info.return_value = {
            "amount": 10_000_000,
            "assets": [],
        }
        mock_algod.AlgodClient.return_value = mock_client

        wallet = AlgorandWallet(mnemonic_phrase="test " * 25)
        assert wallet.get_asset_balance_units(31566704) == 0


class TestSignedPaymentLapsed:
    """A held payment is let go only when the chain proves it can never move money."""

    LAST_VALID = 1_500

    def _header(self, *, protocol="v2", genesis_hash=None):
        from algosdk import account, transaction

        from plumaden_mcp import wallet as wallet_module

        key, address = account.generate_account()
        params = transaction.SuggestedParams(
            fee=1000,
            first=500,
            last=self.LAST_VALID,
            gh=genesis_hash or wallet_module.ALGORAND_TESTNET_CAIP2.removeprefix("algorand:"),
            flat_fee=True,
        )
        with patch.object(wallet_module.AlgorandWallet, "_get_algod_client") as algod_client:
            algod_client.return_value.suggested_params.return_value = params
            wallet = wallet_module.AlgorandWallet(network="testnet")
            wallet._private_key, wallet._address = key, address
            create = (
                wallet.create_v2_payment_signature_header
                if protocol == "v2"
                else wallet.create_x_payment_header
            )
            return create(receiver=address, amount_microalgos=1)

    def _lapsed(self, header, **answer):
        from plumaden_mcp.wallet import signed_payment_lapsed

        with patch("plumaden_mcp.wallet.indexer.IndexerClient") as client:
            client.return_value.search_transactions.configure_mock(**answer)
            return signed_payment_lapsed(str(header)), client

    @pytest.mark.parametrize("protocol", ["v2", "legacy"])
    def test_expired_and_unknown_to_the_chain(self, protocol):
        header = self._header(protocol=protocol)

        lapsed, client = self._lapsed(
            header, return_value={"current-round": self.LAST_VALID + 1, "transactions": []}
        )

        assert lapsed is True
        client.assert_called_once_with("", "https://testnet-idx.algonode.cloud")
        assert client.return_value.search_transactions.call_args.kwargs["txid"] == header.tx_id

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(
                {"return_value": {"current-round": 1_500, "transactions": []}},
                id="still-valid",
            ),
            pytest.param(
                {"return_value": {"current-round": 9_999, "transactions": [{"id": "TX"}]}},
                id="landed",
            ),
            pytest.param({"return_value": {"current-round": 9_999}}, id="no-list"),
            pytest.param({"return_value": {"transactions": []}}, id="no-round"),
            pytest.param({"side_effect": OSError("down")}, id="lookup-failed"),
        ],
    )
    def test_anything_short_of_proof_keeps_the_hold(self, answer):
        assert self._lapsed(self._header(), **answer)[0] is False

    def test_the_payments_own_network_is_asked(self):
        """A wallet since moved to another network must not judge this payment by that chain."""
        from plumaden_mcp.wallet import ALGORAND_MAINNET_CAIP2

        proof = {"return_value": {"current-round": 9_999, "transactions": []}}

        mainnet = self._header(genesis_hash=ALGORAND_MAINNET_CAIP2.removeprefix("algorand:"))
        _, client = self._lapsed(mainnet, **proof)
        client.assert_called_once_with("", "https://mainnet-idx.algonode.cloud")

        elsewhere = self._header(genesis_hash=base64.b64encode(b"x" * 32).decode())
        lapsed, client = self._lapsed(elsewhere, **proof)
        assert lapsed is False
        client.assert_not_called()

    @pytest.mark.parametrize("header", ["", "not base64", base64.b64encode(b"{}").decode()])
    def test_records_without_a_signed_payment_are_kept(self, header):
        lapsed, client = self._lapsed(header)

        assert lapsed is False
        client.assert_not_called()
