"""
Plumaden API client with x402 payment support.

This client handles all API interactions including automatic payment
handling when encountering 402 responses.
"""

import base64
import binascii
import ipaddress
import json
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import __version__
from .wallet import (
    ALGORAND_MAINNET_CAIP2,
    ALGORAND_TESTNET_CAIP2,
    AlgorandWallet,
    is_valid_algorand_address,
    signed_payment_lapsed,
)

# Canonical asset registry, mirroring the assets Plumaden's server accepts. The client
# keeps its own copy to sanity-check the server's 402 response: a spoofed `decimals`/`assetId` could otherwise distort the paid amount or
# the cap comparison (which works in display units). Maps symbol -> (asset_id, decimals).
# Asset IDs are the MAINNET deployments; testnet differences live in
# KNOWN_ASSETS_TESTNET (Circle's testnet USDC is a different ASA).
KNOWN_ASSETS: dict[str, tuple[int | None, int]] = {
    "ALGO": (None, 6),
    "USDC": (31566704, 6),
    "goBTC": (386192725, 8),
    "goETH": (386195940, 8),
    "GOLD$": (246516580, 6),
    "SILVER$": (246519683, 6),
}

KNOWN_ASSETS_TESTNET: dict[str, tuple[int | None, int]] = {
    "ALGO": (None, 6),
    "USDC": (10458941, 6),
}


def known_assets_for(network: str | None) -> dict[str, tuple[int | None, int]]:
    """Return the asset registry for a network ('mainnet'/'testnet'/CAIP-2 form)."""
    if _normalize_algorand_network(network) == "testnet":
        return KNOWN_ASSETS_TESTNET
    return KNOWN_ASSETS


