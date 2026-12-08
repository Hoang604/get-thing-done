#!/usr/bin/env python3
"""Run bounded /loop passes through Codex prompt and stop hooks."""

import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

DEFAULT_ITERATIONS = 3
LOOP_COMMAND_RE = re.compile(r"^/loop\b")
ITERATION_FLAG_RE = re.compile(r"(?:^|\s)--([1-9]\d*)\b")


def state_paths(session_id):
    codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
    state_dir = codex_home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return state_dir / f"loop_{name}.json", state_dir / f"loop_{name}.lock"


def load_state(path, session_id):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"session_id": session_id, "active": False, "target_passes": DEFAULT_ITERATIONS,
                "current_pass": 0, "last_continued_turn": None}
    if not isinstance(state, dict):
        raise ValueError("loop state must be a JSON object")
    active = state.get("active", False)
    target = state.get("target_passes", DEFAULT_ITERATIONS)
    current = state.get("current_pass", 0)
    if not isinstance(active, bool):
        raise ValueError("loop state active must be a boolean")
    if not isinstance(target, int) or isinstance(target, bool) or target < 1:
        raise ValueError("loop state target_passes must be a positive integer")
    if not isinstance(current, int) or isinstance(current, bool) or current < 0:
        raise ValueError("loop state current_pass must be a non-negative integer")
    return {"session_id": session_id, "active": active, "target_passes": target,
            "current_pass": current, "last_continued_turn": state.get("last_continued_turn")}


def save_state(path, state):
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def evaluate_prompt(event, state):
    if state["active"]:
        return
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or LOOP_COMMAND_RE.match(prompt.strip()) is None:
        return
    match = ITERATION_FLAG_RE.search(prompt)
    target = int(match.group(1)) if match else DEFAULT_ITERATIONS
    state.update({"active": True, "target_passes": target, "current_pass": 1,
                  "last_continued_turn": None})


def evaluate_stop(event, state):
    if not state["active"]:
        return {}
    turn_id = event.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id:
        return {}
    if state["current_pass"] >= state["target_passes"]:
        state.update({"active": False, "current_pass": 0, "last_continued_turn": None})
        return {}
    if state["last_continued_turn"] == turn_id:
        return {}
    next_pass = state["current_pass"] + 1
    state["current_pass"] = next_pass
    state["last_continued_turn"] = turn_id
    return {
        "decision": "block",
        "reason": (f"Continue /loop pass {next_pass} of {state['target_passes']}: "
                   "follow $loop from the root nodes through the leaf nodes, reopen "
                   "loop_dag.md, and inspect the current files on disk before refining."),
    }


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "prompt"
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return
    if not isinstance(event, dict):
        return
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return
    state_path, lock_path = state_paths(session_id)
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = load_state(state_path, session_id)
        if mode == "prompt":
            evaluate_prompt(event, state)
            result = {}
        elif mode == "stop":
            result = evaluate_stop(event, state)
        elif mode == "record" and event.get("status") == "failed":
            state.update({"active": False, "current_pass": 0, "last_continued_turn": None})
            result = {}
        else:
            result = {}
        save_state(state_path, state)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    if result:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
