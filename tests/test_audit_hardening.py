"""Regression tests for the 2026-12 audit fixes: key handling, balance and
decimals checks, URL path safety, HTTP hygiene, and edit_post validation."""

import logging
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import responses

from plumaden_mcp.client import (
    MAX_RETRY_AFTER_SECONDS,
    PaymentRequirements,
    PlumadenClient,
    _CappedRetry,
)
from plumaden_mcp.server import _check_base_url, create_server, handle_edit_post
from plumaden_mcp.wallet import (
    ALGORAND_MAINNET_CAIP2,
    AlgorandWallet,
    create_wallet_from_env,
    normalize_network,
)

pytestmark = pytest.mark.unit

BASE = "https://api.example.com/api/v1/"
# 24 valid words + one that is not on the BIP-39/Algorand list.
BAD_MNEMONIC = " ".join(["abandon"] * 24 + ["notaword"])


@pytest.fixture
def client():
    return PlumadenClient(base_url=BASE, api_token="plm_testkey", receipt_file=None)


def _requirements(**overrides):
    values = {
        "scheme": "algorand",
        "network": "testnet",
        "max_amount_required": 900_000,
        "asset": "ALGO",
        "pay_to": "PAYTO",
        "resource": "/api/v1/posts/p/",
        "description": "",
    }
    values.update(overrides)
    return PaymentRequirements(**values)


class TestMnemonicNeverLeaks:
    def test_an_invalid_mnemonic_error_does_not_quote_the_phrase(self):
        with pytest.raises(ValueError) as exc:
            AlgorandWallet(mnemonic_phrase=BAD_MNEMONIC)
        assert "abandon" not in str(exc.value)
        assert "notaword" not in str(exc.value)
        assert exc.value.__cause__ is None and exc.value.__suppress_context__

    def test_create_server_logs_no_mnemonic(self, caplog):
        env = {"PLUMADEN_WALLET_MNEMONIC": BAD_MNEMONIC}
        with patch.dict(os.environ, env, clear=True), caplog.at_level(logging.DEBUG):
            create_server(base_url=BASE)
        assert "Failed to create wallet" in caplog.text  # the capture saw the log
        assert "notaword" not in caplog.text
        assert "abandon" not in caplog.text


class TestWalletConfiguration:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("testnet", "testnet"),
            ("Mainnet", "mainnet"),
            (" MAINNET ", "mainnet"),
            (ALGORAND_MAINNET_CAIP2, "mainnet"),
            ("algorand:wGHE2Pwdvd7S12BL5FaOP20EGYesN73k", "mainnet"),
            ("algorand:SGO1GKSzyE7IEPItTxCByw9x8FmnrCDe", "testnet"),
            (None, "testnet"),
        ],
    )
    def test_network_is_normalised(self, value, expected):
        assert normalize_network(value) == expected

    def test_an_unknown_network_is_refused(self):
        with pytest.raises(ValueError, match="betanet"):
            AlgorandWallet(network="betanet")

    def test_a_mainnet_wallet_uses_the_mainnet_node(self):
        with patch.dict(os.environ, {}, clear=True):
            wallet = AlgorandWallet(network="Mainnet")
        assert wallet.network == "mainnet"
        assert "mainnet" in wallet._get_algod_client().algod_address

    def test_a_missing_wallet_file_is_an_error_not_a_fallback(self, tmp_path):
        env = {
            "PLUMADEN_WALLET_FILE": str(tmp_path / "missing.txt"),
            "PLUMADEN_WALLET_MNEMONIC": "should not be used",
        }
        with patch.dict(os.environ, env, clear=True), pytest.raises(FileNotFoundError):
            create_wallet_from_env()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_a_group_readable_wallet_file_warns(self, tmp_path, caplog):
        key_file = tmp_path / "key.txt"
        key_file.write_text("")  # empty: no mnemonic, so nothing is parsed
        key_file.chmod(0o644)
        with patch.dict(os.environ, {}, clear=True), caplog.at_level(logging.WARNING):
            AlgorandWallet(mnemonic_file=str(key_file))
        assert "chmod 600" in caplog.text


