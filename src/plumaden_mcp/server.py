"""
Plumaden MCP Server implementation.

This server exposes both dedicated and legacy tools for AI agents to browse,
search, and purchase premium content.
"""

import asyncio
import json
import logging
import os
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
from typing import Any

from mcp.server import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolResult,
    ListResourcesResult,
    ListToolsResult,
    Resource,
    TextContent,
    Tool,
    ToolAnnotations,
)

from .client import (
    IMAGE_EXTENSION_TYPES,
    IMAGE_UPLOAD_ALLOWED_TYPES,
    IMAGE_UPLOAD_MAX_BYTES,
    PaymentRequirements,
    PlumadenClient,
    PostDetail,
    PostSummary,
    check_base_url,
    sniff_image_mime,
)
from .wallet import AlgorandWallet, create_wallet_from_env

logger = logging.getLogger(__name__)


LEGACY_TOOL = "plumaden_x402"
TOOL_LIST = "plumaden_list"
TOOL_READ = "plumaden_read"
TOOL_SEARCH = "plumaden_search"
TOOL_CHECK_PRICE = "plumaden_check_price"
TOOL_PURCHASE = "plumaden_purchase"
TOOL_WALLET_INFO = "plumaden_wallet_info"
TOOL_STATUS = "plumaden_status"
TOOL_CATALOG = "plumaden_catalog"
TOOL_AUTHORS = "plumaden_authors"
TOOL_CHECK_PAYMENT = "plumaden_check_payment"
TOOL_POST = "plumaden_post"
TOOL_TRIBES = "plumaden_tribes"
TOOL_TRIBE = "plumaden_tribe"
TOOL_JOIN_TRIBE = "plumaden_join_tribe"
TOOL_SUBSCRIBE_TRIBE = "plumaden_subscribe_tribe"
TOOL_RATE = "plumaden_rate"
TOOL_COMMENTS = "plumaden_comments"
TOOL_COMMENT = "plumaden_comment"
TOOL_FOLLOW = "plumaden_follow"
TOOL_UNFOLLOW = "plumaden_unfollow"
TOOL_EDIT_POST = "plumaden_edit_post"
TOOL_DELETE_POST = "plumaden_delete_post"
TOOL_MY_POSTS = "plumaden_my_posts"
TOOL_UPLOAD_IMAGE = "plumaden_upload_image"

RESOURCE_PUBLISHING_GUIDE = "plumaden://publishing-guide"

# Fallback used only if the packaged markdown is missing (a broken wheel). Keeps
# the resource handler answering with something true rather than raising.
_PUBLISHING_GUIDE_FALLBACK = (
    "# Publishing to Plumaden\n\n"
    "- content_markdown is the input format; HTML and scripts are stripped.\n"
    "- Teasers are generated automatically — do not hand-write one.\n"
    "- Tags: lowercase, at most 5.\n"
    "- Premium: USDC recommended; a payout address must be configured.\n"
    "- Upload local/private images with plumaden_upload_image first, then\n"
    "  substitute the returned URL into the markdown.\n"
    "- Imports: set published_at (create-only, ISO 8601) and canonical_url, and\n"
    "  pass suppress_notifications=true so a batch does not email subscribers\n"
    "  once per article.\n"
)


