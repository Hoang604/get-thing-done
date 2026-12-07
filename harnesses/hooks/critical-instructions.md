# `critical-instructions`

- **Priority:** P0 (#1 — port first)
- **Capability (`harnesses/schema.json`):** None (always beneficial)
- **Required Lifecycle Events:** Model-request or user-prompt injection hook (plus optional token/compaction telemetry hook for anti-bloat throttling)
- **Reference Implementations:**
  - Antigravity: `.gemini/config/scripts/critical_instructions.sh` (`.gemini/config/hooks.json:98-106`)
  - Codex: `.codex/hooks/critical_instructions.sh`, `.codex/hooks/critical_instructions_tracker.py` (`.codex/hooks.json.template`)
  - OpenCode: `.gemini/config/scripts/critical_instructions_opencode.sh`, `harnesses/assets/opencode/plugins/gtd-hooks.ts`
  - Claude Code: `.gemini/config/scripts/critical_instructions_claude.sh`

---

## 1. Purpose & Invariants

Re-injects `<critical_instructions>` operational rules so long turns and context compactions do not cause instruction drift:
1. **Silent application:** Apply constraints without narrating them unless asked.
2. **Exhaustive frontier parallel dispatch:** Map all independent tool calls whose arguments and relevance are already established and dispatch them in one turn; defer only dependent calls; never pad batches with speculative/unbounded reads.
3. **Harness-native `<tool_mechanics>`:** Bounded file inspection (known line ranges first, size/anchor with `wc -l`/`rg -n` before reading unknown targets, stop reading once settled) and `rg`/`fd` discipline instead of `grep`/`find`/`ls`.
4. **Anti-bloat throttling invariant:** Do not re-inject on every model turn. Fire only on:
   - initial turn (`initialized == 0`),
   - `>= 40,000` token growth since last injection,
   - post-compaction (`compaction_count` increased or compaction event fired),
   - *(optional fallback when token telemetry is absent)* every `10` tool calls (Codex pattern) or on every `UserPromptSubmit` (stateless Claude Code pattern).

---

## 2. Required Runtime Inputs

| Input | Antigravity | OpenCode | Codex | Claude Code |
|---|---|---|---|---|
| Session/conversation ID | `stdin.conversationId` | `event.sessionID` | `stdin.session_id` | *(stateless)* |
| Current context tokens | `/tmp/agy_compact_state/<id>.json` → `.last_tokens` | `ctx.session.context()` → last assistant `tokens.input + tokens.cache.read` (stored as `.effective_tokens`) | `PostModelRequest` → `.token_usage.total_tokens` (when `status == "completed"`) | *(none)* |
| Compaction signal | `.compaction_count` integer | count of `type == "compaction" && status == "completed"` | `SessionStart` with `source == "compact"` (or token drop `< previous`) | *(none)* |

---

## 3. Behavioral Specification & State Machine

### Throttled State Machine (Antigravity & OpenCode)
- State file stores 3 non-negative integers: `INITIALIZED LAST_INJECT_TOKENS LAST_INJECT_COMPACT_COUNT` (invalid/corrupted file resets all 3 to `0`).
- **Baseline backfill/reset:** If `(LAST_INJECT_TOKENS == 0 || CUR_TOKENS < LAST_INJECT_TOKENS) && CUR_TOKENS > 0`, set `LAST_INJECT_TOKENS = CUR_TOKENS`.
- **Compaction detection:** `COMPACT_DROP = (COMPACT_COUNT > LAST_INJECT_COMPACT_COUNT)`.
- **Trigger predicate:** `INITIALIZED == 0 || (CUR_TOKENS - LAST_INJECT_TOKENS) >= 40000 || COMPACT_DROP`.
- On trigger: persist `1 CUR_TOKENS COMPACT_COUNT` and emit `<critical_instructions>...</critical_instructions>`.
- On no-op: still persist updated baseline `LAST_INJECT_TOKENS` and emit empty output.

### Codex Multi-Event Variant (`critical_instructions_tracker.py`)
- Persists locked atomic JSON per `sha256(session_id)` with `tool_count`, `current_tokens`, `last_injected_tokens`, `last_warning_turn`, `last_denied_turn`, `warned_in_cycle`:
  - `PostModelRequest` (`status == "completed"`): updates `current_tokens`; resets injection/warning fields if `usage_tokens < previous`.
  - `UserPromptSubmit`: updates `last_injected_tokens = current_tokens` (preserves `warned_in_cycle`) and emits `<critical_instructions>`.
  - `SessionStart` (`source == "compact"`): resets all fields and emits `<critical_instructions>`.
  - `PreToolUse`: checks 95% deny / 90% warn (simplified budget guard), else triggers injection if `current_tokens - last_injected_tokens >= 40000`.
  - `PostToolUse`: increments `tool_count % 10`; injects every 10th tool call.

---

## 4. Outputs & Side Effects

- **Antigravity / OpenCode script stdout:**
  - Trigger: `{"injectSteps": [{"systemMessage": {"systemMessage": "<critical_instructions>...</critical_instructions>"}}]}`
  - No-op: `{"injectSteps": []}`
  - OpenCode plugin (`gtd-hooks.ts`) converts non-empty `injectSteps` into `ctx.session.synthetic({text, delivery: "steer"})` on `context` hook or appends to `event.prompt.text` on `prompt` hook.
- **Claude Code / Codex stdout:**
  - `{"hookSpecificOutput": {"hookEventName": "<event>", "additionalContext": "<critical_instructions>...</critical_instructions>"}}`
- **Trust contract:** Wrap payload in `<critical_instructions>...</critical_instructions>` so global rules (`<harness_injection>` in `src/rules/global.md`) authorize silent application.

---

## 5. Porting Guide

- **Portable core:** The 40k token-growth + post-compaction trigger state machine and parallel-frontier instruction body.
- **Must adapt per harness:**
  1. Rewrite `<tool_mechanics>` strictly to the target harness's real file-read, search, and shell tool names and parameters (e.g., Antigravity `read_file`/`StartLine`–`EndLine`/`run_command`, OpenCode `read`/`grep`/`shell`, Claude Code `Read`/`Grep`/`Bash`, Codex `exec_command`).
  2. Wire token count and compaction detection to the harness's native telemetry (avoid scraping transcripts if the harness passes token usage in hook payloads).
  3. Match the harness's system/context injection JSON envelope. If the harness lacks mid-turn injection, fall back to `UserPromptSubmit` + post-compaction `SessionStart` + optional `PostToolUse` every 10 calls.
