# `decision-harvester`

- **Priority:** P2 (#7 — optional, opt-in per repository via `.gtd/config.yml`)
- **Capability (`harnesses/schema.json`):** None
- **Required Lifecycle Events:** `SessionStart`, `PreInvocation`, and `PostToolUse` (file write/edit and shell tools)
- **Reference Implementation:** `.gemini/config/scripts/decision_harvester_hook.py` (1,201 lines), wired via `.gemini/config/scripts/hook_dispatcher.py:88-100,150-163,342-352` (`.gemini/config/hooks.json:44-89`)
- **Existing Ports:** Antigravity only

---

## 1. Purpose & Invariants

Periodically reminds the agent to capture user-originated, beyond-code future constraints into `.gtd/decisions/<topic>.md`, and keeps a managed index block (`<!-- GTD-DECISIONS:START -->` … `<!-- GTD-DECISIONS:END -->`) synced in the repo's project rules file (`GEMINI.md` or `AGENTS.md`):
1. **Prompt-cache preservation (cold-prefix-only rules mutation):** NEVER edit the repo rules file mid-session during `PostToolUse`. Sync the managed index block **only** at cold-prefix boundaries: `SessionStart`, the very first `PreInvocation` of a session (`last_planner_turn < 0`), or immediately after compaction.
2. **Opt-in prompt injection:** Only inject harvesting prompts when `<workspace>/.gtd/config.yml` (or `.yaml`) sets `enabled: true`. (Index syncing on `SessionStart` and fingerprinting on `PostToolUse` still run whenever `.gtd/decisions/` exists.)
3. **Full-once-per-cycle, short-reminder-thereafter:** First trigger in a context window injects the full 4-section prompt and sets `injected_in_cycle = True`; subsequent triggers in the same cycle inject only the compact reminder. Compaction resets both `messages_since_cycle_start = 0` and `injected_in_cycle = False`.
4. **Reset counter on actual decision edit:** Any successful mutating tool call touching `.gtd/decisions` (by path arg or SHA-256 directory fingerprint change) resets `messages_since_cycle_start = 0` (preserving `injected_in_cycle`).
5. **User-explicit message counting only:** Count only explicit human user messages (exclude `/compact`, `<CONTEXT_SUMMARY>`, `<SYSTEM_MESSAGE>`, and system-injected messages).

---

## 2. Required Runtime Inputs

- **Stdin JSON:** `conversationId`, `transcriptPath`, `workspacePaths` / `workspacePath` / `cwd` / `project_dir`, `toolCall` (`name`, `args` with path keys), `error` (`PostToolUse`).
- **Repo config (`.gtd/config.yml` / `.yaml`):**
  - `enabled: true` (strict boolean)
  - `every_n_messages` (aliases `interval`, `n_messages`; default `5`)
  - `decisions_dir` (default `.gtd/decisions`)
  - Optional prompt overrides: `replace_full` / `prompt.replace.full`, `replace_reminder` / `prompt.replace.reminder`, `inject` / `prompt.inject` (key-value slots merged with built-ins `{{existing_decisions}}` and `{{existing_decisions_count}}`).
- **Compaction boundary:** `last_compaction_turn` from `compact_threshold_tracker` (or native compaction event).
- **Decision files:** `<workspace>/<decisions_dir>/*.md` (first 8,192 bytes parsed for YAML frontmatter `when:`).

---

## 3. Behavioral Specification & State Machine

### State Schema (`/tmp/agy_decision_harvester_state/<id>.json`, `flock`-locked)
`DecisionHarvesterState(conversation_id, messages_since_cycle_start=0, injected_in_cycle=False, last_planner_turn=-1, decisions_fingerprint="", workspace_root="")`

### Managed Index Block Format
Target file: `GEMINI.md` if it exists, else `AGENTS.md` if it exists, else `GEMINI.md`.
```markdown
<!-- GTD-DECISIONS:START -->
## System Decisions
- **When** <cleaned `when` frontmatter>, read [`.gtd/decisions/<topic>.md`](.gtd/decisions/<topic>.md) before acting.
<!-- GTD-DECISIONS:END -->
```
- Files missing valid `when` frontmatter are excluded from the rules index (but surfaced as warnings in the injected snapshot).
- If zero valid entries remain, strip the managed block if present. All writes are atomic (`.tmp` + `os.replace`) and skipped if content is unchanged.
- Fingerprint = SHA-256 over sorted `"{name}:{mtime_ns}:{size}:{when_or_empty}\n"`.

### Event Flow
1. **`SessionStart`:** Resolve workspace root (preferring ancestor containing `.gtd/`); if `decisions_dir` exists, sync managed index block and record `decisions_fingerprint` + `workspace_root`.
2. **`PreInvocation`:**
   - Detect `is_first_invocation = (last_planner_turn < 0)` and `compacted = (last_planner_turn >= 0 and last_compaction_turn > last_planner_turn)`.
   - Sync managed index block iff `compacted` OR (`is_first_invocation` and fingerprint changed or managed block missing).
   - Count new explicit user messages since `max(last_planner_turn, last_compaction_turn)`. On `compacted`, reset `msgs = 0, injected_in_cycle = False` before adding `new_user_msgs`.
   - Fire prompt injection iff `config.enabled` AND `new_user_msgs > 0` AND `msgs >= every_n_messages` AND `msgs % every_n_messages == 0`.
   - Render full template if `not injected_in_cycle` (then set `injected_in_cycle = True`), else short reminder; wrap in `<critical_instructions>...</critical_instructions>`.
3. **`PostToolUse` (non-error write/edit/shell tools):**
   - If tool is not read-only and path arg targets `decisions_dir` OR directory SHA-256 fingerprint changed → reset `messages_since_cycle_start = 0` and save updated fingerprint (without touching `GEMINI.md`/`AGENTS.md`).

---

## 4. Outputs & Side Effects

- `SessionStart`: `{"injectSteps": []}`.
- `PreInvocation`: `{"injectSteps": [{"systemMessage": {"systemMessage": "<critical_instructions>...</critical_instructions>"}}]}` or `{"injectSteps": []}`.
- `PostToolUse`: `{}`.
- Mutates `<workspace>/GEMINI.md` or `AGENTS.md` (cold-prefix boundaries only) and `/tmp/agy_decision_harvester_state/<id>.json`.

---

## 5. Porting Guide

- **Portable core:** `.gtd/config.yml` parser, `.gtd/decisions/*.md` frontmatter scanner & SHA-256 fingerprinter, atomic managed-block sync, slot templating, and cycle state machine.
- **Must adapt per harness:**
  1. **Target rules filename preference:** Match the harness's project-root rules file (`CLAUDE.md` for Claude Code, `AGENTS.md` for Codex/OpenCode, `GEMINI.md` for Antigravity/Gemini CLI).
  2. **User message & compaction counting:** On harnesses with native `UserPromptSubmit` + `SessionStart[compact]`, increment `messages_since_cycle_start` directly on `UserPromptSubmit` and reset on `SessionStart[compact]` instead of scanning JSONL transcripts.
  3. **Tool & path arg names:** Map read-only tool exclusions and file-path argument keys to the harness's tool schema.
  4. **Workspace discovery:** Use the harness's native `cwd`/`project_dir` payload field rather than Antigravity's `/tmp/agy_statusline` fallback.
