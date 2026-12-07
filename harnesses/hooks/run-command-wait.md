# `run-command-wait`

- **Priority:** P3 (#10 — **do not port** unless target harness has identical async-wait parameters)
- **Capability (`harnesses/schema.json`):** None
- **Required Lifecycle Events:** `PreToolUse` on shell tool with argument-overwrite support
- **Reference Implementation:** `.gemini/config/scripts/run_command_wait_hook.py` (77 lines), wired via `.gemini/config/scripts/hook_dispatcher.py:299-306` (`.gemini/config/hooks.json:66-76`)
- **Existing Ports:** Antigravity only

---

## 1. Purpose & Invariants

Normalizes Antigravity `run_command` wait/notification parameters before execution:
1. Prevents normal commands from backgrounding prematurely by forcing `WaitMsBeforeAsync = 10000`.
2. Ensures daemon commands (`IsDaemon: true`) background immediately by forcing `WaitMsBeforeAsync = 500`.
3. Prevents silent hangs on long-running non-daemon commands by injecting a default `NotificationTimeoutSeconds` (`60`s, or `600`s when `"e2e"` appears in `CommandLine.lower()`) whenever missing or non-positive.

---

## 2. Required Runtime Inputs

- **Stdin JSON (`PreToolUse`):** `toolCall.name == "run_command"` and `toolCall.args.{IsDaemon, WaitMsBeforeAsync, NotificationTimeoutSeconds, CommandLine}`.
- **State / env / filesystem:** None (stateless).

---

## 3. Behavioral Specification

- `WaitMsBeforeAsync`: always overwritten to `500` if `IsDaemon is True`, else `10000` (if current value differs or is not a strict `int`).
- `NotificationTimeoutSeconds`: only evaluated when `IsDaemon is not True`; preserved if already a positive strict `int`; otherwise set to `600` if `"e2e"` substring appears in `CommandLine.lower()`, else `60`.
- Runs **last** in `PreToolUse` (`hook_dispatcher.py:299-306`), never denies, fails open on invalid payloads.

---

## 4. Outputs & Side Effects

- Stdout: `{"decision": "allow"}` or `{"decision": "allow", "overwrite": { ... }}`.
- Side effects: None.

---

## 5. Porting Guide

- **Do not port** to Claude Code, OpenCode, or Codex — `WaitMsBeforeAsync`, `IsDaemon`, `NotificationTimeoutSeconds`, and `"overwrite"` patching are 100% bespoke to Antigravity CLI's `run_command` schema.
