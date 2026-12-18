"""Serve a single-run rolling upgrade while its original worker finishes and commits."""
import os
import threading
import time

from fastapi import HTTPException

from . import broker, loops, rpc


class RetiringRun:
    def __init__(self, state):
        self.id = state["id"]
        self.log = state["log_url"]
        self.done = threading.Event()
        self.recent = []

    def cancel(self):
        rpc.call("cancel", loop_id=self.id, scope="loop", log_url=self.log)

    def observe(self, job, persist):
        while True:
            try:
                state = rpc.call("loopStatus")
            except HTTPException as error:
                if error.status_code != 503:
                    raise
                time.sleep(2)
                continue
            if state.get("id") != self.id:
                raise HTTPException(409, "Outgoing loop changed")
            with loops._changed:
                job.update({k: state[k] for k in ("model", "stage", "log_url", "platform", "phase", "output", "step_started")
                            if k in state})
                persist()
            if state["status"] == "succeeded":
                self.recent = state.get("recent", [])
                return
            if state["status"] == "cancelled":
                return
            if state["status"] != "running":
                raise HTTPException(502, state.get("detail") or "Outgoing candidate failed")
            time.sleep(1)


def main():
    state = rpc.call("loopStatus")
    if (state.get("id") != os.environ["BENCHMARK_ADOPT_ID"] or state.get("total") != 1
            or state.get("status") != "running" or not state.get("log_url")):
        raise RuntimeError("Outgoing single-candidate run has changed")
    old_file = loops._state_file
    transition = old_file.with_name("rollover-loop.json")
    if transition.exists():
        raise RuntimeError("A rollover record already exists")
    predecessor = RetiringRun(state)
    loops._retiring = predecessor
    loops._state_file = transition
    loops._active = True
    queue = [(state["project"], state["candidate"])]
    mode = os.environ["BENCHMARK_ADOPT_MODE"]
    turns = int(os.environ["BENCHMARK_ADOPT_TURNS"])
    state.update(queue=queue, queue_size=1, mode=mode, rounds=1+turns,
                 total=None if mode == "infinite" else 1 + (turns if mode == "loop" else 0))
    loops._save(state)

    def promote():
        predecessor.done.wait()
        with loops._changed:
            # The outgoing worker has finished its final state write.
            os.replace(transition, old_file)
            loops._state_file = old_file
            loops._retiring = None

    def drain():
        with loops._changed:
            if loops._active or loops._retiring is not None:
                return False
            def unavailable(**kwargs):
                raise HTTPException(503, "Runner is switching at the loop boundary")
            for action in ("loop", "run", "render", "continueCompleted"):
                broker.ACTIONS[action] = unavailable
            return True

    def health():
        value = loops.runner.health()
        if not predecessor.done.is_set():
            old = rpc.call("health")
            value["running"].extend(job for job in old["running"] if job["log_url"] == predecessor.log)
        return value

    def guarded(action):
        def run(**kwargs):
            if not predecessor.done.is_set():
                raise HTTPException(409, "Use the running loop to start a candidate")
            return action(**kwargs)
        return run

    broker.ACTIONS["health"] = health
    broker.ACTIONS["drain"] = drain
    for action in ("run", "render"):
        broker.ACTIONS[action] = guarded(broker.ACTIONS[action])
    threading.Thread(target=promote, daemon=True).start()
    threading.Thread(target=loops._execute, args=(state, queue), daemon=True).start()
    broker.serve()


if __name__ == "__main__":
    main()
