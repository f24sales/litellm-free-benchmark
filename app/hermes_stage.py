"""Entrypoint in the private, disposable Hermes client container."""
import json
import os
from pathlib import Path
import sys


def started(_call_id, name, _args):
    print("benchmark-tool " + name, flush=True)


def main():
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    model, effort = sys.argv[1:]
    config = {
        "model": {"provider": "custom", "default": model, "base_url": os.environ["OPENAI_V1_URL"],
                  "key_env": "OPENAI_V1_KEY"},
        "tools": {"tool_search": {"enabled": "off"}},
        "mcp_servers": {"blender": {
            "url": "http://127.0.0.1:8000/mcp", "timeout": 300,
            "tools": {"include": ["get_scene_info", "get_object_info", "look", "get_addon_status",
                                  "get_viewport_screenshot", "execute_blender_code"]},
        }},
        "terminal": {"backend": "local", "cwd": "/workspace"},
    }
    (home / "config.yaml").write_text(json.dumps(config))
    # Use the installed SDK directly. The CLI may attach to a user's gateway.
    sys.path.insert(0, "/opt/hermes")
    from run_agent import AIAgent
    from tools.mcp.manager import discover_mcp_tools, shutdown_all_managers

    try:
        tools = discover_mcp_tools(["blender"])
        if not all(any(name.endswith(tool) for name in tools)
                   for tool in ("get_scene_info", "execute_blender_code")):
            raise SystemExit("Hermes could not discover Blender MCP tools.")
        agent = AIAgent(model=model, provider="custom", base_url=os.environ["OPENAI_V1_URL"],
                        api_key=os.environ["OPENAI_V1_KEY"], quiet_mode=True, tool_start_callback=started,
                        reasoning_config={"effort": effort} if effort else None,
                        enabled_toolsets=["file", "terminal", "mcp-blender"])
        result = agent.run_conversation(sys.stdin.read())
        if result.get("failed") or result.get("interrupted") or not result.get("final_response"):
            raise SystemExit("Hermes ended without a completed response.")
        print("Hermes completed.", flush=True)
    finally:
        shutdown_all_managers()


if __name__ == "__main__":
    main()
