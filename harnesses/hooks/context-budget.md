# `context-budget` (`context-budget-guard` + `compact-threshold-tracker`)

- **Priority:** P0 (#2)
- **Capability (`harnesses/schema.json`):** `compaction_hooks`
- **Required Lifecycle Events:**
  - `PreInvocation` (before model turn — one-time 95% warning)
  - `PreToolUse` on read/search tools (97.5% single-turn pause)
  - `PostInvocation` and/or `Stop` (premature `<summary>` hallucination recovery)
- **Reference Implementations:**
  - Antigravity (full): `.gemini/config/scripts/compact_threshold_tracker.py` (951 lines), `.gemini/config/scripts/context_budget_guard.py` (788 lines), wired via `.gemini/config/scripts/hook_dispatcher.py:46-196,271-297,357-397`
  - Codex (partial 90%/95% PreToolUse guard): `.codex/hooks/critical_instructions_tracker.py:74-166`, `.codex/hooks/critical_instructions.sh:22-48`
  - OpenCode (telemetry only): `harnesses/assets/opencode/plugins/gtd-hooks.ts:74-96`

---

## 1. Purpose & Invariants

Prevents silent loss of unsaved work when auto-compaction triggers, without deadlocking the agent:
1. **One-time 95% warning (`PreInvocation`):** At `>= 95%` of the model's compaction threshold, inject a checkpoint reminder **once per compaction cycle** (tailored to active mode: `default`, `boundary-plan`, or `subagent:<ref>`).
2. **Single-step 97.5% read/search pause (`PreToolUse`):** At `>= 97.5%` projected usage, deny **only read/search calls** (`read_file`, shell `rg`/`grep`/`cat`) for **one planner turn** (`blocked_at_planner_turn == current_planner_turn`) so the agent flushes settled edits/plan state to disk first.
3. **Never block persistence:** File write/edit tools and non-read/search commands are exempt so checkpointing always succeeds.
4. **Automatic next-turn unlock:** Once the next model turn starts (`current_planner_turn > blocked_at_planner_turn`), reads/searches unlock automatically so the agent resumes until compaction triggers.
5. **Premature `<summary>` recovery (`PostInvocation` & `Stop`):** If the agent emits `<summary>` or `Compaction Summary Protocol` headings during the warning/block window *without* real compaction, force continuation once per planner turn so execution does not stall.
6. **Compaction & rewind coherence:** On compaction, reset warning/block/pending-token counters and increment `compaction_count`. On conversation rewind, rescan active branch without corrupting learned global thresholds.

---

## 2. Required Runtime Inputs

- **Per-event payload:** `conversationId`, `modelName`, `transcriptPath` (or native token/message telemetry), `lastUserInput` (`PreInvocation`), `toolCall` (`PreToolUse`), `terminationReason` (`Stop`).
- **Token telemetry:**
  - Latest model turn `input_tokens + cache_read_tokens` (`last_tokens`).
  - Post-planner growth estimate: `output_tokens + int(post_step_chars / 3.0)` + cumulative allowed read/search estimates in the current turn (`pending_turn_tokens`).
  - Incoming tool call token estimate (`read_file`: line/byte-capped `min(bytes, 46_080) / 3.0`; shell `cat`: existing file sizes capped at `46_080 / 3.0`; shell `rg`/`grep`: `0` — gated but not exempt; all other tools: `None` = exempt).
- **Threshold configuration:**
  - Optional env override `AGY_CLI_AUTO_COMPACT_OVERRIDE` (int, `Nk`, `Nm`, or `N%` of context window size).
  - Adaptive per-model JSON DB (`~/.gemini/config/compact_thresholds.json`): default `480,000`, floor `460,000`, ceiling `500,000`. Auto-compaction drops (token drop `< 30%` of baseline, excluding manual `/compact`) update `last_auto_compact_tokens`; safe turns raise `max_safe_tokens`.

---

## 3. Behavioral Specification & State Machine

### Per-Conversation State (`/tmp/agy_compact_state/<id>.json`, `flock`-locked)
Tracks: `last_tokens`, `last_turn`, `last_compaction_turn`, `compaction_count`, `warned_in_cycle`, `warned_at_tokens`, `blocked_at_planner_turn`, `post_resumed_at_planner_turn`, `stop_resumed_at_planner_turn`, `pending_turn_tokens`, `has_premature_summary`, `pending_manual_compact`.

### Event Rules
1. **`PreInvocation` (`WARN_RATIO = 0.95`):**
   - If `effective_tokens < int(threshold * 0.95)` and `blocked_at_planner_turn == 0`: clear stale warning flags and return empty.
   - Else if `not warned_in_cycle`: set `warned_in_cycle = True`, `warned_at_tokens = effective_tokens`, inject Step 1–2 checkpoint prompt wrapped in `<critical_instructions>`.
2. **`PreToolUse` (`BLOCK_RATIO = 0.975`, read/search tools only):**
   - Must run **after** `read-file-guard` so `incoming_tokens` prices the trimmed line range.
   - Compute `projected = effective_tokens + incoming_tokens` and `already_reminded = warned_in_cycle or (0 < blocked_at_planner_turn < current_planner_turn)`.
   - **Allow** (and record `projected`) if `blocked_at_planner_turn != current_planner_turn` AND (`already_reminded` OR `projected < int(threshold * 0.975)`).
   - **Deny** otherwise: set `warned_in_cycle = True`, `blocked_at_planner_turn = current_planner_turn` (do not add `incoming_tokens`). First denial in the turn returns the full warning prompt; subsequent denials in the same parallel batch return a concise "persist first, retry next step" reason.
3. **`PostInvocation` & `Stop` (Premature `<summary>` Guard):**
   - `Stop` immediately allows on non-continuable reasons (`USER_CANCELED`, `ERROR`, `MAX_INVOCATIONS`, `MAX_FORCED_INVOCATIONS`, `MAX_TOKEN_BUDGET_EXCEEDED`).
   - Triggers iff `(warned_in_cycle or blocked_at_planner_turn > 0)` AND `has_premature_summary` (response matched `</?summary>` or Compaction Summary headings) AND not already resumed on this `last_turn`.
   - Marks `post_resumed_at_planner_turn = last_turn` (or `stop_resumed_at_planner_turn`) and forces continuation.
4. **Mode-Specific Checkpoint Routing (`resolve_guard_spec`):**
   - **Subagent mode:** If opening prompt references `.../references/<name>.md` (under canonical skill roots, `<= 256 KB`) containing `- **Pre-Compaction Checkpoint (<heading>):** <body>`, inject that exact checkpoint body.
   - **`boundary-plan` mode:** Active after `boundary-plan` activation or editing an unfinalized `implementation_plan*.md` (containing `## Open Investigations` or `[OPEN:`); exits to `default` upon finalizing the plan, switching to `execute`, editing non-plan workspace files, or spawning `boundary-auditor`.
   - **`default` mode:** Generic "persist every settled change to disk before compaction" prompt.

---

## 4. Outputs & Side Effects

- `PreInvocation`: `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` or `{"injectSteps": []}`.
- `PreToolUse`: `{"decision": "allow"}` or `{"decision": "deny", "reason": "..."}`.
- `PostInvocation`: `{"injectSteps": [...], "terminationBehavior": "force_continue"}` or `{"injectSteps": []}`.
- `Stop`: `{"decision": "continue", "reason": "..."}` or `{"decision": "allow"}`.
- Disk state: atomic locked JSON files in `/tmp/agy_compact_state/<id>.json` and `~/.gemini/config/compact_thresholds.json`.

---

## 5. Porting Guide

- **Portable core:** The 95% warn / 97.5% single-turn read-pause state machine, premature-summary regex + continuation guard, and mode-specific checkpoint extraction.
- **Must adapt per harness:**
  1. **Token & threshold source:** If the harness exposes exact token usage and configured compaction limit directly (like Codex `PostModelRequest.token_usage.total_tokens` + `config.toml` `model_auto_compact_token_limit`, or OpenCode `ctx.session.context()`), use those directly instead of parsing Antigravity JSONL transcripts or learning thresholds empirically.
  2. **Guarded tool filter:** Deny only read/search tools (never write/edit tools!) — note that Codex's current partial port denies all `PreToolUse` (`.*`), which can be narrowed to read/search commands if desired.
  3. **Forced continuation:** Map `PostInvocation`/`Stop` continuation to the harness's native stop-blocking API (e.g., Claude Code `Stop` `{"decision": "block", "reason": "..."}`).
  4. Once ported, set `"compaction_hooks": true` in `harnesses/<id>.json` so `boundary-plan`, `boundary-auditor`, and `src/rules/global.md` activate compaction checkpointing instructions.
