# GTD Runtime Hooks — Porting Index

Port-ready specifications for all runtime hooks in this repository, ordered from **highest to lowest porting priority**.

Read this index first to filter which hooks your target harness supports (by required lifecycle events and capabilities), then open **only** the individual hook spec files you intend to port.

---

## Priority-Ranked Hook Matrix

| Priority | Hook | Capability (`schema.json`) | Required Lifecycle Events | Existing Ports | Porting Recommendation | Spec |
|---|---|---|---|---|---|---|
| **P0 — #1** | `critical-instructions` | *(none)* | Before model call or user prompt (+ compaction/token telemetry) | Antigravity, Codex, OpenCode, Claude | **Must port first** — highest leverage per-turn tool/parallelism discipline | [critical-instructions.md](critical-instructions.md) |
| **P0 — #2** | `context-budget` | `compaction_hooks` | PreInvocation, PreToolUse (read/search), PostInvocation, Stop | Antigravity (full), Codex (partial 90/95% guard), OpenCode (telemetry only) | **Must port** if harness auto-compacts — prevents silent loss of unsaved work | [context-budget.md](context-budget.md) |
| **P1 — #3** | `read-file-guard` | *(none)* | PreToolUse, PostToolUse (file read/write/edit) | Antigravity | **High value** on any harness with structured file read/edit/write tools | [read-file-guard.md](read-file-guard.md) |
| **P1 — #4** | `shell-command-guard` | *(none)* | PreToolUse (shell tool) | Antigravity | **High value, easy port** (~95% pure stdlib) — closes `cat`/`sed` bypass around file guards | [shell-command-guard.md](shell-command-guard.md) |
| **P1 — #5** | `worktree-isolation-guard` | `worktree_guard_hook` | PreToolUse, PostToolUse (file + shell tools) | Antigravity | **Conditional** — skip if harness has native worktree isolation; drop `cd` rule on persistent shells | [worktree-isolation-guard.md](worktree-isolation-guard.md) |
| **P2 — #6** | `loop-hook` | *(none)* | PreInvocation (or Prompt), Stop | Antigravity | **Optional** — needed only to auto-drive multi-pass `/loop --N` | [loop-hook.md](loop-hook.md) |
| **P2 — #7** | `decision-harvester` | *(none)* | SessionStart, PreInvocation, PostToolUse | Antigravity | **Optional** — opt-in per repo via `.gtd/config.yml` for `.gtd/decisions/` indexing | [decision-harvester.md](decision-harvester.md) |
| **P2 — #8** | `skill-usage-tracker` | *(none)* | PreInvocation, PostToolUse (file read / skill tool) | Antigravity | **Optional** — passive usage telemetry (`skill_usage.md`), zero correctness impact | [skill-usage-tracker.md](skill-usage-tracker.md) |
| **P3 — #9** | `statusline-tracker` | *(none)* | Custom statusline command + turn/ask hooks | Antigravity | **Harness-specific UI** — port only if harness exposes a custom statusline command | [statusline-tracker.md](statusline-tracker.md) |
| **P3 — #10** | `run-command-wait` | *(none)* | PreToolUse (shell tool with arg overwrite) | Antigravity | **Do not port** — 100% specific to Antigravity's `WaitMsBeforeAsync`/`NotificationTimeoutSeconds` | [run-command-wait.md](run-command-wait.md) |
| **P3 — #11** | `conditional-tool-guard` | *(none)* | PreToolUse (polling/scheduling tools) | Antigravity (disabled by default) | **Do not port** — disabled even in Antigravity; only reuse concept if blocking equivalent polling tools | [conditional-tool-guard.md](conditional-tool-guard.md) |

---

## Cross-Hook Composition & Ordering Rules

When porting multiple hooks into a shared dispatcher (see `.gemini/config/scripts/hook_dispatcher.py`), preserve these exact ordering and data-flow invariants:

1. **`PreToolUse` ordering** (`hook_dispatcher.py:205-309`):
   1. `worktree-isolation-guard` (deny immediately on checkout boundary violation)
   2. `shell-command-guard` (deny `cat`/`sed` before spending work on budget/wait hooks)
   3. `read-file-guard` (deny redundant reads / stale edits, or emit `StartLine`/`EndLine` trim overwrite)
   4. `context-budget` (**must run after `read-file-guard`** so token estimation prices the *trimmed* read range rather than the original un-trimmed args)
   5. `run-command-wait` (only if all deny-capable guards allowed the call)
2. **`Stop` ordering** (`hook_dispatcher.py:377-396`):
   1. `context-budget` (premature `<summary>` recovery takes precedence)
   2. `loop-hook` (runs only when `context-budget` returns `allow`)
3. **Shared telemetry (`compact_threshold_tracker`):**
   - `context-budget`, `critical-instructions`, `read-file-guard`, and `decision-harvester` all rely on per-session token count and `compaction_count` (or `last_compaction_turn`).
   - On harnesses that expose native token usage / compaction events (e.g., Codex `PostModelRequest` + `SessionStart[compact]`, OpenCode `ctx.session.context`), derive telemetry directly from those native events instead of parsing Antigravity's JSONL transcript.
4. **OpenCode non-hook plugin note:**
   - `harnesses/assets/opencode/plugins/subagent-manage.ts` is a **tool-registration plugin** (adding a `subagent_manage` tool with `list`/`send`/`interrupt`/`delete`) rather than a lifecycle hook; it exists to grant OpenCode the `subagent_messaging` capability.

## Where Ported Hooks Live

- Place harness-specific hook assets under `harnesses/assets/<harness-id>/` (or a dedicated harness directory if required by the harness) and wire installation behind a `has_harness "<harness-id>"` guard in `install.sh`.
- Update `capabilities` in `harnesses/<harness-id>.json` (`compaction_hooks`, `worktree_guard_hook`) once the corresponding hook is ported and verified.
