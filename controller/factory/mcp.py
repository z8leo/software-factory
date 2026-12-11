"""Read-only requirements MCP server (REQ-FAC-100).

Minimal MCP over streamable HTTP with JSON responses: ``initialize``, ``tools/list`` and
``tools/call``. Agents see only the requirement versions pinned in their work order, and
there are no write tools (AC2). Register the app's ``/mcp`` URL as an MCP service in
Unity Gateway to put it on the per-role allowlist (gateway/allowlists.yaml).
"""

from __future__ import annotations

import json

from .service import Factory, FactoryError

PROTOCOL_VERSION = "2025-06-18"

TOOLS = [
    {
        "name": "get_work_order",
        "description": "Return your work order: spec, branch, status and the pinned requirement versions.",
        "inputSchema": {"type": "object", "properties": {"work_order_id": {"type": "string"}},
                        "required": ["work_order_id"]},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_requirement",
        "description": "Return one requirement exactly as pinned in your work order (acceptance criteria, "
                       "non-goals, required verification). Other versions are not visible.",
        "inputSchema": {"type": "object", "properties": {"work_order_id": {"type": "string"},
                                                         "requirement_id": {"type": "string"}},
                        "required": ["work_order_id", "requirement_id"]},
        "annotations": {"readOnlyHint": True},
    },
]


def _result(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle(factory: Factory, msg: dict) -> dict:
    method, msg_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        return _result(msg_id, {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                                "serverInfo": {"name": "software-factory-requirements", "version": "1"}})
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        try:
            if name == "get_work_order":
                data = factory.agent_work_order(args["work_order_id"])
            elif name == "get_requirement":
                data = factory.agent_requirement(args["work_order_id"], args["requirement_id"])
            else:
                return _error(msg_id, -32602, f"unknown tool {name}")
        except (FactoryError, KeyError) as exc:
            return _result(msg_id, {"isError": True, "content": [{"type": "text", "text": str(exc)}]})
        return _result(msg_id, {"content": [{"type": "text", "text": json.dumps(data, default=str, indent=2)}]})
    return _error(msg_id, -32601, f"method not found: {method}")
