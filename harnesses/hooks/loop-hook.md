# `loop-hook`

- **Priority:** P2 (#6 — optional, required only for multi-pass `/loop --N`)
- **Capability (`harnesses/schema.json`):** None
- **Required Lifecycle Events:** `PreInvocation` (or user prompt submission) and `Stop`
- **Reference Implementation:** `.gemini/config/scripts/loop_hook.py` (321 lines), wired via `.gemini/config/scripts/hook_dispatcher.py:145-148,390-396` (`.gemini/config/hooks.json:52-57,90-96`)
- **Existing Ports:** Antigravity only

---

## 1. Purpose & Invariants

Automates multi-pass refinement when a user invokes `/loop` (default `3` passes, or `--<N>` for `N >= 1`):
1. **Exact pass count:** Initial `/loop` turn counts as pass `1`. Each idle stop with `current_pass < target_passes` forces another full pass until `current_pass == target_passes`.
2. **Idle-only continuation:** Only continues when `fullyIdle == True` (does not fire while background tasks or subagents are still active).
3. **Respect user cancellation:** On `USER_CANCELED`, clears pending injection and allows stop without destroying loop state.
4. **Hard reset on fatal stops:** On `ERROR`, `MAX_INVOCATIONS`, `MAX_FORCED_INVOCATIONS`, `MAX_TOKEN_BUDGET_EXCEEDED`, `TERMINAL_STEP_TYPE`, or `TERMINAL_CUSTOM_HOOK`, resets `active = False, current_pass = 0, pending_inject = False` and allows stop.
5. **Precedence:** Must run **after** `context-budget` in `Stop` so premature `<summary>` recovery takes priority.

---

## 2. Required Runtime Inputs

- **Stdin JSON:**
  - `conversationId` (empty → no-op)
  - `PreInvocation`: `lastUserInput` (matched against `^/loop\b` and `(?:^|\s)--([1-9]\d*)\b`), `workspacePaths` (to locate `loop/SKILL.md`)
  - `Stop`: `terminationReason` (default `"NO_TOOL_CALL"`), `fullyIdle` (strict boolean)
- **Filesystem:** Searches workspace, script root, and `$HOME` for `loop/SKILL.md` to reference in the injected continuation prompt.

---

## 3. Behavioral Specification & State Machine

### State Schema (`/tmp/agy_loop_state/<id>.json`, `flock`-locked)
`LoopState(conversation_id, active=False, target_passes=3, current_pass=0, pending_inject=False)`

### Transitions (Antigravity 2-Phase Handoff)
Because Antigravity's `Stop` hook cannot inject a user message directly, continuation uses a 2-phase flag `pending_inject`:
1. **`PreInvocation` when `active == False`:**
   - If `lastUserInput.strip()` matches `^/loop\b`: set `active = True`, `target_passes = parse(--N) or 3`, `current_pass = 1`, `pending_inject = False`. Return `{"injectSteps": []}`.
2. **`Stop` when `active == True`:**
   - `USER_CANCELED` → clear `pending_inject = False`, return `allow`.
   - Non-continuable reason → reset `active = False, current_pass = 0, pending_inject = False`, return `allow`.
   - `not fullyIdle` → return `allow` (unchanged).
   - `current_pass < target_passes` → set `pending_inject = True`, return `{"decision": "continue"}`.
   - `current_pass >= target_passes` → reset state to inactive, return `{"decision": "allow"}`.
3. **`PreInvocation` when `active == True` and `pending_inject == True`:**
   - Increment `current_pass += 1`, clear `pending_inject = False`, inject a `userMessage` instructing the agent to reopen `loop_dag.md` and run a fresh root-to-leaf refinement pass without reusing prior reads.

---

## 4. Outputs & Side Effects

- `Stop`: `{"decision": "continue"}` or `{"decision": "allow"}`.
- `PreInvocation`: `{"injectSteps": [{"userMessage": "<continuation prompt>"}]}` or `{"injectSteps": []}`.
- Disk state: atomic locked JSON at `/tmp/agy_loop_state/<id>.json`.

---

## 5. Porting Guide

- **Portable core:** `/loop` + `--<N>` parsing and pass-counter state machine.
- **Simpler on single-phase `Stop` harnesses:** On harnesses where `Stop` directly accepts a continuation prompt (e.g., Claude Code `{"decision": "block", "reason": "<continuation prompt>"}`), collapse the 2-phase `pending_inject` handoff: increment `current_pass` and return the continuation prompt right inside `Stop`, using `UserPromptSubmit` only to detect `/loop [--N]` and arm `active = True`.
- **Must adapt:** Replace Antigravity's `@[<path>]` file-mention syntax, `loop/SKILL.md` lookup paths, and hardcoded `read_file` tool name in the continuation prompt with the target harness's installed `skills_dir` and native file-read tool name.
