"""Both standalone bridge entry points over real stdio and loopback HTTP."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import test_mcp_bridge as bridge_support

TOKEN = bridge_support.TOKEN
peer = bridge_support.peer
read_replies = bridge_support.read_replies

ROOT = Path(__file__).resolve().parents[1]
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
MODERN_VERSION = "2026-07-28"


def modern(request_id, method, **params):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": {
            **params,
            "_meta": {VERSION_KEY: MODERN_VERSION, CAPABILITIES_KEY: {}},
        },
    }


@pytest.fixture(params=["packaged", "standalone"])
def bridge_client(request, tmp_path, peer):
    url, received = peer
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR"}
    }
    if request.param == "packaged":
        entry = ROOT / "lantai" / "cli" / "mcp_bridge.py"
        env.update(
            LANTAI_BRIDGE_BASE_URL=url,
            LANTAI_BRIDGE_API_KEY=TOKEN,
            LANTAI_BRIDGE_ALLOW_LOOPBACK_HTTP="1",
        )
    else:
        # A copied script with isolated Python proves it needs no installed package.
        entry = tmp_path / "lantai_mcp_bridge.py"
        entry.write_bytes((ROOT / "scripts" / entry.name).read_bytes())
        (tmp_path / "lantai_remote.conf").write_text(
            json.dumps({"host": "127.0.0.1", "port": int(url.rsplit(":", 1)[1]), "api_key": TOKEN}),
            encoding="utf-8",
        )

    def run(*frames):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(entry)],
            input=("\n".join(json.dumps(frame) for frame in frames) + "\n").encode(),
            capture_output=True,
            cwd=tmp_path,
            env=env,
            timeout=15,
        )
        replies = read_replies(proc)
        assert set(replies) == {frame["id"] for frame in frames if "id" in frame}
        assert TOKEN.encode() not in proc.stdout + proc.stderr
        return replies

    return run, received, request.param


def test_bridge_discovery_is_local_and_truthfully_advertises_only_tools(bridge_client):
    run, received, _kind = bridge_client
    replies = run(
        modern(1, "server/discover"), {"jsonrpc": "2.0", "id": 2, "method": "server/discover"}
    )
    assert replies[1]["result"] == replies[2]["result"]
    result = replies[1]["result"]
    assert result["supportedVersions"] == ["2026-07-28", "2024-11-05"]
    assert result["capabilities"] == {"tools": {}}
    assert result["resultType"] == "complete"
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "public"
    assert result["_meta"][SERVER_INFO_KEY]["name"] == "lantai-remote"
    assert "serverInfo" not in result
    assert "tools" not in result
    assert received == []


def test_bridge_rejects_bad_modern_metadata_before_http_and_keeps_serving(bridge_client):
    run, received, _kind = bridge_client
    frames = []
    for request_id, method in enumerate(
        ("server/discover", "tools/list", "initialize", "tools/call", "ping"), 1
    ):
        frame = modern(request_id, method, name="raw_add", arguments={"content": "must not write"})
        frame["params"]["_meta"][VERSION_KEY] = "9999-01-01"
        frames.append(frame)
    invalid_metadata = [
        {CAPABILITIES_KEY: {}},
        {VERSION_KEY: None, CAPABILITIES_KEY: {}},
        {VERSION_KEY: MODERN_VERSION},
        {VERSION_KEY: MODERN_VERSION, CAPABILITIES_KEY: []},
    ]
    frames.extend(
        {"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {"_meta": meta}}
        for index, meta in enumerate(invalid_metadata, 6)
    )
    notification = modern(10, "notifications/initialized")
    del notification["id"]
    notification["params"]["_meta"][VERSION_KEY] = "unsupported"
    replies = run(*frames, notification, modern(10, "ping"))
    for request_id in range(1, 6):
        assert replies[request_id]["error"] == {
            "code": -32022,
            "message": "Unsupported protocol version",
            "data": {"supported": [MODERN_VERSION], "requested": "9999-01-01"},
        }
    for request_id in range(6, 10):
        assert replies[request_id]["error"]["code"] == -32602
    assert replies[10]["result"] == {}
    assert received == []


def test_bridge_modern_calls_use_real_http_and_legacy_fallback_stays_unchanged(bridge_client):
    run, received, _kind = bridge_client
    capable_list = modern(2, "tools/list")
    capable_list["params"]["_meta"][CAPABILITIES_KEY] = {
        "extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}},
        "user_id": "must-not-become-identity",
    }
    capable_call = modern(3, "tools/call", name="search", arguments={"query": "synthetic lookup"})
    capable_call["params"]["_meta"].update(capable_list["params"]["_meta"])
    replies = run(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "9999-01-01", "capabilities": {}},
        },
        capable_list,
        capable_call,
        modern(4, "tools/list"),
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
        modern(6, "initialize"),
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "search",
                "arguments": {"query": "legacy lookup"},
                "_meta": {"unrelated": True},
            },
        },
        modern(8, "tools/call", name="search", arguments={"query": "503"}),
        modern(9, "tools/call", name="shishi_vault", arguments={}),
    )
    assert replies[1]["result"]["protocolVersion"] == "2024-11-05"
    assert replies[1]["result"]["capabilities"] == {"tools": {}}
    assert "resultType" not in replies[1]["result"]
    assert replies[2]["result"] == replies[4]["result"]
    modern_list = replies[2]["result"]
    names = [tool["name"] for tool in modern_list["tools"]]
    assert names == sorted(names)
    assert modern_list["tools"] == sorted(
        replies[5]["result"]["tools"], key=lambda tool: tool["name"]
    )
    assert all("ui" not in tool.get("_meta", {}) for tool in modern_list["tools"])
    assert modern_list["resultType"] == "complete"
    assert modern_list["ttlMs"] == 0
    assert modern_list["cacheScope"] == "private"
    assert set(replies[5]["result"]) == {"tools"}
    assert replies[6]["error"]["code"] == -32601
    assert replies[9]["error"]["code"] == -32602
    for request_id in (3, 7):
        assert json.loads(replies[request_id]["result"]["content"][0]["text"])["ok"] is True
    for request_id in (3, 8):
        assert replies[request_id]["result"]["resultType"] == "complete"
    assert "resultType" not in replies[7]["result"]
    assert replies[8]["result"]["isError"] is True
    assert len(received) == 3
    assert [body["query"] for _, _, _, body in received] == [
        "synthetic lookup",
        "legacy lookup",
        "503",
    ]
    for _, path, headers, body in received:
        headers = {key.lower(): value for key, value in headers.items()}
        assert path == "/search"
        assert headers["x-api-key"] == TOKEN
        assert set(body) == {"query", "top_k"}
        assert not any(
            key.lower() in {"x-user-id", "x-tenant-id", "x-session-id"} for key in headers
        )


def test_modern_metadata_preserves_each_bridges_existing_attribution_boundary(bridge_client):
    run, received, kind = bridge_client
    context = {"version": 1, "request_session_id": "host-A", "request_id": "call-A"}
    attributed = modern(1, "tools/call", name="search", arguments={"query": "attributed lookup"})
    attributed["params"]["_meta"].update(
        {"io.lantai/attribution": context, "user_id": "must-not-authenticate"}
    )
    invalid_version = modern(3, "tools/call", name="search", arguments={"query": "must not run"})
    invalid_version["params"]["_meta"][VERSION_KEY] = "2024-11-05"
    replies = run(
        attributed,
        modern(2, "tools/call", name="search", arguments={"query": "plain lookup"}),
        invalid_version,
    )
    assert replies[3]["error"] == {
        "code": -32022,
        "message": "Unsupported protocol version",
        "data": {"supported": [MODERN_VERSION], "requested": "2024-11-05"},
    }
    for request_id in (1, 2):
        assert replies[request_id]["result"]["resultType"] == "complete"
        assert json.loads(replies[request_id]["result"]["content"][0]["text"])["ok"] is True
    assert len(received) == 2
    for index, (_, path, headers, body) in enumerate(received):
        assert path == "/search"
        assert body.get("attribution") == (context if kind == "standalone" and index == 0 else None)
        assert set(body) <= {"query", "top_k", "attribution"}
        headers = {key.lower(): value for key, value in headers.items()}
        assert headers["x-api-key"] == TOKEN
        assert "x-session-id" not in headers
        assert "x-user-id" not in headers
