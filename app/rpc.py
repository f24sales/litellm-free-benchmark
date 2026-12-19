"""Private, bounded JSON protocol for the local benchmark runner."""
import json
import os
import socket


SOCKET = os.environ.get("BENCHMARK_RUNNER_SOCKET", "/run/litellm-free-benchmark-runner.sock")
MAX_MESSAGE = 1024 * 1024
MAX_IMAGE = 24 * 1024 * 1024


def exchange(action, params, timeout):
    """The observer uses this transport without importing the web stack."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(timeout)
            sock.connect(SOCKET)
            sock.sendall(json.dumps({"action": action, "params": params}).encode() + b"\n")
            with sock.makefile("rb") as stream:
                raw = stream.readline(MAX_MESSAGE + 1)
                if len(raw) > MAX_MESSAGE:
                    raise ValueError("Oversized response")
                response = json.loads(raw)
                if "image_bytes" in response:
                    size = response["image_bytes"]
                    if action != "get_rendering" or type(size) is not int or not 0 < size <= MAX_IMAGE:
                        raise ValueError("Invalid image response")
                    data = stream.read(size)
                    if len(data) != size:
                        raise ValueError("Incomplete image")
                    return {"result": data}
        return response
    except (OSError, ValueError):
        return {"status": 503, "error": "Benchmark runner unavailable"}


def call(action, **params):
    from fastapi import HTTPException

    response = exchange(action, params, 240)
    if not isinstance(response, dict):
        raise HTTPException(503, "Benchmark runner unavailable") from None
    if "error" in response:
        raise HTTPException(response["status"], response["error"])
    return response["result"]
