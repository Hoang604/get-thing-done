# `skill-usage-tracker`

- **Priority:** P2 (#8 — optional telemetry, zero impact on correctness or safety)
- **Capability (`harnesses/schema.json`):** None
- **Required Lifecycle Events:** `PreInvocation` (or user prompt) and `PostToolUse` on file-read / skill-invocation tool
- **Reference Implementation:** `.gemini/config/scripts/skill_usage_tracker.py` (661 lines), wired via `.gemini/config/scripts/hook_dispatcher.py:137-143,334-340` (`.gemini/config/hooks.json:52-57,78-88`)
- **Existing Ports:** Antigravity only

---

## 1. Purpose & Invariants

Passively counts skill activations per user turn and maintains a sorted markdown table at `~/.gemini/skill_usage.md` (or harness-specific equivalent):
1. **Dual detection:** Detects both direct `/<skill-name>` slash commands (`PreInvocation`) and agent reads of `.../skills/<name>/SKILL.md` (`PostToolUse`).
2. **Per-turn deduplication:** Activating `/skill` and then reading its `SKILL.md` (or reading it twice in the same user turn) increments the counter **at most once per user turn**.
3. **Ignore failed & continuation reads:** Skip `PostToolUse` when `error` is non-empty or when `StartLine > 1` / `ByteOffset > 0`.
4. **Canonical skill naming:** Prefer YAML frontmatter `name:` from `SKILL.md` (first 4,096 bytes); fall back to parent directory name.
5. **Concurrent write safety:** Uses `fcntl.flock(LOCK_EX)` + atomic `.tmp` + `os.replace()` on both per-session state and the global markdown ledger.

---

## 2. Required Runtime Inputs

- **Stdin JSON:**
  - `conversationId`, `transcriptPath` (for turn-key derivation)
  - `PreInvocation`: `lastUserInput`, `workspacePaths` / `workspacePath` / `cwd`
  - `PostToolUse`: `error`, `toolCall.{name, args.{Path, StartLine, ByteOffset}}`
- **Filesystem:** Scans workspace and `$HOME` candidate skill roots (`.gemini/antigravity-cli/skills`, `.gemini/config/skills`, `.agents/skills`, `.claude/skills`, plugin globs, builtin dirs) to verify that a `/command` actually corresponds to an installed skill (ignoring `/compact`, `/help`, etc.).

---

## 3. Behavioral Specification & State Machine

- **Slash detection (`PreInvocation`):** Match `^\s*/([A-Za-z0-9][A-Za-z0-9_.:-]*)(?=\s|$)`. Check `<root>/<cmd>/SKILL.md` first, then scan child dirs for matching frontmatter `name:`.
- **File-read detection (`PostToolUse`):** Accept iff `error` is empty, tool is file read, not a continuation read, basename is `SKILL.md`, and `"skills"` appears in parent path parts.
- **Deduplication (`SkillTurnState` in `/tmp/agy_skill_usage_state/<id>.json`):**
  - Tracks `(turn_key, recorded_skills, user_turn_count, last_user_input)`.
  - If `turn_key` matches current turn and `skill_name` is already in `recorded_skills`, skip.
  - Reconciles `no_transcript:<input>` bootstrap race on the first turn once the transcript flushes.
- **Ledger format (`~/.gemini/skill_usage.md`):**
  - Sorted by `(-count, skill_name)` with columns `` | `skill` | count | YYYY-MM-DD HH:MM:SS | `` and total count header.

---

## 4. Outputs & Side Effects

- `PreInvocation`: always `{"injectSteps": []}`.
- `PostToolUse`: always `{}`.
- Writes `/tmp/agy_skill_usage_state/<id>.json` and `~/.gemini/skill_usage.md`.

---

## 5. Porting Guide

- **Portable core:** Frontmatter name parser, atomic markdown ledger update, per-turn dedup logic, and slash-command matcher.
- **Must adapt per harness:**
  1. Add the target harness's `install.skills_dir` to `SKILL_DIR_REL_CANDIDATES` (and watch native `Skill` tool calls if the harness invokes skills via a dedicated tool instead of reading `SKILL.md`).
  2. Replace Antigravity transcript turn-key extraction with the harness's native `turn_id` / `message_id` when available.
  3. Note: in Antigravity, `worktree_isolation_guard.py` imports `extract_invoked_skill` from this module; keep that helper self-contained if porting `worktree-isolation-guard` without `skill-usage-tracker`.
