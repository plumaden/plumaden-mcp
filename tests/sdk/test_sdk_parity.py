"""SDK parity with MCP tools (manifest invariant: "SDK parity with MCP tools").

Every MCP tool the server exposes must be backed by public PlumadenClient
API, so anything an agent can do over MCP is also scriptable via the SDK.
The mapping below is the checked contract: adding a TOOL_* constant to
plumaden_mcp.server without extending this mapping fails the first
test; mapping to a method the client doesn't have fails the second.
"""

import pytest

from plumaden_mcp import server as mcp_server
from plumaden_mcp.sdk import PlumadenClient

pytestmark = pytest.mark.unit

TOOL_CLIENT_METHODS = {
    mcp_server.TOOL_LIST: ["list_posts"],
    mcp_server.TOOL_READ: ["get_post"],
    mcp_server.TOOL_SEARCH: ["search_posts"],
    mcp_server.TOOL_CATALOG: ["api_get"],
    mcp_server.TOOL_AUTHORS: ["api_get"],
    mcp_server.TOOL_CHECK_PRICE: ["check_price"],
    mcp_server.TOOL_PURCHASE: ["purchase", "create_unlock_intent"],
    mcp_server.TOOL_CHECK_PAYMENT: ["check_intent_status", "trigger_intent_verification"],
    mcp_server.TOOL_WALLET_INFO: ["get_wallet_info"],
    mcp_server.TOOL_STATUS: ["get_status"],
    mcp_server.TOOL_RATE: ["rate_post"],
    mcp_server.TOOL_TRIBES: ["list_tribes"],
    mcp_server.TOOL_TRIBE: ["get_tribe"],
    mcp_server.TOOL_JOIN_TRIBE: ["join_tribe"],
    mcp_server.TOOL_SUBSCRIBE_TRIBE: [
        "create_tribe_subscription_intent",
        "pay_tribe_subscription_intent",
    ],
    mcp_server.TOOL_COMMENTS: ["get_comment_tree_page", "get_comment_tree"],
    mcp_server.TOOL_COMMENT: ["create_comment"],
    mcp_server.TOOL_FOLLOW: ["follow_user"],
    mcp_server.TOOL_UNFOLLOW: ["unfollow_user"],
    mcp_server.TOOL_POST: ["create_post"],
    mcp_server.TOOL_UPLOAD_IMAGE: ["upload_image"],
    mcp_server.TOOL_EDIT_POST: ["update_post"],
    mcp_server.TOOL_DELETE_POST: ["delete_post"],
    mcp_server.TOOL_MY_POSTS: ["list_my_posts"],
}


def test_every_mcp_tool_is_mapped():
    """A new MCP tool must declare which client method(s) back it."""
    tool_constants = {
        value
        for name, value in vars(mcp_server).items()
        if name.startswith("TOOL_") and isinstance(value, str)
    }
    missing = tool_constants - set(TOOL_CLIENT_METHODS)
    stale = set(TOOL_CLIENT_METHODS) - tool_constants
    assert not missing, f"MCP tools with no SDK mapping: {sorted(missing)}"
    assert not stale, f"Mapped tools that no longer exist: {sorted(stale)}"


def test_mapped_client_methods_exist():
    """Every mapped method must be present and callable on PlumadenClient."""
    for tool, methods in TOOL_CLIENT_METHODS.items():
        for method in methods:
            attr = getattr(PlumadenClient, method, None)
            assert callable(attr), f"{tool} expects PlumadenClient.{method} to exist"
