# `statusline-tracker` (`track_turn.sh` + `statusline.sh`)

- **Priority:** P3 (#9 — harness-specific terminal UI widget)
- **Capability (`harnesses/schema.json`):** None
- **Required Lifecycle Events:** Custom terminal statusline refresh command + `PreInvocation`, `PostInvocation`, `PreToolUse`/`PostToolUse` (question tool), `Stop`
- **Reference Implementations:**
  - `.gemini/config/scripts/track_turn.sh` (41 lines; `.gemini/config/hooks.json:2-43`)
  - `.gemini/antigravity-cli/statusline.sh` (724 lines; registered in `~/.gemini/antigravity-cli/settings.json` `"statusLine"` by `install.sh:121-150`)
- **Existing Ports:** Antigravity only

---

## 1. Purpose & Invariants

Renders a responsive 2-line TrueColor ANSI terminal status bar with deterministic work-time tracking and token/cost telemetry:
1. **3-phase cumulative work stopwatch (`IDLE` / `RUNNING` / `PAUSED`):** Counts elapsed time **only** while the agent is actively working (`RUNNING`), excluding `IDLE` and `PAUSED` intervals (awaiting `ask_question`, `tool_confirmation_pending`, or `reviewing`). Resets to `0` on `IDLE → RUNNING`, resumes on `PAUSED → RUNNING`, freezes on `RUNNING → PAUSED|IDLE`. Serialized with `flock -x`.
2. **Idempotent cumulative token/cost tracking:** Deduplicates repeated statusline refresh ticks via a usage signature (`.turn` file) so cumulative input, cache-hit %, output, USD cost, and `out/in` ratio increment strictly once per completed model step.
3. **Cache-drop badge:** Displays a red `▼<pct>%` alert when non-compacted effective cache hit drops below `30%` on contexts `>= 10,000` input tokens.
4. **Raw snapshot export & quota tracing:** Writes `/tmp/agy_statusline/<conv_id>/latest.json` and `turn-<N>/statusline_input.json` (used as fallback inputs by `decision-harvester` and `compact-threshold-tracker`) and spawns `quota_tracer.py ingest` asynchronously on meaningful usage/quota deltas (or every 30s while subagents are running).

---

## 2. Required Runtime Inputs

- **`track_turn.sh`:** Stdin JSON `{conversationId, initialNumSteps, fullyIdle}` + CLI event arg (`pre_invocation|post_invocation|pre_ask|post_ask|stop`). Writes `/tmp/agy_turn_<id>` and `/tmp/agy_ask_<id>` (`"1"` during `ask_question`, `"0"` otherwise).
- **`statusline.sh`:** Stdin JSON from Antigravity CLI `{agent_state, context_window.{used_percentage, current_usage.*}, vcs.{branch, dirty}, model.{display_name, effort}, terminal_width, conversation_id, quota["gemini-5h"|"3p-5h"|"-weekly"], email, task_count, pending_input_count, subagents[], tool_confirmation_pending}`.
- **Dependencies:** `bash`, `jq`, `awk`, `sed`, `flock`, `date`, `tr`.

---

## 3. Behavioral Specification & Responsive Layout

- **Phase priority:** `IDLE` (state in `idle|error` and zero active tasks/pending inputs/running subagents) → `PAUSED` (`ask_flag == 1` or `tool_confirmation_pending` or `reviewing`) → `RUNNING`. Self-heals stale `ask_flag == 1` back to `0` when entering `IDLE`.
- **Breakpoints (`terminal_width`):**
  - `>= 120`: full quota labels + reset times, verbose token labels, 15-char sub-cell context bar (`█▓▒░·`), full model name.
  - `85..119`: compact quota (`5h`, `wk`) + token labels with per-category `$cost`, 15-char context bar.
  - `< 85`: shortened model name, no reset durations, 8-char context bar, total cost only (`< 80` also omits output & ratio).

---

## 4. Outputs & Side Effects

- `track_turn.sh`: stdout `{"decision": "allow"}` (for `pre_ask`/`stop` with `conversationId`) or `{}`; writes `/tmp/agy_turn_<id>` and `/tmp/agy_ask_<id>`.
- `statusline.sh`: stdout 2-line ANSI bar; writes `/tmp/agy_statusline/<id>/*` and `/tmp/agy_cumulative_<id>.*`; asynchronously invokes `quota_tracer.py ingest`.

---

## 5. Porting Guide

- **Usually skip unless the target harness supports a custom `statusLine` command.**
- **Heavily Antigravity-coupled:** Almost every input field (`agent_state`, `quota["gemini-5h"]`, `subagents[]`, `tool_confirmation_pending`, `model.effort`, `terminal_width`) and the hardcoded model pricing table are specific to Antigravity CLI.
- **If porting to a harness with a statusline command (e.g., Claude Code `statusLine`):** Keep the 3-phase `flock` stopwatch and ANSI rendering helpers, rewrite the single `jq` input extraction block for the harness's JSON schema, and drop Antigravity-only quota/subagent fields and `quota_tracer.py`.
