# `conditional-tool-guard`

- **Priority:** P3 (#11 — **do not port**; disabled by default even in Antigravity)
- **Capability (`harnesses/schema.json`):** None
- **Required Lifecycle Events:** `PreToolUse` on discouraged polling/scheduling tools
- **Reference Implementation:** `.gemini/config/scripts/conditional_tool_guard.py` (154 lines), registered standalone with `"enabled": false` in `.gemini/config/hooks.json:107-121`
- **Existing Ports:** Antigravity only (disabled)

---

## 1. Purpose & Invariants

Blocks `manage_task` and `schedule` by default to prevent polling loops or sleep workarounds against Antigravity's reactive-wakeup model, allowing them **only** when the current user turn explicitly names the tool (`\b<tool_name>\b`, case-insensitive):
1. **Fail-closed:** Missing/unparseable payload, missing transcript, or no matching mention → `deny`.
2. **Current-turn allowlist:** Allows iff the tool name appears in any `USER_INPUT` step from the latest explicit user prompt onward, OR inside an `.md` file referenced in that user prompt or read via `read_file` during the current turn (up to 1 MiB per file).

---

## 2. Required Runtime Inputs

- **Stdin JSON (`PreToolUse`):** `toolCall.name` (`"manage_task"` or `"schedule"`) and `transcriptPath`.
- **Transcript & filesystem:** Scans JSONL transcript from the latest `USER_INPUT` (`source == "USER_EXPLICIT"`, fallback `source != "SYSTEM"`) forward for text mentions, `.md` path references in the anchor user prompt, and `read_file` calls targeting `.md` files; reads up to `1 MiB` of each matched `.md` file.

---

## 3. Behavioral Specification

1. Reverse-scan transcript to find `last_user_idx`.
2. Check regex `\b<tool_name>\b` (case-insensitive) across `content` of all `USER_INPUT` steps in `steps[last_user_idx:]` → if matched, `allow`.
3. Extract `.md` paths mentioned in `steps[last_user_idx].content` unioned with `read_file` `.md` paths in `steps[last_user_idx:]`; read up to 1 MiB each and test regex → if matched, `allow`.
4. Otherwise `deny`.

---

## 4. Outputs & Side Effects

- Stdout: `{"decision": "allow"}` or `{"decision": "deny", "reason": "BLOCKED: Tool '<name>' execution is prohibited ..."}`.
- Side effects: None (read-only).

---

## 5. Porting Guide

- **Do not port as-is:** Currently disabled in `.gemini/config/hooks.json:108`, and both the guarded tool names (`manage_task`, `schedule`) and JSONL transcript format are Antigravity-specific.
- **Concept only:** Reuse the "allow discouraged tool only when named in current turn or read `.md` skill" pattern if another harness introduces analogous polling/cron tools that agents misuse.
