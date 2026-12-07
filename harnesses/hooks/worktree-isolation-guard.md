# `worktree-isolation-guard`

- **Priority:** P1 (#5 — conditional on harness worktree & shell model)
- **Capability (`harnesses/schema.json`):** `worktree_guard_hook`
- **Required Lifecycle Events:** `PreToolUse` and `PostToolUse` on file tools and shell tool
- **Reference Implementation:** `.gemini/config/scripts/worktree_isolation_guard.py` (559 lines), importing `shell_parser.parse_shell_segments`, `compact_threshold_tracker.sanitize_id`, and `skill_usage_tracker.extract_invoked_skill`; wired via `.gemini/config/scripts/hook_dispatcher.py:206-210,320-323` (`.gemini/config/hooks.json:66-89`)
- **Existing Ports:** Antigravity only

---

## 1. Purpose & Invariants

Once a conversation creates a linked git worktree via `git worktree add`, prevents accidental reads, edits, or commands against the main repository checkout:
1. **Automatic session lock:** Succeeding `git worktree add <path>` binds the conversation to `(main_root, worktree_path)`.
2. **Main-checkout containment:** While locked, file operations and shell commands targeting `main_root` outside `worktree_path` are blocked with a suggestion pointing to the equivalent path inside `worktree_path`.
3. **Stateless-shell enforcement (Antigravity):** On stateless shells where every command resets to `main_root`, requires every shell command to enter `worktree_path` first (`cd "<wt>" && ...` or `git -C "<wt>" ...`).
4. **Safe exemptions & automatic unlock:** Read-only access to main-repo agent customization directories (`.gemini`, `.agents`, `.agent`, `_agents`, `_agent`, `.claude`) remains allowed; reading `finishing-a-development-branch/SKILL.md`, running `git worktree remove <target>`, or deleting the worktree directory automatically unlocks the session.

---

## 2. Required Runtime Inputs

- **Stdin JSON:**
  - `conversationId` (fallback `"default"`)
  - Workspace root priority: `workspacePaths[0]` → `workspacePath` → `cwd` → `project_dir` → `Path.cwd()`
  - `toolCall`: `{name, args}` — path keys `Path`, `TargetFile`, `FilePath`, `DirectoryPath`, `SearchPath`, `Cwd`; shell key `CommandLine`
  - `error` (`PostToolUse` — non-empty string skips lock/unlock transitions)
- **Filesystem:** Checks `Path(worktree_path).is_dir()` and reads skill frontmatter when checking for `finishing-a-development-branch`.

---

## 3. Behavioral Specification & State Machine

### State Schema (`/tmp/agy_worktree_state/<id>.json`, atomic `.tmp` + `os.replace`)
`WorktreeIsolationState(conversation_id, main_root, worktree_path)` — both paths stored resolved/absolute.

### Lock / Unlock Transitions
- **Lock (`PostToolUse` on shell tool, no `error`):**
  - Prefilters `\bgit\b.*?\bworktree\s+add\b`, parses via `parse_shell_segments`, tracks `VAR=val`, `$VAR`/`${VAR}`, `cd <dir>`, `git -C <dir>`, skips flags (`-b`, `-B`, `--orphan` consume 1 arg), resolves first positional target path.
  - Persists lock iff `target.is_dir()` exists.
- **Unlock (3 paths):**
  1. `PostToolUse` on read tool targeting `finishing-a-development-branch/SKILL.md` (non-continuation read).
  2. `PostToolUse` on shell tool matching `git worktree remove` for `worktree_path`, or `!Path(worktree_path).is_dir()`.
  3. Lazy cleanup on any state load when `!Path(worktree_path).is_dir()`.

### Enforcement Rules While Locked (`PreToolUse`, runs #1 before all other guards)
- **Exemption #1:** Reading `finishing-a-development-branch/SKILL.md` → always `allow`.
- **Rule A — File/path-bearing tool args:**
  - Resolve each path arg against `main_root`:
    - Inside `worktree_path` (checked *before* `main_root` so nested `.worktrees/<branch>` works) → **allow**.
    - Inside `main_root` (outside `worktree_path`):
      - Read-only tool AND first path component under `main_root` is in `{.gemini, .agents, .agent, _agents, _agent, .claude}` → **allow**.
      - Otherwise (including writes/edits to customization dirs) → **DENY**, suggesting `worktree_path / rel_to_main`.
    - Completely outside `main_root` (e.g., `/tmp/...`, `~/.gemini/...`) → **allow**.
- **Rule B — Shell tool:**
  - **Exemption #3:** `git worktree remove` targeting `worktree_path` → **allow**.
  - **Sub-rule B1 (stateless shell entry):** Inspect the first segment with non-empty `tokens`. Must be `cd <dir>` or `git -C <dir> ...` resolving inside `worktree_path`. Fail-closed: unparseable shell (`parse_shell_segments() is None`) → **DENY**.
  - **Sub-rule B2 (leaked absolute paths):** Scan all `env_assignments` values and `tokens` across all segments (splitting `flag=/abs/path` on `=` and expanding `$VAR`). Any absolute path strictly inside `main_root` (excluding exact `main_root`, paths inside `worktree_path`, and customization dirs) → **DENY**, suggesting `worktree_path / rel_leak`.

---

## 4. Outputs & Side Effects

- `PreToolUse`: `{"decision": "allow"}` or `{"decision": "deny", "reason": "BLOCKED (Worktree Isolation): ..."}`.
- `PostToolUse`: `{}`.
- Disk state: creates/deletes `/tmp/agy_worktree_state/<id>.json`.

---

## 5. Porting Guide

- **Decision matrix before porting:**
  1. **Harness has native worktree isolation** (e.g., Claude Code `EnterWorktree` / `--worktree` / subagent `isolation: "worktree"`): **Do NOT port.** Leave `"worktree_guard_hook": false` in `harnesses/<id>.json`.
  2. **Harness has a persistent shell (no native worktree isolation):** **Drop Sub-rule B1** (forcing `cd "<wt>" &&` on every command is noise in a persistent shell; check current cwd if exposed). Port **Rule A** (file tool path guard) and **Rule B2** (leaked absolute main-repo paths) using `shell_parser.py`.
  3. **Harness has a stateless per-command shell (like Antigravity):** Port all rules (A, B1, B2) and set `"worktree_guard_hook": true` in `harnesses/<id>.json` so `using-git-worktrees` and `finishing-a-development-branch` render the isolation hook notes.
- **Adapter changes:** Map tool names, path/command arg keys, and skill-read detection (if the harness uses a dedicated `Skill` tool instead of `read_file` on `SKILL.md`, detect `finishing-a-development-branch` there too).
