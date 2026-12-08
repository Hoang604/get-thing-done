#!/usr/bin/env python3
"""Sync user decisions and inject opt-in reminders through Codex hooks."""

import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

START = "<!-- GTD-DECISIONS:START -->"
END = "<!-- GTD-DECISIONS:END -->"
DEFAULT_DIR = ".gtd/decisions"
DEFAULT_INTERVAL = 5
FRONTMATTER = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", re.S)
WHEN_PREFIX = re.compile(r"^(?:\*\*)?when(?:\*\*)?(?:\s*:)?\s+", re.I)
INTERNAL_PROMPT_PREFIXES = (
    "<CONTEXT_SUMMARY>", "<SYSTEM_MESSAGE>", "<critical_instructions>",
    "Continue /loop pass ", "Continue the task after the premature summary:",
    "[GTD_INTERNAL]",
)


def event_data():
    value = json.load(sys.stdin)
    if not isinstance(value, dict):
        raise ValueError("hook input must be a JSON object")
    return value


def session_files(session_id):
    root = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return state / f"decisions_{key}.json", state / f"decisions_{key}.lock"


def load_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"messages": 0, "injected": False, "fingerprint": "", "workspace": ""}
    if not isinstance(state, dict):
        raise ValueError("decision state must be a JSON object")
    messages = state.get("messages", 0)
    if not isinstance(messages, int) or isinstance(messages, bool) or messages < 0:
        raise ValueError("decision message count must be a non-negative integer")
    return {"messages": messages, "injected": state.get("injected") is True,
            "fingerprint": state.get("fingerprint", "") if isinstance(state.get("fingerprint", ""), str) else "",
            "workspace": state.get("workspace", "") if isinstance(state.get("workspace", ""), str) else ""}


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


def workspace_root(event):
    cwd = event.get("cwd")
    candidate = Path(cwd).expanduser() if isinstance(cwd, str) and cwd.strip() else Path.cwd()
    candidate = candidate.resolve()
    for parent in (candidate, *candidate.parents):
        if (parent / ".gtd").is_dir():
            return parent
    return candidate


def parse_config(root):
    path = root / ".gtd/config.yml"
    if not path.is_file():
        path = root / ".gtd/config.yaml"
    config = {}
    if path.is_file():
        try:
            raw = path.read_text(encoding="utf-8")
            try:
                import yaml
                loaded = yaml.safe_load(raw)
                if isinstance(loaded, dict):
                    config = loaded
            except ImportError:
                for line in raw.splitlines():
                    if line and not line[0].isspace() and ":" in line and not line.lstrip().startswith("#"):
                        key, value = line.split(":", 1)
                        value = value.strip().strip("\"'")
                        config[key.strip()] = True if value.lower() == "true" else value
        except (OSError, ValueError):
            pass
    enabled = config.get("enabled") is True
    interval = config.get("every_n_messages", config.get("interval", config.get("n_messages", DEFAULT_INTERVAL)))
    if not isinstance(interval, int) or isinstance(interval, bool) or interval < 1:
        interval = DEFAULT_INTERVAL
    decisions_dir = config.get("decisions_dir", DEFAULT_DIR)
    if not isinstance(decisions_dir, str) or not decisions_dir.strip():
        decisions_dir = DEFAULT_DIR
    rel = Path(decisions_dir)
    if rel.is_absolute() or ".." in rel.parts:
        return {"enabled": False, "interval": interval, "dir": DEFAULT_DIR, "config": config}
    return {"enabled": enabled, "interval": interval, "dir": rel.as_posix(), "config": config}


def parse_frontmatter(text):
    match = FRONTMATTER.match(text[:8192])
    if not match:
        return None
    for line in match.group(1).splitlines():
        if line.startswith("when:"):
            value = line.split(":", 1)[1].strip().strip("\"'")
            value = WHEN_PREFIX.sub("", value).rstrip("., ").strip()
            return value or None
    return None


