# ADR-0089: DSH opt-in recall 与独立远程 MCP bridge

Date: 2026-11-19
Status: Accepted

## Context

DSH integration has separate jobs: per-call attribution for tools already exposed by Lantai, optional pre-step retrieval for a human turn, and a standalone remote MCP bridge for DSH installations that cannot launch the local server. These must not implicitly become automatic dialogue ingestion or share a session-wide mutable identity.

## Decision

Update (2026-11-19): the recall activation clause in item 2 is suspended by [ADR-0090](0090-mainline-workspace-safety-contracts.md). The separate MCP attribution adapter and explicit bridge remain supported; the recall research bundle rejects activation before side effects.

1. Keep the existing `lantai-attribution` tool adapter separate. It forwards bounded per-call attribution; the label is not authentication or an ACL.
2. Ship `lantai-recall` as a separate disabled-by-default Host bundle. It only runs after admission of a human main-session turn, requires an exact workspace allowlist, bounds text/output/time, blocks common credential-like material, and leaves normal session admission untouched. It does not register MCP tools, write dialogue, or checkpoint data.
3. Document that selected user text is sent to the configured Lantai service and returned excerpts become persisted conversation content. Disabling or revoking later does not erase those transcripts. Test with synthetic data and a dedicated service credential.
4. Ship `lantai-mcp-bridge` as a standalone stdio client. It never imports local Settings or opens the local database; it requires exactly one explicit API credential, defaults to HTTPS, disables redirects/proxy discovery, limits request/response size and timeout, and redacts upstream bodies.
5. Permit plaintext HTTP only with a separate opt-in and a literal loopback IP. Do not accept arbitrary hostnames or use transport session IDs as business identity.

### Request-scoped bridge protocol compatibility (B3)

Both `lantai/cli/mcp_bridge.py` and the standalone `scripts/lantai_mcp_bridge.py`
accept the modern reserved version and client-capability metadata with the same
validation order as `lantai/cli/mcp_protocol.py`. Either reserved key opts into
strict validation before any HTTP dispatch; unsupported versions return `-32022`
with supported/requested version data and do not retry a potentially accepted write.
Notifications remain response-free. Without reserved metadata, the legacy
handshake keeps its `2024-11-05` fallback and existing response shapes.

`server/discover` is local and advertises only the bridge's tool capability;
the bridges do not implement the local server's app resources. Modern tool lists
are sorted, complete, private, and have zero cache lifetime. Modern tool results
are complete; `initialize` is legacy-only. Client capabilities belong to the
individual request and never alter the tool allowlist or authentication. The
REST service has no MCP metadata contract, so protocol metadata terminates at the
bridge; existing allowlisted business fields and standalone attribution labels
retain their prior forwarding rules.

The bridge scripts intentionally retain small standard-library-only protocol
copies so that direct isolated execution and copying the standalone script do
not require installing Lantai or loading local settings. Subprocess/HTTP contract
tests cover both copies alongside the existing local stdio protocol suite.

## Compatibility and rollback

Both integrations are opt-in and additive. Existing local MCP and `include:mcp-lantai` setups continue unchanged. Disable the recall bundle or remove the bridge configuration to roll back. Attribution persistence is independent; do not delete schema-v46 records as an integration rollback.

## Verification

Recall: four Node loopback Host tests. Remote bridge: five subprocess stdio/HTTP tests using synthetic credentials and a loopback peer. These verify isolated adapter behavior; they do not authorize a production workspace, validate real credentials, or count as a human DSH GUI acceptance.
