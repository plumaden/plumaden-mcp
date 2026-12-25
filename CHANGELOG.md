# Changelog

All notable changes to `plumaden-mcp`. The release workflow refuses to publish a
version with no dated entry here.

## 0.1.3 — unreleased

- A payment the server refused after it was signed, for example at a daily spend
  cap, no longer blocks that post for good. The hold is dropped once the chain
  proves that the payment never landed and its signature has expired, about an
  hour after signing. Until then a retry still replays the same signed payment,
  so a post is never paid for twice.
- The error for a refused payment includes the server's reason.
- `plumaden_check_payment` on an expired checkout tells the agent to ask the user
  whether they already paid, instead of sending it to a new purchase. Plumaden
  still puts a late payment through, so buying again could charge them twice.
- Reads Algorand's network id in the short form too: `algorand:` and the first 32
  characters of the genesis hash, as CAIP-2 has it and as Plumaden's `PAYMENT-REQUIRED`
  header now writes it. This covers `PLUMADEN_NETWORK` and a server's 402. Buying from
  such a server already worked.
- The release workflow runs actions pinned to a commit.

## 0.1.2 — 2026-12-12

- Auto-pay sends the standard x402 v2 `PAYMENT-SIGNATURE` header by default
  (`protocol_version="avm_v2"`). The signed transaction and its resource-binding
  note are unchanged, and Plumaden accepts both formats. Set
  `PLUMADEN_X402_PROTOCOL=legacy` to keep sending `X-Payment`; any other value
  stops the server at startup.
- `plumaden_check_payment` treats `settlement_failed` as paid (the buyer has the
  post; only the creator payout failed), and its description says to poll until
  `is_complete`: refunded, expired, failed and cancelled end polling too.
- `plumaden_delete_post` and the publishing guide say that deleting removes
  buyers' access, that Plumaden refuses a delete while a payment could still
  land, and that `plumaden_edit_post` with `status="delisted"` takes a post down
  while buyers keep it.

## 0.1.1 — 2026-12-05

Security and payment-safety fixes from an audit.

- An invalid `PLUMADEN_WALLET_MNEMONIC` no longer writes the phrase to the log:
  algosdk's error quoted the words, and the server logged it.
- The balance check counts the account's minimum balance (0.1 ALGO plus 0.1 per
  opted-in asset), so a payment the chain would reject is refused before it is
  signed.
- A server-sent `decimals: 0` is kept, not read as 6; out-of-range decimals are
  refused.
- Slugs, handles and ids are percent-encoded as one path segment, so
  `../users/me` can no longer send a request to another endpoint.
- `PLUMADEN_NETWORK` accepts any case or the CAIP-2 id and refuses anything
  else, so the wallet and the network check always agree.
- A named `PLUMADEN_WALLET_FILE` that is missing no longer falls back silently
  to `PLUMADEN_WALLET_MNEMONIC`: the server starts with no wallet and logs a
  warning. A group- or world-readable one logs a warning.
- `Retry-After` sleeps are capped at 30 seconds (they could hang a tool call
  for hours).
- Writes, payment requests and requests carrying a receipt or intent token no
  longer follow redirects. Plain `http` to a non-loopback host is refused, by
  the server and the SDK client alike, unless `PLUMADEN_ALLOW_INSECURE_HTTP=1`.
- With a wallet but no `PLUMADEN_MAX_AUTO_PAY`, the server warns at startup and
  tells the agent that only a user-stated `max_price` limits a purchase.
- `plumaden_edit_post` refuses an invalid `status` or `premium_amount` instead
  of dropping it and reporting success.
- The journal only tightens a directory it creates (or the default
  `~/.plumaden`), never one the user already had, such as the home directory,
  a project or `/tmp`.
- Python 3.14 classifier (CI already tested it); dependabot ignores `mcp` 2.x.
- README: `PLUMADEN_MAX_SESSION_SPEND` is a lifetime budget, what `~/.plumaden/`
  holds, and the legacy `plumaden_x402` tool.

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
