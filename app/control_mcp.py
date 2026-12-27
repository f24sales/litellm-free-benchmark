"""Authenticated, stateless MCP controls for the benchmark."""
import base64
import json

from fastapi import HTTPException
from fastapi.responses import Response

from pydantic import ValidationError

from . import main
from .rpc import call


def tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required,
                            "additionalProperties": False}}


TEXT = {"type": "string"}
TARGET = {"name": TEXT, "cand": TEXT}
TOOLS = [
    tool("run_history", "List retained runs with run IDs, outcomes and audit URLs.", {}, []),
    tool("run_audit", "Read sanitized events for one run. Omit offset for the latest page or start at zero.",
         {"run_id": TEXT, "offset": {"type":"integer","minimum":0},
          "limit": {"type":"integer","minimum":1,"maximum":200}}, ["run_id"]),
    tool("render_status", "Check for a newer saved scene or ground plan or a running preview.", TARGET, ["name", "cand"]),
    tool("render_now", "Start a preview only for a newer saved scene or ground plan. Check render_status for completion.", TARGET, ["name", "cand"]),
    tool("list_renderings", "List latest complete galleries, with view IDs and revisions. Filter by project name or candidate.", TARGET, []),
    tool("get_rendering", "View one PNG from list_renderings. Pass its revision to keep a set consistent.",
         {**TARGET, "view": TEXT, "revision": TEXT}, ["name", "cand", "view"]),
    tool("benchmark_map", "Read setup, active standalone and loop runs, live events and current queue.", {}, []),
    tool("loop_status", "Read the current loop, live events and direct_runs.", {}, []),
    tool("run_candidate", "Start one standalone job. Set dry_run to validate only.",
         {**TARGET, "dry_run": {"type": "boolean"}}, ["name", "cand"]),
    tool("plot_options", "List project maps, free plots, model access, agents and Blender MCP stages.", {"name": TEXT}, ["name"]),
    tool("projects", "List candidates, available stages and session volumes.", {}, []),
    tool("cancel", "Stop a loop or candidate by ID. For a direct job use scope and loop_id direct and its exact log_url.",
         {"loop_id": TEXT, "scope": {"enum": ["candidate", "loop", "direct"]}, "log_url": TEXT}, ["scope", "loop_id"]),
    tool("set_stage", "Set the stage for the next launch of a candidate.",
         {**TARGET, "stage": {"type": "integer", "minimum": 0}}, ["name", "cand", "stage"]),
    tool("reset_session", "Delete the saved Pi session for one idle candidate.", TARGET, ["name", "cand"]),
]


# Reuse the same input schemas and validated operations as the HTTP routes.
CONTROLS = {
    "start_loop": (main.LoopIn, main.loop, "Start a loop for selected projects and candidates."),
    "change_mode": (main.ModeIn, main.change_loop_mode, "Set continuation by loop ID. Use mode=loop, remaining=true, runs=0 to finish active runs without starting more."),
    "set_runtime": (main.RuntimeIn, main.runtime, "Preview parallelism or queue changes, then pass the preview as expected to apply."),
    "create_plot": (main.NewPlot, main.create_plot, "Create a candidate in project using map_id, plot and profile. Omit model to start with a blank stage 0."),
    "set_candidate_enabled": (main.CandidateEnabled, main.set_candidate_enabled, "Disable a candidate and release its plot, or enable it if the plot is free."),
    "set_stage_plan": (main.StagePlan, main.set_stage_plan, "Update stage rows or assign an unused candidate with map_id and plot. Omitted stages are preserved unless removed."),
}
for operation, (model, _, description) in CONTROLS.items():
    schema = model.model_json_schema()
    schema["additionalProperties"] = False
    if operation == "create_plot":
        schema["properties"]["project"] = TEXT
        schema["required"].append("project")
    if operation in ("set_stage_plan", "set_candidate_enabled"):
        schema["properties"].update(TARGET)
        schema["required"].extend(TARGET)
    TOOLS.append(dict(name=operation, description=description, inputSchema=schema))


def invoke(name, args):
    if name in CONTROLS:
        model, handler, _ = CONTROLS[name]
        inputs = args.copy()
        target = {}
        if name == "create_plot":
            target = {"name": inputs.pop("project")}
        if name in ("set_stage_plan", "set_candidate_enabled"):
            target = {key: inputs.pop(key) for key in TARGET}
            if not all(isinstance(value, str) for value in target.values()):
                raise ValueError("Invalid target")
        return handler(**target, body=model.model_validate(inputs))
    for key, value in args.items():
        expected = {"stage": int, "dry_run": bool, "offset": int, "limit": int}.get(key, str)
        if type(value) is not expected:
            raise ValueError("Invalid parameter type")
    if name == "plot_options":
        return main.plot_options(**args)
    if name == "run_history":
        return main.latest_log(lines=1, history=True)["runs"]
    if name in ("benchmark_map", "loop_status"):
        return main.loop_status(map=name == "benchmark_map")
    if name == "run_candidate":
        return main.run(**args)
    if name == "cancel":
        return main.cancel(main.CancelIn(**args))
    if name in ("set_stage", "reset_session"):
        return call("settings", **args, **({"reset": True} if name == "reset_session" else {}))
    return call(name, **args)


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
                or not set(spec.get("required", [])).issubset(args)):
            return {**reply, "error": {"code": -32602, "message": "Unknown tool or invalid arguments"}}
        try:
            value = invoke(name, args)
            if name == "get_rendering":
                result = {"content": [{"type": "image", "mimeType": "image/png",
                                       "data": base64.b64encode(value).decode("ascii")}]}
            else:
                result = {"content": [{"type": "text", "text": json.dumps(value)}]}
        except (ValidationError, ValueError):
            return {**reply, "error": {"code": -32602, "message": "Invalid arguments"}}
        except HTTPException as error:
            result = {"isError": True, "content": [{"type": "text", "text": str(error.detail)}]}
    else:
        return {**reply, "error": {"code": -32601, "message": "Method not found"}}
    return {**reply, "result": result}
