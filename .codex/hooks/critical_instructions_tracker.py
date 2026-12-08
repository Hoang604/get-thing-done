#!/usr/bin/env python3
"""Track per-session Codex token usage and checkpoint injection intervals."""

import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

GROWTH_INTERVAL = 40_000


def read_event():
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("hook input must be valid JSON") from exc
    if not isinstance(event, dict):
        raise ValueError("hook input must be a JSON object")
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("hook input must include a non-empty session_id")
    return event, session_id


def token_count(event):
    usage = event.get("token_usage")
    if usage is None:
        return None
    if not isinstance(usage, dict):
        raise ValueError("token_usage must be an object or null")
    total = usage.get("total_tokens")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ValueError("token_usage.total_tokens must be a non-negative integer")
    return total


def read_search_tokens(event):
    tool_name = event.get("tool_name")
    tool_input = event.get("tool_input")
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return None
    if tool_name in ("Bash", "exec_command"):
        command = tool_input.get("command")
        if not isinstance(command, str):
            return None
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            return None
        segments = []
        segment = []
        for token in tokens:
            if token and all(char in ";&|" for char in token):
                if segment:
                    segments.append(segment)
                    segment = []
            else:
                segment.append(token)
        if segment:
            segments.append(segment)
        cwd = event.get("cwd")
        base_dir = Path(cwd) if isinstance(cwd, str) else Path.cwd()
        estimated_bytes = 0
        recognized = False
        for parts in segments:
            if not parts:
                continue
            command_name = Path(parts[0]).name
            if command_name not in {"cat", "sed", "head", "tail", "less", "rg", "grep"}:
                continue
            recognized = True
            if command_name in {"rg", "grep"}:
                continue
            for value in parts[1:]:
                if value.startswith("-") or value == "-":
                    continue
                path = Path(value)
                if not path.is_absolute():
                    path = base_dir / path
                try:
                    if path.is_file():
                        estimated_bytes += min(path.stat().st_size, 46_080)
                except OSError:
                    continue
        if not recognized:
            return None
        return int(min(estimated_bytes, 46_080) / 3)
    if re.search(r"(?:read|search|grep)", tool_name, re.IGNORECASE):
        path_value = next((tool_input.get(key) for key in ("file_path", "path", "file")
                           if isinstance(tool_input.get(key), str)), None)
        if path_value is None:
            return 0
        path = Path(path_value)
        if not path.is_absolute():
            cwd = event.get("cwd")
            path = (Path(cwd) if isinstance(cwd, str) else Path.cwd()) / path
        try:
            return int(min(path.stat().st_size, 46_080) / 3) if path.is_file() else 0
        except OSError:
            return 0
    return None


def state_paths(session_id):
    codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
    state_dir = codex_home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return state_dir / f"critical_instructions_{name}.json", state_dir / f"critical_instructions_{name}.lock"


def load_state(path):
    try:
        with path.open(encoding="utf-8") as stream:
            state = json.load(stream)
    except FileNotFoundError:
        return {"initialized": False, "compact_pending": False, "tool_count": 0,
                "current_tokens": None, "last_injected_tokens": None,
                "last_warning_turn": None, "last_denied_turn": None, "warned_in_cycle": False}
    if not isinstance(state, dict):
        raise ValueError(f"tracker state is not a JSON object: {path}")
    return state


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


