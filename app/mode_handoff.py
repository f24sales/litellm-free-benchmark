"""Carry a live mode choice across a runner upgrade at a single-run boundary."""
import json
import logging
import os
from pathlib import Path
import tempfile
import threading

from fastapi import HTTPException

from .rpc import call

_lock = threading.RLock()
_intent = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/benchmark-web")) / "mode.json"


def supported(state):
    return ("mode" not in state and state.get("status") == "running"
            and state.get("total") == 1 and state.get("project") and state.get("candidate"))


def pending():
    try:
        return json.loads(_intent.read_bytes())
    except FileNotFoundError:
        return None


def view(state):
    if not supported(state):
        return state
    with _lock:
        item = pending()
        mode, turns = (item["mode"], item["turns"]) if item and item["id"] == state["id"] else ("once", 0)
        return dict(state, mode=mode, position=1, queue_size=1,
                    total=None if mode == "infinite" else 1 + turns)


def choose(loop_id, mode, turns):
    with _lock:
        state = call("loopStatus")
        if not supported(state) or state["id"] != loop_id or state.get("cancelling"):
            raise HTTPException(409, "Run has changed")
        with tempfile.NamedTemporaryFile(mode="w", dir=_intent.parent, delete=False) as out:
            json.dump(dict(id=loop_id, mode=mode, turns=turns if mode == "loop" else 0), out)
        os.replace(out.name, _intent)
        return view(state)


def reconcile():
    with _lock:
        item = pending()
        if not item:
            return
        state = call("loopStatus")
        if state.get("id") == item["id"] and "mode" not in state:
            if state["status"] == "running":
                return
            if state["status"] == "succeeded" and item["mode"] != "once":
                call("continueCompleted", loop_id=item["id"], mode=item["mode"], turns=item["turns"])
        _intent.unlink(missing_ok=True)


def watch(stop):
    while not stop.wait(2):
        try:
            reconcile()
        except HTTPException as error:
            # The outgoing runner can finish before its replacement owns the socket.
            if error.status_code not in (400, 503):
                logging.warning("Pending mode handoff returned HTTP %d", error.status_code)
        except OSError:
            logging.exception("Cannot access the pending mode handoff")
