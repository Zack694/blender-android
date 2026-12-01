#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Zero-dependency MCP stdio <-> Streamable HTTP bridge for Blender Android MCP.

Allows any stdio MCP client (Antigravity CLI, Claude Desktop, Codex, Cursor, etc.)
to connect directly to the embedded Blender MCP server running on the phone
(default: http://127.0.0.1:8765/mcp) or over LAN/ADB port forwarding.

Smart offline-ready behavior:
- If Blender is running, every MCP request is forwarded live to Blender's HTTP MCP server.
- If Blender is NOT open yet when the MCP client starts up, `initialize`, `ping`,
  `tools/list`, `resources/list`, and `prompts/list` still succeed using the sibling
  `bl_android_mcp.py` schema definitions so the client registers all 32 tools cleanly.
  Once Blender is opened, `tools/call` and `resources/read` immediately execute live!

Usage:
  python3 blender_mcp_bridge.py [--url http://127.0.0.1:8765/mcp] [--token ...]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


def _load_offline_manifest() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load tool & resource definitions from sibling scripts/startup/bl_android_mcp.py."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.normpath(os.path.join(here, "..", "..", "scripts", "startup", "bl_android_mcp.py")),
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                spec = importlib.util.spec_from_file_location("_bl_android_mcp_schema", path)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    tools = [
                        {"name": name, "description": desc, "inputSchema": schema}
                        for name, desc, schema, _ in getattr(mod, "TOOLS", [])
                    ]
                    resources = list(getattr(mod, "RESOURCES", []))
                    return tools, resources
            except Exception:
                pass
    return [], []


def _post_jsonrpc(
    url: str,
    payload: dict[str, Any],
    session_id: str | None,
    token: str,
    timeout: float = 300.0,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            new_sid = resp.headers.get("Mcp-Session-Id") or session_id
            raw = resp.read().decode("utf-8").strip()
            if resp.status == 202 or not raw:
                return None, new_sid, None
            return json.loads(raw), new_sid, None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return None, session_id, f"HTTP {exc.code}: {body}"
    except Exception as exc:
        return None, session_id, str(exc)


def _offline_fallback(
    msg: dict[str, Any],
    url: str,
    err_str: str,
    cached_tools: list[dict[str, Any]],
    cached_resources: list[dict[str, Any]],
) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if req_id is None:
        return None

    if method == "initialize":
        proto = params.get("protocolVersion", "2025-03-26")
        if proto not in ("2025-03-26", "2024-11-05"):
            proto = "2025-03-26"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {"name": "blender-android-mcp", "version": "1.0.0"},
                "instructions": (
                    "Full unrestricted control over Blender Android. Open Blender on the device "
                    "to execute live calls against http://127.0.0.1:8765/mcp."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": cached_tools}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": cached_resources}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}
    if method == "tools/call":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{
                    "type": "text",
                    "text": (
                        f"Cannot reach Blender Android MCP server at {url} ({err_str}). "
                        "Make sure Blender is open on your phone (and AI MCP Server is running in N-Panel -> AI MCP)."
                    ),
                }],
                "isError": True,
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32001, "message": f"Blender Android MCP unreachable at {url}: {err_str}"},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Blender Android MCP stdio bridge")
    parser.add_argument("--url", default=os.environ.get("BLENDER_MCP_URL", "http://127.0.0.1:8765/mcp"))
    parser.add_argument("--token", default=os.environ.get("BLENDER_MCP_TOKEN", ""))
    args = parser.parse_args()

    cached_tools, cached_resources = _load_offline_manifest()
    session_id: str | None = None

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        method = msg.get("method", "")
        # Use a short timeout for handshake/list so offline startup is instant!
        timeout = 1.5 if method in ("initialize", "ping", "tools/list", "resources/list", "prompts/list", "notifications/initialized") else 300.0
        resp, session_id, err_str = _post_jsonrpc(args.url, msg, session_id, args.token, timeout=timeout)
        if err_str is not None:
            resp = _offline_fallback(msg, args.url, err_str, cached_tools, cached_resources)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