class TestBalanceCheck:
    def _wallet(self, amount, min_balance, asset_units=0):
        wallet = MagicMock()
        wallet.get_account_info.return_value = {"amount": amount, "min-balance": min_balance}
        wallet.get_asset_balance_units.return_value = asset_units
        return wallet

    def test_algo_purchase_keeps_the_minimum_balance(self, client):
        # 1.0 ALGO held, 0.2 ALGO locked (opted into one asset): 0.9 ALGO can't be paid.
        client.wallet = self._wallet(1_000_000, 200_000)
        refusal = client._check_wallet_balances(_requirements(max_amount_required=900_000))
        assert refusal is not None and refusal[0] == "insufficient_balance"

    def test_algo_purchase_within_the_spendable_balance_passes(self, client):
        client.wallet = self._wallet(1_000_000, 100_000)
        assert client._check_wallet_balances(_requirements(max_amount_required=800_000)) is None

    def test_asa_purchase_needs_fees_above_the_minimum_balance(self, client):
        client.wallet = self._wallet(200_500, 200_000, asset_units=5_000_000)
        refusal = client._check_wallet_balances(
            _requirements(asset="USDC", asset_id=10458941, max_amount_required=1_500_000)
        )
        assert refusal is not None and refusal[0] == "insufficient_balance"


class TestDecimals:
    @pytest.mark.parametrize(("raw", "expected"), [(0, 0), ("0", 0), (6, 6), (None, 6), ("", 6)])
    def test_zero_decimals_is_kept(self, client, raw, expected):
        data = {"paymentRequirements": {"maxAmountRequired": "5", "decimals": raw}}
        assert client._parse_payment_requirements(data).decimals == expected

    @pytest.mark.parametrize("raw", [-1, 20, True])
    def test_out_of_range_decimals_are_refused(self, client, raw):
        data = {"paymentRequirements": {"maxAmountRequired": "5", "decimals": raw}}
        with pytest.raises(ValueError):
            client._parse_payment_requirements(data)


class TestPathSafety:
    @pytest.mark.parametrize("bad", ["..", ".", "", "  "])
    def test_dot_segments_are_refused(self, bad):
        with pytest.raises(ValueError):
            PlumadenClient._seg(bad)

    def test_slashes_and_queries_are_encoded(self):
        assert PlumadenClient._seg("../users/me") == "..%2Fusers%2Fme"
        assert PlumadenClient._seg("a?b#c") == "a%3Fb%23c"
        assert PlumadenClient._seg("my-post") == "my-post"

    @responses.activate
    def test_a_traversal_slug_cannot_reach_another_endpoint(self, client):
        responses.add(responses.DELETE, f"{BASE}posts/..%2Fusers%2Fme/", status=404)
        client.delete_post("../users/me")
        assert len(responses.calls) == 1
        assert "/posts/..%2Fusers%2Fme/" in responses.calls[0].request.url


class TestHttpHygiene:
    def test_retry_after_is_capped(self):
        retry = _CappedRetry(total=2)
        response = MagicMock()
        response.headers = {"Retry-After": "3600"}
        response.getheader = lambda name, default=None: response.headers.get(name, default)
        with patch("urllib3.util.retry.Retry.get_retry_after", return_value=3600.0):
            assert retry.get_retry_after(response) == MAX_RETRY_AFTER_SECONDS
        # Retry.new() keeps the subclass, so the cap survives every retry.
        assert isinstance(retry.new(), _CappedRetry)

    @responses.activate
    def test_writes_do_not_follow_redirects(self, client):
        responses.add(
            responses.POST,
            f"{BASE}posts/",
            status=301,
            headers={"Location": "https://api.example.com/api/v1/posts/?page=1"},
        )
        response = client._request("POST", "posts/", json={})
        assert response.status_code == 301
        assert len(responses.calls) == 1

    @responses.activate
    def test_payment_requests_do_not_follow_redirects(self, client):
        responses.add(
            responses.GET,
            f"{BASE}posts/p/",
            status=302,
            headers={"Location": "https://elsewhere.example/pay"},
        )
        response = client._request("GET", "posts/p/", headers={"PAYMENT-SIGNATURE": "sig"})
        assert response.status_code == 302
        assert len(responses.calls) == 1

    @pytest.mark.parametrize("header", ["X-Payment-Receipt", "X-Payment-Intent-Token"])
    @responses.activate
    def test_bearer_credentials_do_not_follow_redirects(self, client, header):
        responses.add(
            responses.GET,
            f"{BASE}posts/p/",
            status=302,
            headers={"Location": "https://elsewhere.example/steal"},
        )
        response = client._request("GET", "posts/p/", headers={header: "tok"})
        assert response.status_code == 302
        assert len(responses.calls) == 1

    def test_the_sdk_client_refuses_plain_http_too(self):
        with patch.dict(os.environ, {}, clear=True), pytest.raises(ValueError, match="https"):
            PlumadenClient(base_url="http://plumaden.example/api/v1/", receipt_file=None)

    @pytest.mark.parametrize(
        "url",
        [
            "https://qa.plumaden.io/api/v1/",
            "http://localhost:8000/api/v1/",
            "http://127.0.0.1/",
            "http://127.0.0.2:8000/",
            "http://[::1]:8000/",
            "http://plumaden.localhost:8000/",
        ],
    )
    def test_https_and_loopback_are_accepted(self, url):
        _check_base_url(url)

    def test_plain_http_to_a_remote_host_is_refused(self):
        with patch.dict(os.environ, {}, clear=True), pytest.raises(ValueError, match="https"):
            _check_base_url("http://plumaden.example/api/v1/")

    def test_plain_http_can_be_allowed_explicitly(self):
        with patch.dict(os.environ, {"PLUMADEN_ALLOW_INSECURE_HTTP": "1"}, clear=True):
            _check_base_url("http://dev-box.lan/api/v1/")

    def test_no_cap_with_a_wallet_is_called_out(self, caplog):
        wallet = MagicMock()
        wallet.is_loaded = True
        with patch.dict(os.environ, {}, clear=True), caplog.at_level(logging.WARNING):
            create_server(base_url=BASE, wallet=wallet)
        assert "PLUMADEN_MAX_AUTO_PAY is not set" in caplog.text


