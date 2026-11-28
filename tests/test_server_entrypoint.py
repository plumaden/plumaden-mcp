"""The stdio entrypoint must actually start and serve MCP requests.

Regression coverage for a bug that made the entire MCP surface unreachable:
``run_server()`` called ``Server.run(read, write)`` without the SDK's required
``initialization_options``, so ``python -m plumaden_mcp`` — the command in
the README's Claude Desktop config, and the ``plumaden-mcp`` console script
shipped by ``packages/plumaden-mcp`` — died with ``TypeError`` before serving a
single request. All 24 tools were unreachable.

The rest of the suite calls ``create_server()`` and the ``handle_*`` functions
directly, which is why nothing caught it. This test drives the real subprocess
over stdio the way an MCP client does, so a broken entrypoint fails the build.
"""

import asyncio
import os
import sys

import pytest

pytestmark = pytest.mark.unit

mcp_client = pytest.importorskip("mcp.client.stdio", reason="MCP SDK not installed")
from mcp import ClientSession, StdioServerParameters  # noqa: E402

# Generous: covers interpreter startup on a cold CI runner. Bounded so a server
# that never completes the handshake fails instead of hanging the suite.
HANDSHAKE_TIMEOUT_SECONDS = 60


def _server_params() -> StdioServerParameters:
    env = dict(os.environ)
    env.update(
        {
            "PLUMADEN_API_URL": "http://localhost:1/api/v1/",
            # No wallet and no auto-pay budget: starting the server must never
            # depend on payment credentials being present.
            "PLUMADEN_MAX_AUTO_PAY": "0",
        }
    )
    env.pop("PLUMADEN_WALLET_MNEMONIC", None)
    env.pop("PLUMADEN_WALLET_FILE", None)
    return StdioServerParameters(command=sys.executable, args=["-m", "plumaden_mcp"], env=env)


async def _initialize_and_list_tools():
    async with mcp_client.stdio_client(_server_params()) as (read, write):
        async with ClientSession(read, write) as session:
            init_result = await session.initialize()
            listed = await session.list_tools()
            return init_result, listed


@pytest.mark.asyncio
async def test_stdio_entrypoint_completes_handshake_and_lists_tools():
    init_result, listed = await asyncio.wait_for(
        _initialize_and_list_tools(), timeout=HANDSHAKE_TIMEOUT_SECONDS
    )

    assert init_result.serverInfo.name
    tool_names = {tool.name for tool in listed.tools}
    # Spot-check the read path an agent starts from; a server that starts but
    # registers nothing is just as unusable as one that fails to start.
    assert {"plumaden_search", "plumaden_catalog", "plumaden_read"} <= tool_names