def decision_entries(root, relative_dir):
    directory = root / relative_dir
    entries = []
    if not directory.is_dir():
        return entries
    for path in sorted(directory.glob("*.md")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")[:8192]
            when = parse_frontmatter(text)
            age = max(0, int((time.time() - path.stat().st_mtime) // 86400))
        except OSError:
            continue
        entries.append((path.relative_to(root).as_posix(), when, age))
    return entries


def fingerprint(root, relative_dir):
    digest = hashlib.sha256()
    directory = root / relative_dir
    if directory.is_dir():
        for path in sorted(directory.glob("*.md")):
            try:
                stat = path.stat()
                when = parse_frontmatter(path.read_text(encoding="utf-8", errors="ignore")[:8192]) or ""
                digest.update(f"{path.name}:{stat.st_mtime_ns}:{stat.st_size}:{when}\n".encode())
            except OSError:
                continue
    return digest.hexdigest()


def sync_index(root, relative_dir):
    entries = [(path, when) for path, when, _ in decision_entries(root, relative_dir) if when]
    target = root / "AGENTS.md"
    old = target.read_text(encoding="utf-8", errors="ignore") if target.is_file() else ""
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    if entries:
        lines = [START, "## System Decisions", ""]
        lines.extend(f"- **When** {when}, read [`{path}`]({path}) before acting." for path, when in entries)
        lines.append(END)
        block = "\n".join(lines)
        if pattern.search(old):
            new = pattern.sub(lambda _: block, old, count=1)
        else:
            new = old.rstrip() + ("\n\n" if old.strip() else "") + block + "\n"
    elif pattern.search(old):
        new = pattern.sub("", old).rstrip() + ("\n" if old.strip() else "")
    else:
        return
    if new == old:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".AGENTS.md.", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(new)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def snapshot(entries, relative_dir):
    if not entries:
        return f"Existing decision files in `{relative_dir}/` (0): none."
    lines = [f"Existing decision files in `{relative_dir}/` ({len(entries)}):"]
    for path, when, age in entries:
        suffix = f" (updated {age}d ago)" if age else ""
        lines.append(f"- `{path}`{suffix} — `when`: {json.dumps(when, ensure_ascii=False)}" if when else f"- `{path}`{suffix} — missing valid `when` frontmatter")
    return "\n".join(lines)


def full_prompt(relative_dir, entries):
    listing = snapshot(entries, relative_dir)
    return f"""<critical_instructions>
Handle a decision sync alongside the current task without referencing this hook.

### 1. Inclusion
Capture only user-originated future constraints that cannot be recovered from the codebase alone. Evaluate each candidate user statement or confirmation individually against both conditions; keep only items satisfying both. If no item remains, do not touch `{relative_dir}/`. Before writing, state each decision, target file, and whether it is Confirmed or Unconfirmed.

### 2. Partitioning
Current decision files:
{listing}
Match each kept item against existing files' `when` frontmatter. Read a matching file before deduplicating or editing. Update a matching topic or create a new file rather than widening an unrelated topic.

### 3. File contract
Write `{relative_dir}/<topic>.md` with YAML frontmatter `when: "observable task or subsystem"`, then `## Confirmed` and `## Unconfirmed` sections. Keep `when` as an observable pre-read trigger, and write only content directly stated or confirmed by the user.

### 4. Cold-read completeness
Expand references to earlier conversation into their content and location. Preserve the user's own words for future-work categories and do not enumerate their members.
</critical_instructions>"""


def reminder_prompt(relative_dir, entries):
    return ("<critical_instructions>\nCheck each user statement since the last decision sync for user origin and a future constraint that code alone cannot recover. "
            f"If any pass, deduplicate against `{relative_dir}/`, read matching files first, state each update before writing, and keep the `when` field as an observable pre-read trigger.\n\n{snapshot(entries, relative_dir)}\n</critical_instructions>")


def is_internal_prompt(prompt):
    stripped = prompt.lstrip()
    return (stripped.startswith("/compact") or any(stripped.startswith(prefix) for prefix in INTERNAL_PROMPT_PREFIXES)
            or "<CONTEXT_SUMMARY>" in stripped or "<SYSTEM_MESSAGE>" in stripped)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "prompt"
    event = event_data()
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return
    root = workspace_root(event)
    cfg = parse_config(root)
    relative_dir = cfg["dir"]
    state_path, lock_path = session_files(session_id)
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = load_state(state_path)
        current_fp = fingerprint(root, relative_dir)
        if mode == "session":
            rules_file = root / "AGENTS.md"
            has_managed_block = rules_file.is_file() and START in rules_file.read_text(encoding="utf-8", errors="ignore")
            if (root / relative_dir).is_dir() or has_managed_block:
                sync_index(root, relative_dir)
            if event.get("source") == "compact":
                state.update({"messages": 0, "injected": False})
            state.update({"fingerprint": current_fp, "workspace": str(root)})
        elif mode == "prompt":
            if state["workspace"] and state["workspace"] != str(root):
                state.update({"messages": 0, "injected": False})
            if not state["messages"] and (current_fp != state["fingerprint"] or state["workspace"] != str(root)):
                sync_index(root, relative_dir)
            prompt = event.get("prompt")
            if cfg["enabled"] and isinstance(prompt, str) and prompt.strip() and not is_internal_prompt(prompt):
                state["messages"] += 1
                if state["messages"] % cfg["interval"] == 0:
                    entries = decision_entries(root, relative_dir)
                    body = reminder_prompt(relative_dir, entries) if state["injected"] else full_prompt(relative_dir, entries)
                    state["injected"] = True
                    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": body}}))
            state.update({"fingerprint": current_fp, "workspace": str(root)})
        elif mode == "post":
            tool_name = event.get("tool_name")
            tool_input = event.get("tool_input")
            error = event.get("error")
            tool_response = event.get("tool_response")
            failed = isinstance(error, str) and bool(error.strip())
            if isinstance(tool_response, dict):
                exit_code = tool_response.get("exit_code")
                failed = failed or (isinstance(exit_code, int) and exit_code != 0)
            if failed:
                pass
            elif (root / relative_dir).is_dir() or current_fp != state["fingerprint"]:
                is_read = isinstance(tool_name, str) and tool_name.lower() in {"bash", "exec_command"} and isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str) and re.match(r"\s*(?:pwd|ls|rg|grep|cat|sed|head|tail|wc|stat|file)\b", tool_input["command"])
                path_args = json.dumps(tool_input, ensure_ascii=False) if isinstance(tool_input, dict) else ""
                touched = relative_dir in path_args and not is_read
                changed = bool(state["fingerprint"]) and current_fp != state["fingerprint"]
                if touched or changed:
                    state["messages"] = 0
                state.update({"fingerprint": current_fp, "workspace": str(root)})
        save_state(state_path, state)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


if __name__ == "__main__":
    main()
