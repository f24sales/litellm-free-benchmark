"""Configure an existing Vibe session before passing a benchmark stage to it."""
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID

SERVER = "/opt/mistral-vibe/tools/mistral-vibe/bin/vibe-app-server"


def configure(session, alias, effort):
    with subprocess.Popen([SERVER, "--cli-plugins", "--disable-external-monitoring"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as server:
        def send(message):
            server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            server.stdin.flush()

        def request(index, method, params):
            send({"id": index, "method": method, "params": params})
            for line in server.stdout:
                response = json.loads(line)
                if response.get("id") == index:
                    if "error" in response:
                        raise RuntimeError(f"{method}: {response['error'].get('message')}")
                    return
            raise RuntimeError(f"Vibe closed during {method}")

        try:
            request(1, "initialize", {"clientInfo": {"name": "benchmark", "version": "1"}})
            send({"method": "initialized", "params": {}})
            request(2, "session/resume", {"sessionId": session, "agentConfig": {"cwd": "/workspace"},
                                          "interruptLeftTurn": True})
            request(3, "config/model/write", {"sessionId": session, "modelAlias": alias,
                                             "reasoningEffort": effort, "sessionOnly": True})
            request(4, "session/stop", {"sessionId": session})
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()


def main():
    session, alias, effort, *prompt = sys.argv[1:]
    session = str(UUID(session))
    # The image wrapper generates its provider config from the container environment.
    cli = "vibe"
    if os.environ.get("BENCHMARK_VIBE_OAUTH") == "1":
        cli = "/opt/mistral-vibe/bin/vibe"
        for key in ("MISTRAL_API_KEY", "OPENAI_V1_KEY", "OPENAI_V1_URL"):
            os.environ.pop(key, None)
    else:
        subprocess.run(["vibe", "config", "--help"], check=True, stdout=subprocess.DEVNULL)
    home = Path(os.environ.get("VIBE_HOME", Path.home() / ".vibe"))
    sessions = Path(os.environ.get("VIBE_SESSION_LOGGING__SAVE_DIR") or home / "logs/session")
    exists = (sessions / "unified" / session / "CURRENT").is_file()
    if exists:
        configure(session, alias, effort or None)
    if prompt:
        args = [cli, "--resume", session] if exists else [cli, "--session-id", session]
        if not exists and alias:
            args.extend(["--model", alias])
        if effort and not exists:
            args.extend(["--thinking", effort])
        if prompt[1:] == ["--review"]:
            args.extend(["--add-dir", "/review"])
        os.execvp(cli, [*args, "--prompt", prompt[0]])


if __name__ == "__main__":
    main()
