"""Authenticated, stateless MCP controls for the benchmark."""
import base64
import json

from fastapi import HTTPException
from fastapi.responses import Response

from .rpc import call


def tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required,
                            "additionalProperties": False}}


TEXT = {"type": "string"}
TARGET = {"name": TEXT, "cand": TEXT}
TOOLS = [
    tool("render_status", "Check for a newer saved scene or a running preview.", TARGET, ["name", "cand"]),
    tool("render_now", "Start a preview only for a newer saved scene. Check render_status for completion.", TARGET, ["name", "cand"]),
    tool("list_renderings", "List latest complete galleries, with view IDs and revisions. Filter by project name or candidate.", TARGET, []),
    tool("get_rendering", "View one PNG from list_renderings. Pass its revision to keep a set consistent.",
         {**TARGET, "view": TEXT, "revision": TEXT}, ["name", "cand", "view"]),
    tool("loop_status", "Read the current loop, candidate and log URL.", {}, []),
    tool("projects", "List candidates, available stages and session volumes.", {}, []),
    tool("cancel", "Stop the named loop or its current candidate. For a candidate pass its current log_url.",
         {"loop_id": TEXT, "scope": {"enum": ["candidate", "loop"]}, "log_url": TEXT}, ["scope", "loop_id"]),
    tool("set_stage", "Release an available stage for an idle candidate.",
         {**TARGET, "stage": {"type": "integer", "minimum": 0}}, ["name", "cand", "stage"]),
    tool("reset_session", "Delete the saved Pi session for one idle candidate.", TARGET, ["name", "cand"]),
]


def dispatch(message):
    ident = message.get("id")
    reply = {"jsonrpc": "2.0", "id": ident}
    method = message.get("method")
    if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return {**reply, "error": {"code": -32600, "message": "Invalid request"}}
    if "id" not in message:
        return Response(status_code=202)
    params = message.get("params", {})
    if not isinstance(params, dict):
        return {**reply, "error": {"code": -32602, "message": "Invalid parameters"}}
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in ("2025-03-26", "2025-06-18", "2025-11-25") else "2025-06-18"
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "litellm-free-benchmark", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments", {})
        spec = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
        if (spec is None or not isinstance(args, dict) or set(args) - spec["properties"].keys()
                or not set(spec["required"]).issubset(args)
                or any(type(v) is not (int if k == "stage" else str) for k, v in args.items())):
            return {**reply, "error": {"code": -32602, "message": "Unknown tool or invalid arguments"}}
        action = {"loop_status": "loopStatus", "set_stage": "settings", "reset_session": "settings"}.get(name, name)
        try:
            value = call(action, **args, **({"reset": True} if name == "reset_session" else {}))
            if name == "get_rendering":
                result = {"content": [{"type": "image", "mimeType": "image/png",
                                       "data": base64.b64encode(value).decode("ascii")}]}
            else:
                result = {"content": [{"type": "text", "text": json.dumps(value)}]}
        except HTTPException as error:
            result = {"isError": True, "content": [{"type": "text", "text": str(error.detail)}]}
    else:
        return {**reply, "error": {"code": -32601, "message": "Method not found"}}
    return {**reply, "result": result}
