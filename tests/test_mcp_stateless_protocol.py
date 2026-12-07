"""Dual-era MCP contracts through real stdio and isolated persistent stores."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from lantai.cli import mcp
from tests.test_mcp_app_protocol import (
    DEFAULT_TOOLS,
    ROOT,
    UI_EXTENSION,
    UI_MIME,
    UI_RESOURCE,
    _initialize_frame,
)

VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
MODERN_VERSION = "2026-07-28"


def modern_frame(request_id: int, method: str, *, apps: bool = False, **params) -> dict:
    capabilities = {"extensions": {UI_EXTENSION: {"mimeTypes": [UI_MIME]}}} if apps else {}
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": {
            **params,
            "_meta": {VERSION_KEY: MODERN_VERSION, CAPABILITIES_KEY: capabilities},
        },
    }


def run_stdio(tmp_path: Path, frames: list[dict]) -> dict[int, dict]:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    env = dict(os.environ)
    env.update(
        LANTAI_HOME=str(home),
        REMEMBRANCE_HOME=str(home),
        DATABASE_URL=f"sqlite:///{(home / 'remembrance.db').as_posix()}",
        CHROMADB_PATH=str(home / ".chromadb"),
        PYTHONPATH=str(ROOT),
        OPENAI_API_KEY="test-key",
        OPENAI_BASE_URL="http://127.0.0.1:9/v1",
        ANONYMIZED_TELEMETRY="False",
        PYTHONIOENCODING="utf-8",
        LANTAI_MCP_PROFILE="core",
    )
    for name in ("API_KEY", "RERANKER_API_KEY", "MCP_TOOL_PROFILE"):
        env.pop(name, None)
    bootstrap = (
        "from lantai.storage.db import init_db; init_db(); "
        "from lantai.storage.vector_store import get_vector_store; "
        "store = get_vector_store(); "
        "from lantai.cli.mcp import main; main()"
    )
    proc = subprocess.run(
        [sys.executable, "-c", bootstrap],
        input="\n".join(json.dumps(frame) for frame in frames) + "\n",
        capture_output=True,
        cwd=ROOT,
        env=env,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-6000:]
    assert (home / "remembrance.db").is_file()
    assert (home / ".chromadb" / "chroma.sqlite3").is_file()
    responses = [json.loads(line) for line in proc.stdout.splitlines()]
    assert all(response["jsonrpc"] == "2.0" for response in responses)
    ids = [response["id"] for response in responses]
    assert len(ids) == len(set(ids))
    assert set(ids) == {frame["id"] for frame in frames if "id" in frame}
    return {response["id"]: response for response in responses}


def test_stdio_discover_without_initialize(tmp_path):
    responses = run_stdio(tmp_path, [modern_frame(1, "server/discover")])
    result = responses[1]["result"]
    assert result["supportedVersions"] == ["2026-07-28", "2024-11-05"]
    assert result["capabilities"] == {"tools": {}, "resources": {}}
    assert result["resultType"] == "complete"
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "public"
    assert result["_meta"][SERVER_INFO_KEY] == {"name": "lantai", "version": "0.70.0"}
    assert "serverInfo" not in result
    assert "tools" not in result


def test_stdio_modern_capabilities_are_per_request_and_lists_are_private(tmp_path):
    frames = [
        modern_frame(1, "tools/list", apps=True),
        modern_frame(2, "resources/list", apps=True),
        modern_frame(3, "resources/read", apps=True, uri=UI_RESOURCE),
        modern_frame(4, "tools/list"),
        modern_frame(5, "resources/list"),
        modern_frame(6, "resources/read", uri=UI_RESOURCE),
        {"jsonrpc": "2.0", "id": 7, "method": "tools/list"},
        modern_frame(8, "tools/list", apps=True),
    ]
    responses = run_stdio(tmp_path, frames)
    app_tools = responses[1]["result"]["tools"]
    assert {tool["name"] for tool in app_tools} == DEFAULT_TOOLS
    names = [tool["name"] for tool in app_tools]
    assert names == sorted(names)
    assert responses[8]["result"] == responses[1]["result"]
    assert any("ui" in tool.get("_meta", {}) for tool in app_tools)
    for request_id in (4, 7):
        assert all(
            "ui" not in tool.get("_meta", {}) for tool in responses[request_id]["result"]["tools"]
        )
    assert "resultType" not in responses[7]["result"]
    for request_id in (1, 2, 4, 5, 8):
        result = responses[request_id]["result"]
        assert result["resultType"] == "complete"
        assert result["ttlMs"] == 0
        assert result["cacheScope"] == "private"
    assert [resource["uri"] for resource in responses[2]["result"]["resources"]] == [UI_RESOURCE]
    assert responses[3]["result"]["resultType"] == "complete"
    assert responses[3]["result"]["contents"][0]["mimeType"] == UI_MIME
    assert responses[5]["result"]["resources"] == []
    assert responses[6]["error"]["code"] == -32602


def test_stdio_unsupported_version_rejected_before_dispatch_and_child_survives(tmp_path):
    frames = []
    for request_id, method in enumerate(
        ("server/discover", "tools/list", "initialize", "tools/call"), 1
    ):
        frame = modern_frame(
            request_id, method, apps=True, name="add", arguments={"content": "synthetic"}
        )
        frame["params"]["_meta"][VERSION_KEY] = "9999-01-01"
        frames.append(frame)
    frames.extend([modern_frame(5, "server/discover"), {"id": 6, "method": "ping"}])
    responses = run_stdio(tmp_path, frames)
    for request_id in range(1, 5):
        assert responses[request_id]["error"] == {
            "code": -32022,
            "message": "Unsupported protocol version",
            "data": {"supported": ["2026-07-28"], "requested": "9999-01-01"},
        }
    assert responses[5]["result"]["supportedVersions"] == ["2026-07-28", "2024-11-05"]
    assert responses[6]["result"] == {}


def test_stdio_invalid_modern_metadata_and_notifications_leave_server_alive(tmp_path):
    frames = []
    for request_id, meta in enumerate(
        (
            {CAPABILITIES_KEY: {}},
            {VERSION_KEY: None, CAPABILITIES_KEY: {}},
            {VERSION_KEY: MODERN_VERSION},
            {VERSION_KEY: MODERN_VERSION, CAPABILITIES_KEY: []},
        ),
        1,
    ):
        frames.append({"id": request_id, "method": "tools/list", "params": {"_meta": meta}})
    frames.extend(
        [
            {
                "method": "notifications/initialized",
                "params": {"_meta": {VERSION_KEY: "unsupported"}},
            },
            modern_frame(5, "tools/call", name="mem_recent", arguments={"limit": 1}),
        ]
    )
    responses = run_stdio(tmp_path, frames)
    for request_id in range(1, 5):
        assert responses[request_id]["error"]["code"] == -32602
    result = responses[5]["result"]
    assert result["resultType"] == "complete"
    assert json.loads(result["content"][0]["text"])["memories"] == []


@pytest.mark.parametrize("legacy_apps", [False, True])
def test_concurrent_modern_requests_do_not_read_or_mutate_legacy_session(legacy_apps):
    session = mcp.McpAppSession()
    mcp.handle(_initialize_frame(supports_ui=legacy_apps), session=session)
    start = Barrier(2)

    def discover(apps):
        start.wait(timeout=10)
        tools = mcp.handle(modern_frame(10, "tools/list", apps=apps), session=session)["result"][
            "tools"
        ]
        resources = mcp.handle(modern_frame(11, "resources/list", apps=apps), session=session)[
            "result"
        ]["resources"]
        return tools, resources

    with ThreadPoolExecutor(max_workers=2) as executor:
        app = executor.submit(discover, True)
        plain = executor.submit(discover, False)
        app_tools, app_resources = app.result(timeout=15)
        plain_tools, plain_resources = plain.result(timeout=15)
    assert any("ui" in tool.get("_meta", {}) for tool in app_tools)
    assert all("ui" not in tool.get("_meta", {}) for tool in plain_tools)
    assert app_resources and plain_resources == []
    assert session.supports_mcp_apps is legacy_apps
    legacy = mcp.handle({"id": 12, "method": "resources/list"}, session=session)["result"]
    assert bool(legacy["resources"]) is legacy_apps
    app_tools[0]["inputSchema"]["caller-owned"] = True
    assert all("caller-owned" not in tool["inputSchema"] for tool in mcp.TOOLS.values())


def test_concurrent_stdio_children_keep_request_capabilities_isolated(tmp_path):
    start = Barrier(2)

    def discover(apps):
        start.wait(timeout=10)
        return run_stdio(
            tmp_path / str(apps),
            [
                modern_frame(1, "tools/list", apps=apps),
                modern_frame(2, "resources/list", apps=apps),
            ],
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        app = executor.submit(discover, True)
        plain = executor.submit(discover, False)
        app_responses = app.result(timeout=65)
        plain_responses = plain.result(timeout=65)
    assert any("ui" in tool.get("_meta", {}) for tool in app_responses[1]["result"]["tools"])
    assert all("ui" not in tool.get("_meta", {}) for tool in plain_responses[1]["result"]["tools"])
    assert app_responses[2]["result"]["resources"]
    assert plain_responses[2]["result"]["resources"] == []


def test_stdio_legacy_handshake_keeps_version_fallback_and_session(tmp_path):
    frames = []
    for request_id, version in enumerate(
        ("2024-11-05", "2025-11-25", "2026-07-28", "9999-01-01"), 1
    ):
        frame = _initialize_frame(supports_ui=True)
        frame["id"] = request_id
        frame["params"]["protocolVersion"] = version
        frames.append(frame)
    frames.extend(
        [
            {"method": "notifications/initialized"},
            modern_frame(5, "resources/list"),
            {"id": 6, "method": "resources/list"},
            modern_frame(7, "initialize", apps=False),
            {"id": 8, "method": "resources/list"},
        ]
    )
    responses = run_stdio(tmp_path, frames)
    for request_id in range(1, 5):
        assert responses[request_id]["result"] == {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "lantai", "version": "0.70.0"},
        }
    assert responses[5]["result"]["resources"] == []
    assert responses[7]["error"]["code"] == -32601
    assert responses[6]["result"] == responses[8]["result"]
    assert responses[6]["result"]["resources"]
