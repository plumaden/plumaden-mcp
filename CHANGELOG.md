# Changelog

All notable changes to `plumaden-mcp`. The release workflow refuses to publish a
version with no dated entry here.

## 0.1.0 — 2026-11-27

First public release.

- MCP server over stdio (`plumaden-mcp`, or `python -m plumaden_mcp`): search,
  read, buy and publish on Plumaden. Write tools are listed only when an API
  token is set.
- Purchases auto-pay from a dedicated wallet within per-purchase and session
  caps, or return a QR / pay link for the human's own wallet. The client checks
  the server's `payTo` and asset metadata before signing.
- Python SDK (`plumaden_mcp.sdk`) with the same operations as the MCP tools.
- The publishing guide ships as the MCP resource `plumaden://publishing-guide`.
- Requires Python 3.11+ and the MCP SDK 1.22 or later (below 2.0).
