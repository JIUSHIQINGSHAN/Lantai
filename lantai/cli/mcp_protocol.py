"""Wire contracts for the legacy handshake and request-scoped stdio protocol."""

LEGACY_PROTOCOL_VERSION = "2024-11-05"
MODERN_PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_PROTOCOL_VERSIONS = (MODERN_PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION)
VERSION_META_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_META_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_META_KEY = "io.modelcontextprotocol/serverInfo"


def discovery_result() -> dict:
    """Only invariant server capabilities may be shared across clients."""
    return {
        "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "capabilities": {"tools": {}, "resources": {}},
        "resultType": "complete",
        "ttlMs": 0,
        "cacheScope": "public",
        "_meta": {SERVER_INFO_META_KEY: {"name": "lantai", "version": "0.70.0"}},
    }


def request_metadata(params: object) -> dict | None:
    """Presence of either reserved key opts into modern validation, even if malformed."""
    meta = params.get("_meta") if isinstance(params, dict) else None
    if isinstance(meta, dict) and (VERSION_META_KEY in meta or CAPABILITIES_META_KEY in meta):
        return meta
    return None


def validate_metadata(meta: dict) -> dict | None:
    """Validate modern requests without applying legacy version fallback."""
    requested = meta.get(VERSION_META_KEY)
    if not isinstance(requested, str):
        return {"code": -32602, "message": "protocolVersion must be a string"}
    if requested != MODERN_PROTOCOL_VERSION:
        return {
            "code": -32022,
            "message": "Unsupported protocol version",
            "data": {"supported": [MODERN_PROTOCOL_VERSION], "requested": requested},
        }
    if not isinstance(meta.get(CAPABILITIES_META_KEY), dict):
        return {"code": -32602, "message": "clientCapabilities must be an object"}
    return None


def complete_result(result: dict, *, modern: bool, listing: bool = False) -> dict:
    """Decorate the modern result whitelist while preserving legacy wire shapes."""
    if not modern:
        return result
    # Lists vary with the tool profile and request capabilities. Never share them.
    return {
        **result,
        "resultType": "complete",
        **({"ttlMs": 0, "cacheScope": "private"} if listing else {}),
    }