class TestJournalDirectory:
    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_a_receipt_file_in_the_working_directory_leaves_it_alone(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        tmp_path.chmod(0o755)
        PlumadenClient._atomic_write_json(Path("receipts.json"), {})
        assert tmp_path.stat().st_mode & 0o777 == 0o755

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_a_directory_it_creates_is_owner_only(self, tmp_path):
        PlumadenClient._atomic_write_json(tmp_path / "state" / "receipts.json", {})
        assert (tmp_path / "state").stat().st_mode & 0o777 == 0o700

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_an_existing_directory_is_left_alone_but_files_are_private(self, tmp_path):
        shared = tmp_path / "shared"
        shared.mkdir(mode=0o755)
        shared.chmod(0o755)
        PlumadenClient._atomic_write_json(shared / "receipts.json", {})
        assert shared.stat().st_mode & 0o777 == 0o755
        assert (shared / "receipts.json").stat().st_mode & 0o777 == 0o600

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_the_default_state_directory_is_tightened(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        default_dir = tmp_path / ".plumaden"
        default_dir.mkdir(mode=0o755)
        default_dir.chmod(0o755)
        PlumadenClient._atomic_write_json(default_dir / "receipts.json", {})
        assert default_dir.stat().st_mode & 0o777 == 0o700


class TestEditPostValidation:
    @pytest.fixture
    def mock_client(self):
        client = MagicMock()
        client.api_token = "plm_testkey"
        client.update_post.return_value = {"id": 7, "slug": "post", "status": "published"}
        return client

    async def test_an_invalid_status_is_an_error(self, mock_client):
        result = await handle_edit_post(mock_client, {"slug": "post", "status": "live"})
        assert result.isError
        assert result.structuredContent["error"] == "invalid_status"
        mock_client.update_post.assert_not_called()

    async def test_an_invalid_premium_amount_is_an_error(self, mock_client):
        result = await handle_edit_post(mock_client, {"slug": "post", "premium_amount": "lots"})
        assert result.isError
        assert result.structuredContent["error"] == "invalid_premium_amount"
        mock_client.update_post.assert_not_called()

    async def test_a_valid_edit_still_goes_through(self, mock_client):
        result = await handle_edit_post(
            mock_client, {"slug": "post", "status": "draft", "premium_amount": "0.5"}
        )
        assert not result.isError
        mock_client.update_post.assert_called_once()


class TestX402ProtocolSetting:
    """PLUMADEN_X402_PROTOCOL picks the auto-pay wire format; avm_v2 unless set."""

    def _client_kwargs(self, env):
        target = f"{create_server.__module__}.PlumadenClient"
        with patch.dict(os.environ, env, clear=True), patch(target) as client_cls:
            create_server(base_url=BASE)
        return client_cls.call_args.kwargs

    def test_defaults_to_avm_v2(self):
        assert self._client_kwargs({})["protocol_version"] == "avm_v2"

    def test_legacy_is_the_escape_hatch(self):
        kwargs = self._client_kwargs({"PLUMADEN_X402_PROTOCOL": " Legacy "})
        assert kwargs["protocol_version"] == "legacy"

    def test_a_typo_fails_closed(self):
        with patch.dict(os.environ, {"PLUMADEN_X402_PROTOCOL": "v1"}, clear=True):
            with pytest.raises(ValueError, match="PLUMADEN_X402_PROTOCOL"):
                create_server(base_url=BASE)