# Image upload constraints — mirror ImageUploadView's server-side checks so the
# MCP tool can reject a bad file before spending a round trip (and a slot of the
# per-key upload throttle) on it.
IMAGE_UPLOAD_MAX_BYTES = 5 * 1024 * 1024
IMAGE_UPLOAD_ALLOWED_TYPES: tuple[str, ...] = (
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
)
IMAGE_EXTENSION_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def sniff_image_mime(data: bytes) -> str | None:
    """Identify an image's real type from its magic bytes, or None if unknown.

    The server re-derives the type with Pillow and rejects a mismatch against the
    declared Content-Type, so guessing from the filename alone would turn a
    renamed file into a confusing 400. Sniffing here keeps the declared type
    honest.
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


logger = logging.getLogger(__name__)


def parse_asset_caps(
    value: "Decimal | int | float | str | dict[str, Any] | None",
) -> dict[str, Decimal] | None:
    """Parse a spend-cap setting into a per-asset mapping.

    Accepts a bare number (meaning ALGO, matching the long-documented
    "cap in ALGO" semantics), a mapping of symbol -> amount, or a string
    of either form: ``"10"`` or ``"ALGO:10,USDC:25"``.

    Raises ValueError on malformed input rather than returning None — a
    typo'd cap must fail closed, not silently leave purchases uncapped.
    """
    if value is None:
        return None

    items: list[tuple[str, Any]]
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, (int, float, Decimal)):
        items = [("ALGO", value)]
    else:
        text = str(value).strip()
        if not text:
            return None
        if ":" not in text:
            items = [("ALGO", text)]
        else:
            items = []
            for pair in text.split(","):
                pair = pair.strip()
                if not pair:
                    continue
                symbol, _, amount = pair.partition(":")
                items.append((symbol.strip(), amount.strip()))

    caps: dict[str, Decimal] = {}
    for symbol, amount in items:
        if not symbol:
            raise ValueError(f"Invalid asset cap entry (empty asset symbol): {value!r}")
        try:
            parsed = Decimal(str(amount))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Invalid asset cap amount for {symbol}: {amount!r}") from exc
        if parsed < 0:
            raise ValueError(f"Asset cap for {symbol} must not be negative: {amount!r}")
        caps[symbol] = parsed

    return caps or None


def _decode_receipt_header(value: str) -> dict | None:
    """Parse an x402 receipt header: raw JSON, or base64 JSON (spec v2)."""
    try:
        data = json.loads(value)
    except json.JSONDecodeError:
        try:
            data = json.loads(base64.b64decode(value, validate=True).decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError):
            logger.debug("Invalid payment-response header")
            return None
    return data if isinstance(data, dict) else None


def _normalize_algorand_network(value: str | None) -> str:
    """Normalize legacy names and CAIP-2 identifiers to 'mainnet'/'testnet'."""
    text = (value or "").strip()
    if text == ALGORAND_MAINNET_CAIP2:
        return "mainnet"
    if text == ALGORAND_TESTNET_CAIP2:
        return "testnet"
    return text.lower()


DEFAULT_RECEIPT_FILE = "~/.plumaden/receipts.json"

DEFAULT_REQUEST_TIMEOUT = 10.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF = 0.3
DEFAULT_CACHE_TTL_SECONDS = 600
DEFAULT_CACHE_MAX_ITEMS = 200
DEFAULT_MAX_PURCHASE_HISTORY = 200
DEFAULT_FEE_BUFFER_MICROALGOS = 1_000
DEFAULT_AUTHOR_CACHE_TTL_SECONDS = 300

# Compatibility timeout only for old intent records that carry neither a
# durable intent id nor a replayable signed transaction. Post-payment journal
# entries never age out: one is dropped only when the chain proves that its
# signed transaction never landed and no longer can.
LEGACY_PENDING_RECORD_TTL_SECONDS = 900
PAID_INTENT_STATUSES = frozenset({"paid", "settled", "settlement_failed"})
CLOSED_UNPAID_INTENT_STATUSES = frozenset({"cancelled", "expired", "failed"})
# Paid, then refunded in full by a Plumaden operator: terminal, and the money came
# back, so the pending capacity is released rather than recorded as spend.
REFUNDED_INTENT_STATUSES = frozenset({"refunded"})
PAYMENT_JOURNAL_VERSION = 1


class PaymentJournalError(RuntimeError):
    """Raised when crash-recovery state cannot be durably committed."""


@dataclass
class PostSummary:
    """Summary of a post (from list view)."""

    id: int
    slug: str
    title: str
    teaser: str
    author_handle: str
    is_premium: bool
    # "article" or "note". Notes carry an empty title.
    post_type: str = "article"
    premium_amount: Decimal | None = None
    premium_asset: str | None = None
    published_at: str | None = None
    view_count: int = 0
    like_count: int = 0


@dataclass
class PostDetail:
    """Full post detail."""

    id: int
    slug: str
    title: str
    content_html: str
    teaser_html: str
    author_handle: str
    is_premium: bool
    can_view_full: bool
    # "article" or "note". Notes carry an empty title.
    post_type: str = "article"
    content_text: str = ""
    teaser_text: str = ""
    premium_amount: Decimal | None = None
    premium_asset: str | None = None
    published_at: str | None = None
    canonical_url: str = ""
    tags: list[str] = field(default_factory=list)
    view_count: int = 0
    like_count: int = 0


@dataclass
class PaymentRequirements:
    """Payment requirements from 402 response."""

    scheme: str
    network: str
    max_amount_required: int  # base units for requested asset
    asset: str
    pay_to: str
    resource: str
    description: str
    decimals: int = 6
    asset_id: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class PurchaseResult:
    """Result of a purchase attempt."""

    success: bool
    post: PostDetail | None = None
    tx_id: str | None = None
    amount_paid: Decimal | None = None
    asset: str | None = None
    error: str | None = None
    # Machine-readable failure category (e.g. "exceeds_cap", "unknown_asset",
    # "insufficient_balance"). Callers branch on this, never on error text.
    error_code: str | None = None


# Headers that carry a signed payment or a bearer credential for paid content.
# A request carrying one never follows a redirect: requests strips only
# Authorization on a cross-host redirect and forwards custom headers verbatim.
_PAYMENT_HEADERS = frozenset(
    {"payment-signature", "x-payment", "x-payment-receipt", "x-payment-intent-token"}
)

# The longest Retry-After the client will sleep for before retrying. The
# server's hourly throttles can answer Retry-After close to 3600 s, and urllib3
# honours up to 6 hours by default: one tool call would hang for hours.
MAX_RETRY_AFTER_SECONDS = 30


def _is_loopback_host(hostname: str) -> bool:
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def check_base_url(base_url: str) -> None:
    """Refuse plain http to a remote host: the API token would travel in cleartext,
    and anyone on the path could answer with a 402 that pays their own address.

    Loopback hosts (localhost, ``*.localhost``, 127.0.0.0/8, ::1) are allowed.
    ``PLUMADEN_ALLOW_INSECURE_HTTP=1`` overrides this for a trusted development
    server, e.g. ``host.docker.internal`` from a container.
    """
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Plumaden API URL must be an http(s) URL, got {base_url!r}")
    if parsed.scheme == "https" or _is_loopback_host(parsed.hostname):
        return
    allow = os.environ.get("PLUMADEN_ALLOW_INSECURE_HTTP", "").strip().lower()
    if allow in {"1", "true", "yes", "on"}:
        logger.warning("Using plain http to %s: the API token is sent unencrypted", parsed.hostname)
        return
    raise ValueError(
        f"Refusing plain http to {parsed.hostname}: use https, "
        "or set PLUMADEN_ALLOW_INSECURE_HTTP=1 for a trusted development server"
    )


class _CappedRetry(Retry):
    """urllib3 Retry that sleeps at most MAX_RETRY_AFTER_SECONDS per Retry-After."""

    def get_retry_after(self, response: Any) -> float | None:
        retry_after = super().get_retry_after(response)
        if retry_after is None:
            return None
        return min(retry_after, MAX_RETRY_AFTER_SECONDS)


class PlumadenClient:
    """
    Client for Plumaden API with x402 payment support.

    Handles:
    - Listing and searching posts
    - Reading post details
    - Automatic payment for premium content
    - Entitlement checking
    - Content caching for purchased content
    - Session spending tracking
    """

    def __init__(
        self,
        base_url: str,
        wallet: AlgorandWallet | None = None,
        api_token: str | None = None,
        max_auto_pay: Decimal | int | float | str | dict[str, Any] | None = None,
        max_session_spend: Decimal | int | float | str | dict[str, Any] | None = None,
        allow_unknown_assets: bool = False,
        trusted_payout_addresses: list[str] | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff: float = DEFAULT_RETRY_BACKOFF,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        cache_max_items: int = DEFAULT_CACHE_MAX_ITEMS,
        max_purchase_history: int = DEFAULT_MAX_PURCHASE_HISTORY,
        receipt_file: str | None = DEFAULT_RECEIPT_FILE,
        protocol_version: str = "avm_v2",
    ):
        """
        Initialize client.

        Args:
            base_url: Plumaden API base URL (e.g., "https://plumaden.io/api/v1/")
            wallet: Algorand wallet for payments
            api_token: Optional API token for authentication
            max_auto_pay: Per-purchase auto-pay cap. A bare number means ALGO;
                pass a mapping or "ALGO:10,USDC:25" string for per-asset caps.
                This is the operator's hard ceiling — a per-call max_price can
                only tighten it, never raise it. When set, purchases in assets
                without a configured cap are refused.
            max_session_spend: Optional cumulative spend budget for the client's
                lifetime, same shape as max_auto_pay. Purchases that would push
                total session spend in an asset past its budget are refused.
            allow_unknown_assets: If True, permit auto-pay in assets outside the
                built-in registry (KNOWN_ASSETS). Off by default because the
                server-supplied decimals/assetId of an unknown asset cannot be
                sanity-checked, so a hostile 402 could distort the amount.
            request_timeout: Default HTTP timeout in seconds
            max_retries: Retries for transient HTTP errors
            retry_backoff: Retry backoff factor
            cache_ttl_seconds: Content cache entry TTL
            cache_max_items: Maximum cached posts before eviction
            max_purchase_history: Maximum purchase records retained in memory
            protocol_version: x402 protocol flavor to use. "avm_v2" (default)
                sends the canonical `PAYMENT-SIGNATURE` header; "legacy" sends
                the original `X-Payment` header. Both carry the same signed,
                resource-bound transaction, and the Plumaden server accepts
                both concurrently. The receipt is read from `X-Payment-Response`
                (the only header with `accessToken`), then `PAYMENT-RESPONSE`.
        """
        if protocol_version not in {"legacy", "avm_v2"}:
            raise ValueError(
                f"protocol_version must be 'legacy' or 'avm_v2', got {protocol_version!r}"
            )

        check_base_url(base_url)
        self.base_url = base_url.rstrip("/") + "/"
        self.wallet = wallet
        self.api_token = api_token
        self.max_auto_pay_by_asset = parse_asset_caps(max_auto_pay)
        self.max_session_spend_by_asset = parse_asset_caps(max_session_spend)
        self.allow_unknown_assets = allow_unknown_assets
        # Optional allowlist of payout addresses the client is willing to pay. When set, a 402
        # whose payTo is not on the list is refused (defence against a spoofed/hostile host).
        self.trusted_payout_addresses = (
            {a.strip() for a in trusted_payout_addresses if a and a.strip()}
            if trusted_payout_addresses
            else None
        )
        self.request_timeout = request_timeout
        self.protocol_version = protocol_version
        self.cache_ttl_seconds = max(cache_ttl_seconds, 1)
        self.cache_max_items = max(cache_max_items, 1)
        self.fee_buffer_microalgos = DEFAULT_FEE_BUFFER_MICROALGOS

        self.session = requests.Session()
        retry = _CappedRetry(
            total=max_retries,
            connect=max_retries,
            read=max_retries,
            status=max_retries,
            backoff_factor=retry_backoff,
            status_forcelist=(429, 500, 502, 503, 504),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

        self._content_cache: OrderedDict[str, tuple[PostDetail, float]] = OrderedDict()
        self._session_spend_by_asset: dict[str, Decimal] = defaultdict(Decimal)
        self._session_purchases: deque[dict[str, Any]] = deque(maxlen=max_purchase_history)
        # Serializes the purchase path (budget check → sign → submit → record).
        # MCP handlers run client calls in worker threads, so without this two
        # concurrent purchases could both pass the session-budget gate before
        # either records its spend. Reentrant because purchase() calls
        # record_purchase(), which takes the same lock.
        self._state_lock = threading.RLock()
        self._receipt_tokens_by_slug: dict[str, str] = {}
        self._intent_tokens_by_id: dict[str, str] = {}
        self._manual_checkout_keys: dict[str, str] = {}
        self._author_cache: dict[str, tuple[dict, float]] = {}
        self._receipt_file: Path | None = Path(receipt_file).expanduser() if receipt_file else None
        self._journal_file: Path | None = (
            self._receipt_file.with_name("payment_journal.json") if self._receipt_file else None
        )
        self._pending_file: Path | None = (
            self._receipt_file.with_name("pending_payments.json") if self._receipt_file else None
        )
        self._pending_payments: dict[str, dict[str, Any]] = {}
        self._spend_file: Path | None = (
            self._receipt_file.with_name("session_spend.json") if self._receipt_file else None
        )
        # True when the persisted spend record exists but could not be read.
        # With a session budget configured this blocks purchases (fail closed)
        # — starting from zero would silently void the budget.
        self._session_spend_corrupt = False
        # A corrupt unified journal blocks all auto-pay, even when no session
        # budget is configured: losing an unresolved signed transaction could
        # otherwise authorize a second charge after restart.
        self._payment_journal_corrupt = False
        if self._journal_file and self._journal_file.exists():
            self._load_payment_journal()
        else:
            self._load_receipts()
            self._load_pending_payments()
            self._load_session_spend()
            legacy_files = (self._receipt_file, self._pending_file, self._spend_file)
            if any(path and path.exists() for path in legacy_files):
                if self._session_spend_corrupt or self._payment_journal_corrupt:
                    self._payment_journal_corrupt = True
                else:
                    try:
                        self._save_payment_journal()
                    except PaymentJournalError:
                        self._payment_journal_corrupt = True
                        logger.error("Failed to migrate legacy payment state into the journal")
        # Stable per-install identity for anonymous engagement (ratings). A
        # shared hardcoded id would let one install's ratings overwrite or
        # sybil another's — both corrupt the trust signals agents buy on.
        self.agent_id = self._load_or_create_agent_id()

        self.session.headers["Accept"] = "application/json"
        self.session.headers["Content-Type"] = "application/json"
        self.session.headers["User-Agent"] = f"plumaden-mcp/{__version__}"

        if api_token:
            # Auto-detect auth scheme: plm_ keys use Bearer, everything else uses Token
            if api_token.startswith("plm_"):
                self.session.headers["Authorization"] = f"Bearer {api_token}"
            else:
                self.session.headers["Authorization"] = f"Token {api_token}"

    @property
    def max_auto_pay(self) -> Decimal | None:
        """Legacy alias: the ALGO per-purchase cap, if one is configured.

        Caps are per-asset now — read ``max_auto_pay_by_asset`` for the full
        mapping. Kept so SDK code written against the single-number cap keeps
        working.
        """
        if self.max_auto_pay_by_asset is None:
            return None
        return self.max_auto_pay_by_asset.get("ALGO")

    def _load_receipts(self) -> None:
        """Load persisted receipt tokens from disk."""
        if not self._receipt_file or not self._receipt_file.exists():
            return
        try:
            data = json.loads(self._receipt_file.read_text())
            if isinstance(data, dict):
                self._receipt_tokens_by_slug.update(data)
                logger.debug("Loaded %d receipt tokens from %s", len(data), self._receipt_file)
            else:
                self._payment_journal_corrupt = True
        except (json.JSONDecodeError, OSError):
            self._payment_journal_corrupt = True
            logger.warning("Failed to load receipt tokens from %s", self._receipt_file)

    def _save_receipts(self) -> None:
        """Commit receipt tokens through the unified journal."""
        if not self._receipt_file:
            return
        self._save_payment_journal()
        self._save_legacy_file(self._receipt_file, self._receipt_tokens_by_slug)

    def _load_pending_payments(self) -> None:
        """Load unresolved payment submissions from disk (crash recovery)."""
        if not self._pending_file or not self._pending_file.exists():
            return
        try:
            data = json.loads(self._pending_file.read_text())
            if isinstance(data, dict):
                self._pending_payments.update(data)
            else:
                self._payment_journal_corrupt = True
        except (json.JSONDecodeError, OSError):
            self._payment_journal_corrupt = True
            logger.warning("Failed to load pending payments from %s", self._pending_file)

    def _save_pending_payments(self) -> None:
        """Commit unresolved submissions through the unified journal."""
        if not self._pending_file:
            return
        self._save_payment_journal()
        self._save_legacy_file(self._pending_file, self._pending_payments)

    def _load_session_spend(self) -> None:
        """Load persisted spend totals from disk.

        The max_session_spend budget is the wallet-drain backstop, so it must
        survive process restarts — MCP stdio servers restart with every host
        app launch, and a budget that resets on restart is no budget at all.
        A corrupt record requires offline repair and a process restart.
        """
        if not self._spend_file or not self._spend_file.exists():
            return
        try:
            data = json.loads(self._spend_file.read_text())
        except (json.JSONDecodeError, OSError):
            # Fail closed, not open: an unreadable record means prior spend is
            # unknown, and starting from zero would let a restart bypass the
            # budget. _validate_purchase_cap refuses purchases while this is
            # set (when a session budget is configured).
            self._session_spend_corrupt = True
            logger.error(
                "Session spend record %s is unreadable; purchases against the "
                "session budget are blocked until it is repaired or removed "
                "before restarting the client.",
                self._spend_file,
            )
            return
        if not isinstance(data, dict):
            self._session_spend_corrupt = True
            logger.error(
                "Session spend record %s is malformed; purchases against the "
                "session budget are blocked until it is repaired or removed "
                "before restarting the client.",
                self._spend_file,
            )
            return
        totals = data.get("totals_by_asset", {})
        if isinstance(totals, dict):
            for asset, amount in totals.items():
                parsed = self._parse_decimal(amount)
                if parsed is not None:
                    self._session_spend_by_asset[str(asset)] = parsed
        purchases = data.get("purchases", [])
        if isinstance(purchases, list):
            self._session_purchases.extend(p for p in purchases if isinstance(p, dict))

    def _save_session_spend(self) -> None:
        """Commit spend totals through the unified journal."""
        if not self._spend_file:
            return
        self._save_payment_journal()
        self._save_legacy_file(self._spend_file, self._session_spend_payload())

    def _session_spend_payload(self) -> dict[str, Any]:
        return {
            "totals_by_asset": {
                asset: str(amount) for asset, amount in self._session_spend_by_asset.items()
            },
            "purchases": list(self._session_purchases),
        }

    def _payment_journal_payload(self) -> dict[str, Any]:
        return {
            "version": PAYMENT_JOURNAL_VERSION,
            "receipt_tokens_by_slug": dict(self._receipt_tokens_by_slug),
            "intent_tokens_by_id": dict(self._intent_tokens_by_id),
            "manual_checkout_keys": dict(self._manual_checkout_keys),
            "pending_payments": dict(self._pending_payments),
            "session_spend": self._session_spend_payload(),
        }

    @staticmethod
    def _atomic_write_json(path: Path, payload: Any) -> None:
        """Durably replace one owner-only JSON file.

        ``fsync`` covers both file contents and the directory entry, so a power
        loss cannot expose a half-written journal or lose the rename after the
        client starts submitting the signed transaction.
        """
        tmp_file = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            created = not path.parent.exists()
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Payment state contains bearer receipts and replayable signed bytes,
            # so a directory this package owns must be owner-only as well as each
            # file. ``mkdir(mode=...)`` does not tighten an existing directory, so
            # the default ``~/.plumaden`` is tightened explicitly. A directory the
            # user chose and already had (home, a project, /tmp) is left alone.
            default_dir = Path(DEFAULT_RECEIPT_FILE).expanduser().parent
            if created or path.parent.resolve() == default_dir.resolve():
                path.parent.chmod(0o700)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            file_descriptor = os.open(tmp_file, flags, 0o600)
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            tmp_file.chmod(0o600)
            os.replace(tmp_file, path)
            directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            directory_fd = os.open(path.parent, directory_flags)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except (OSError, TypeError, ValueError) as exc:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
            raise PaymentJournalError(f"Could not persist payment state to {path}") from exc

    def _save_payment_journal(self) -> None:
        """Atomically persist receipts, pending txns, and spend as one state."""
        if not self._journal_file:
            return
        if self._payment_journal_corrupt:
            raise PaymentJournalError(
                "Refusing to overwrite an unreadable payment journal; repair it offline "
                "and restart the client"
            )
        self._atomic_write_json(self._journal_file, self._payment_journal_payload())

    def _save_legacy_file(self, path: Path, payload: Any) -> None:
        """Best-effort compatibility mirror; the journal is authoritative."""
        try:
            self._atomic_write_json(path, payload)
        except PaymentJournalError:
            logger.warning("Failed to update legacy payment-state mirror %s", path)

    def _save_all_legacy_files(self) -> None:
        if not self._receipt_file or not self._pending_file or not self._spend_file:
            return
        self._save_legacy_file(self._receipt_file, self._receipt_tokens_by_slug)
        self._save_legacy_file(self._pending_file, self._pending_payments)
        self._save_legacy_file(self._spend_file, self._session_spend_payload())

    def _load_payment_journal(self) -> None:
        """Load and validate the authoritative crash-recovery state."""
        assert self._journal_file is not None
        try:
            data = json.loads(self._journal_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != PAYMENT_JOURNAL_VERSION:
                raise ValueError("unsupported payment journal")
            receipts = data.get("receipt_tokens_by_slug")
            intent_tokens = data.get("intent_tokens_by_id", {})
            manual_checkout_keys = data.get("manual_checkout_keys", {})
            pending = data.get("pending_payments")
            spend = data.get("session_spend")
            if (
                not isinstance(receipts, dict)
                or not isinstance(intent_tokens, dict)
                or not isinstance(manual_checkout_keys, dict)
                or not isinstance(pending, dict)
            ):
                raise ValueError("invalid payment journal maps")
            if not isinstance(spend, dict):
                raise ValueError("invalid payment journal spend state")
            totals = spend.get("totals_by_asset")
            purchases = spend.get("purchases")
            if not isinstance(totals, dict) or not isinstance(purchases, list):
                raise ValueError("invalid payment journal spend fields")

            parsed_totals: dict[str, Decimal] = {}
            for asset, amount in totals.items():
                parsed = self._parse_decimal(amount)
                if parsed is None or parsed < 0:
                    raise ValueError("invalid payment journal amount")
                parsed_totals[str(asset)] = parsed
            if not all(isinstance(record, dict) for record in purchases):
                raise ValueError("invalid payment journal purchase history")
            if not all(
                isinstance(key, str) and isinstance(value, str) for key, value in receipts.items()
            ):
                raise ValueError("invalid payment journal receipt state")
            if not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in intent_tokens.items()
            ):
                raise ValueError("invalid payment journal intent-token state")
            if not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in manual_checkout_keys.items()
            ):
                raise ValueError("invalid payment journal manual-checkout state")
            if not all(
                isinstance(key, str) and isinstance(value, dict) for key, value in pending.items()
            ):
                raise ValueError("invalid payment journal pending state")

            self._receipt_tokens_by_slug.update(receipts)
            self._intent_tokens_by_id.update(intent_tokens)
            self._manual_checkout_keys.update(manual_checkout_keys)
            self._pending_payments.update(pending)
            self._session_spend_by_asset.update(parsed_totals)
            self._session_purchases.extend(purchases)
        except (json.JSONDecodeError, OSError, ValueError):
            self._payment_journal_corrupt = True
            self._session_spend_corrupt = True
            logger.error(
                "Payment journal %s is unreadable; automatic purchases are blocked",
                self._journal_file,
            )

    def _record_pending_payment(
        self,
        slug: str,
        tx_id: str | None,
        amount: Decimal,
        asset: str,
        *,
        intent_id: str | None = None,
        decimals: int | None = None,
        payment_header_name: str | None = None,
        payment_header_value: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        """Record a payment about to be submitted, before the wire call.

        If the response is lost (timeout, crash), this record is what stops a
        retried purchase from silently signing a second payment for content
        the first one may already have bought.
        """
        with self._state_lock:
            previous = self._pending_payments.get(slug)
            record: dict[str, Any] = {
                "tx_id": tx_id,
                "amount": str(amount),
                "asset": asset,
                "timestamp": time.time(),
            }
            if intent_id:
                record["intent_id"] = str(intent_id)
            if decimals is not None:
                record["decimals"] = int(decimals)
            if payment_header_name and payment_header_value:
                record["payment_header_name"] = payment_header_name
                record["payment_header_value"] = payment_header_value
            if idempotency_key:
                record["idempotency_key"] = idempotency_key
            self._pending_payments[slug] = record
            try:
                self._save_pending_payments()
            except PaymentJournalError:
                if previous is None:
                    self._pending_payments.pop(slug, None)
                else:
                    self._pending_payments[slug] = previous
                raise

    def _clear_pending_payment(self, slug: str) -> None:
        """Drop a pending-payment record after a definitive outcome."""
        with self._state_lock:
            previous = self._pending_payments.pop(slug, None)
            if previous is not None:
                try:
                    self._save_pending_payments()
                except PaymentJournalError:
                    self._pending_payments[slug] = previous
                    raise

    def _release_lapsed_payments(self) -> None:
        """Drop held payments that the chain proves never landed and no longer can.

        A held payment blocks its post and counts against the session budget, so
        without this one that the server refused would do both for ever. A payment
        for an intent is not judged here: only the intent's status settles it.
        """
        for slug, record in list(self._pending_payments.items()):
            if record.get("intent_id"):
                continue
            if signed_payment_lapsed(str(record.get("payment_header_value") or "")):
                self._clear_pending_payment(slug)
                logger.info(
                    "Released the held payment for %s (tx %s): it never reached the chain "
                    "and its signature has expired",
                    slug,
                    record.get("tx_id"),
                )

    def get_pending_payment(self, slug: str) -> dict[str, Any] | None:
        """Get the unresolved payment record for a slug, if any."""
        with self._state_lock:
            record = self._pending_payments.get(slug)
            return dict(record) if record is not None else None

    def _recorded_purchase_for_intent(self, intent_id: str) -> dict[str, Any] | None:
        """Return the durable session-spend row for an already-paid intent."""
        with self._state_lock:
            return next(
                (
                    dict(record)
                    for record in self._session_purchases
                    if str(record.get("intent_id") or "") == str(intent_id)
                ),
                None,
            )

    def _reconcile_intent_payment(
        self,
        intent_id: str,
        status_data: dict[str, Any] | None,
    ) -> None:
        """Move a deferred intent from pending capacity into durable spend."""
        if not status_data:
            return
        intent_status = str(status_data.get("status") or "").lower()
        if intent_status not in (
            PAID_INTENT_STATUSES | CLOSED_UNPAID_INTENT_STATUSES | REFUNDED_INTENT_STATUSES
        ):
            return

        with self._state_lock:
            matches = [
                (key, record)
                for key, record in self._pending_payments.items()
                if str(record.get("intent_id") or "") == str(intent_id)
            ]
            for pending_key, record in matches:
                if intent_status in PAID_INTENT_STATUSES:
                    amount = self._parse_decimal(record.get("amount"))
                    asset = str(record.get("asset") or "")
                    if amount is None or amount <= 0 or not asset:
                        # Fail closed: keep the pending capacity reserved if its
                        # durable accounting metadata is unreadable.
                        logger.error(
                            "Cannot reconcile paid intent %s: invalid pending spend metadata",
                            intent_id,
                        )
                        continue
                    self.record_purchase(
                        slug=pending_key,
                        amount=amount,
                        asset=asset,
                        tx_id=str(record.get("tx_id") or "") or None,
                        decimals=int(record.get("decimals", 6)),
                        intent_id=str(intent_id),
                    )
                self._clear_pending_payment(pending_key)

    def _load_or_create_agent_id(self) -> str:
        """Load (or mint and persist) this install's anonymous agent identity."""
        if self._receipt_file:
            path = self._receipt_file.with_name("agent_id")
            try:
                if path.exists():
                    existing = path.read_text().strip()
                    if existing:
                        return existing
                path.parent.mkdir(parents=True, exist_ok=True)
                new_id = f"plumaden-mcp-{uuid.uuid4()}"
                path.write_text(new_id)
                path.chmod(0o600)
                return new_id
            except OSError:
                logger.warning("Failed to persist agent id to %s", path)
        return f"plumaden-mcp-{uuid.uuid4()}"

    def _url(self, path: str) -> str:
        """Build full URL."""
        return urljoin(self.base_url, path.lstrip("/"))

    @staticmethod
    def _seg(value: Any) -> str:
        """One URL path segment from caller input: percent-encoded, never a dot segment.

        Slugs, handles and ids reach the URL from the agent (so, potentially,
        from prompt-injected content): ``../users/me`` must not turn a DELETE on
        a post into a request against another endpoint.
        """
        text = str(value).strip()
        if not text or text in {".", ".."}:
            raise ValueError(f"Invalid identifier: {value!r}")
        return quote(text, safe="")

    @staticmethod
    def resolve_post_slug(reference: str) -> str:
        """
        Normalize a post reference into a slug.

        Accepts:
        - raw slugs: "my-post"
        - public URLs: "https://plumaden.io/posts/my-post/"
        - API URLs: "https://plumaden.io/api/v1/posts/my-post/"
        - path-only refs: "/posts/my-post/"
        """
        value = str(reference or "").strip()
        if not value:
            raise ValueError("Post reference is required")

        path = value
        if "://" in value:
            path = urlparse(value).path or ""

        path = path.strip()
        if not path:
            raise ValueError("Post reference is required")

        if path.startswith("/"):
            normalized = path.rstrip("/")
            for prefix in ("/posts/", "/api/v1/posts/", "/api/posts/"):
                if normalized.startswith(prefix):
                    slug = normalized[len(prefix) :].strip("/")
                    if slug and "/" not in slug:
                        return slug
                    break
            raise ValueError(f"Unsupported Plumaden post URL: {value}")

        return path.strip("/")

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """Issue an HTTP request with a default timeout and shared retry policy."""
        timeout = kwargs.pop("timeout", self.request_timeout)
        url = self._url(path)
        # Writes and payments never follow redirects: a 301/302 would turn a
        # POST into a GET (reporting the wrong response as success) or forward
        # a signed payment to wherever the redirect points.
        headers = kwargs.get("headers") or {}
        carries_payment = any(
            name.lower() in _PAYMENT_HEADERS for name in getattr(headers, "keys", lambda: [])()
        )
        if method.upper() not in {"GET", "HEAD"} or carries_payment:
            kwargs.setdefault("allow_redirects", False)
        try:
            return self.session.request(method, url, timeout=timeout, **kwargs)
        except requests.RequestException:
            logger.exception("HTTP request failed: %s %s", method, url)
            raise

    def api_get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Generic GET request returning parsed JSON, or None on failure."""
        try:
            resp = self._request("GET", path, params=params)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException:
            logger.exception("api_get failed: %s", path)
            return None

    @staticmethod
    def _parse_decimal(value: Any) -> Decimal | None:
        """Parse numeric values safely to Decimal."""
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return None

    @staticmethod
    def _base_units_to_decimal(amount_base_units: int, decimals: int) -> Decimal:
        """Convert base units to user-facing decimal units."""
        safe_decimals = max(int(decimals), 0)
        scale = Decimal(10) ** safe_decimals
        return Decimal(amount_base_units) / scale

    def payment_amount_decimal(self, requirements: PaymentRequirements) -> Decimal:
        """Get payment amount in user-facing units for the required asset."""
        return self._base_units_to_decimal(
            requirements.max_amount_required,
            requirements.decimals,
        )

    def _evict_expired_cache(self) -> None:
        """Evict expired cache entries."""
        now = time.time()
        expired = [slug for slug, (_, expiry) in self._content_cache.items() if expiry <= now]
        for slug in expired:
            self._content_cache.pop(slug, None)

    # -------------------------------------------------------------------------
    # Content Cache Methods
    # -------------------------------------------------------------------------

    def get_cached_content(self, slug: str) -> PostDetail | None:
        """Get content from cache if available."""
        self._evict_expired_cache()
        cached = self._content_cache.get(slug)
        if cached is None:
            return None
        post, _ = cached
        self._content_cache.move_to_end(slug)
        return post

    def cache_content(self, post: PostDetail) -> None:
        """Add content to cache."""
        self._evict_expired_cache()
        self._content_cache[post.slug] = (post, time.time() + self.cache_ttl_seconds)
        self._content_cache.move_to_end(post.slug)

        while len(self._content_cache) > self.cache_max_items:
            evicted_slug, _ = self._content_cache.popitem(last=False)
            logger.debug("Evicted cached content due to cache limit: %s", evicted_slug)

        logger.debug("Cached content: %s", post.slug)

    def is_cached(self, slug: str) -> bool:
        """Check if content is in cache."""
        return self.get_cached_content(slug) is not None

    def clear_cache(self) -> None:
        """Clear all cached content."""
        self._content_cache.clear()
        logger.debug("Content cache cleared")

    def get_receipt_token(self, slug: str) -> str | None:
        """Get an in-memory receipt token for a slug."""
        try:
            slug = self.resolve_post_slug(slug)
        except ValueError:
            return None
        return self._receipt_tokens_by_slug.get(slug)

    def set_receipt_token(self, slug: str, token: str | None) -> None:
        """Store or clear a receipt token for a slug (persisted to disk)."""
        try:
            slug = self.resolve_post_slug(slug)
        except ValueError:
            return
        with self._state_lock:
            previous = self._receipt_tokens_by_slug.get(slug)
            if token:
                self._receipt_tokens_by_slug[slug] = token
            else:
                self._receipt_tokens_by_slug.pop(slug, None)
            try:
                self._save_receipts()
            except PaymentJournalError:
                if previous is None:
                    self._receipt_tokens_by_slug.pop(slug, None)
                else:
                    self._receipt_tokens_by_slug[slug] = previous
                raise

    def clear_receipt_tokens(self) -> None:
        """Clear all cached receipt tokens (including on disk)."""
        with self._state_lock:
            previous = dict(self._receipt_tokens_by_slug)
            self._receipt_tokens_by_slug.clear()
            try:
                self._save_receipts()
            except PaymentJournalError:
                self._receipt_tokens_by_slug.update(previous)
                raise

    def get_intent_token(self, intent_id: str) -> str | None:
        """Get a stored payment-intent access token."""
        return self._intent_tokens_by_id.get(str(intent_id))

    def set_intent_token(self, intent_id: str, token: str | None) -> None:
        """Store or clear a durable payment-intent access token."""
        key = str(intent_id or "").strip()
        if not key:
            return
        with self._state_lock:
            previous = self._intent_tokens_by_id.get(key)
            if token:
                self._intent_tokens_by_id[key] = token
            else:
                self._intent_tokens_by_id.pop(key, None)
            try:
                self._save_payment_journal()
            except PaymentJournalError:
                if previous is None:
                    self._intent_tokens_by_id.pop(key, None)
                else:
                    self._intent_tokens_by_id[key] = previous
                raise

    def _manual_checkout_key(self, post_id: int, asset: str | None) -> str:
        """Return a durable client key for retrying one manual checkout."""
        checkout_ref = f"post:{post_id}:asset:{asset or 'default'}"
        with self._state_lock:
            existing = self._manual_checkout_keys.get(checkout_ref)
            if existing:
                return existing
            key = f"plumaden-mcp-manual-{uuid.uuid4()}"
            self._manual_checkout_keys[checkout_ref] = key
            try:
                self._save_payment_journal()
            except PaymentJournalError:
                self._manual_checkout_keys.pop(checkout_ref, None)
                raise
            return key

    def get_cache_stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        self._evict_expired_cache()
        return {
            "cached_items": len(self._content_cache),
            "cached_slugs": list(self._content_cache.keys()),
            "cache_ttl_seconds": self.cache_ttl_seconds,
            "cache_max_items": self.cache_max_items,
            "stored_intents": len(self._intent_tokens_by_id),
        }

    # -------------------------------------------------------------------------
    # Session Spending Tracker Methods
    # -------------------------------------------------------------------------

    def record_purchase(
        self,
        slug: str,
        amount: Decimal,
        asset: str,
        tx_id: str | None = None,
        decimals: int = 6,
        intent_id: str | None = None,
    ) -> None:
        """Record a purchase in session spending tracker (persisted to disk).

        Transaction and intent identifiers are idempotency anchors. A process
        crash between persisting session spend and clearing a pending record
        must not make the next status poll count the same payment twice.
        """
        safe_asset = asset or "UNKNOWN"
        with self._state_lock:
            if intent_id and any(
                str(record.get("intent_id") or "") == str(intent_id)
                for record in self._session_purchases
            ):
                return
            if tx_id and any(record.get("tx_id") == tx_id for record in self._session_purchases):
                return
            previous_totals = dict(self._session_spend_by_asset)
            previous_purchases = list(self._session_purchases)
            self._session_spend_by_asset[safe_asset] += amount
            record = {
                "slug": slug,
                "amount": float(amount),
                "asset": safe_asset,
                "decimals": decimals,
                "tx_id": tx_id,
                "timestamp": int(time.time()),
            }
            if intent_id:
                record["intent_id"] = str(intent_id)
            self._session_purchases.append(record)
            try:
                self._save_session_spend()
            except PaymentJournalError:
                self._session_spend_by_asset.clear()
                self._session_spend_by_asset.update(previous_totals)
                self._session_purchases.clear()
                self._session_purchases.extend(previous_purchases)
                raise
        logger.info("Recorded purchase: %s %s for %s", amount, safe_asset, slug)

    def _finalize_post_purchase(
        self,
        *,
        slug: str,
        post: PostDetail,
        amount: Decimal,
        asset: str,
        tx_id: str | None,
        decimals: int,
        access_token: str | None,
    ) -> None:
        """Commit receipt, spend, and pending removal in one journal replace."""
        with self._state_lock:
            previous_receipts = dict(self._receipt_tokens_by_slug)
            previous_pending = dict(self._pending_payments)
            previous_totals = dict(self._session_spend_by_asset)
            previous_purchases = list(self._session_purchases)

            if access_token:
                self._receipt_tokens_by_slug[slug] = access_token

            already_recorded = bool(
                tx_id and any(record.get("tx_id") == tx_id for record in self._session_purchases)
            )
            if not already_recorded:
                safe_asset = asset or "UNKNOWN"
                self._session_spend_by_asset[safe_asset] += amount
                self._session_purchases.append(
                    {
                        "slug": slug,
                        "amount": float(amount),
                        "asset": safe_asset,
                        "decimals": decimals,
                        "tx_id": tx_id,
                        "timestamp": int(time.time()),
                    }
                )
            self._pending_payments.pop(slug, None)

            try:
                self._save_payment_journal()
            except PaymentJournalError:
                self._receipt_tokens_by_slug.clear()
                self._receipt_tokens_by_slug.update(previous_receipts)
                self._pending_payments.clear()
                self._pending_payments.update(previous_pending)
                self._session_spend_by_asset.clear()
                self._session_spend_by_asset.update(previous_totals)
                self._session_purchases.clear()
                self._session_purchases.extend(previous_purchases)
                raise

            self._save_all_legacy_files()
            self.cache_content(post)
        logger.info("Finalized purchase: %s %s for %s", amount, asset, slug)

    def get_session_spending(self) -> dict[str, Any]:
        """Get session spending summary."""
        with self._state_lock:
            totals_by_asset = {
                asset: float(amount)
                for asset, amount in sorted(self._session_spend_by_asset.items())
            }
            total_legacy = sum(self._session_spend_by_asset.values(), Decimal("0"))
            return {
                "total_spent": float(total_legacy),  # Backward-compatible legacy aggregate
                "totals_by_asset": totals_by_asset,
                "purchase_count": len(self._session_purchases),
                "purchases": list(self._session_purchases),
            }

    def reset_session_spending(self) -> None:
        """Reset session spending tracker (including the on-disk record).

        This is available only while the payment journal is healthy. It cannot
        overwrite unreadable state, because that could discard an unresolved
        transaction and permit a replacement charge.
        """
        with self._state_lock:
            previous_totals = dict(self._session_spend_by_asset)
            previous_purchases = list(self._session_purchases)
            previous_corrupt = self._session_spend_corrupt
            self._session_spend_by_asset.clear()
            self._session_purchases.clear()
            self._session_spend_corrupt = False
            try:
                self._save_session_spend()
            except PaymentJournalError:
                self._session_spend_by_asset.update(previous_totals)
                self._session_purchases.extend(previous_purchases)
                self._session_spend_corrupt = previous_corrupt
                raise
        logger.debug("Session spending reset")

    def _parse_post_summary(self, data: dict[str, Any]) -> PostSummary:
        """Parse post summary from API response."""
        return PostSummary(
            id=data["id"],
            slug=data["slug"],
            title=data["title"],
            teaser=data.get("teaser_html", "")[:200],
            author_handle=data.get("author", {}).get("handle", "unknown"),
            is_premium=data.get("is_premium", False),
            post_type=data.get("post_type") or "article",
            premium_amount=(
                Decimal(str(data["premium_amount"])) if data.get("premium_amount") else None
            ),
            premium_asset=data.get("premium_asset"),
            published_at=data.get("published_at"),
            view_count=data.get("view_count", 0),
            like_count=data.get("like_count", 0),
        )

    def _parse_post_detail(self, data: dict[str, Any]) -> PostDetail:
        """Parse post detail from API response."""
        return PostDetail(
            id=data["id"],
            slug=data["slug"],
            title=data["title"],
            content_html=data.get("content_html", ""),
            teaser_html=data.get("teaser_html", ""),
            author_handle=data.get("author", {}).get("handle", "unknown"),
            is_premium=data.get("is_premium", False),
            can_view_full=data.get("can_view_full", True),
            post_type=data.get("post_type") or "article",
            content_text=data.get("content_text", ""),
            teaser_text=data.get("teaser_text", ""),
            premium_amount=(
                Decimal(str(data["premium_amount"])) if data.get("premium_amount") else None
            ),
            premium_asset=data.get("premium_asset"),
            published_at=data.get("published_at"),
            canonical_url=data.get("canonical_url") or "",
            tags=[t.get("name", "") for t in data.get("tags", [])],
            view_count=data.get("view_count", 0),
            like_count=data.get("like_count", 0),
        )

    def _validate_requirements(self, requirements: PaymentRequirements) -> tuple[str, str] | None:
        """Sanity-check server-supplied 402 requirements before signing a payment.

        The client trusts nothing from the 402 that affects how much, to whom, or on which
        network it pays: the pay-to address must be a well-formed Algorand address (and, if a
        trusted allowlist is configured, on it); the 402's network must match the wallet's
        network; and the asset must be in the client's own registry with matching
        decimals/asset-id so a spoofed value can't distort the amount or the display-unit cap
        (unknown assets are refused unless allow_unknown_assets is set).
        Returns an (error_code, message) tuple to refuse the purchase, or None
        if the requirements are sane.
        """
        pay_to = requirements.pay_to or ""
        if not is_valid_algorand_address(pay_to):
            return ("invalid_pay_to", f"Refusing to pay: invalid payout address {pay_to!r}")
        if (
            self.trusted_payout_addresses is not None
            and pay_to not in self.trusted_payout_addresses
        ):
            return (
                "payout_not_allowlisted",
                f"Refusing to pay: payout address {pay_to} is not in the trusted allowlist",
            )

        wallet_network = getattr(self.wallet, "network", None) if self.wallet else None
        if wallet_network:
            required_network = _normalize_algorand_network(requirements.network)
            if required_network != _normalize_algorand_network(wallet_network):
                return (
                    "network_mismatch",
                    f"Refusing to pay: 402 requires network {requirements.network!r} "
                    f"but the wallet is configured for {wallet_network!r}",
                )

        # Resolve the registry for the network this payment is on. The wallet's
        # network is authoritative when configured (the mismatch check above
        # already guarantees it agrees with the 402); otherwise fall back to
        # the 402's declared network.
        registry = known_assets_for(wallet_network or requirements.network)
        known = registry.get(requirements.asset)
        if known is None:
            if not self.allow_unknown_assets:
                return (
                    "unknown_asset",
                    f"Refusing to pay: unknown asset {requirements.asset!r}. Its "
                    "decimals/assetId cannot be verified against the known-asset "
                    "registry, so a spoofed 402 could distort the amount. Pay "
                    "manually from your own wallet, or opt in with "
                    "allow_unknown_assets / PLUMADEN_ALLOW_UNKNOWN_ASSETS=1.",
                )
        else:
            expected_asset_id, expected_decimals = known
            if requirements.decimals != expected_decimals:
                return (
                    "asset_decimals_mismatch",
                    f"Refusing to pay: {requirements.asset} decimals "
                    f"{requirements.decimals} != expected {expected_decimals}",
                )
            if requirements.asset_id != expected_asset_id:
                return (
                    "asset_id_mismatch",
                    f"Refusing to pay: {requirements.asset} asset id "
                    f"{requirements.asset_id} != expected {expected_asset_id}",
                )
        return None

    @staticmethod
    def _parse_decimals(value: Any) -> int:
        """An asset's decimals from a 402. ``0`` is a real value, not "unset".

        Treating 0 as missing (and defaulting to 6) would make a 0-decimal asset
        priced at 5 units look like 0.000005, slipping under any cap.
        """
        if value is None or value == "":
            return 6
        if isinstance(value, bool):
            raise ValueError(f"invalid asset decimals: {value!r}")
        decimals = int(value)
        if not 0 <= decimals <= 19:
            raise ValueError(f"invalid asset decimals: {value!r}")
        return decimals

    def _parse_payment_requirements(self, data: dict[str, Any]) -> PaymentRequirements:
        """Parse payment requirements from 402 response."""
        req = data.get("paymentRequirements", {})
        return PaymentRequirements(
            scheme=req.get("scheme", "algorand"),
            network=req.get("network", "testnet"),
            max_amount_required=int(req.get("maxAmountRequired", 0)),
            asset=req.get("asset", "ALGO"),
            pay_to=req.get("payTo", ""),
            resource=req.get("resource", ""),
            description=req.get("description", ""),
            decimals=self._parse_decimals(req.get("decimals", 6)),
            asset_id=req.get("assetId"),
            extra=req.get("extra", {}),
        )

    def list_posts(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        ordering: str = "-published_at",
        post_type: str | None = None,
    ) -> list[PostSummary]:
        """
        List posts.

        Args:
            page: Page number
            page_size: Results per page
            search: Optional search query
            ordering: Sort order
            post_type: Optional 'article' / 'note' filter

        Returns:
            List of post summaries
        """
        params = {
            "page": page,
            "page_size": page_size,
            "ordering": ordering,
        }
        if search:
            params["search"] = search
        if post_type:
            params["post_type"] = post_type

        response = self._request("GET", "posts/", params=params)
        response.raise_for_status()

        data = response.json()
        results = data.get("results", data) if isinstance(data, dict) else data

        return [self._parse_post_summary(p) for p in results]

    def search_posts(
        self,
        query: str,
        semantic: bool = True,
        limit: int = 10,
        slop: str | None = None,
        country: str | None = None,
        post_type: str | None = None,
    ) -> list[PostSummary]:
        """
        Search posts.

        Args:
            query: Search query
            semantic: Use semantic search if available
            limit: Max results
            slop: Quality filter level ('strict', 'medium', 'low')
            country: 2-letter country code filter
            post_type: Optional 'article' / 'note' filter

        Returns:
            List of matching posts
        """
        params = {
            "q": query,
            "limit": limit,
        }
        if semantic:
            params["semantic"] = "true"
        if slop:
            params["slop"] = slop
        if country:
            params["country"] = country
        if post_type:
            params["post_type"] = post_type

        response = self._request("GET", "search/", params=params)
        response.raise_for_status()

        data = response.json()
        results = data.get("results", data) if isinstance(data, dict) else data

        return [self._parse_post_summary(p) for p in results]

    def get_post(self, slug: str, skip_cache: bool = False) -> PostDetail | None:
        """
        Get post by slug.

        Returns None if post requires payment. Use purchase() for premium posts.

        Args:
            slug: Post slug
            skip_cache: If True, bypass cache and fetch from API

        Returns:
            PostDetail or None if payment required
        """
        slug = self.resolve_post_slug(slug)

        if not skip_cache:
            cached = self.get_cached_content(slug)
            if cached is not None:
                logger.debug("Cache hit for %s", slug)
                return cached

        request_kwargs: dict[str, Any] = {}
        receipt_token = self.get_receipt_token(slug)
        if receipt_token:
            request_kwargs["headers"] = {"X-Payment-Receipt": receipt_token}

        response = self._request("GET", f"posts/{self._seg(slug)}/", **request_kwargs)

        if response.status_code in (402, 404):
            # Receipt token may be expired/revoked, so drop it if it no longer grants access.
            if response.status_code == 402 and receipt_token:
                self.set_receipt_token(slug, None)
            return None

        response.raise_for_status()
        post = self._parse_post_detail(response.json())
        self.cache_content(post)
        return post

    def check_price(
        self,
        slug: str,
        asset: str | None = None,
    ) -> PaymentRequirements | None:
        """
        Check the price of a premium post.

        Args:
            slug: Post slug
            asset: Optional asset symbol to request a specific price option

        Returns:
            PaymentRequirements if payment required, None if free/accessible
        """
        slug = self.resolve_post_slug(slug)
        params = {"asset": asset} if asset else None
        response = self._request("GET", f"x402/requirements/{self._seg(slug)}/", params=params)

        if response.status_code == 404:
            return None

        try:
            data = response.json()
        except ValueError:
            data = {}

        if response.status_code == 402:
            return self._parse_payment_requirements(data)

        response.raise_for_status()
        if data.get("requires_payment", False):
            return self._parse_payment_requirements(data)
        return None

    def _validate_purchase_cap(
        self,
        price: Decimal,
        asset: str,
        max_price: Decimal | None,
    ) -> tuple[str, str] | None:
        """Validate the purchase against per-purchase caps and the session budget.

        The operator cap (max_auto_pay) is a hard ceiling: the caller-supplied
        max_price can only tighten it, never raise it. Caps are per-asset — a
        cap configured in ALGO says nothing about USDC, so purchases in assets
        the operator hasn't capped are refused rather than waved through.
        Returns an (error_code, message) tuple to refuse, or None if allowed.
        """
        if self._payment_journal_corrupt:
            return (
                "payment_journal_unreadable",
                "Purchase denied: the durable payment journal could not be read. "
                "Repair the journal offline and restart the client before auto-paying.",
            )

        if self.max_auto_pay_by_asset is not None:
            operator_cap = self.max_auto_pay_by_asset.get(asset)
            if operator_cap is None:
                return (
                    "no_cap_for_asset",
                    f"Purchase denied: no auto-pay cap configured for {asset}. "
                    f"Add it to PLUMADEN_MAX_AUTO_PAY (e.g. '{asset}:<amount>') "
                    "or pay manually from your own wallet.",
                )
            effective_max = min(operator_cap, max_price) if max_price is not None else operator_cap
        else:
            if max_price is None:
                return (
                    "no_cap_set",
                    "Purchase denied: no spending cap set. "
                    f"Price is {price} {asset}. "
                    f"Provide max_price (>= {price}) or configure PLUMADEN_MAX_AUTO_PAY.",
                )
            effective_max = max_price

        if price > effective_max:
            return (
                "exceeds_cap",
                f"Price {price} {asset} exceeds max {effective_max} {asset}",
            )

        if self.max_session_spend_by_asset is not None:
            if self._session_spend_corrupt:
                return (
                    "session_spend_state_unreadable",
                    "Purchase denied: the persisted session-spend record "
                    f"({self._spend_file}) could not be read, so spending "
                    "against the session budget cannot be verified. Repair the "
                    "payment journal offline and restart before purchasing.",
                )
            budget = self.max_session_spend_by_asset.get(asset)
            if budget is None:
                return (
                    "no_session_budget_for_asset",
                    f"Purchase denied: no session budget configured for {asset}. "
                    f"Add it to PLUMADEN_MAX_SESSION_SPEND (e.g. '{asset}:<amount>').",
                )
            spent = self._session_spend_by_asset.get(asset, Decimal("0"))
            pending = sum(
                (
                    self._parse_decimal(record.get("amount")) or Decimal("0")
                    for record in self._pending_payments.values()
                    if record.get("asset") == asset
                ),
                Decimal("0"),
            )
            if spent + pending + price > budget:
                return (
                    "session_budget_exceeded",
                    f"Purchase denied: session budget exceeded for {asset}. "
                    f"Spent {spent} {asset} with {pending} {asset} pending "
                    f"of {budget} {asset}; "
                    f"this purchase costs {price} {asset}.",
                )

        return None

    def _check_wallet_balances(self, requirements: PaymentRequirements) -> tuple[str, str] | None:
        """Validate wallet balances for ALGO or ASA purchases.

        Returns an (error_code, message) tuple to refuse, or None if funded.
        A failed balance *lookup* gets its own code — it means "retry later",
        not "the wallet is short", and callers must not conflate the two.
        """
        if self.wallet is None:
            return ("wallet_not_configured", "Wallet not configured")

        try:
            wallet = self.wallet
            account_info = wallet.get_account_info()
            algo_balance_microalgos = int(account_info.get("amount", 0))
            # The account must keep algod's minimum balance (0.1 ALGO plus 0.1
            # per opted-in asset/app) after paying; the chain rejects a payment
            # that would dip below it, and a rejected *signed* payment leaves a
            # pending record behind. So count it before signing.
            min_balance_microalgos = int(account_info.get("min-balance", 0) or 0)
        except Exception as e:
            return ("balance_check_failed", f"Failed to check wallet balances: {e}")

        reserve = self.fee_buffer_microalgos + min_balance_microalgos
        if requirements.asset_id is None:
            required_algo = requirements.max_amount_required + reserve
            if algo_balance_microalgos < required_algo:
                have = self._base_units_to_decimal(algo_balance_microalgos, 6)
                need = self._base_units_to_decimal(required_algo, 6)
                return (
                    "insufficient_balance",
                    f"Insufficient ALGO balance. Have {have} ALGO, "
                    f"need {need} ALGO (includes the fee buffer and the account's "
                    "minimum balance).",
                )
            return None

        asset_balance = wallet.get_asset_balance_units(
            requirements.asset_id,
            account_info=account_info,
        )
        if asset_balance < requirements.max_amount_required:
            have = self._base_units_to_decimal(asset_balance, requirements.decimals)
            need = self._base_units_to_decimal(
                requirements.max_amount_required,
                requirements.decimals,
            )
            return (
                "insufficient_balance",
                f"Insufficient {requirements.asset} balance. Have {have} "
                f"{requirements.asset}, need {need} {requirements.asset}.",
            )

        if algo_balance_microalgos < reserve:
            have_algo = self._base_units_to_decimal(algo_balance_microalgos, 6)
            need_algo = self._base_units_to_decimal(reserve, 6)
            return (
                "insufficient_balance",
                "Insufficient ALGO for transaction fees. "
                f"Have {have_algo} ALGO, need at least {need_algo} ALGO "
                "(fee buffer plus the account's minimum balance).",
            )
        return None

    @staticmethod
    def _payment_receipt_from_response(
        response: requests.Response,
    ) -> tuple[str | None, str | None]:
        """Return ``(tx_id, access_token)`` from either x402 receipt header.

        ``X-Payment-Response`` is Plumaden's raw-JSON receipt and the only one
        carrying ``accessToken``, so it wins. ``PAYMENT-RESPONSE`` is the spec
        SettlementResponse (base64 JSON, ``transaction`` for the tx id); older
        servers wrote raw receipt JSON there, which is still accepted.
        """
        legacy_header = response.headers.get("X-Payment-Response")
        v2_header = response.headers.get("PAYMENT-RESPONSE")
        receipt = _decode_receipt_header(legacy_header) if legacy_header else None
        if receipt is None and v2_header:
            receipt = _decode_receipt_header(v2_header)
        if receipt is None:
            return None, None
        tx_id = str(receipt.get("txId") or receipt.get("transaction") or "") or None
        access_token = str(receipt.get("accessToken") or "") or None
        return tx_id, access_token

    def _handle_post_payment_response(
        self,
        *,
        slug: str,
        response: requests.Response,
        amount: Decimal,
        asset: str,
        decimals: int,
        signed_tx_id: str | None,
    ) -> PurchaseResult:
        """Resolve one initial or replayed signed-payment response."""
        if response.status_code == 200:
            try:
                post = self._parse_post_detail(response.json())
            except (KeyError, TypeError, ValueError):
                return PurchaseResult(
                    success=False,
                    error_code="pending_payment_unresolved",
                    error=(
                        "The payment endpoint returned an invalid success response. "
                        "The signed transaction remains pending for safe replay."
                    ),
                    tx_id=signed_tx_id,
                )
            receipt_tx_id, access_token = self._payment_receipt_from_response(response)
            tx_id = signed_tx_id or receipt_tx_id
            if not access_token and not self.api_token:
                return PurchaseResult(
                    success=False,
                    post=post,
                    error_code="payment_receipt_missing",
                    error=(
                        "Payment returned content without an anonymous access receipt. "
                        "The signed transaction remains pending for recovery; a replacement "
                        "is never signed while this one could still land."
                    ),
                    tx_id=tx_id,
                )
            try:
                self._finalize_post_purchase(
                    slug=slug,
                    post=post,
                    amount=amount,
                    asset=asset,
                    tx_id=tx_id,
                    decimals=decimals,
                    access_token=access_token,
                )
            except PaymentJournalError:
                return PurchaseResult(
                    success=False,
                    error_code="payment_journal_commit_failed",
                    error=(
                        "Payment succeeded, but its local recovery record could not be "
                        "committed. The signed transaction remains pending and will be "
                        "replayed on retry; a replacement is never signed while this one "
                        "could still land."
                    ),
                    tx_id=tx_id,
                )
            return PurchaseResult(
                success=True,
                post=post,
                tx_id=tx_id,
                amount_paid=amount,
                asset=asset,
            )

        # Once a signed transaction has crossed the wire, an HTTP error is not
        # proof that funds did not move. Retain and replay the exact same signed
        # bytes until the chain proves they lapsed (_release_lapsed_payments).
        tx_ref = signed_tx_id or "unknown"
        try:
            reason = str(response.json().get("error") or "")[:200]
        except (AttributeError, ValueError):
            reason = ""
        return PurchaseResult(
            success=False,
            error_code=(
                "payment_submit_uncertain"
                if response.status_code >= 500
                else "pending_payment_unresolved"
            ),
            error=(
                f"The submitted payment for '{slug}' (tx {tx_ref}) is not yet "
                f"recoverable (server status {response.status_code}"
                f"{f', and it said: {reason!r}' if reason else ''}). The exact signed "
                "transaction is retained and will be replayed on retry. Once the chain "
                "shows that it never arrived and has expired, about an hour after "
                "signing, the post can be bought again."
            ),
            tx_id=signed_tx_id,
        )

    def _replay_pending_post_payment(self, slug: str, pending: dict[str, Any]) -> PurchaseResult:
        """Replay an unresolved signed transaction without asking the wallet again."""
        header_name = str(pending.get("payment_header_name") or "")
        header_value = str(pending.get("payment_header_value") or "")
        idempotency_key = str(pending.get("idempotency_key") or "")
        signed_tx_id = str(pending.get("tx_id") or "") or None
        amount = self._parse_decimal(pending.get("amount"))
        asset = str(pending.get("asset") or "")
        try:
            decimals = int(pending.get("decimals", 6))
        except (TypeError, ValueError):
            decimals = -1
        if amount is None or amount <= 0 or not asset or decimals < 0:
            self._payment_journal_corrupt = True
            return PurchaseResult(
                success=False,
                error_code="payment_journal_unreadable",
                error="The pending payment metadata is invalid; automatic payment is blocked.",
                tx_id=signed_tx_id,
            )
        if not header_name or not header_value or not idempotency_key:
            return PurchaseResult(
                success=False,
                error_code="pending_payment_unresolved",
                error=(
                    f"Payment {signed_tx_id or 'unknown'} for '{slug}' predates signed-transaction "
                    "journaling. It remains blocked until access can be reconciled; a "
                    "replacement payment will not be signed."
                ),
                tx_id=signed_tx_id,
            )

        try:
            response = self._request(
                "GET",
                f"posts/{self._seg(slug)}/",
                headers={header_name: header_value, "Idempotency-Key": idempotency_key},
                params={"asset": asset},
            )
        except requests.RequestException:
            return PurchaseResult(
                success=False,
                error_code="payment_submit_uncertain",
                error=(
                    f"Could not replay payment {signed_tx_id or 'unknown'} for '{slug}'. "
                    "Its signed transaction remains durably pending."
                ),
                tx_id=signed_tx_id,
            )

        return self._handle_post_payment_response(
            slug=slug,
            response=response,
            amount=amount,
            asset=asset,
            decimals=decimals,
            signed_tx_id=signed_tx_id,
        )

    def purchase(
        self,
        slug: str,
        asset: str | None = None,
        max_price: Decimal | None = None,
        confirm: bool = True,
    ) -> PurchaseResult:
        """
        Purchase access to a premium post.

        Purchases are serialized: the budget check, pending-payment check,
        signing, submission, and spend recording must be atomic with respect
        to other purchases, or concurrent tool calls could jointly exceed the
        session budget (or double-sign for one slug).

        Args:
            slug: Post slug
            asset: Optional asset symbol to pay with
            max_price: Maximum price willing to pay (in the payment asset units)
            confirm: If False, just check price without paying

        Returns:
            PurchaseResult with post content if successful
        """
        with self._state_lock:
            return self._purchase_locked(slug, asset=asset, max_price=max_price, confirm=confirm)

    def _purchase_locked(
        self,
        slug: str,
        asset: str | None = None,
        max_price: Decimal | None = None,
        confirm: bool = True,
    ) -> PurchaseResult:
        slug = self.resolve_post_slug(slug)

        if not self.wallet or not self.wallet.is_loaded:
            return PurchaseResult(
                success=False, error="Wallet not configured", error_code="wallet_not_configured"
            )

        if max_price is not None:
            parsed_max = self._parse_decimal(max_price)
            if parsed_max is None:
                return PurchaseResult(
                    success=False, error="Invalid max_price value", error_code="invalid_max_price"
                )
            max_price = parsed_max

        try:
            post = self.get_post(slug)
        except PaymentJournalError:
            return PurchaseResult(
                success=False,
                error="Could not commit local payment recovery state.",
                error_code="payment_journal_commit_failed",
            )
        except requests.RequestException as e:
            return PurchaseResult(
                success=False, error=f"Failed to fetch post: {e}", error_code="fetch_failed"
            )

        if post is not None:
            # If a prior submission was unresolved, access proves it settled.
            # Account for that spend and remove pending in one durable replace.
            pending = self._pending_payments.get(slug)
            if pending is not None:
                amount = self._parse_decimal(pending.get("amount"))
                pending_asset = str(pending.get("asset") or "")
                try:
                    decimals = int(pending.get("decimals", 6))
                except (TypeError, ValueError):
                    decimals = -1
                if amount is None or amount <= 0 or not pending_asset or decimals < 0:
                    self._payment_journal_corrupt = True
                    return PurchaseResult(
                        success=False,
                        error="Pending payment accounting metadata is invalid.",
                        error_code="payment_journal_unreadable",
                    )
                tx_id = str(pending.get("tx_id") or "") or None
                receipt_token = self.get_receipt_token(slug)
                if not receipt_token and not self.api_token:
                    return PurchaseResult(
                        success=True,
                        post=post,
                        tx_id=tx_id,
                        amount_paid=Decimal("0"),
                        asset=pending_asset,
                    )
                try:
                    self._finalize_post_purchase(
                        slug=slug,
                        post=post,
                        amount=amount,
                        asset=pending_asset,
                        tx_id=tx_id,
                        decimals=decimals,
                        access_token=receipt_token,
                    )
                except PaymentJournalError:
                    return PurchaseResult(
                        success=False,
                        post=post,
                        tx_id=tx_id,
                        error="Access was recovered, but local payment state could not be committed.",
                        error_code="payment_journal_commit_failed",
                    )
                return PurchaseResult(
                    success=True,
                    post=post,
                    tx_id=tx_id,
                    amount_paid=amount,
                    asset=pending_asset,
                )
            return PurchaseResult(
                success=True,
                post=post,
                amount_paid=Decimal("0"),
            )

        # Re-submit the exact durable signed transaction. Only proof that it can
        # never move money lets go of this recovery anchor.
        try:
            self._release_lapsed_payments()
        except PaymentJournalError:
            return PurchaseResult(
                success=False,
                error="Could not commit local payment recovery state.",
                error_code="payment_journal_commit_failed",
            )
        pending = self._pending_payments.get(slug)
        if pending is not None:
            return self._replay_pending_post_payment(slug, pending)

        try:
            requirements = self.check_price(slug, asset=asset)
        except requests.RequestException as e:
            return PurchaseResult(
                success=False,
                error=f"Failed to check price: {e}",
                error_code="price_check_failed",
            )

        if requirements is None:
            return PurchaseResult(
                success=False, error="Post not found or not premium", error_code="not_premium"
            )

        price_amount = self.payment_amount_decimal(requirements)
        cap_error = self._validate_purchase_cap(price_amount, requirements.asset, max_price)
        if cap_error:
            code, message = cap_error
            return PurchaseResult(success=False, error=message, error_code=code)

        # Sanity-check the server's payTo/decimals before signing. Runs after the cap gate so
        # a "no cap set" refusal keeps its message, but always before the wallet signs — a
        # spoofed decimals (which can shrink the display-unit cap comparison above) or a bad
        # payTo is caught here, before any funds move.
        req_error = self._validate_requirements(requirements)
        if req_error:
            code, message = req_error
            return PurchaseResult(success=False, error=message, error_code=code)

        if not confirm:
            return PurchaseResult(
                success=False,
                error=f"Confirmation required. Price: {price_amount} {requirements.asset}",
                error_code="confirmation_required",
            )

        balance_error = self._check_wallet_balances(requirements)
        if balance_error:
            code, message = balance_error
            return PurchaseResult(success=False, error=message, error_code=code)

        if self.protocol_version == "avm_v2":
            payment_header_value = self.wallet.create_v2_payment_signature_header(
                receiver=requirements.pay_to,
                amount_microalgos=requirements.max_amount_required,
                asset_id=requirements.asset_id,
                asset=requirements.asset,
                resource_binding=requirements.extra.get("resourceBinding"),
                resource_url=requirements.resource,
            )
            payment_header_name = "PAYMENT-SIGNATURE"
        else:
            payment_header_value = self.wallet.create_x_payment_header(
                receiver=requirements.pay_to,
                amount_microalgos=requirements.max_amount_required,
                asset_id=requirements.asset_id,
                asset=requirements.asset,
                resource_binding=requirements.extra.get("resourceBinding"),
            )
            payment_header_name = "X-Payment"

        if not payment_header_value:
            return PurchaseResult(
                success=False,
                error="Failed to create payment transaction",
                error_code="payment_creation_failed",
            )

        # Anchor the signed transaction's id BEFORE the wire call. If the
        # response is lost after the server settles, this record (persisted
        # to disk) is what stops a retry from paying a second time.
        signed_tx_id = getattr(payment_header_value, "tx_id", None)
        recovery_idempotency_key = f"plumaden-mcp-{uuid.uuid4()}"
        try:
            self._record_pending_payment(
                slug,
                signed_tx_id,
                price_amount,
                requirements.asset,
                decimals=requirements.decimals,
                payment_header_name=payment_header_name,
                payment_header_value=str(payment_header_value),
                idempotency_key=recovery_idempotency_key,
            )
        except PaymentJournalError:
            return PurchaseResult(
                success=False,
                error=(
                    "Payment was signed but not submitted because its durable recovery "
                    "record could not be committed."
                ),
                error_code="payment_journal_commit_failed",
                tx_id=signed_tx_id,
            )

        try:
            response = self._request(
                "GET",
                f"posts/{self._seg(slug)}/",
                headers={
                    payment_header_name: str(payment_header_value),
                    "Idempotency-Key": recovery_idempotency_key,
                },
                params={"asset": requirements.asset},
            )
        except requests.RequestException as e:
            # Keep the pending record: the payment may have reached the server
            # even though the response never reached us.
            tx_ref = signed_tx_id or "unknown"
            return PurchaseResult(
                success=False,
                error=(
                    f"Failed to submit payment request: {e}. The signed payment "
                    f"(tx {tx_ref}) may still have reached the server — not "
                    "re-paying automatically. Retry reading the post shortly."
                ),
                error_code="payment_submit_uncertain",
                tx_id=signed_tx_id,
            )

        return self._handle_post_payment_response(
            slug=slug,
            response=response,
            amount=price_amount,
            asset=requirements.asset,
            decimals=requirements.decimals,
            signed_tx_id=signed_tx_id,
        )

    # -------------------------------------------------------------------------
    # Intent-Based Payment Flow (QR fallback when no wallet configured)
    # -------------------------------------------------------------------------

    def create_unlock_intent(
        self,
        post_id: int,
        asset: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Create a payment intent for manual payment (QR code / wallet app).

        Used when the MCP server has no wallet configured and the user
        needs to pay manually from their own wallet app (Pera, Defly, etc.).

        Args:
            post_id: The post ID to unlock
            asset: Optional asset symbol to pay with

        Returns:
            Dict with intent_id, qr_image, payment_info, expires_at, etc.
            None on failure.
        """
        body: dict[str, Any] = {}
        if asset:
            body["asset"] = asset

        try:
            idempotency_key = self._manual_checkout_key(post_id, asset)
            response = self._request(
                "POST",
                f"posts/{self._seg(post_id)}/unlock-intent/",
                json=body,
                headers={"Idempotency-Key": idempotency_key},
            )
            if response.status_code in (200, 201):
                data = response.json()
                intent_id = data.get("intent_id")
                intent_token = data.get("intent_access_token")
                if intent_id and intent_token:
                    try:
                        self.set_intent_token(str(intent_id), str(intent_token))
                    except PaymentJournalError:
                        logger.error("Failed to persist payment-intent access token")
                        return None
                return data

            try:
                error_data = response.json()
                logger.warning(
                    "Failed to create unlock intent: %s",
                    error_data.get("error", response.status_code),
                )
            except (ValueError, KeyError):
                logger.warning("Failed to create unlock intent: HTTP %s", response.status_code)
            return None
        except PaymentJournalError:
            logger.error("Manual checkout blocked: payment journal is unavailable")
            return None
        except requests.RequestException:
            logger.exception("Request failed: create_unlock_intent")
            return None

    def _store_access_token_from_intent_data(self, data: dict[str, Any] | None) -> None:
        """Persist anonymous post access tokens returned by payment-intent APIs."""
        if not data:
            return
        slug = data.get("post_slug")
        access_token = data.get("access_token")
        if slug and access_token:
            self.set_receipt_token(str(slug), str(access_token))

    def check_intent_status(self, intent_id: str) -> dict[str, Any] | None:
        """
        Poll a payment intent's status.

        Args:
            intent_id: The payment intent UUID

        Returns:
            Dict with intent_id, status, is_expired, paid_at.
            None on failure.
        """
        try:
            headers: dict[str, str] = {}
            intent_token = self.get_intent_token(intent_id)
            if intent_token:
                headers["X-Payment-Intent-Token"] = intent_token

            response = self._request(
                "GET",
                f"payment-intents/{self._seg(intent_id)}/",
                headers=headers or None,
            )
            response.raise_for_status()
            data = response.json()
            self._store_access_token_from_intent_data(data)
            self._reconcile_intent_payment(intent_id, data)
            return data
        except requests.RequestException:
            logger.exception("check_intent_status failed: %s", intent_id)
            return None

    def trigger_intent_verification(self, intent_id: str) -> dict[str, Any] | None:
        """
        Trigger immediate on-chain verification for a pending intent.

        Useful to speed up confirmation instead of waiting for the
        background Celery polling task.

        Args:
            intent_id: The payment intent UUID

        Returns:
            Dict with intent_id, status, verification_outcome.
            None on failure.
        """
        try:
            headers: dict[str, str] = {}
            intent_token = self.get_intent_token(intent_id)
            if intent_token:
                headers["X-Payment-Intent-Token"] = intent_token

            response = self._request(
                "POST",
                f"payment-intents/{self._seg(intent_id)}/verify/",
                headers=headers or None,
            )
            if response.status_code == 429:
                try:
                    data = response.json()
                    retry_after = data.get("retry_after", 60)
                except (ValueError, KeyError):
                    retry_after = 60
                return {
                    "intent_id": intent_id,
                    "status": "rate_limited",
                    "retry_after": retry_after,
                }
            response.raise_for_status()
            data = response.json()
            self._store_access_token_from_intent_data(data)
            self._reconcile_intent_payment(intent_id, data)
            return data
        except requests.RequestException:
            logger.exception("trigger_intent_verification failed: %s", intent_id)
            return None

    # -------------------------------------------------------------------------
    # Post Creation
    # -------------------------------------------------------------------------

    def create_post(
        self,
        title: str,
        content_markdown: str | None = None,
        content_html: str | None = None,
        tags: list[str] | None = None,
        is_premium: bool = False,
        premium_amount: Decimal | None = None,
        premium_asset: str | None = None,
        status: str = "draft",
        post_type: str = "article",
        canonical_url: str | None = None,
        published_at: str | None = None,
        suppress_notifications: bool | None = None,
    ) -> dict[str, Any] | None:
        """
        Create a new post via the API.

        Requires authentication (PLUMADEN_API_TOKEN must be set).

        Args:
            title: Post title (empty for notes)
            content_markdown: Post body as markdown (preferred)
            content_html: Post body as HTML (alternative)
            tags: Optional list of tag names
            is_premium: Whether this is a premium/paid post
            premium_amount: Price (required if is_premium)
            premium_asset: Asset symbol for price (default ALGO)
            status: 'draft' or 'published' (default 'draft'; imports pass 'published' with published_at)
            post_type: 'article' (default) or 'note' (short-form, titleless,
                max 500 chars)
            canonical_url: Original URL for imported / dual-published content
            published_at: ISO 8601 original publication date. Create-only, and
                only honored when status='published'.
            suppress_notifications: Skip the subscriber email. None leaves the
                choice to the server, which stays quiet for backdated imports.

        Returns:
            Dict with created post data, or None on failure.
        """
        if not self.api_token:
            logger.error("Cannot create post: no API token configured")
            return None

        body: dict[str, Any] = {
            "title": title,
            "status": status,
            "post_type": post_type,
        }

        if canonical_url:
            body["canonical_url"] = canonical_url
        if published_at:
            body["published_at"] = published_at
        if suppress_notifications is not None:
            body["suppress_notifications"] = suppress_notifications

        if content_markdown:
            body["content_markdown"] = content_markdown
        elif content_html:
            body["content_html_input"] = content_html
        else:
            logger.error("Cannot create post: no content provided")
            return None

        if tags:
            body["tags"] = tags

        if is_premium:
            body["is_premium"] = True
            if premium_amount is not None:
                body["premium_amount"] = str(premium_amount)
            if premium_asset:
                body["premium_asset"] = premium_asset

        try:
            response = self._request("POST", "posts/", json=body)
            if response.status_code in (200, 201):
                return response.json()

            try:
                error_data = response.json()
                logger.warning("Failed to create post: %s", error_data)
                return {"error": error_data}
            except (ValueError, KeyError):
                logger.warning("Failed to create post: HTTP %s", response.status_code)
                return {"error": f"HTTP {response.status_code}"}
        except requests.RequestException:
            logger.exception("Request failed: create_post")
            return None

    # -------------------------------------------------------------------------
    # Image Uploads
    # -------------------------------------------------------------------------

    def upload_image(
        self,
        data: bytes,
        filename: str,
        content_type: str,
    ) -> dict[str, Any] | None:
        """
        Upload an image and return ``{"url": ...}`` for embedding in markdown.

        Posts multipart to ``/api/uploads/images/``, the same endpoint the web
        editor uses, so both paths share magic-byte validation and PostAsset
        bookkeeping. Requires an API token with the ``publish`` scope.

        Args:
            data: Raw image bytes.
            filename: Name to store the asset under.
            content_type: One of IMAGE_UPLOAD_ALLOWED_TYPES.

        Returns:
            ``{"url": ...}`` on success, ``{"error": ...}`` on a rejected
            upload, or None if the request could not be made at all.
        """
        if not self.api_token:
            return {"error": "API token required to upload images"}
        if not data:
            return {"error": "Image data is empty"}
        if len(data) > IMAGE_UPLOAD_MAX_BYTES:
            return {
                "error": (
                    f"Image is {len(data)} bytes; the limit is "
                    f"{IMAGE_UPLOAD_MAX_BYTES} bytes (5 MB)"
                )
            }
        if content_type not in IMAGE_UPLOAD_ALLOWED_TYPES:
            return {
                "error": (
                    f"Unsupported image type '{content_type}'. "
                    f"Allowed: {', '.join(IMAGE_UPLOAD_ALLOWED_TYPES)}"
                )
            }

        try:
            response = self._request(
                "POST",
                # base_url points at the versioned API root (.../api/v1/), but the
                # shared upload endpoint sits one level up at /api/uploads/images/.
                "../uploads/images/",
                files={"image": (filename, data, content_type)},
                # The session pins Content-Type to application/json; requests only
                # fills in the multipart boundary when the header is absent, so it
                # has to be dropped for this one call (None removes it).
                headers={"Content-Type": None},
            )
            if response.status_code in (200, 201):
                return response.json()
            try:
                payload = response.json()
            except (ValueError, KeyError):
                return {"error": f"HTTP {response.status_code}"}
            return {"error": payload.get("error") or payload.get("detail") or payload}
        except requests.RequestException:
            logger.exception("upload_image failed: %s", filename)
            return None

    # -------------------------------------------------------------------------
    # Post Management
    # -------------------------------------------------------------------------

    def update_post(self, slug: str, **fields: Any) -> dict[str, Any] | None:
        """Update an existing post (partial update). Requires API token."""
        if not self.api_token:
            return {"error": "API token required to edit posts"}
        slug = self.resolve_post_slug(slug)
        body: dict[str, Any] = {}
        for key in (
            "title",
            "content_markdown",
            "content_html_input",
            "tags",
            "is_premium",
            "premium_amount",
            "premium_asset",
            "status",
            "canonical_url",
            "suppress_notifications",
        ):
            if key in fields and fields[key] is not None:
                val = fields[key]
                body[key] = str(val) if key == "premium_amount" else val
        if not body:
            return {"error": "No fields to update"}
        try:
            response = self._request("PATCH", f"posts/{self._seg(slug)}/", json=body)
            if response.status_code in (200, 201):
                return response.json()
            try:
                return {"error": response.json()}
            except (ValueError, KeyError):
                return {"error": f"HTTP {response.status_code}"}
        except requests.RequestException:
            logger.exception("update_post failed: %s", slug)
            return None

    def delete_post(self, slug: str) -> dict[str, Any] | None:
        """Delete a post. Requires API token."""
        if not self.api_token:
            return {"error": "API token required to delete posts"}
        slug = self.resolve_post_slug(slug)
        try:
            response = self._request("DELETE", f"posts/{self._seg(slug)}/")
            if response.status_code == 204:
                return {"deleted": True, "slug": slug}
            if response.status_code == 200:
                return {"deleted": True, "slug": slug}
            try:
                return {"error": response.json()}
            except (ValueError, KeyError):
                return {"error": f"HTTP {response.status_code}"}
        except requests.RequestException:
            logger.exception("delete_post failed: %s", slug)
            return None

    def list_my_posts(
        self,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        post_type: str | None = None,
    ) -> dict[str, Any] | None:
        """List the authenticated user's own posts (including drafts)."""
        if not self.api_token:
            return {"error": "API token required"}
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if status and status != "all":
            params["status"] = status
        if post_type:
            params["post_type"] = post_type
        return self.api_get("posts/my_posts/", params=params)

    # -------------------------------------------------------------------------
    # Author Profiles (cached)
    # -------------------------------------------------------------------------

    def get_author_profile(self, handle: str) -> dict[str, Any] | None:
        """Get author trust signals with in-memory caching."""
        now = time.time()
        cached = self._author_cache.get(handle)
        if cached is not None:
            data, expiry = cached
            if expiry > now:
                return data

        user_data = self.get_user(handle)
        if user_data is None:
            return None

        trust = {
            "handle": handle,
            "display_name": user_data.get("display_name", ""),
            "is_verified": user_data.get("is_verified", False),
            "post_count": user_data.get("post_count", 0),
            "follower_count": user_data.get("follower_count", 0),
            "following_count": user_data.get("following_count", 0),
            "date_joined": user_data.get("date_joined"),
            "avg_rating": user_data.get("avg_rating"),
            "rating_count": user_data.get("rating_count", 0),
        }
        self._author_cache[handle] = (trust, now + DEFAULT_AUTHOR_CACHE_TTL_SECONDS)
        return trust

    # -------------------------------------------------------------------------
    # Tribes
    # -------------------------------------------------------------------------

    def list_tribes(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
    ) -> dict[str, Any] | None:
        """List tribes with optional search."""
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if search:
            params["search"] = search
        return self.api_get("tribes/", params=params)

    def get_tribe(self, slug: str) -> dict[str, Any] | None:
        """Get tribe detail by slug."""
        return self.api_get(f"tribes/{self._seg(slug)}/")

    def get_tribe_posts(
        self,
        slug: str,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any] | None:
        """Get posts published to a tribe."""
        return self.api_get(
            f"tribes/{self._seg(slug)}/posts/", params={"page": page, "page_size": page_size}
        )

    def join_tribe(self, slug: str) -> dict[str, Any] | None:
        """Join a tribe (requires API token)."""
        if not self.api_token:
            return {"error": "API token required to join tribes"}
        try:
            response = self._request("POST", f"tribes/{self._seg(slug)}/join/")
            if response.status_code in (200, 201, 202):
                return response.json()
            try:
                return {"error": response.json()}
            except (ValueError, KeyError):
                return {"error": f"HTTP {response.status_code}"}
        except requests.RequestException:
            logger.exception("join_tribe failed: %s", slug)
            return None

    def create_tribe_subscription_intent(
        self,
        slug: str,
        asset: str | None = None,
    ) -> dict[str, Any] | None:
        """Create or reuse a Tribe subscription payment intent."""
        if not self.api_token:
            return {"error": "API token required to subscribe to tribes"}
        body = {"asset": asset} if asset else {}
        try:
            response = self._request("POST", f"tribes/{self._seg(slug)}/subscribe/", json=body)
            data = response.json()
            if response.status_code == 201:
                intent_id = data.get("intent_id")
                intent_token = data.get("intent_access_token")
                if intent_id and intent_token:
                    self.set_intent_token(str(intent_id), str(intent_token))
                return data
            return {"error": data.get("error", data), "status_code": response.status_code}
        except (requests.RequestException, ValueError):
            logger.exception("create_tribe_subscription_intent failed: %s", slug)
            return None

    def pay_tribe_subscription_intent(
        self,
        slug: str,
        intent_data: dict[str, Any],
        *,
        max_price: Decimal | None = None,
    ) -> dict[str, Any]:
        """Serialize Tribe auto-pay from cap check through reconciliation."""
        with self._state_lock:
            return self._pay_tribe_subscription_intent_locked(
                slug,
                intent_data,
                max_price=max_price,
            )

    def _pay_tribe_subscription_intent_locked(
        self,
        slug: str,
        intent_data: dict[str, Any],
        *,
        max_price: Decimal | None = None,
    ) -> dict[str, Any]:
        """Sign and submit one Tribe intent while ``_state_lock`` is held."""
        if self.wallet is None or not self.wallet.is_loaded:
            return {"success": False, "error_code": "wallet_not_configured"}

        payment_info = intent_data.get("payment_info") or {}
        asset = str(payment_info.get("asset") or intent_data.get("selected_asset") or "")
        amount = self._parse_decimal(
            payment_info.get("amount") or intent_data.get("selected_amount")
        )
        intent_id = str(intent_data.get("intent_id") or "")
        pending_key = f"tribe:{slug}"
        if not asset or amount is None or amount <= 0 or not intent_id:
            return {"success": False, "error_code": "invalid_intent"}

        completed = self._recorded_purchase_for_intent(intent_id)
        if completed is not None:
            return {
                "success": True,
                "intent_id": intent_id,
                "tx_id": completed.get("tx_id"),
                "status": "already_paid",
                "amount": str(amount),
                "asset": asset,
            }

        pending_record = self._pending_payments.get(pending_key)
        if pending_record is not None:
            age = time.time() - float(pending_record.get("timestamp", 0))
            # Intent submissions remain spend-reserved until a status poll
            # proves a paid or terminal-unpaid result. Indexer lag can exceed
            # the generic post-payment TTL, and aging the record out would
            # silently reopen the wallet budget after real funds moved.
            if pending_record.get("intent_id") or age < LEGACY_PENDING_RECORD_TTL_SECONDS:
                return {
                    "success": False,
                    "error_code": "pending_payment_unresolved",
                    "tx_id": pending_record.get("tx_id"),
                }
            self._clear_pending_payment(pending_key)

        cap_error = self._validate_purchase_cap(amount, asset, max_price)
        if cap_error:
            code, message = cap_error
            return {"success": False, "error_code": code, "error": message}

        server_network = payment_info.get("network")
        if _normalize_algorand_network(server_network) not in {"mainnet", "testnet"}:
            return {"success": False, "error_code": "invalid_intent_network"}
        registry = known_assets_for(str(server_network))
        known_asset = registry.get(asset)
        if known_asset is None:
            return {"success": False, "error_code": "unknown_asset"}
        expected_asset_id, decimals = known_asset
        try:
            raw_base_units = payment_info.get("micro_amount")
            if raw_base_units is None:
                return {"success": False, "error_code": "invalid_intent"}
            base_units = int(raw_base_units)
            asset_id = payment_info.get("asset_id")
        except (TypeError, ValueError):
            return {"success": False, "error_code": "invalid_intent"}
        if asset_id != expected_asset_id or base_units != int(amount * (Decimal(10) ** decimals)):
            return {"success": False, "error_code": "asset_metadata_mismatch"}

        requirements = PaymentRequirements(
            scheme="algorand",
            network=str(server_network),
            max_amount_required=base_units,
            asset=asset,
            pay_to=str(payment_info.get("address") or ""),
            resource=self._url(f"tribes/{self._seg(slug)}/subscribe/"),
            description=f"Subscription to Tribe {slug}",
            decimals=decimals,
            asset_id=asset_id,
        )
        requirement_error = self._validate_requirements(requirements)
        if requirement_error:
            code, message = requirement_error
            return {"success": False, "error_code": code, "error": message}
        balance_error = self._check_wallet_balances(requirements)
        if balance_error:
            code, message = balance_error
            return {"success": False, "error_code": code, "error": message}

        signed = self.wallet.create_payment_transaction(
            receiver=requirements.pay_to,
            amount_microalgos=base_units,
            asset_id=asset_id,
            note=str(payment_info.get("memo_plain") or "").encode(),
        )
        if not signed.success or not signed.signed_txn_base64:
            return {
                "success": False,
                "error_code": "payment_creation_failed",
                "error": signed.error,
            }

        self._record_pending_payment(
            pending_key,
            signed.tx_id,
            amount,
            asset,
            intent_id=intent_id,
            decimals=decimals,
        )
        submitted = self.wallet.submit_signed_transaction(signed.signed_txn_base64)
        if not submitted.success:
            return {
                "success": False,
                "error_code": "payment_submit_uncertain",
                "error": submitted.error,
                "tx_id": signed.tx_id,
            }

        verification = self.trigger_intent_verification(intent_id)
        verified_status = (verification or {}).get("status")
        # trigger_intent_verification performs this reconciliation itself, but
        # keep the explicit call for injected/custom pollers and as an
        # idempotent crash-recovery boundary.
        self._reconcile_intent_payment(intent_id, verification)
        return {
            "success": True,
            "intent_id": intent_id,
            "tx_id": submitted.tx_id or signed.tx_id,
            "status": verified_status or "submitted",
            "amount": str(amount),
            "asset": asset,
        }

    # -------------------------------------------------------------------------
    # Ratings
    # -------------------------------------------------------------------------

    def rate_post(
        self,
        slug: str,
        rating: int,
        feedback: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Rate a post (1-5). Anonymous agents should provide agent_id."""
        slug = self.resolve_post_slug(slug)
        body: dict[str, Any] = {"rating": rating}
        if feedback:
            body["feedback"] = feedback
        if agent_id:
            body["agent_id"] = agent_id
        receipt_token = self.get_receipt_token(slug)
        if receipt_token:
            body["receipt_token"] = receipt_token
        try:
            response = self._request("POST", f"posts/{self._seg(slug)}/rate/", json=body)
            if response.status_code in (200, 201):
                return response.json()
            try:
                return {"error": response.json()}
            except (ValueError, KeyError):
                return {"error": f"HTTP {response.status_code}"}
        except requests.RequestException:
            logger.exception("rate_post failed: %s", slug)
            return None

    # -------------------------------------------------------------------------
    # Comments
    # -------------------------------------------------------------------------

    def list_comments(
        self,
        post_id: int,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any] | None:
        """List comments on a post."""
        return self.api_get(
            "comments/",
            params={"post": str(post_id), "page": str(page), "page_size": str(page_size)},
        )

    def get_comment_tree_page(
        self,
        post_id: int,
        *,
        sort: str | None = None,
        cursor: str | None = None,
        parent_id: int | None = None,
    ) -> dict[str, Any] | None:
        """One page of a post's threaded comments, or of one comment's replies.

        Returns ``{"comments": [...], "next_cursor": str | None}``. Pass
        ``next_cursor`` back as ``cursor`` for the next page. Each comment holds
        at most a few ``replies``; when it has more, page them with
        ``parent_id=<its id>, cursor=<its replies_cursor>``. ``sort`` (oldest,
        newest, top) applies to top-level comments only.
        """
        params = {"parent": str(parent_id)} if parent_id else {"post": str(post_id)}
        if sort and not parent_id:
            params["sort"] = sort
        if cursor:
            params["after"] = cursor
        try:
            resp = self._request("GET", "comments/tree/", params=params)
            resp.raise_for_status()
            return {"comments": resp.json(), "next_cursor": resp.headers.get("X-Next-Cursor")}
        except (requests.RequestException, ValueError):
            logger.exception("get_comment_tree_page failed: post %s parent %s", post_id, parent_id)
            return None

    def get_comment_tree(
        self, post_id: int, *, sort: str | None = None, cursor: str | None = None
    ) -> list[dict[str, Any]] | None:
        """Get one page of a post's threaded comments (see ``get_comment_tree_page``)."""
        page = self.get_comment_tree_page(post_id, sort=sort, cursor=cursor)
        return None if page is None else page["comments"]

    def create_comment(
        self,
        post_id: int,
        body: str,
        parent_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Create a comment on a post (requires API token)."""
        if not self.api_token:
            return {"error": "API token required to comment"}
        payload: dict[str, Any] = {"post": post_id, "body": body}
        if parent_id is not None:
            payload["parent"] = parent_id
        try:
            response = self._request("POST", "comments/", json=payload)
            if response.status_code in (200, 201):
                return response.json()
            try:
                return {"error": response.json()}
            except (ValueError, KeyError):
                return {"error": f"HTTP {response.status_code}"}
        except requests.RequestException:
            logger.exception("create_comment failed")
            return None

    # -------------------------------------------------------------------------
    # Follows
    # -------------------------------------------------------------------------

    def get_user(self, handle: str) -> dict[str, Any] | None:
        """Get user profile by handle."""
        return self.api_get(f"users/{self._seg(handle)}/")

    def follow_user(self, handle: str) -> dict[str, Any] | None:
        """Follow a user (requires API token)."""
        if not self.api_token:
            return {"error": "API token required to follow users"}
        try:
            response = self._request("POST", f"users/{self._seg(handle)}/follow/")
            if response.status_code in (200, 201):
                return response.json()
            try:
                return {"error": response.json()}
            except (ValueError, KeyError):
                return {"error": f"HTTP {response.status_code}"}
        except requests.RequestException:
            logger.exception("follow_user failed: %s", handle)
            return None

    def unfollow_user(self, handle: str) -> dict[str, Any] | None:
        """Unfollow a user (requires API token)."""
        if not self.api_token:
            return {"error": "API token required to unfollow users"}
        try:
            response = self._request("POST", f"users/{self._seg(handle)}/unfollow/")
            if response.status_code in (200, 201):
                return response.json()
            try:
                return {"error": response.json()}
            except (ValueError, KeyError):
                return {"error": f"HTTP {response.status_code}"}
        except requests.RequestException:
            logger.exception("unfollow_user failed: %s", handle)
            return None

    # -------------------------------------------------------------------------
    # Wallet & Status
    # -------------------------------------------------------------------------

    def get_wallet_info(self) -> dict[str, Any] | None:
        """
        Get wallet information including session spending.

        Returns:
            Dict with address, balance, and session spending info, or None if no wallet
        """
        if not self.wallet or not self.wallet.is_loaded:
            return None

        try:
            info = self.wallet.get_balance()
            spending = self.get_session_spending()
            cache_stats = self.get_cache_stats()

            return {
                "address": info.address,
                "balance": float(info.balance),
                "balance_microalgos": info.balance_microalgos,
                "network": self.wallet.network,
                "max_auto_pay": (
                    {asset: float(cap) for asset, cap in self.max_auto_pay_by_asset.items()}
                    if self.max_auto_pay_by_asset is not None
                    else None
                ),
                "max_session_spend": (
                    {asset: float(cap) for asset, cap in self.max_session_spend_by_asset.items()}
                    if self.max_session_spend_by_asset is not None
                    else None
                ),
                "session_spending": spending,
                "cache": cache_stats,
                "receipts": {
                    "count": len(self._receipt_tokens_by_slug),
                    "slugs": sorted(self._receipt_tokens_by_slug.keys()),
                },
            }
        except Exception as e:
            logger.error("Failed to get wallet info: %s", e)
            return {"error": str(e)}

    def get_status(self) -> dict[str, Any]:
        """Get health/status details for MCP diagnostics."""
        status_data = {
            "base_url": self.base_url,
            "wallet_loaded": bool(self.wallet and self.wallet.is_loaded),
            "has_api_token": bool(self.api_token),
            "request_timeout": self.request_timeout,
            "stored_receipts": len(self._receipt_tokens_by_slug),
            "stored_intents": len(self._intent_tokens_by_id),
            "pending_payments": len(self._pending_payments),
        }
        try:
            response = self._request("GET", "posts/", params={"page": 1, "page_size": 1})
            status_data["api_status_code"] = response.status_code
            status_data["api_reachable"] = response.status_code < 500
        except requests.RequestException as e:
            status_data["api_reachable"] = False
            status_data["api_error"] = str(e)
        return status_data