def load_publishing_guide() -> str:
    """Return the house-style guide shipped alongside this module."""
    try:
        from importlib.resources import files

        return (
            files("plumaden_mcp")
            .joinpath("resources/publishing_guide.md")
            .read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        logger.warning("Packaged publishing guide missing; serving the summary fallback")
        return _PUBLISHING_GUIDE_FALLBACK


_COMPACT_KEYS = {
    "action",
    "slug",
    "url",
    "post_id",
    "success",
    "ok",
    "error",
    "next_action",
    "next_action_args",
    "next_action_hint",
    "count",
    "has_more",
    "page",
    "requires_payment",
    "price",
    "asset",
    "payment_mode",
    "intent_id",
    "tx_id",
    "amount_paid",
    "balance",
    "status",
    "is_complete",
    "handle",
    "author_trust",
}


def _build_compact(is_error: bool, data: dict[str, Any]) -> dict[str, Any]:
    """Extract a compact machine-readable summary from a full data dict."""
    compact: dict[str, Any] = {"ok": not is_error}
    for key in _COMPACT_KEYS:
        if key in data:
            compact[key] = data[key]
    # Extract slugs list from nested results for discovery tools
    for results_key in ("posts", "results"):
        items = data.get(results_key)
        if isinstance(items, list) and items:
            slugs = [
                p.get("slug") or p.get("handle", "") for p in items[:20] if isinstance(p, dict)
            ]
            if slugs:
                compact["slugs"] = slugs
            break
    return compact


def _result(
    text: str,
    is_error: bool = False,
    data: dict[str, Any] | None = None,
) -> CallToolResult:
    """Build a CallToolResult with embedded JSON for agent-to-agent routing."""
    output = text
    if data is not None:
        compact = _build_compact(is_error, data)
        output += "\n\n---\n```json\n" + json.dumps(compact, default=str) + "\n```"

    # list[Any]: the content union grows with each MCP SDK release, and a list of
    # TextContent is valid under every version this package supports.
    payload: list[Any] = [TextContent(type="text", text=output)]
    kwargs: dict[str, Any] = {"content": payload}
    if data is not None:
        kwargs["structuredContent"] = data

    try:
        return CallToolResult(isError=is_error, **kwargs)
    except TypeError:
        fallback = CallToolResult(content=payload)
        if hasattr(fallback, "isError"):
            fallback.isError = is_error
        if data is not None:
            fallback.structuredContent = data
        return fallback


def _error(text: str, data: dict[str, Any] | None = None) -> CallToolResult:
    """Build an error call result."""
    return _result(text, is_error=True, data=data)


def _to_decimal(value: Any) -> Decimal | None:
    """Parse an optional Decimal from tool args."""
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (ValueError, TypeError, ArithmeticError):
        return None


def _clamp_int(
    value: Any,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    """Parse and clamp integer arguments."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _parse_post_id(value: Any) -> int | None:
    """Parse a positive integer post id, or None if malformed."""
    if isinstance(value, bool):
        return None
    try:
        parsed = int(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _to_bool(value: Any, default: bool = False) -> bool:
    """Parse flexible boolean-like arguments."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _resolve_post_reference(
    client: PlumadenClient,
    arguments: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Resolve a slug or public/API URL into the canonical slug."""
    reference = (arguments.get("slug") or arguments.get("url") or "").strip()
    if not reference:
        return None, None
    try:
        return client.resolve_post_slug(reference), reference
    except ValueError:
        return None, reference


def _short_address(address: str) -> str:
    """Truncate long addresses for readability."""
    if len(address) <= 20:
        return address
    return f"{address[:10]}...{address[-6:]}"


def _decimal_to_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return str(value)


def _post_type_arg(arguments: dict[str, Any]) -> str | None:
    """Validated 'article' / 'note' filter from tool arguments."""
    value = str(arguments.get("post_type") or "").strip().lower()
    return value if value in ("article", "note") else None


def _display_title(
    title: str,
    author_handle: str,
    post_type: str = "article",
    status: str | None = None,
) -> str:
    """Human-readable label for a post that may have no title of its own.

    Only a note is named after its author; an untitled article is a draft in
    progress (or an old untitled row), never somebody's note. ``status`` is
    optional because most read surfaces only ever return published posts.

    Mirrors how Plumaden's own site titles a post, so agents and readers see
    the same title.
    """
    if title:
        return title
    if post_type == "note":
        return f"Note by @{author_handle}"
    return "Untitled draft" if status == "draft" else "Untitled post"


def _post_summary_data(post: PostSummary) -> dict[str, Any]:
    return {
        "id": post.id,
        "slug": post.slug,
        "title": post.title,
        "display_title": _display_title(post.title, post.author_handle, post.post_type),
        "post_type": post.post_type,
        "teaser": _html_to_text(post.teaser),
        "author_handle": post.author_handle,
        "is_premium": post.is_premium,
        "premium_amount": _decimal_to_text(post.premium_amount),
        "premium_asset": post.premium_asset,
        "published_at": post.published_at,
        "view_count": post.view_count,
        "like_count": post.like_count,
    }


def _post_detail_data(post: PostDetail) -> dict[str, Any]:
    return {
        "id": post.id,
        "slug": post.slug,
        "title": post.title,
        "display_title": _display_title(post.title, post.author_handle, post.post_type),
        "post_type": post.post_type,
        "author_handle": post.author_handle,
        "is_premium": post.is_premium,
        "can_view_full": post.can_view_full,
        "premium_amount": _decimal_to_text(post.premium_amount),
        "premium_asset": post.premium_asset,
        "published_at": post.published_at,
        "tags": list(post.tags),
        "view_count": post.view_count,
        "like_count": post.like_count,
        "content_text": post.content_text or _html_to_text(post.content_html or ""),
        "teaser_text": post.teaser_text or _html_to_text(post.teaser_html or ""),
    }


def _payment_requirements_data(requirements: PaymentRequirements) -> dict[str, Any]:
    return {
        "scheme": requirements.scheme,
        "network": requirements.network,
        "max_amount_required": requirements.max_amount_required,
        "asset": requirements.asset,
        "asset_id": requirements.asset_id,
        "decimals": requirements.decimals,
        "price": _decimal_to_text(
            Decimal(requirements.max_amount_required) / (Decimal(10) ** requirements.decimals)
        ),
        "pay_to": requirements.pay_to,
        "resource": requirements.resource,
        "description": requirements.description,
        "extra": requirements.extra,
    }


class _HTMLToTextParser(HTMLParser):
    """Small HTML-to-text parser for tool output formatting."""

    _newline_tags = {
        "br",
        "p",
        "div",
        "section",
        "article",
        "header",
        "footer",
        "ul",
        "ol",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._newline_tags:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._newline_tags:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        text = unescape("".join(self._parts))
        lines = [line.strip() for line in text.splitlines()]

        compact_lines: list[str] = []
        previous_blank = False
        for line in lines:
            if line == "":
                if not previous_blank:
                    compact_lines.append("")
                previous_blank = True
            else:
                compact_lines.append(line)
                previous_blank = False

        return "\n".join(compact_lines).strip()


def _html_to_text(content_html: str) -> str:
    """Convert HTML into plain text with basic structure preservation."""
    try:
        parser = _HTMLToTextParser()
        parser.feed(content_html or "")
        parser.close()
        return parser.get_text()
    except Exception:
        return content_html or ""


DEFAULT_API_URL = "http://localhost:8000/api/v1/"
# The check lives in the client so SDK users get it too; kept here under its
# old name for callers that imported it.
_check_base_url = check_base_url


def create_server(
    base_url: str | None = None,
    api_token: str | None = None,
    wallet: AlgorandWallet | None = None,
    max_auto_pay: Decimal | str | dict[str, Any] | None = None,
    max_session_spend: Decimal | str | dict[str, Any] | None = None,
) -> "Server":
    """
    Create and configure the MCP server.

    Args:
        base_url: Plumaden API URL (or PLUMADEN_API_URL env var)
        api_token: API token (or PLUMADEN_API_TOKEN env var)
        wallet: Algorand wallet (or create from env vars)
        max_auto_pay: Per-purchase auto-pay cap (or PLUMADEN_MAX_AUTO_PAY env
            var). Bare number = ALGO; use "ALGO:10,USDC:25" for per-asset caps.
        max_session_spend: Cumulative session spend budget, same shape
            (or PLUMADEN_MAX_SESSION_SPEND env var).

    Returns:
        Configured MCP Server

    Raises:
        ValueError: if a cap setting is malformed — spend caps fail closed
            rather than silently starting the server uncapped.
    """
    # Load config from environment if not provided
    base_url = base_url or os.environ.get("PLUMADEN_API_URL") or DEFAULT_API_URL
    check_base_url(base_url)
    api_token = api_token or os.environ.get("PLUMADEN_API_TOKEN")

    if max_auto_pay is None:
        max_auto_pay = os.environ.get("PLUMADEN_MAX_AUTO_PAY") or None
    if max_session_spend is None:
        max_session_spend = os.environ.get("PLUMADEN_MAX_SESSION_SPEND") or None
    allow_unknown_assets = _to_bool(os.environ.get("PLUMADEN_ALLOW_UNKNOWN_ASSETS"), default=False)
    # x402 wire flavor for auto-pay: the spec's v2 by default; "legacy" is the escape hatch.
    protocol_version = (os.environ.get("PLUMADEN_X402_PROTOCOL") or "avm_v2").strip().lower()
    if protocol_version not in ("avm_v2", "legacy"):
        raise ValueError(
            f"PLUMADEN_X402_PROTOCOL must be 'avm_v2' or 'legacy', got {protocol_version!r}"
        )

    # Optional payout-address allowlist (comma-separated) — when set, the client refuses to
    # pay a 402 whose payTo is not on the list.
    trusted_payout_addresses = [
        addr.strip()
        for addr in os.environ.get("PLUMADEN_TRUSTED_PAYOUT_ADDRESSES", "").split(",")
        if addr.strip()
    ] or None

    # Create wallet if not provided
    if wallet is None:
        try:
            wallet = create_wallet_from_env()
        except Exception as e:
            logger.warning("Failed to create wallet from env: %s", e)
            wallet = None

    # Create API client
    client = PlumadenClient(
        base_url=base_url,
        wallet=wallet,
        api_token=api_token,
        max_auto_pay=max_auto_pay,
        max_session_spend=max_session_spend,
        allow_unknown_assets=allow_unknown_assets,
        trusted_payout_addresses=trusted_payout_addresses,
        protocol_version=protocol_version,
    )

    # Build capability summary for instructions
    has_wallet = wallet is not None and wallet.is_loaded
    has_token = bool(api_token)
    cap_lines = []
    if has_wallet:
        cap_lines.append(
            "- Wallet is configured. Purchases will be signed and submitted automatically."
        )
        if client.max_auto_pay_by_asset is not None:
            caps_text = ", ".join(
                f"{cap} {asset}" for asset, cap in client.max_auto_pay_by_asset.items()
            )
            cap_lines.append(
                f"- Auto-pay cap per purchase: {caps_text}. A max_price argument "
                "can tighten this cap but never raise it."
            )
        else:
            logger.warning(
                "A wallet is loaded but PLUMADEN_MAX_AUTO_PAY is not set: the agent's own "
                "max_price is the only per-purchase limit. Set PLUMADEN_MAX_AUTO_PAY."
            )
            cap_lines.append(
                "- No operator auto-pay cap is configured: only buy when the user has "
                "stated the most they will pay, and pass that as max_price."
            )
        if client.max_session_spend_by_asset is not None:
            budget_text = ", ".join(
                f"{cap} {asset}" for asset, cap in client.max_session_spend_by_asset.items()
            )
            cap_lines.append(f"- Session spend budget: {budget_text}.")
    else:
        cap_lines.append(
            "- No wallet configured. Purchases will return a QR code for "
            "the user to pay manually from their Algorand wallet (Pera, Defly, etc.)."
        )
    if has_token:
        cap_lines.append(
            "- API token is set. You can create, edit, and delete posts, "
            "comment, follow authors, and join tribes."
        )

    server_instructions = (
        "You are connected to Plumaden, a content marketplace with Algorand payments.\n"
        "\n"
        "Current capabilities:\n" + "\n".join(cap_lines) + "\n"
        "\n"
        "Routing:\n"
        "- Every tool response ends with a machine-readable JSON block. Use it for\n"
        "  routing decisions (next_action, slugs, post_id, balance) instead of parsing prose.\n"
        "\n"
        "Workflow guidelines:\n"
        "- Use plumaden_search or plumaden_catalog to find content first.\n"
        "- Use plumaden_check_price before plumaden_purchase to confirm the price.\n"
        "- If plumaden_purchase returns payment_mode: manual_qr, present payment\n"
        "  details and call plumaden_check_payment after the user pays.\n"
        "- After purchase or payment confirmation, call plumaden_read to fetch content.\n"
        "- plumaden_read includes author trust signals (ratings, post count, followers).\n"
        "  Use these to evaluate content quality before purchasing.\n"
        "- After reading content, rate it with plumaden_rate (1-5 stars).\n"
        "- Do not retry purchases that fail due to price exceeding the cap.\n"
        "- Use plumaden_my_posts to see your published content, plumaden_edit_post\n"
        "  (status='delisted' takes a post off sale; buyers keep it) to manage posts.\n"
        "- plumaden_delete_post is permanent and removes buyers' access: confirm\n"
        "  with the user first, and prefer delisting a post that has sold.\n"
    )

    # Create MCP server
    from . import __version__

    server = Server(
        "plumaden-x402",
        version=__version__,
        instructions=server_instructions,
    )

    # ----- Tool definitions split by capability -----

    # Tools available to all agents (no auth required)
    read_tools = [
        # ----- Discovery -----
        Tool(
            name=TOOL_LIST,
            description=(
                "List the most recent published posts in reverse chronological order. "
                "Use this for a general feed view. For filtered or sorted browsing, "
                "use plumaden_catalog instead."
            ),
            annotations=ToolAnnotations(
                title="List posts",
                readOnlyHint=True,
                idempotentHint=True,
                openWorldHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                    "post_type": {
                        "type": "string",
                        "enum": ["article", "note"],
                        "description": (
                            "Only long-form articles, or only short notes. "
                            "Notes have no title — results carry display_title."
                        ),
                    },
                },
            },
        ),
        Tool(
            name=TOOL_READ,
            description=(
                "Read the full content of a specific post by its slug or URL. "
                "Returns content and author trust signals if accessible. "
                "If the post is premium and unpurchased, returns price info — use "
                "plumaden_check_price or plumaden_purchase as a next step."
            ),
            annotations=ToolAnnotations(title="Read post", readOnlyHint=True, idempotentHint=True),
            inputSchema={
                "type": "object",
                "properties": {"slug": {"type": "string"}, "url": {"type": "string"}},
            },
        ),
        Tool(
            name=TOOL_SEARCH,
            description=(
                "Search posts by keyword or natural language query. "
                "Supports semantic (AI embedding) search for meaning-based matches "
                "and keyword search for exact matches. Use this when the user is "
                "looking for specific topics. Use plumaden_catalog for browsing by "
                "category, price, or rating."
            ),
            annotations=ToolAnnotations(
                title="Search content",
                readOnlyHint=True,
                idempotentHint=True,
                openWorldHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "semantic": {"type": "boolean", "default": True},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                    "slop": {
                        "type": "string",
                        "enum": ["strict", "medium", "low"],
                        "description": "AI quality filter: 'strict' (<=0.3), 'medium' (<=0.6), 'low' (<=0.85).",
                    },
                    "country": {"type": "string", "description": "2-letter country code"},
                    "post_type": {
                        "type": "string",
                        "enum": ["article", "note"],
                        "description": "Only long-form articles, or only short notes.",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name=TOOL_CATALOG,
            description=(
                "Browse the content marketplace with filters for category, tag, "
                "price range, minimum rating, and author. Use this for structured "
                "browsing and discovery. For free-text search, use plumaden_search."
            ),
            annotations=ToolAnnotations(
                title="Browse catalog",
                readOnlyHint=True,
                idempotentHint=True,
                openWorldHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "category": {"type": "string", "description": "Filter by category slug"},
                    "tag": {"type": "string", "description": "Filter by tag slug"},
                    "post_type": {
                        "type": "string",
                        "enum": ["article", "note"],
                        "description": (
                            "Only long-form articles, or only short notes. "
                            "Notes are never premium and have no title."
                        ),
                    },
                    "price": {
                        "type": "string",
                        "description": (
                            "'free', 'premium', or a max price in USD (e.g. '5.00'). "
                            "Each post's price is converted to USD at current rates "
                            "(returned as price_usd) before comparing."
                        ),
                    },
                    "min_rating": {
                        "type": "number",
                        "description": "Minimum average rating (e.g. 3.5)",
                    },
                    "author": {"type": "string", "description": "Filter by author handle"},
                    "slop": {
                        "type": "string",
                        "enum": ["strict", "medium", "low"],
                        "description": "AI-generated content quality filter. 'strict' (score <=0.3), 'medium' (<=0.6), 'low' (<=0.85).",
                    },
                    "country": {
                        "type": "string",
                        "description": "2-letter country code (e.g. 'US', 'GB')",
                    },
                    "sort": {
                        "type": "string",
                        "enum": ["newest", "popular", "top_rated", "price_low", "price_high"],
                        "default": "newest",
                    },
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                },
            },
        ),
        Tool(
            name=TOOL_AUTHORS,
            description=(
                "Browse the author reputation directory. Shows post counts, "
                "average ratings, view totals, and top topics for each author. "
                "Use plumaden_follow to track authors you find interesting."
            ),
            annotations=ToolAnnotations(
                title="Browse authors",
                readOnlyHint=True,
                idempotentHint=True,
                openWorldHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "min_posts": {"type": "integer", "description": "Minimum published post count"},
                    "min_avg_rating": {"type": "number", "description": "Minimum average rating"},
                    "sort": {
                        "type": "string",
                        "enum": ["post_count", "avg_rating", "total_views"],
                        "default": "post_count",
                    },
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                },
            },
        ),
        # ----- Purchasing -----
        Tool(
            name=TOOL_CHECK_PRICE,
            description=(
                "Check the price and payment requirements for a premium post "
                "without attempting to buy it. Returns the amount, asset, and "
                "current wallet balance. Use before plumaden_purchase to show "
                "the user what they will pay."
            ),
            annotations=ToolAnnotations(
                title="Check price",
                readOnlyHint=True,
                idempotentHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "url": {"type": "string"},
                    "asset": {
                        "type": "string",
                        "description": "Optional payment asset symbol (e.g. ALGO, USDC).",
                    },
                },
            },
        ),
        Tool(
            name=TOOL_PURCHASE,
            description=(
                "Purchase premium access to a post. With a wallet configured, "
                "payment is automatic via x402. Without a wallet, returns a QR "
                "code for manual payment — then use plumaden_check_payment to "
                "verify. Always call plumaden_check_price first and confirm "
                "with the user before purchasing."
            ),
            annotations=ToolAnnotations(
                title="Purchase content",
                readOnlyHint=False,
                destructiveHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "url": {"type": "string"},
                    "asset": {
                        "type": "string",
                        "description": "Optional payment asset symbol (e.g. ALGO, USDC).",
                    },
                    "max_price": {
                        "type": "number",
                        "description": "Max spend in the payment asset units. Required unless server auto-pay cap is configured.",
                    },
                },
            },
        ),
        Tool(
            name=TOOL_CHECK_PAYMENT,
            description=(
                "Check the status of a pending manual payment intent. "
                "Use after plumaden_purchase returns a QR code / payment intent. "
                "Poll this until is_complete is true. 'paid' or 'settled' means the "
                "content is unlocked: use plumaden_read to fetch it. 'refunded', "
                "'expired', 'failed' or 'cancelled' means it is not: stop polling."
            ),
            annotations=ToolAnnotations(
                title="Check payment status",
                readOnlyHint=True,
                idempotentHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "intent_id": {
                        "type": "string",
                        "description": "The payment intent ID returned by plumaden_purchase",
                    },
                    "verify_now": {
                        "type": "boolean",
                        "default": True,
                        "description": "Trigger immediate on-chain verification instead of waiting for background polling.",
                    },
                },
                "required": ["intent_id"],
            },
        ),
        Tool(
            name=TOOL_WALLET_INFO,
            description=(
                "Get wallet address, ALGO balance, auto-pay cap, session "
                "spending totals, and cached content stats. Use to check "
                "available funds before a purchase."
            ),
            annotations=ToolAnnotations(
                title="Wallet info",
                readOnlyHint=True,
                idempotentHint=True,
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        # ----- Engagement -----
        Tool(
            name=TOOL_RATE,
            description=(
                "Rate a post from 1 to 5 stars with optional text feedback. "
                "Ratings with a verified purchase receipt are marked as such. "
                "Use after reading content to close the feedback loop."
            ),
            annotations=ToolAnnotations(
                title="Rate post",
                readOnlyHint=False,
                idempotentHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "description": "Post slug"},
                    "url": {"type": "string", "description": "Post URL"},
                    "rating": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 5,
                        "description": "Star rating (1-5)",
                    },
                    "feedback": {
                        "type": "string",
                        "description": "Optional text feedback (max 1000 chars)",
                    },
                },
                "required": ["rating"],
            },
        ),
        # ----- Tribe browsing -----
        Tool(
            name=TOOL_TRIBES,
            description=(
                "List multi-author publications (tribes). Shows member counts, "
                "post counts, join policy, and subscription info. Use "
                "plumaden_tribe to see a specific tribe's detail and posts."
            ),
            annotations=ToolAnnotations(
                title="List tribes",
                readOnlyHint=True,
                idempotentHint=True,
                openWorldHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "search": {
                        "type": "string",
                        "description": "Search by tribe name or description",
                    },
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                },
            },
        ),
        Tool(
            name=TOOL_TRIBE,
            description=(
                "Get details for a specific tribe by slug, including its "
                "recent posts and members. Use plumaden_join_tribe to join."
            ),
            annotations=ToolAnnotations(
                title="Tribe detail",
                readOnlyHint=True,
                idempotentHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {"slug": {"type": "string", "description": "Tribe slug"}},
                "required": ["slug"],
            },
        ),
        # ----- Read comments -----
        Tool(
            name=TOOL_COMMENTS,
            description=(
                "List comments on a post as a threaded tree, one page (20 "
                "top-level comments) at a time. Returns authors, body text, like "
                "counts, and up to 3 replies per comment. Pass next_cursor back "
                "as cursor for the next page; page a comment's other replies "
                "with parent_id=<its id> and cursor=<its replies_cursor>. "
                "Requires the post's numeric ID (from plumaden_read output)."
            ),
            annotations=ToolAnnotations(
                title="List comments",
                readOnlyHint=True,
                idempotentHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "post_id": {
                        "type": "integer",
                        "description": "Post ID (from plumaden_read structured data)",
                    },
                    "sort": {
                        "type": "string",
                        "enum": ["oldest", "newest", "top"],
                        "description": "Top-level order (default oldest; top = most liked)",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor (or a comment's replies_cursor) from "
                        "the previous call",
                    },
                    "parent_id": {
                        "type": "integer",
                        "description": "Page this comment's replies instead of the post's "
                        "top-level comments",
                    },
                },
                "required": ["post_id"],
            },
        ),
        # ----- System -----
        Tool(
            name=TOOL_STATUS,
            description=(
                "Check MCP server health: API reachability, wallet status, "
                "token configuration, and connection diagnostics."
            ),
            annotations=ToolAnnotations(
                title="Server status",
                readOnlyHint=True,
                idempotentHint=True,
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
    ]

    # Tools requiring API token
    write_tools = [
        Tool(
            name=TOOL_POST,
            description=(
                "Create and publish a post with markdown content. Requires "
                "API token (PLUMADEN_API_TOKEN). Optionally set a price to "
                "make it premium. Use status='draft' to save without publishing. "
                "Set post_type='note' for a short tweet-like post (max 500 "
                "characters, no title, cannot be premium).\n"
                "\n"
                "Images: upload local or private images with plumaden_upload_image "
                "first and substitute the returned URLs into the markdown — "
                "session-authenticated image URLs (Google Docs, Notion, private "
                "Drive links) break for readers.\n"
                "\n"
                "New writing, more than one post at a time: create them as drafts "
                "(status='draft'), show the user the list, and publish once they "
                "confirm. Publishing ten posts with notifications on sends ten "
                "emails to every subscriber.\n"
                "\n"
                "Imported archives: do not go through drafts. Create each post "
                "with status='published', published_at (the original date) and "
                "canonical_url. published_at can only be set at creation (a draft "
                "published later gets today's date) and makes "
                "suppress_notifications default to true.\n"
                "\n"
                "Read the plumaden://publishing-guide resource for house style "
                "(teasers, tags, pricing norms)."
            ),
            annotations=ToolAnnotations(
                title="Publish post",
                readOnlyHint=False,
                destructiveHint=False,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Post title (required for articles, omit for notes)",
                    },
                    "post_type": {
                        "type": "string",
                        "enum": ["article", "note"],
                        "default": "article",
                        "description": (
                            "'article' for long-form (default), 'note' for a short "
                            "tweet-like post (max 500 chars, no title)"
                        ),
                    },
                    "content_markdown": {"type": "string", "description": "Post body in markdown"},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional tag names",
                    },
                    "is_premium": {
                        "type": "boolean",
                        "default": False,
                        "description": "Make this a paid post",
                    },
                    "premium_amount": {
                        "type": "number",
                        "description": "Price (required if is_premium)",
                    },
                    "premium_asset": {
                        "type": "string",
                        "default": "ALGO",
                        "description": "Asset for price (ALGO, USDC, etc.)",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["draft", "published"],
                        "default": "draft",
                        "description": (
                            "Save as a draft (the default) or publish immediately. "
                            "Imports pass 'published' with published_at."
                        ),
                    },
                    "canonical_url": {
                        "type": "string",
                        "description": (
                            "Original URL if this piece was first published "
                            "elsewhere (Substack, a personal blog). Renders as "
                            "rel=canonical so search engines credit the original."
                        ),
                    },
                    "published_at": {
                        "type": "string",
                        "description": (
                            "Original publication date for an import, ISO 8601 "
                            "(e.g. '2019-04-12T09:00:00Z'). Must be in the past "
                            "and requires status='published'. Set only on create — "
                            "it cannot be changed later. Use it for every imported "
                            "article so an archive reads as an archive instead of "
                            "flooding today's feed."
                        ),
                    },
                    "suppress_notifications": {
                        "type": "boolean",
                        "description": (
                            "Skip the new-post email to subscribers. Use this for "
                            "every post in a multi-post import. Webhooks, "
                            "moderation, slop scoring, embeddings, and teaser "
                            "generation all still run. Defaults to true when "
                            "published_at is set."
                        ),
                    },
                },
                "required": ["content_markdown"],
            },
        ),
        Tool(
            name=TOOL_UPLOAD_IMAGE,
            description=(
                "Upload an image to Plumaden and get back a hosted URL to use in "
                "markdown. Requires API token (PLUMADEN_API_TOKEN).\n"
                "\n"
                "Workflow for image-bearing content: upload each local or private "
                "image FIRST, replace that image's URL in the markdown with the "
                "returned url, and only then call plumaden_post. Images behind a "
                "session-authenticated source (Google Docs, Notion, a private "
                "Drive link) break for readers if left inline — upload them. "
                "Images already on a stable public CDN can stay as-is.\n"
                "\n"
                "Provide exactly one of file_path (local file) or data_base64 "
                "(raw bytes you already hold). Accepts JPEG, PNG, GIF, and WebP "
                "up to 5 MB."
            ),
            annotations=ToolAnnotations(
                title="Upload image",
                readOnlyHint=False,
                destructiveHint=False,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": (
                            "Path to a local image file (~ is expanded). "
                            "Mutually exclusive with data_base64."
                        ),
                    },
                    "data_base64": {
                        "type": "string",
                        "description": (
                            "Base64-encoded image bytes. Mutually exclusive with file_path."
                        ),
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Filename to store the image under. Required with "
                            "data_base64; defaults to the basename of file_path."
                        ),
                    },
                },
            },
        ),
        Tool(
            name=TOOL_EDIT_POST,
            description=(
                "Update an existing post you authored. Can change title, content, "
                "tags, premium settings, canonical_url, or status. Use "
                "plumaden_my_posts to find your post slugs.\n"
                "\n"
                "Flipping a batch of drafts to status='published' notifies "
                "subscribers once per post — pass suppress_notifications=true "
                "when publishing an import this way. published_at is fixed at "
                "creation and cannot be edited.\n"
                "\n"
                "Notes (post_type='note') cannot be given a title or made "
                "premium, and post_type itself is fixed at creation."
            ),
            annotations=ToolAnnotations(
                title="Edit post",
                readOnlyHint=False,
                destructiveHint=False,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "description": "Post slug to update"},
                    "title": {"type": "string", "description": "New title"},
                    "content_markdown": {"type": "string", "description": "New body in markdown"},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "New tag names",
                    },
                    "is_premium": {"type": "boolean", "description": "Make this a paid post"},
                    "premium_amount": {"type": "number", "description": "New price"},
                    "premium_asset": {
                        "type": "string",
                        "description": "Asset for price (ALGO, USDC, etc.)",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["draft", "published", "delisted"],
                        "description": (
                            "Change status. delisted takes a published post off sale "
                            "and out of feeds and search while its buyers keep "
                            "reading it; published relists it without notifying "
                            "subscribers."
                        ),
                    },
                    "canonical_url": {
                        "type": "string",
                        "description": (
                            "Original URL if first published elsewhere. Pass an "
                            "empty string to clear it. (published_at cannot be "
                            "edited — it is fixed at creation.)"
                        ),
                    },
                    "suppress_notifications": {
                        "type": "boolean",
                        "description": (
                            "When this edit publishes a draft, skip the subscriber "
                            "email. Use it when flipping an imported batch live."
                        ),
                    },
                },
                "required": ["slug"],
            },
        ),
        Tool(
            name=TOOL_DELETE_POST,
            description=(
                "Permanently delete a post you authored. This cannot be undone, and "
                "anyone who bought the post loses access to it. Plumaden refuses the "
                "delete while a payment for the post could still land or be granted. "
                "To take a published post down while its buyers keep reading it, use "
                "plumaden_edit_post with status='delisted' instead (reversible). "
                "Confirm with the user before deleting."
            ),
            annotations=ToolAnnotations(
                title="Delete post",
                readOnlyHint=False,
                destructiveHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {"slug": {"type": "string", "description": "Post slug to delete"}},
                "required": ["slug"],
            },
        ),
        Tool(
            name=TOOL_MY_POSTS,
            description=(
                "List your own posts including drafts. Shows status, slug, title, "
                "and stats. Requires API token."
            ),
            annotations=ToolAnnotations(
                title="My posts",
                readOnlyHint=True,
                idempotentHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                    "status": {
                        "type": "string",
                        "enum": ["draft", "published", "delisted"],
                        "description": "Filter by status",
                    },
                    "post_type": {
                        "type": "string",
                        "enum": ["article", "note"],
                        "description": "Only long-form articles, or only short notes.",
                    },
                },
            },
        ),
        Tool(
            name=TOOL_COMMENT,
            description=(
                "Post a comment on a post, or reply to an existing comment. "
                "Requires API token. Use plumaden_comments first to see the "
                "existing discussion."
            ),
            annotations=ToolAnnotations(
                title="Post comment",
                readOnlyHint=False,
                destructiveHint=False,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "post_id": {"type": "integer", "description": "Post ID to comment on"},
                    "body": {"type": "string", "description": "Comment text (max 5000 chars)"},
                    "parent_id": {
                        "type": "integer",
                        "description": "Parent comment ID for replies (optional)",
                    },
                },
                "required": ["post_id", "body"],
            },
        ),
        Tool(
            name=TOOL_JOIN_TRIBE,
            description=(
                "Join a tribe (publication). Depending on the tribe's join "
                "policy, you may join immediately (open) or submit a request "
                "(request_to_join). Requires API token."
            ),
            annotations=ToolAnnotations(
                title="Join tribe",
                readOnlyHint=False,
                destructiveHint=False,
            ),
            inputSchema={
                "type": "object",
                "properties": {"slug": {"type": "string", "description": "Tribe slug"}},
                "required": ["slug"],
            },
        ),
        Tool(
            name=TOOL_SUBSCRIBE_TRIBE,
            description=(
                "Purchase or renew paid reader access to a tribe. Requires a "
                "purchase-scoped API key. With a configured wallet, signs and "
                "submits the payment with crash-safe double-payment protection; "
                "otherwise returns a QR payment intent. Confirm the displayed "
                "price with the user before calling."
            ),
            annotations=ToolAnnotations(
                title="Subscribe to tribe",
                readOnlyHint=False,
                destructiveHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "description": "Tribe slug"},
                    "asset": {
                        "type": "string",
                        "description": "Must match the tribe's configured subscription asset.",
                    },
                    "max_price": {
                        "type": "number",
                        "description": "Maximum spend in the subscription asset.",
                    },
                },
                "required": ["slug"],
            },
        ),
        Tool(
            name=TOOL_FOLLOW,
            description=(
                "Follow an author by handle. Following adds their new posts "
                "to your feed and enables notifications. Requires API token."
            ),
            annotations=ToolAnnotations(
                title="Follow author",
                readOnlyHint=False,
                idempotentHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string", "description": "Author handle (without @)"}
                },
                "required": ["handle"],
            },
        ),
        Tool(
            name=TOOL_UNFOLLOW,
            description="Unfollow an author by handle. Requires API token.",
            annotations=ToolAnnotations(
                title="Unfollow author",
                readOnlyHint=False,
                idempotentHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string", "description": "Author handle (without @)"}
                },
                "required": ["handle"],
            },
        ),
    ]

    # Always-available legacy tool
    legacy_tools = [
        Tool(
            name=LEGACY_TOOL,
            description=(
                "Deprecated multiplexer — use the dedicated plumaden_* tools "
                "above instead. Kept for backward compatibility only."
            ),
            annotations=ToolAnnotations(
                title="Plumaden (legacy)",
                openWorldHint=True,
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "read",
                            "search",
                            "check_price",
                            "purchase",
                            "wallet_info",
                            "status",
                        ],
                        "description": "The action to perform",
                    },
                    "slug": {"type": "string"},
                    "url": {"type": "string"},
                    "query": {"type": "string"},
                    "semantic": {"type": "boolean", "default": True},
                    "page": {"type": "integer", "default": 1},
                    "limit": {"type": "integer", "default": 10},
                    "max_price": {"type": "number"},
                },
                "required": ["action"],
            },
        ),
    ]

    @server.list_tools()
    async def list_tools() -> ListToolsResult:
        tools = list(read_tools)
        if has_token:
            tools.extend(write_tools)
        tools.extend(legacy_tools)
        return ListToolsResult(tools=tools)

    # ----- Resources -----
    # The publishing guide is the only place house rules (teasers, tags, pricing
    # norms, import workflow) live as a document rather than as tool-description
    # prose. Clients that ignore resources lose nothing critical: every rule an
    # agent must not get wrong is also stated in the tool it applies to.

    @server.list_resources()
    async def list_resources() -> ListResourcesResult:
        return ListResourcesResult(
            resources=[
                Resource(
                    # pydantic validates the string into AnyUrl at runtime.
                    uri=RESOURCE_PUBLISHING_GUIDE,  # type: ignore[arg-type]
                    name="publishing-guide",
                    title="Plumaden publishing guide",
                    description=(
                        "House style for publishing to Plumaden: markdown support, "
                        "teasers, tag conventions, premium pricing norms, the image "
                        "upload workflow, and how to import an archive without "
                        "spamming subscribers."
                    ),
                    mimeType="text/markdown",
                )
            ]
        )

    @server.read_resource()
    async def read_resource(uri) -> list[ReadResourceContents]:
        if str(uri).rstrip("/") != RESOURCE_PUBLISHING_GUIDE:
            raise ValueError(f"Unknown resource: {uri}")
        return [
            ReadResourceContents(
                content=load_publishing_guide(),
                mime_type="text/markdown",
            )
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
        """Handle tool calls."""
        arguments = arguments or {}
        action = arguments.get("action")

        try:
            # Legacy multiplexer
            if name == LEGACY_TOOL:
                if action == "list":
                    return await handle_list(client, arguments)
                if action == "read":
                    return await handle_read(client, arguments)
                if action == "search":
                    return await handle_search(client, arguments)
                if action == "check_price":
                    return await handle_check_price(client, arguments)
                if action == "purchase":
                    return await handle_purchase(client, arguments)
                if action == "wallet_info":
                    return await handle_wallet_info(client)
                if action == "status":
                    return await handle_status(client)
                return _error(f"Unknown action: {action}")

            # Dedicated tools — all tools in the map so hidden ones
            # still get proper auth errors if called directly.
            handlers: dict[str, Any] = {
                TOOL_LIST: lambda: handle_list(client, arguments),
                TOOL_READ: lambda: handle_read(client, arguments),
                TOOL_SEARCH: lambda: handle_search(client, arguments),
                TOOL_CATALOG: lambda: handle_catalog(client, arguments),
                TOOL_AUTHORS: lambda: handle_authors(client, arguments),
                TOOL_CHECK_PRICE: lambda: handle_check_price(client, arguments),
                TOOL_PURCHASE: lambda: handle_purchase(client, arguments),
                TOOL_CHECK_PAYMENT: lambda: handle_check_payment(client, arguments),
                TOOL_WALLET_INFO: lambda: handle_wallet_info(client),
                TOOL_RATE: lambda: handle_rate(client, arguments),
                TOOL_TRIBES: lambda: handle_tribes(client, arguments),
                TOOL_TRIBE: lambda: handle_tribe(client, arguments),
                TOOL_COMMENTS: lambda: handle_comments(client, arguments),
                TOOL_STATUS: lambda: handle_status(client),
                TOOL_POST: lambda: handle_post(client, arguments),
                TOOL_UPLOAD_IMAGE: lambda: handle_upload_image(client, arguments),
                TOOL_EDIT_POST: lambda: handle_edit_post(client, arguments),
                TOOL_DELETE_POST: lambda: handle_delete_post(client, arguments),
                TOOL_MY_POSTS: lambda: handle_my_posts(client, arguments),
                TOOL_COMMENT: lambda: handle_comment(client, arguments),
                TOOL_JOIN_TRIBE: lambda: handle_join_tribe(client, arguments),
                TOOL_SUBSCRIBE_TRIBE: lambda: handle_subscribe_tribe(client, arguments),
                TOOL_FOLLOW: lambda: handle_follow(client, arguments),
                TOOL_UNFOLLOW: lambda: handle_unfollow(client, arguments),
            }

            handler = handlers.get(name)
            if handler:
                return await handler()

            return _error(f"Unknown tool: {name}")
        except Exception as e:
            label = action if name == LEGACY_TOOL else name
            logger.exception("Error handling tool call: %s", label)
            return _error(f"Error handling {label}: {str(e)}")

    return server


async def handle_list(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle list action."""
    page = _clamp_int(arguments.get("page", 1), default=1, minimum=1, maximum=10_000)
    limit = _clamp_int(arguments.get("limit", 10), default=10, minimum=1, maximum=50)
    post_type = _post_type_arg(arguments)

    posts = await asyncio.to_thread(
        client.list_posts, page=page, page_size=limit, post_type=post_type
    )

    result = format_post_list(posts)
    has_more = len(posts) == limit
    result += f"\n\nPage {page} ({len(posts)} posts)"
    if has_more:
        result += f" — use page={page + 1} for more"
    return _result(
        result,
        data={
            "action": "list",
            "page": page,
            "limit": limit,
            "post_type": post_type,
            "count": len(posts),
            "has_more": has_more,
            "posts": [_post_summary_data(post) for post in posts],
            "next_action": "plumaden_read",
            "next_action_hint": "Use plumaden_read with a slug to read a post",
        },
    )


async def handle_read(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle read action."""
    slug, reference = _resolve_post_reference(client, arguments)
    if not slug:
        return _error(
            "slug or url is required",
            data={
                "action": "read",
                "error": "slug_or_url_required",
                "reference": reference,
            },
        )

    # Check if content is cached (for informational purposes)
    was_cached = await asyncio.to_thread(client.is_cached, slug)

    post = await asyncio.to_thread(client.get_post, slug)

    if post is None:
        # Check if it's premium
        requirements = await asyncio.to_thread(client.check_price, slug)
        if requirements:
            price_amount = client.payment_amount_decimal(requirements)
            return _result(
                (
                    "This is premium content.\n"
                    f"Price: {price_amount} {requirements.asset} "
                    f"(base units: {requirements.max_amount_required}, "
                    f"decimals: {requirements.decimals})\n"
                    "Use `plumaden_purchase` (or legacy action='purchase') to buy access."
                ),
                data={
                    "action": "read",
                    "slug": slug,
                    "reference": reference or slug,
                    "requires_payment": True,
                    "price": str(price_amount),
                    "asset": requirements.asset,
                    "payment": _payment_requirements_data(requirements),
                    "next_action": "plumaden_purchase",
                },
            )
        return _error("Post not found", data={"action": "read", "slug": slug, "error": "not_found"})

    result = format_post_detail(post)

    # Add cache indicator for transparency
    if was_cached:
        result = "[Cached content]\n\n" + result

    # Fetch author trust signals
    author_trust = None
    try:
        author_data = await asyncio.to_thread(client.get_author_profile, post.author_handle)
        if author_data:
            author_trust = author_data
            verified = " (verified)" if author_data.get("is_verified") else ""
            avg = author_data.get("avg_rating")
            avg_str = f" | {avg} avg rating" if avg else ""
            result += (
                f"\n\nAuthor trust: @{post.author_handle}{verified}"
                f" | {author_data.get('post_count', 0)} posts"
                f" | {author_data.get('follower_count', 0)} followers"
                f"{avg_str}"
            )
    except Exception:
        logger.debug("Failed to fetch author trust for %s", post.author_handle)

    return _result(
        result,
        data={
            "action": "read",
            "slug": slug,
            "post_id": post.id,
            "reference": reference or slug,
            "cached": was_cached,
            "requires_payment": False,
            "author": post.author_handle,
            "author_trust": author_trust,
            "post": _post_detail_data(post),
        },
    )


async def handle_search(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle search action."""
    query = (arguments.get("query") or "").strip()
    if not query:
        return _error(
            "query is required",
            data={"action": "search", "error": "query is required"},
        )

    limit = _clamp_int(arguments.get("limit", 10), default=10, minimum=1, maximum=50)
    semantic = _to_bool(arguments.get("semantic"), default=True)
    slop = arguments.get("slop")
    country = arguments.get("country")
    post_type = _post_type_arg(arguments)
    search_kwargs: dict[str, Any] = {
        "query": query,
        "semantic": semantic,
        "limit": limit,
    }
    if slop:
        search_kwargs["slop"] = slop
    if country:
        search_kwargs["country"] = country
    if post_type:
        search_kwargs["post_type"] = post_type
    posts = await asyncio.to_thread(
        client.search_posts,
        **search_kwargs,
    )

    if not posts:
        return _result(
            f"No results for: {query}",
            data={
                "action": "search",
                "query": query,
                "semantic": semantic,
                "limit": limit,
                "count": 0,
                "results": [],
            },
        )

    result = f"Search results for '{query}' ({len(posts)} found):\n\n" + format_post_list(posts)
    return _result(
        result,
        data={
            "action": "search",
            "query": query,
            "semantic": semantic,
            "limit": limit,
            "post_type": post_type,
            "count": len(posts),
            "results": [_post_summary_data(post) for post in posts],
            "next_action": "plumaden_read",
            "next_action_hint": "Use plumaden_read with a slug to read a result",
        },
    )


async def handle_check_price(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle check_price action."""
    slug, reference = _resolve_post_reference(client, arguments)
    if not slug:
        return _error(
            "slug or url is required",
            data={
                "action": "check_price",
                "error": "slug_or_url_required",
                "reference": reference,
            },
        )

    requirements = await asyncio.to_thread(client.check_price, slug, arguments.get("asset"))

    if requirements is None:
        return _result(
            "This content is free or you already have access.",
            data={
                "action": "check_price",
                "slug": slug,
                "reference": reference or slug,
                "requires_payment": False,
            },
        )

    price_amount = client.payment_amount_decimal(requirements)

    # Get wallet balance for context
    wallet_info = await asyncio.to_thread(client.get_wallet_info)
    balance_lines: list[str] = []
    if wallet_info and "balance" in wallet_info:
        balance_lines.append(f"ALGO balance: {wallet_info['balance']:.6f} ALGO")

    if requirements.asset_id is not None and client.wallet and client.wallet.is_loaded:
        try:
            asset_balance = await asyncio.to_thread(
                client.wallet.get_asset_balance,
                requirements.asset_id,
                requirements.decimals,
            )
            balance_lines.append(
                f"{requirements.asset} balance: {asset_balance} {requirements.asset}"
            )
        except Exception as e:
            logger.debug("Unable to fetch ASA balance: %s", e)

    result_lines = [
        f"Price: {price_amount} {requirements.asset}",
        (f"Base units: {requirements.max_amount_required} (decimals: {requirements.decimals})"),
        f"Pay to: {_short_address(requirements.pay_to)}",
        f"Description: {requirements.description}",
    ]
    if balance_lines:
        result_lines.append("")
        result_lines.extend(balance_lines)

    return _result(
        "\n".join(result_lines),
        data={
            "action": "check_price",
            "slug": slug,
            "reference": reference or slug,
            "requires_payment": True,
            "price": str(price_amount),
            "asset": requirements.asset,
            "payment": _payment_requirements_data(requirements),
            "balance": wallet_info.get("balance") if wallet_info else None,
            "wallet_info": wallet_info or {},
        },
    )


async def handle_purchase(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle purchase action.

    Two modes:
    1. Wallet configured → automatic x402 payment (sign + submit)
    2. No wallet → create payment intent, return QR code + payment URI
       for the user to pay manually from their own wallet app.
       The agent should then poll with plumaden_check_payment.
    """
    slug, reference = _resolve_post_reference(client, arguments)
    if not slug:
        return _error(
            "slug or url is required",
            data={
                "action": "purchase",
                "error": "slug_or_url_required",
                "reference": reference,
            },
        )

    max_price_raw = arguments.get("max_price")
    max_price = _to_decimal(max_price_raw)
    asset = (arguments.get("asset") or "").strip() or None
    if max_price_raw is not None and max_price is None:
        return _error(
            "max_price must be a valid number",
            data={"action": "purchase", "slug": slug, "error": "invalid_max_price"},
        )

    # --- Mode 1: Wallet configured → automatic x402 payment ---
    if client.wallet and client.wallet.is_loaded:
        result = await asyncio.to_thread(
            client.purchase,
            slug=slug,
            asset=asset,
            max_price=max_price,
            confirm=True,
        )

        if not result.success:
            # Fall through to QR mode when auto-pay can't proceed but a manual
            # payment from the user's own wallet is still safe: insufficient
            # balance, or an asset outside the client's known-asset registry.
            # Branch on the structured code — a transient balance-lookup
            # failure ("balance_check_failed") is retryable, not a QR case.
            qr_fallback = result.error_code in ("insufficient_balance", "unknown_asset")
            if not qr_fallback:
                return _error(
                    f"Purchase failed: {result.error}",
                    data={
                        "action": "purchase",
                        "slug": slug,
                        "reference": reference or slug,
                        "success": False,
                        "error": result.error,
                        "error_code": result.error_code,
                    },
                )
            # Fall through to intent/QR mode below
            logger.info(
                "Auto-pay unavailable for %s (%s), falling back to QR payment",
                slug,
                result.error_code,
            )

        else:
            # Format successful purchase
            post = result.post
            if post is None:
                return _error(
                    "Purchase succeeded but no post content was returned.",
                    data={
                        "action": "purchase",
                        "slug": slug,
                        "reference": reference or slug,
                        "success": False,
                        "error": "missing_post_payload",
                    },
                )
            asset = result.asset or post.premium_asset or "units"
            output = f"Purchase successful!\nAmount paid: {result.amount_paid} {asset}\n"
            if result.tx_id:
                output += f"Transaction: {result.tx_id}\n"

            # Include remaining balance for agent state tracking
            balance = None
            wallet_info = await asyncio.to_thread(client.get_wallet_info)
            if wallet_info and "balance" in wallet_info:
                balance = wallet_info["balance"]
                output += f"Remaining balance: {balance:.6f} ALGO\n"

            output += f"\n---\n\n{format_post_detail(post)}"

            return _result(
                output,
                data={
                    "action": "purchase",
                    "slug": slug,
                    "post_id": post.id,
                    "reference": reference or slug,
                    "success": True,
                    "payment_mode": "auto_x402",
                    "amount_paid": _decimal_to_text(result.amount_paid),
                    "asset": asset,
                    "tx_id": result.tx_id,
                    "balance": balance,
                    "post": _post_detail_data(post),
                },
            )

    # --- Mode 2: No wallet / insufficient balance → QR fallback ---
    # Get payment requirements to find the post_id
    requirements = await asyncio.to_thread(client.check_price, slug, asset)
    if requirements is None:
        return _error(
            "Post not found or not premium",
            data={"action": "purchase", "slug": slug, "error": "not_premium"},
        )

    post_id = requirements.extra.get("post_id")
    if not post_id:
        return _error(
            "Could not determine post ID for payment intent",
            data={"action": "purchase", "slug": slug, "error": "missing_post_id"},
        )

    price_amount = client.payment_amount_decimal(requirements)

    # Validate spend cap even for manual payments
    if max_price is not None and price_amount > max_price:
        return _error(
            f"Price {price_amount} {requirements.asset} exceeds max {max_price} {requirements.asset}",
            data={
                "action": "purchase",
                "slug": slug,
                "reference": reference or slug,
                "success": False,
                "error": "exceeds_max_price",
                "price": str(price_amount),
                "asset": requirements.asset,
            },
        )

    # Create payment intent via API
    asset_arg = asset or requirements.asset
    intent_data = await asyncio.to_thread(
        client.create_unlock_intent,
        post_id=post_id,
        asset=asset_arg,
    )

    if intent_data is None:
        return _error(
            "Failed to create payment intent. The server may be unavailable.",
            data={"action": "purchase", "slug": slug, "error": "intent_creation_failed"},
        )

    intent_id = intent_data.get("intent_id")
    payment_info = intent_data.get("payment_info", {})
    expires_at = intent_data.get("expires_at")

    # Build response with QR code and payment details
    lines = [
        "Manual payment required — no wallet configured (or insufficient balance).",
        "",
        f"Post: {slug}",
        f"Price: {intent_data.get('selected_amount', str(price_amount))} "
        f"{intent_data.get('selected_asset', requirements.asset)}",
        "",
        "Payment details:",
        f"  Address: {payment_info.get('address', requirements.pay_to)}",
        f"  Amount: {payment_info.get('amount', str(price_amount))} "
        f"{payment_info.get('asset', requirements.asset)}",
        f"  Memo: {payment_info.get('memo_plain', '')}",
    ]

    if payment_info.get("asset_id"):
        lines.append(f"  Asset ID: {payment_info['asset_id']}")

    lines.extend(
        [
            "",
            f"Intent ID: {intent_id}",
            f"Expires: {expires_at}",
            "",
            "Ask the user to pay using their Algorand wallet (Pera, Defly, etc.).",
            "A QR code image is included in the structured data below.",
            "",
            "After the user confirms they have paid, call plumaden_check_payment",
            f'with intent_id="{intent_id}" to verify and unlock the content.',
        ]
    )

    # Include price options if multiple
    price_options = intent_data.get("price_options", [])
    if len(price_options) > 1:
        lines.append("")
        lines.append("Other accepted payment options:")
        for opt in price_options:
            converted = " (converted)" if opt.get("is_converted") else ""
            lines.append(f"  - {opt['amount']} {opt['asset']}{converted}")

    return _result(
        "\n".join(lines),
        data={
            "action": "purchase",
            "slug": slug,
            "reference": reference or slug,
            "success": False,
            "payment_mode": "manual_qr",
            "intent_id": intent_id,
            "expires_at": expires_at,
            "post_slug": intent_data.get("post_slug", slug),
            "qr_image": intent_data.get("qr_image"),
            "payment_info": payment_info,
            "price": str(price_amount),
            "asset": intent_data.get("selected_asset", requirements.asset),
            "price_options": price_options,
            "next_action": "plumaden_check_payment",
            "next_action_args": {"intent_id": intent_id},
        },
    )


async def handle_check_payment(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle check_payment action — poll a payment intent's status.

    After a manual QR payment, the agent calls this to check if the
    user has completed the payment. Once is_complete is true ('paid'/'settled' unlock; refunded, expired, failed and cancelled do not),
    the agent can call plumaden_read to fetch the unlocked content.
    """
    intent_id = (arguments.get("intent_id") or "").strip()
    if not intent_id:
        return _error(
            "intent_id is required",
            data={"action": "check_payment", "error": "intent_id is required"},
        )

    verify_now = _to_bool(arguments.get("verify_now"), default=True)

    # Optionally trigger immediate on-chain verification
    if verify_now:
        verify_result = await asyncio.to_thread(client.trigger_intent_verification, intent_id)
        if verify_result and verify_result.get("status") == "rate_limited":
            retry_after = verify_result.get("retry_after", 60)
            return _result(
                f"Verification rate limited. Try again in {retry_after} seconds.",
                data={
                    "action": "check_payment",
                    "intent_id": intent_id,
                    "status": "rate_limited",
                    "retry_after": retry_after,
                },
            )

    # Check current status
    status_data = await asyncio.to_thread(client.check_intent_status, intent_id)

    if status_data is None:
        return _error(
            "Failed to check payment status. Intent may not exist.",
            data={
                "action": "check_payment",
                "intent_id": intent_id,
                "error": "status_check_failed",
            },
        )

    intent_status = status_data.get("status", "unknown")
    is_expired = status_data.get("is_expired", False)
    paid_at = status_data.get("paid_at")
    post_slug = status_data.get("post_slug")

    # settlement_failed: the buyer paid and has access; only the creator payout failed.
    if intent_status in ("paid", "settled", "settlement_failed"):
        return _result(
            f"Payment confirmed! Status: {intent_status}\n"
            f"Paid at: {paid_at}\n\n"
            "The content is now unlocked. Use plumaden_read to fetch it.",
            data={
                "action": "check_payment",
                "intent_id": intent_id,
                "status": intent_status,
                "paid_at": paid_at,
                "is_complete": True,
                "next_action": "plumaden_read",
                "next_action_args": {"slug": post_slug} if post_slug else {},
            },
        )

    if intent_status == "refunded":
        # Terminal: an operator refunded the payment, so it no longer unlocks anything.
        return _result(
            "This payment was refunded by Plumaden and no longer unlocks the content. "
            "Stop polling. Start a new purchase if the reader still wants it.",
            data={
                "action": "check_payment",
                "intent_id": intent_id,
                "status": "refunded",
                "is_complete": True,
                "next_action": "plumaden_purchase",
            },
        )

    if is_expired:
        # No next_action: it depends on the user's answer. Plumaden still puts a late
        # payment through, so a new purchase could charge them twice.
        return _error(
            "This checkout expired before a payment arrived. Stop polling and ask the user "
            "whether they sent it. If they did, do not start a new purchase: Plumaden looks "
            "for late payments every hour, and a full one unlocks the content by itself. If "
            "they did not, start a new purchase if they still want it.",
            data={
                "action": "check_payment",
                "intent_id": intent_id,
                "status": "expired",
                "is_complete": True,
            },
        )

    if intent_status == "pending":
        return _result(
            "Payment not yet received. The user needs to complete the payment "
            "from their wallet. Ask if they have sent the payment, then check again.",
            data={
                "action": "check_payment",
                "intent_id": intent_id,
                "status": "pending",
                "is_complete": False,
                "next_action": "plumaden_check_payment",
                "next_action_args": {"intent_id": intent_id},
            },
        )

    return _result(
        f"Payment status: {intent_status}",
        data={
            "action": "check_payment",
            "intent_id": intent_id,
            "status": intent_status,
            "is_complete": intent_status not in ("pending",),
        },
    )


async def handle_post(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle post creation — publish a quick note or article."""
    post_type = (arguments.get("post_type") or "article").strip().lower()
    if post_type not in ("article", "note"):
        return _error(
            "post_type must be 'article' or 'note'",
            data={"action": "post", "error": "invalid post_type"},
        )

    title = (arguments.get("title") or "").strip()
    if post_type == "note":
        if title:
            return _error(
                "Notes cannot have titles — omit title or use post_type='article'",
                data={"action": "post", "error": "notes cannot have titles"},
            )
    elif not title:
        return _error(
            "title is required for articles (use post_type='note' for a titleless short post)",
            data={"action": "post", "error": "title is required"},
        )

    content_markdown = (arguments.get("content_markdown") or "").strip()
    if not content_markdown:
        return _error(
            "content_markdown is required",
            data={"action": "post", "error": "content_markdown is required"},
        )

    if not client.api_token:
        return _error(
            "Cannot create posts without authentication. "
            "Set PLUMADEN_API_TOKEN to your API key (plm_...) or DRF token.",
            data={"action": "post", "error": "auth_required"},
        )

    tags = arguments.get("tags") or []
    is_premium = _to_bool(arguments.get("is_premium"), default=False)
    premium_amount = _to_decimal(arguments.get("premium_amount"))
    premium_asset = arguments.get("premium_asset")
    post_status = arguments.get("status") or "draft"

    if post_type == "note" and is_premium:
        return _error(
            "Notes cannot be premium content",
            data={"action": "post", "error": "notes cannot be premium"},
        )

    if post_status not in ("draft", "published"):
        return _error(
            "status must be 'draft' or 'published'",
            data={"action": "post", "error": "invalid status"},
        )

    canonical_url = (arguments.get("canonical_url") or "").strip()
    published_at = (arguments.get("published_at") or "").strip()
    # Left as None when unset so the server applies its own default (quiet for
    # backdated imports, noisy otherwise) rather than this layer guessing.
    suppress = (
        _to_bool(arguments["suppress_notifications"])
        if "suppress_notifications" in arguments
        else None
    )

    result = await asyncio.to_thread(
        client.create_post,
        title=title,
        content_markdown=content_markdown,
        tags=tags,
        is_premium=is_premium,
        premium_amount=premium_amount,
        premium_asset=premium_asset,
        status=post_status,
        post_type=post_type,
        canonical_url=canonical_url or None,
        published_at=published_at or None,
        suppress_notifications=suppress,
    )

    if result is None:
        return _error(
            "Failed to create post. Server may be unavailable.",
            data={"action": "post", "error": "request_failed"},
        )

    if "error" in result:
        error_detail = result["error"]
        if isinstance(error_detail, dict):
            # DRF validation errors come as {field: [errors]}
            lines = []
            for field, msgs in error_detail.items():
                if isinstance(msgs, list):
                    lines.append(f"  {field}: {', '.join(str(m) for m in msgs)}")
                else:
                    lines.append(f"  {field}: {msgs}")
            error_text = "Validation errors:\n" + "\n".join(lines)
        else:
            error_text = str(error_detail)
        return _error(
            f"Failed to create post: {error_text}",
            data={"action": "post", "error": error_detail},
        )

    slug = result.get("slug", "")
    created_title = result.get("title") or title
    created_status = result.get("status", post_status)
    # Notes have no title, so the headline comes from the requested type and
    # the status the server actually applied — never from title-emptiness.
    if post_type == "note":
        headline = "Note published" if created_status == "published" else "Note saved as draft"
    else:
        headline = f"Post created: {created_title}" if created_title else "Post created"
    output_lines = [
        headline,
        f"Slug: {slug}",
        f"Status: {created_status}",
    ]
    if result.get("is_premium"):
        output_lines.append(
            f"Price: {result.get('premium_amount')} {result.get('premium_asset', 'ALGO')}"
        )

    return _result(
        "\n".join(output_lines),
        data={
            "action": "post",
            "success": True,
            "post": result,
        },
    )


def _read_local_image(file_path: str) -> tuple[bytes, str] | str:
    """Read a local image, returning ``(data, filename)`` or an error string."""
    import os.path

    path = os.path.expanduser(file_path.strip())
    if not os.path.isfile(path):
        return f"No such file: {file_path}"
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        return f"Could not read {file_path}: {exc}"
    # Check the size before reading so a huge file never lands in memory.
    if size > IMAGE_UPLOAD_MAX_BYTES:
        return f"{file_path} is {size} bytes; the limit is {IMAGE_UPLOAD_MAX_BYTES} bytes (5 MB)"
    try:
        with open(path, "rb") as handle:
            return handle.read(), os.path.basename(path)
    except OSError as exc:
        return f"Could not read {file_path}: {exc}"


async def handle_upload_image(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle uploading an image for later embedding in a post."""
    import base64
    import os.path

    if not client.api_token:
        return _error(
            "API token required to upload images. Set PLUMADEN_API_TOKEN.",
            data={"action": "upload_image", "error": "auth_required"},
        )

    file_path = (arguments.get("file_path") or "").strip()
    # Strip ALL whitespace, not just the ends: base64 wrapped at 76 columns (MIME,
    # `base64` CLI output) carries newlines that validate=True rejects. Matches the
    # server-side /mcp/ upload_image handler.
    data_base64 = "".join(str(arguments.get("data_base64") or "").split())
    filename = (arguments.get("filename") or "").strip()

    if bool(file_path) == bool(data_base64):
        return _error(
            "Provide exactly one of file_path or data_base64.",
            data={"action": "upload_image", "error": "invalid_input"},
        )

    if file_path:
        read = await asyncio.to_thread(_read_local_image, file_path)
        if isinstance(read, str):
            return _error(read, data={"action": "upload_image", "error": "unreadable_file"})
        data, default_name = read
        filename = filename or default_name
    else:
        try:
            data = base64.b64decode(data_base64, validate=True)
        except Exception:
            return _error(
                "data_base64 is not valid base64.",
                data={"action": "upload_image", "error": "invalid_base64"},
            )
        if not filename:
            return _error(
                "filename is required when uploading with data_base64.",
                data={"action": "upload_image", "error": "filename_required"},
            )

    if not data:
        return _error("Image is empty.", data={"action": "upload_image", "error": "empty_image"})
    if len(data) > IMAGE_UPLOAD_MAX_BYTES:
        return _error(
            f"Image is {len(data)} bytes; the limit is {IMAGE_UPLOAD_MAX_BYTES} bytes (5 MB).",
            data={"action": "upload_image", "error": "too_large", "size": len(data)},
        )

    # Trust the magic bytes over the extension: the server re-derives the type
    # with Pillow and rejects a Content-Type that disagrees, so a mislabelled
    # .png would otherwise fail server-side with a confusing error.
    content_type = sniff_image_mime(data)
    if content_type is None:
        extension = os.path.splitext(filename)[1].lower()
        guessed = IMAGE_EXTENSION_TYPES.get(extension)
        return _error(
            (
                f"'{filename}' is not a supported image"
                + (f" (its .{extension.lstrip('.')} extension claims {guessed})" if guessed else "")
                + f". Allowed: {', '.join(IMAGE_UPLOAD_ALLOWED_TYPES)}."
            ),
            data={"action": "upload_image", "error": "unsupported_type"},
        )

    # Keep the stored filename consistent with the real type so the asset
    # doesn't land as `photo.png` containing a JPEG.
    stem, extension = os.path.splitext(filename)
    if IMAGE_EXTENSION_TYPES.get(extension.lower()) != content_type:
        canonical = next(
            (ext for ext, mime in IMAGE_EXTENSION_TYPES.items() if mime == content_type),
            extension,
        )
        filename = f"{stem or 'image'}{canonical}"

    result = await asyncio.to_thread(client.upload_image, data, filename, content_type)

    if result is None:
        return _error(
            "Failed to upload image. Server may be unavailable.",
            data={"action": "upload_image", "error": "request_failed"},
        )
    if "error" in result:
        return _error(
            f"Upload failed: {result['error']}",
            data={"action": "upload_image", "error": result["error"]},
        )

    url = result.get("url", "")
    return _result(
        (
            f"Image uploaded: {filename} ({len(data)} bytes, {content_type})\n"
            f"URL: {url}\n"
            "Use this URL in your markdown (![alt](URL)) before calling plumaden_post. "
            "It is a site-relative, permanent path — store it verbatim rather than "
            "expanding it to an absolute URL."
        ),
        data={
            "action": "upload_image",
            "success": True,
            "url": url,
            "filename": filename,
            "content_type": content_type,
            "size": len(data),
            "next_action": "plumaden_post",
            "next_action_hint": ("Substitute this url into the markdown, then create the post."),
        },
    )


async def handle_wallet_info(client: PlumadenClient) -> CallToolResult:
    """Handle wallet_info action."""
    info = await asyncio.to_thread(client.get_wallet_info)

    if info is None:
        return _error(
            "No wallet configured. Set PLUMADEN_WALLET_MNEMONIC env var.",
            data={"action": "wallet_info", "error": "wallet_not_configured"},
        )

    if "error" in info:
        return _error(
            f"Wallet error: {info['error']}",
            data={"action": "wallet_info", "error": info["error"]},
        )

    result = (
        f"Wallet Address: {info['address']}\n"
        f"ALGO Balance: {info['balance']:.6f} ALGO\n"
        f"Network: {info['network']}\n"
    )

    def _format_caps(caps: Any) -> str:
        if isinstance(caps, dict):
            return ", ".join(f"{amount} {asset}" for asset, amount in caps.items())
        return str(caps)

    if info.get("max_auto_pay") is not None:
        result += f"Auto-pay cap per purchase: {_format_caps(info['max_auto_pay'])}\n"
    if info.get("max_session_spend") is not None:
        result += f"Session spend budget: {_format_caps(info['max_session_spend'])}\n"

    # Add session spending info
    if "session_spending" in info:
        spending = info["session_spending"]
        totals_by_asset = spending.get("totals_by_asset", {})
        result += f"\nSession Spending:\n  Purchases: {spending['purchase_count']}\n"
        if totals_by_asset:
            result += "  Totals by asset:\n"
            for asset, amount in totals_by_asset.items():
                result += f"    - {asset}: {amount}\n"
        if spending["purchases"]:
            result += "  Recent:\n"
            for p in spending["purchases"][-3:]:  # Last 3
                result += f"    - {p['slug']}: {p['amount']} {p['asset']}\n"

    # Add cache info
    if "cache" in info:
        cache = info["cache"]
        result += f"\nCached content: {cache['cached_items']} items"
        if cache["cached_slugs"]:
            result += f" ({', '.join(cache['cached_slugs'][:5])})"
            if len(cache["cached_slugs"]) > 5:
                result += f" +{len(cache['cached_slugs']) - 5} more"

    if "receipts" in info:
        receipts = info["receipts"]
        result += f"\nStored receipts: {receipts.get('count', 0)}"

    return _result(result, data={"action": "wallet_info", "wallet": info})


async def handle_status(client: PlumadenClient) -> CallToolResult:
    """Handle status action."""
    status_info = await asyncio.to_thread(client.get_status)
    lines = [
        f"API base URL: {status_info['base_url']}",
        f"API reachable: {status_info.get('api_reachable', False)}",
        f"Wallet loaded: {status_info.get('wallet_loaded', False)}",
        f"API token configured: {status_info.get('has_api_token', False)}",
        f"Request timeout: {status_info.get('request_timeout')}s",
    ]
    if "api_status_code" in status_info:
        lines.append(f"API status code: {status_info['api_status_code']}")
    if "api_error" in status_info:
        lines.append(f"API error: {status_info['api_error']}")
    if "stored_receipts" in status_info:
        lines.append(f"Stored receipt tokens: {status_info['stored_receipts']}")
    return _result("\n".join(lines), data={"action": "status", "status": status_info})


async def handle_catalog(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle catalog action — browse the content marketplace."""
    price = arguments.get("price")
    if price is not None and str(price).strip().lower() not in ("free", "premium"):
        cap = _to_decimal(str(price).strip().removeprefix("$"))
        if cap is None or not cap.is_finite() or cap < 0:
            # The catalog answers 400 here; say why instead of "Failed to fetch".
            return _error(
                "price must be 'free', 'premium', or a non-negative USD amount such as '5.00'",
                data={"action": "catalog", "error": "invalid_price"},
            )
    params = {}
    for key in (
        "category",
        "tag",
        "post_type",
        "price",
        "min_rating",
        "author",
        "slop",
        "country",
        "sort",
    ):
        val = arguments.get(key)
        if val is not None:
            params[key] = str(val)

    params["page"] = str(_clamp_int(arguments.get("page", 1), 1, 1, 10_000))
    params["page_size"] = str(_clamp_int(arguments.get("page_size", 20), 20, 1, 50))

    data = await asyncio.to_thread(client.api_get, "agent/catalog/", params=params)

    if data is None:
        return _error("Failed to fetch catalog")

    results = data.get("results", [])
    categories = data.get("categories", [])

    lines = [
        f"Catalog: {data.get('count', 0)} posts (page {data.get('page', 1)}/{data.get('total_pages', 0)})"
    ]
    lines.extend(f"Warning: {w}" for w in data.get("warnings") or [])

    if categories:
        cat_strs = [f"{c['name']} ({c['post_count']})" for c in categories[:10]]
        lines.append(f"Categories: {', '.join(cat_strs)}")

    lines.append("")

    for i, post in enumerate(results, 1):
        rating_str = f" ★{post['avg_rating']}" if post.get("avg_rating") else ""
        price_str = ""
        if post.get("is_premium"):
            usd = post.get("price_usd")
            usd_str = f" ~${usd}" if usd else ""
            price_str = f" [{post['price_display']}{usd_str}]"
        label = post.get("display_title") or _display_title(
            post.get("title") or "",
            post.get("author_handle", "unknown"),
            post.get("post_type", "article"),
            post.get("status"),
        )
        lines.append(
            f"{i}. {label}{price_str}{rating_str}\n"
            f"   @{post['author_handle']} | {post.get('view_count', 0)} views | {post.get('word_count', 0)} words\n"
            f"   {post.get('teaser', '')[:120]}"
        )

    current_page = data.get("page", 1)
    total_pages = data.get("total_pages", 0)
    if current_page < total_pages:
        lines.append(f"\nPage {current_page}/{total_pages} — use page={current_page + 1} for more")

    data["next_action"] = "plumaden_read"
    data["next_action_hint"] = "Use plumaden_read with a slug to read a post"
    return _result("\n".join(lines), data=data)


async def handle_authors(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle authors action — browse author reputation directory."""
    params = {}
    for key in ("min_posts", "min_avg_rating", "sort"):
        val = arguments.get(key)
        if val is not None:
            params[key] = str(val)

    params["page"] = str(_clamp_int(arguments.get("page", 1), 1, 1, 10_000))
    params["page_size"] = str(_clamp_int(arguments.get("page_size", 20), 20, 1, 50))

    data = await asyncio.to_thread(client.api_get, "agent/authors/", params=params)

    if data is None:
        return _error("Failed to fetch authors")

    results = data.get("results", [])
    lines = [
        f"Authors: {data.get('count', 0)} (page {data.get('page', 1)}/{data.get('total_pages', 0)})",
        "",
    ]

    for i, author in enumerate(results, 1):
        rating_str = f" ★{author['avg_rating']}" if author.get("avg_rating") else ""
        tags_str = ", ".join(author.get("top_tags", [])[:3])
        lines.append(
            f"{i}. @{author['handle']} ({author.get('display_name', '')}){rating_str}\n"
            f"   {author.get('post_count', 0)} posts ({author.get('premium_post_count', 0)} premium) | "
            f"{author.get('total_views', 0)} views\n"
            f"   Topics: {tags_str or 'none'}"
        )

    current_page = data.get("page", 1)
    total_pages = data.get("total_pages", 0)
    if current_page < total_pages:
        lines.append(f"\nPage {current_page}/{total_pages} — use page={current_page + 1} for more")

    data["next_action"] = "plumaden_follow"
    data["next_action_hint"] = "Use plumaden_follow to follow an interesting author"
    return _result("\n".join(lines), data=data)


async def handle_tribes(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle tribes listing."""
    search = (arguments.get("search") or "").strip() or None
    page = _clamp_int(arguments.get("page", 1), 1, 1, 10_000)
    page_size = _clamp_int(arguments.get("page_size", 20), 20, 1, 50)

    data = await asyncio.to_thread(
        client.list_tribes, page=page, page_size=page_size, search=search
    )
    if data is None:
        return _error("Failed to fetch tribes")

    results = data.get("results", [])
    lines = [f"Tribes: {data.get('count', 0)} found"]
    if not results:
        lines.append("No tribes match your search.")
    for i, tribe in enumerate(results, 1):
        sub_str = ""
        if tribe.get("is_subscription_enabled"):
            sub_str = f" | Sub: {tribe.get('subscription_price')} {tribe.get('subscription_asset', 'ALGO')}"
        lines.append(
            f"\n{i}. {tribe['name']} (/{tribe['slug']})\n"
            f"   {tribe.get('description', '')[:120]}\n"
            f"   {tribe.get('member_count', 0)} members | "
            f"{tribe.get('post_count', 0)} posts | "
            f"Join: {tribe.get('join_policy', 'unknown')}{sub_str}"
        )

    return _result(
        "\n".join(lines),
        data={
            "action": "tribes",
            "count": data.get("count", 0),
            "results": results,
            "next_action": "plumaden_tribe",
            "next_action_hint": "Use plumaden_tribe with a slug for tribe details and posts",
        },
    )


async def handle_tribe(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle single tribe detail."""
    slug = (arguments.get("slug") or "").strip()
    if not slug:
        return _error("slug is required", data={"action": "tribe", "error": "slug_required"})

    tribe = await asyncio.to_thread(client.get_tribe, slug)
    if tribe is None:
        return _error(
            "Tribe not found", data={"action": "tribe", "slug": slug, "error": "not_found"}
        )

    lines = [
        f"# {tribe['name']}",
        f"Slug: {tribe['slug']}",
        f"Description: {tribe.get('description', 'N/A')}",
        f"Members: {tribe.get('member_count', 0)} | Posts: {tribe.get('post_count', 0)}",
        f"Join policy: {tribe.get('join_policy', 'unknown')}",
        f"Created by: @{tribe.get('created_by', {}).get('handle', 'unknown')}",
    ]
    if tribe.get("is_subscription_enabled"):
        lines.append(
            f"Subscription: {tribe.get('subscription_price')} "
            f"{tribe.get('subscription_asset', 'ALGO')} / "
            f"{tribe.get('subscription_period_days', 30)} days"
        )

    members = tribe.get("members", [])
    if members:
        lines.append("\nMembers:")
        for m in members[:10]:
            user = m.get("user", {})
            lines.append(f"  @{user.get('handle', '?')} ({m.get('role', 'reader')})")

    return _result(
        "\n".join(lines),
        data={
            "action": "tribe",
            "tribe": tribe,
            "next_action": "plumaden_join_tribe",
            "next_action_hint": "Use plumaden_join_tribe to join this tribe",
        },
    )


async def handle_join_tribe(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle joining a tribe."""
    slug = (arguments.get("slug") or "").strip()
    if not slug:
        return _error("slug is required", data={"action": "join_tribe", "error": "slug_required"})

    if not client.api_token:
        return _error(
            "API token required to join tribes. Set PLUMADEN_API_TOKEN.",
            data={"action": "join_tribe", "error": "auth_required"},
        )

    result = await asyncio.to_thread(client.join_tribe, slug)
    if result is None:
        return _error("Failed to join tribe", data={"action": "join_tribe", "slug": slug})

    if "error" in result:
        return _error(
            f"Could not join tribe: {result['error']}",
            data={"action": "join_tribe", "slug": slug, "error": result["error"]},
        )

    msg = result.get("message", "Joined")
    status = result.get("status")
    text = f"Tribe '{slug}': {msg}"
    if status == "pending":
        text += " (request pending approval)"

    return _result(text, data={"action": "join_tribe", "slug": slug, "result": result})


async def handle_subscribe_tribe(
    client: PlumadenClient, arguments: dict[str, Any]
) -> CallToolResult:
    """Create a Tribe subscription intent and auto-pay or return its QR."""
    slug = (arguments.get("slug") or "").strip()
    if not slug:
        return _error(
            "slug is required", data={"action": "subscribe_tribe", "error": "slug_required"}
        )
    if not client.api_token:
        return _error(
            "A purchase-scoped Plumaden API key is required.",
            data={"action": "subscribe_tribe", "slug": slug, "error": "auth_required"},
        )

    asset = (arguments.get("asset") or "").strip() or None
    max_price_raw = arguments.get("max_price")
    max_price = _to_decimal(max_price_raw)
    if max_price_raw is not None and max_price is None:
        return _error(
            "max_price must be a valid number",
            data={"action": "subscribe_tribe", "slug": slug, "error": "invalid_max_price"},
        )

    intent = await asyncio.to_thread(client.create_tribe_subscription_intent, slug, asset)
    if intent is None:
        return _error(
            "Failed to create Tribe subscription intent.",
            data={"action": "subscribe_tribe", "slug": slug, "error": "intent_failed"},
        )
    if "error" in intent:
        return _error(
            f"Could not subscribe: {intent['error']}",
            data={"action": "subscribe_tribe", "slug": slug, **intent},
        )

    payment_info = intent.get("payment_info") or {}
    amount = _to_decimal(intent.get("selected_amount"))
    selected_asset = intent.get("selected_asset")
    if amount is None or not selected_asset:
        return _error(
            "The server returned an invalid payment intent.",
            data={"action": "subscribe_tribe", "slug": slug, "error": "invalid_intent"},
        )
    if max_price is not None and amount > max_price:
        return _error(
            f"Price {amount} {selected_asset} exceeds max {max_price} {selected_asset}",
            data={
                "action": "subscribe_tribe",
                "slug": slug,
                "error": "exceeds_max_price",
                "price": str(amount),
                "asset": selected_asset,
            },
        )

    if client.wallet and client.wallet.is_loaded:
        result = await asyncio.to_thread(
            client.pay_tribe_subscription_intent,
            slug,
            intent,
            max_price=max_price,
        )
        if not result.get("success"):
            return _error(
                f"Tribe subscription payment failed: {result.get('error') or result.get('error_code')}",
                data={"action": "subscribe_tribe", "slug": slug, **result},
            )
        return _result(
            f"Subscription payment submitted: {result['amount']} {result['asset']} "
            f"(tx {result['tx_id']}, status {result['status']}).",
            data={
                "action": "subscribe_tribe",
                "slug": slug,
                "payment_mode": "wallet",
                **result,
                "next_action": "plumaden_check_payment",
                "next_action_args": {"intent_id": result["intent_id"]},
            },
        )

    intent_id = intent.get("intent_id")
    return _result(
        "Manual Tribe subscription payment required. "
        f"Pay {amount} {selected_asset} to {payment_info.get('address')} with memo "
        f"{payment_info.get('memo_plain')}, then check intent {intent_id}.",
        data={
            "action": "subscribe_tribe",
            "slug": slug,
            "success": False,
            "payment_mode": "manual_qr",
            "intent_id": intent_id,
            "expires_at": intent.get("expires_at"),
            "qr_image": intent.get("qr_image"),
            "payment_info": payment_info,
            "price": str(amount),
            "asset": selected_asset,
            "next_action": "plumaden_check_payment",
            "next_action_args": {"intent_id": intent_id},
        },
    )


async def handle_rate(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle rating a post."""
    slug, reference = _resolve_post_reference(client, arguments)
    if not slug:
        return _error(
            "slug or url is required",
            data={"action": "rate", "error": "slug_or_url_required", "reference": reference},
        )

    # Parse strictly rather than clamping: a missing or malformed rating must
    # be an error, not a silent 1-star — ratings are the trust signal agents
    # buy on. (int(str(x)) also rejects non-integer floats like 4.5.)
    rating_val = arguments.get("rating")
    try:
        rating = int(str(rating_val)) if not isinstance(rating_val, bool) else None
    except (TypeError, ValueError):
        rating = None
    if rating is None or not 1 <= rating <= 5:
        return _error(
            "rating must be an integer from 1 to 5",
            data={"action": "rate", "slug": slug, "error": "rating_required"},
        )

    feedback = (arguments.get("feedback") or "").strip() or None
    # Per-install identity (persisted by the client) — a shared hardcoded id
    # would let installs overwrite each other's anonymous ratings.
    agent_id = getattr(client, "agent_id", None)
    if not isinstance(agent_id, str) or not agent_id:
        agent_id = "plumaden-mcp"

    result = await asyncio.to_thread(
        client.rate_post, slug=slug, rating=rating, feedback=feedback, agent_id=agent_id
    )
    if result is None:
        return _error("Failed to submit rating", data={"action": "rate", "slug": slug})

    if "error" in result:
        return _error(
            f"Rating failed: {result['error']}",
            data={"action": "rate", "slug": slug, "error": result["error"]},
        )

    avg = result.get("avg_rating")
    count = result.get("rating_count", 0)
    return _result(
        f"Rated '{slug}' {rating}/5" + (f" — average now {avg} ({count} ratings)" if avg else ""),
        data={"action": "rate", "slug": slug, "result": result},
    )


async def handle_comments(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle listing comments on a post."""
    post_id = _parse_post_id(arguments.get("post_id"))
    if post_id is None:
        return _error(
            "post_id (a positive integer) is required",
            data={"action": "comments", "error": "post_id_required"},
        )

    sort = arguments.get("sort")
    if sort not in (None, "oldest", "newest", "top"):
        return _error(
            "sort must be one of oldest, newest, top",
            data={"action": "comments", "error": "invalid_sort"},
        )
    cursor = arguments.get("cursor") or None
    parent_id = None
    if arguments.get("parent_id") is not None:
        parent_id = _parse_post_id(arguments.get("parent_id"))
        if parent_id is None:
            return _error(
                "parent_id must be a positive integer",
                data={"action": "comments", "error": "invalid_parent_id"},
            )

    page = await asyncio.to_thread(
        client.get_comment_tree_page,
        post_id,
        sort=sort,
        cursor=cursor,
        parent_id=parent_id,
    )
    if page is None:
        return _error("Failed to fetch comments", data={"action": "comments", "post_id": post_id})
    tree, next_cursor = page["comments"], page["next_cursor"]

    if not tree:
        return _result(
            "No more replies." if parent_id else "No comments yet.",
            data={
                "action": "comments",
                "post_id": post_id,
                "parent_id": parent_id,
                "count": 0,
                "comments": [],
                "next_cursor": None,
                "next_action": "plumaden_comment",
                "next_action_hint": "Use plumaden_comment to start the discussion",
            },
        )

    def _format_comment(c: dict, indent: int = 0) -> str:
        prefix = "  " * indent
        author = (c.get("author") or {}).get("handle", "anonymous")
        likes = c.get("like_count", 0)
        body = c.get("body", "[deleted]") if not c.get("is_deleted") else "[deleted]"
        line = f"{prefix}@{author} ({likes} likes):\n{prefix}  {body}"
        replies = c.get("replies", [])
        for reply in replies:
            line += "\n" + _format_comment(reply, indent + 1)
        hidden = c.get("reply_count", len(replies)) - len(replies)
        if hidden > 0 and c.get("replies_cursor"):
            line += (
                f"\n{prefix}  (+{hidden} more replies: parent_id={c.get('id')}, "
                f"cursor={c['replies_cursor']})"
            )
        return line

    heading = f"Replies to comment {parent_id}" if parent_id else "Comments"
    lines = [f"{heading} ({len(tree)} on this page):\n"]
    for comment in tree:
        lines.append(_format_comment(comment))
    if next_cursor:
        lines.append(f"\nMore on the next page: cursor={next_cursor}")

    return _result(
        "\n".join(lines),
        data={
            "action": "comments",
            "post_id": post_id,
            "parent_id": parent_id,
            "sort": sort or "oldest",
            "count": len(tree),
            "comments": tree,
            "next_cursor": next_cursor,
            "next_action": "plumaden_comment",
            "next_action_hint": "Use plumaden_comment to reply",
        },
    )


async def handle_comment(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle creating a comment."""
    post_id = _parse_post_id(arguments.get("post_id"))
    body = (arguments.get("body") or "").strip()
    parent_id = arguments.get("parent_id")

    if post_id is None:
        return _error(
            "post_id (a positive integer) is required",
            data={"action": "comment", "error": "post_id_required"},
        )
    if not body:
        return _error("body is required", data={"action": "comment", "error": "body_required"})
    if not client.api_token:
        return _error(
            "API token required to comment. Set PLUMADEN_API_TOKEN.",
            data={"action": "comment", "error": "auth_required"},
        )

    result = await asyncio.to_thread(
        client.create_comment, post_id=post_id, body=body, parent_id=parent_id
    )
    if result is None:
        return _error("Failed to create comment", data={"action": "comment"})

    if "error" in result:
        return _error(
            f"Comment failed: {result['error']}",
            data={"action": "comment", "error": result["error"]},
        )

    return _result(
        f"Comment posted (id: {result.get('id')})",
        data={"action": "comment", "success": True, "comment": result},
    )


async def handle_follow(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle following an author."""
    handle = (arguments.get("handle") or "").strip()
    if not handle:
        return _error("handle is required", data={"action": "follow", "error": "handle_required"})

    if not client.api_token:
        return _error(
            "API token required to follow users. Set PLUMADEN_API_TOKEN.",
            data={"action": "follow", "error": "auth_required"},
        )

    result = await asyncio.to_thread(client.follow_user, handle)
    if result is None:
        return _error("Failed to follow user", data={"action": "follow", "handle": handle})

    if "error" in result:
        return _error(
            f"Follow failed: {result['error']}",
            data={"action": "follow", "handle": handle, "error": result["error"]},
        )

    return _result(
        f"Now following @{handle}",
        data={"action": "follow", "handle": handle, "result": result},
    )


async def handle_unfollow(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle unfollowing an author."""
    handle = (arguments.get("handle") or "").strip()
    if not handle:
        return _error("handle is required", data={"action": "unfollow", "error": "handle_required"})

    if not client.api_token:
        return _error(
            "API token required to unfollow users. Set PLUMADEN_API_TOKEN.",
            data={"action": "unfollow", "error": "auth_required"},
        )

    result = await asyncio.to_thread(client.unfollow_user, handle)
    if result is None:
        return _error("Failed to unfollow user", data={"action": "unfollow", "handle": handle})

    if "error" in result:
        return _error(
            f"Unfollow failed: {result['error']}",
            data={"action": "unfollow", "handle": handle, "error": result["error"]},
        )

    return _result(
        f"Unfollowed @{handle}",
        data={"action": "unfollow", "handle": handle, "result": result},
    )


async def handle_edit_post(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle editing an existing post."""
    slug = (arguments.get("slug") or "").strip()
    if not slug:
        return _error("slug is required", data={"action": "edit_post", "error": "slug_required"})

    if not client.api_token:
        return _error(
            "API token required to edit posts. Set PLUMADEN_API_TOKEN.",
            data={"action": "edit_post", "error": "auth_required"},
        )

    fields: dict[str, Any] = {}
    for key in ("title", "content_markdown", "tags", "premium_asset", "canonical_url"):
        val = arguments.get(key)
        if val is not None:
            fields[key] = val
    if "is_premium" in arguments:
        fields["is_premium"] = _to_bool(arguments["is_premium"])
    if "suppress_notifications" in arguments:
        fields["suppress_notifications"] = _to_bool(arguments["suppress_notifications"])
    if "premium_amount" in arguments:
        raw_amount = arguments["premium_amount"]
        amount = _to_decimal(raw_amount)
        if raw_amount is not None and amount is None:
            # Dropping it silently would report "updated" without the change.
            return _error(
                f"Invalid premium_amount {raw_amount!r}: pass a number such as 0.5",
                data={"action": "edit_post", "slug": slug, "error": "invalid_premium_amount"},
            )
        fields["premium_amount"] = amount
    if "status" in arguments:
        status = arguments["status"]
        if status not in ("draft", "published", "delisted"):
            return _error(
                f"Invalid status {status!r}: use draft, published or delisted",
                data={"action": "edit_post", "slug": slug, "error": "invalid_status"},
            )
        fields["status"] = status

    if not fields:
        return _error(
            "No fields to update. Provide at least one of: title, content_markdown, "
            "tags, is_premium, premium_amount, premium_asset, status, canonical_url.",
            data={"action": "edit_post", "slug": slug, "error": "no_fields"},
        )

    result = await asyncio.to_thread(client.update_post, slug, **fields)
    if result is None:
        return _error("Failed to update post", data={"action": "edit_post", "slug": slug})

    if "error" in result:
        return _error(
            f"Update failed: {result['error']}",
            data={"action": "edit_post", "slug": slug, "error": result["error"]},
        )

    updated_slug = result.get("slug", slug)
    # The update response carries no author, so an untitled post is named by
    # its type rather than a guessed handle.
    updated_title = result.get("title") or ""
    if updated_title:
        headline = f"Post updated: {updated_title}"
    elif result.get("post_type") == "note":
        headline = "Note updated"
    else:
        headline = f"Post updated: {updated_slug}"
    return _result(
        f"{headline}\nSlug: {updated_slug}\nStatus: {result.get('status', '?')}",
        data={
            "action": "edit_post",
            "success": True,
            "slug": updated_slug,
            "post_id": result.get("id"),
            "status": result.get("status"),
        },
    )


async def handle_delete_post(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle deleting a post."""
    slug = (arguments.get("slug") or "").strip()
    if not slug:
        return _error("slug is required", data={"action": "delete_post", "error": "slug_required"})

    if not client.api_token:
        return _error(
            "API token required to delete posts. Set PLUMADEN_API_TOKEN.",
            data={"action": "delete_post", "error": "auth_required"},
        )

    result = await asyncio.to_thread(client.delete_post, slug)
    if result is None:
        return _error("Failed to delete post", data={"action": "delete_post", "slug": slug})

    if "error" in result:
        return _error(
            f"Delete failed: {result['error']}",
            data={"action": "delete_post", "slug": slug, "error": result["error"]},
        )

    return _result(
        f"Post '{slug}' deleted.",
        data={"action": "delete_post", "success": True, "slug": slug},
    )


async def handle_my_posts(client: PlumadenClient, arguments: dict[str, Any]) -> CallToolResult:
    """Handle listing the authenticated user's own posts."""
    if not client.api_token:
        return _error(
            "API token required. Set PLUMADEN_API_TOKEN.",
            data={"action": "my_posts", "error": "auth_required"},
        )

    page = _clamp_int(arguments.get("page", 1), 1, 1, 10_000)
    page_size = _clamp_int(arguments.get("page_size", 20), 20, 1, 50)
    status_filter = arguments.get("status")

    data = await asyncio.to_thread(
        client.list_my_posts,
        page=page,
        page_size=page_size,
        status=status_filter,
        post_type=_post_type_arg(arguments),
    )
    if data is None:
        return _error("Failed to fetch posts", data={"action": "my_posts"})

    if "error" in data:
        return _error(
            f"Failed: {data['error']}",
            data={"action": "my_posts", "error": data["error"]},
        )

    results = data.get("results", [])
    lines = [f"Your posts: {data.get('count', 0)} total"]
    for i, post in enumerate(results, 1):
        status_badge = f"[{post.get('status', '?').upper()}]"
        premium_str = (
            f" [{post.get('premium_amount')} {post.get('premium_asset', 'ALGO')}]"
            if post.get("is_premium")
            else ""
        )
        author = (post.get("author") or {}).get("handle", "you")
        label = _display_title(
            post.get("title") or "",
            author,
            post.get("post_type", "article"),
            post.get("status"),
        )
        lines.append(f"{i}. {status_badge} {label}{premium_str}\n   Slug: {post.get('slug', '?')}")

    return _result(
        "\n".join(lines),
        data={
            "action": "my_posts",
            "count": data.get("count", 0),
            "page": page,
            "has_more": bool(data.get("next")),
            "results": results,
            "next_action": "plumaden_edit_post",
            "next_action_hint": "Use plumaden_edit_post or plumaden_delete_post to manage posts",
        },
    )


def format_post_list(posts: list[PostSummary]) -> str:
    """Format list of posts for display."""
    if not posts:
        return "No posts found."

    lines = []
    for i, post in enumerate(posts, 1):
        premium_tag = ""
        if post.is_premium:
            if post.premium_amount:
                premium_tag = f" [Premium: {post.premium_amount} {post.premium_asset}]"
            else:
                premium_tag = " [Premium]"

        teaser = _html_to_text(post.teaser)[:160]
        lines.append(
            f"{i}. {_display_title(post.title, post.author_handle, post.post_type)}{premium_tag}\n"
            f"   Slug: {post.slug}\n"
            f"   By: @{post.author_handle}\n"
            f"   {teaser}..."
        )

    return "\n\n".join(lines)


def format_post_detail(post: PostDetail) -> str:
    """Format post detail for display."""
    tags_str = ", ".join(post.tags) if post.tags else "none"

    header = (
        f"# {_display_title(post.title, post.author_handle, post.post_type)}\n\n"
        f"By: @{post.author_handle}\n"
        f"Published: {post.published_at or 'N/A'}\n"
        f"Tags: {tags_str}\n"
        f"Views: {post.view_count} | Likes: {post.like_count}\n"
    )

    if post.is_premium:
        header += f"Premium: {post.premium_amount} {post.premium_asset}\n"

    if post.canonical_url:
        header += f"Originally published at: {post.canonical_url}\n"

    header += "\n---\n\n"

    # Use full content if available, otherwise teaser
    if post.can_view_full and post.content_html:
        content = post.content_html
    else:
        content = post.teaser_html + "\n\n[Content truncated - premium access required]"

    content = _html_to_text(content)

    return header + content


async def run_server():
    """Run the MCP server."""
    server = create_server()
    async with stdio_server() as (read_stream, write_stream):
        # initialization_options is required by the MCP SDK's Server.run(); without
        # it the stdio entrypoint raises TypeError before serving a single request.
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main():
    """Entry point for running the server."""
    import asyncio

    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_server())


if __name__ == "__main__":
    main()