def configured_limit():
    raw = os.environ.get("CODEX_AUTO_COMPACT_TOKEN_LIMIT")
    if raw is not None:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError("CODEX_AUTO_COMPACT_TOKEN_LIMIT must be a positive integer") from exc
        if value <= 0:
            raise ValueError("CODEX_AUTO_COMPACT_TOKEN_LIMIT must be a positive integer")
        return value

    config_path = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser() / "config.toml"
    try:
        import tomllib
    except ImportError:
        return None
    try:
        with config_path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        return None
    value = config.get("model_auto_compact_token_limit")
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"model_auto_compact_token_limit in {config_path} must be a positive integer")
    scope = config.get("model_auto_compact_token_limit_scope", "total")
    if scope not in ("total", "body_after_prefix"):
        raise ValueError(f"model_auto_compact_token_limit_scope in {config_path} is invalid")
    if scope == "body_after_prefix":
        return None
    return value


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {"record", "before-tool", "after-tool", "prompt", "compact", "stop"}:
        raise ValueError("usage: critical_instructions_tracker.py {record|before-tool|after-tool|prompt|compact|stop}")
    operation = sys.argv[1]
    event, session_id = read_event()
    state_path, lock_path = state_paths(session_id)
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = load_state(state_path)
        result = ""

        if operation == "record":
            status = event.get("status")
            if status not in ("completed", "failed", "cancelled"):
                raise ValueError("PostModelRequest input must include a valid status")
            usage_tokens = token_count(event)
            if usage_tokens is not None and status == "completed":
                previous = state.get("current_tokens")
                if isinstance(previous, int) and usage_tokens < previous:
                    state["compact_pending"] = True
                    state["last_injected_tokens"] = None
                    state["last_warning_turn"] = None
                    state["last_denied_turn"] = None
                    state["warned_in_cycle"] = False
                state["current_tokens"] = usage_tokens

        elif operation == "prompt":
            current = state.get("current_tokens")
            last_injected = state.get("last_injected_tokens")
            initialized = state.get("initialized", False)
            should_inject = not initialized or state.get("compact_pending", False)
            if isinstance(current, int) and not isinstance(current, bool):
                if isinstance(last_injected, int) and current < last_injected:
                    should_inject = True
                elif isinstance(last_injected, int) and current - last_injected >= GROWTH_INTERVAL:
                    should_inject = True
                elif last_injected is None:
                    state["last_injected_tokens"] = current
            if should_inject:
                state["initialized"] = True
                state["compact_pending"] = False
                state["last_injected_tokens"] = current if isinstance(current, int) else None
                result = "inject"
            else:
                result = "none"
            state["last_warning_turn"] = None
            state["last_denied_turn"] = None

        elif operation == "before-tool":
            result = {"action": "none"}
            turn_id = event.get("turn_id")
            if not isinstance(turn_id, str) or not turn_id:
                raise ValueError("PreToolUse input must include a non-empty turn_id")
            current = state.get("current_tokens")
            last_injected = state.get("last_injected_tokens")
            growth_due = isinstance(current, int) and (
                not isinstance(last_injected, int) or current - last_injected >= GROWTH_INTERVAL
            )
            limit = configured_limit()
            incoming = read_search_tokens(event)
            projected = current + incoming if isinstance(current, int) and incoming is not None else current
            ratio = projected / limit if limit and isinstance(projected, int) else 0
            blocked_turn = state.get("blocked_at_planner_turn")
            is_read_search = incoming is not None
            already_reminded = (state.get("warned_in_cycle", False)
                                or (blocked_turn is not None and blocked_turn != turn_id))
            if (is_read_search and isinstance(projected, int) and ratio >= 0.975
                    and blocked_turn == turn_id):
                result = {"action": "deny", "reason": "Context is still at the read/search checkpoint limit; persist settled work and retry in the next turn."}
            elif (is_read_search and isinstance(projected, int) and ratio >= 0.975
                    and blocked_turn != turn_id and not already_reminded):
                state["blocked_at_planner_turn"] = turn_id
                state["last_denied_turn"] = turn_id
                state["warned_in_cycle"] = True
                state["warned_at_tokens"] = projected
                result = {"action": "deny", "current_tokens": projected, "limit": limit,
                          "percentage": f"{ratio * 100:.1f}",
                          "reason": "Context is near compaction. Persist settled work before retrying reads or searches."}
            elif (isinstance(projected, int) and ratio >= 0.95
                  and not state.get("warned_in_cycle", False)):
                state["last_warning_turn"] = turn_id
                state["warned_in_cycle"] = True
                state["warned_at_tokens"] = projected
                result = {"action": "warn", "current_tokens": projected, "limit": limit,
                          "percentage": f"{ratio * 100:.1f}"}
            elif growth_due:
                state["initialized"] = True
                state["last_injected_tokens"] = current
                result = {"action": "growth"}

        elif operation == "after-tool":
            count = state.get("tool_count", 0)
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise ValueError("tracker tool_count state must be a non-negative integer")
            count += 1
            state["tool_count"] = count % 10
            if count % 10 == 0 and state.get("current_tokens") is None:
                state["initialized"] = True
                current = state.get("current_tokens")
                if isinstance(current, int):
                    state["last_injected_tokens"] = current
                result = "inject"

        elif operation == "compact":
            state.update({"initialized": True, "compact_pending": False, "tool_count": 0,
                          "current_tokens": None, "last_injected_tokens": None,
                          "blocked_at_planner_turn": None, "warned_at_tokens": None,
                          "last_warning_turn": None, "last_denied_turn": None,
                          "warned_in_cycle": False})
            result = "inject"

        elif operation == "stop":
            turn_id = event.get("turn_id")
            message = event.get("last_assistant_message")
            premature_summary = isinstance(message, str) and re.search(
                r"</?summary>|Compaction Summary Protocol|Context for governing # User Requests|Read-next working set|Settled state and open work",
                message, re.IGNORECASE)
            has_checkpoint = (state.get("warned_in_cycle", False)
                              or state.get("blocked_at_planner_turn") is not None)
            if (isinstance(turn_id, str) and turn_id and premature_summary and has_checkpoint
                    and not event.get("stop_hook_active", False)
                    and state.get("stop_resumed_at_turn") != turn_id):
                state["stop_resumed_at_turn"] = turn_id
                result = {"decision": "block", "reason": "Continue the task after the premature summary: persist settled work, then resume the remaining steps."}
            else:
                result = {}

        save_state(state_path, state)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    if operation in {"before-tool", "stop"}:
        print(json.dumps(result))
    else:
        print(result)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        print(f"critical instructions tracker: {exc}", file=sys.stderr)
        sys.exit(2)
