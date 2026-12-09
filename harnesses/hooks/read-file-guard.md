# `read-file-guard`

- **Priority:** P1 (#3)
- **Capability (`harnesses/schema.json`):** None
- **Required Lifecycle Events:** `PreToolUse` and `PostToolUse` on file read, write, and edit tools
- **Reference Implementation:** `.gemini/config/scripts/read_file_guard.py` (1,012 lines), wired via `.gemini/config/scripts/hook_dispatcher.py:238-270,325-333` (`.gemini/config/hooks.json:66-89`)
- **Existing Ports:** Antigravity only

---

## 1. Purpose & Invariants

Enforces 4 context-hygiene and file-integrity guarantees per conversation compaction cycle:
1. **JSON tool-spill guard:** Blocks dumping large (`> 10 KB`) JSON tool-output spill files into context via the file-read tool; forces shell filtering (`jq`/`python3`) or `<= 80`-line slices on pretty-printed JSON.
2. **Duplicate read suppression & edge trimming:** Tracks exact returned 1-based line intervals per text file bound to its disk fingerprint `(mtime_ns, size, sha256)`. Denies completely redundant re-reads and trims leading/trailing already-read overlap when `>= 5` lines are saved.
3. **Read-before-overwrite & external-staleness protection:** Denies overwriting an existing text file (`write_file` non-append) that was never read in the current context window, and denies `edit_file` / `write_file` if a tracked file's on-disk fingerprint changed externally since the last read/edit.
4. **Compaction & rewind coherence:** Clears all tracked ranges/files on compaction and prunes entries from rewound steps (`step_index >= rewind_cutoff`).

---

## 2. Required Runtime Inputs

- **Per-event payload:**
  - `conversationId`, optional `transcriptPath`, optional `stepIdx`
  - Workspace root candidates: `workspacePaths`, `workspacePath`, `cwd` (for resolving relative paths)
  - `toolCall`: `{name, args}`:
    - Read tool: `Path`, optional `StartLine`, `EndLine`, `ByteOffset`
    - Write tool: `Path`, optional `Append`
    - Edit tool: `Path`
  - `error` (`PostToolUse` only — non-empty string signals tool failure)
- **Disk access:** Reads target file to compute `(mtime_ns, size, sha256)`, total line count, binary detection, and exact returned range under tool line/byte caps.

---

## 3. Behavioral Specification & State Machine

### Constants & Exemptions
- Caps: `MAX_READ_FILE_LINES = 800`, `MAX_READ_FILE_BYTES = 46_080` (`READ_FILE_HEADER_MARGIN_BYTES = 1_024` → `45,056` effective bytes counting `"<lineno>: "` prefix per line), `MAX_TRACKED_FILE_BYTES = 10_000_000`, `MIN_EDGE_TRIM_LINES = 5`.
- JSON spill thresholds: `size > 10_240`, `JSON_PARSE_MAX_BYTES = 2_000_000`, `JSON_SPILL_SINGLE_LINE_CHARS = 4_000`, `JSON_SPILL_FEW_LINES_THRESHOLD = 20`, `JSON_SPILL_MAX_PRETTY_LINES = 80`.
- **Exemptions (always allow / skip tracking):**
  - Conversation artifact directories (`~/.gemini/antigravity*/brain/<conv>/...`, **excluding** `.system_generated/` spill outputs).
  - Non-existent, empty (`size == 0`), `> 10 MB`, or binary files (23 binary extensions + `\x00` in first 8,192 bytes).
  - `write_file` with `Append: true` or targeting a canonical path inside a `.gtd/` directory (`PreToolUse` read-before-overwrite/staleness exempt; `PostToolUse` fingerprint refresh, `read_file` dedup, and `edit_file` staleness still apply).
  - `read_file` with `ByteOffset > 0` (exempt from dedup tracking, but still checked by JSON spill guard).
  - Files in `unblocked_files` bypass read dedup/trimming (still tracked for edit staleness).

### `PreToolUse` Rules
1. **`write_file` / `edit_file`:**
   - Skip if `Append: true`, `write_file` inside `.gtd/`, or file does not exist / is binary.
   - If file is **not** tracked in `state.files`:
     - `write_file` → **DENY** (`read <target> before overwriting existing file in this context window`).
     - `edit_file` → **ALLOW**.
   - If tracked `entry.fingerprint != disk.fingerprint` → **DENY** for both `edit_file` and `write_file` (`changed on disk since last read/edit. Re-read before modifying`).
2. **`read_file`:**
   - **JSON spill check:** If path matches tool-output spill path (`/.system_generated/steps/<id>/output.txt`), `size > 10,240`, and content is JSON:
     - Deny if `ByteOffset > 0`.
     - Deny if `size > 2 MB`, any line `> 4,000` chars, or `total_lines <= 20` (minified/compact JSON).
     - Deny if line range omitted or `(EndLine - StartLine + 1) > 80`.
   - Clamp requested `[req_start, req_end]` to `[1..total_lines]` and `req_start + 799`.
   - If tracked fingerprint differs from disk, drop stale entry and **ALLOW**.
   - Subtract tracked `entry.ranges` from `(req_start, req_end)`:
     - Empty remainder → **DENY** (`L<start>-L<end> already in context (unchanged)`).
     - Non-empty remainder → compute outer span `[unread[0].start, unread[-1].end]` (keeps interior covered gaps intact). If `trimmed_lines < 5`, **ALLOW** unchanged; else **ALLOW** with argument overwrite for changed `StartLine`/`EndLine`.

### `PostToolUse` Rules
- **`edit_file` / `write_file`:**
  - On `error`: remove `state.files[path]`; for failed `edit_file`, add `path` to `unblocked_files` so recovery re-reads are never blocked.
  - On success: store fresh disk fingerprint with **empty** `ranges = []` (subsequent edits pass, external changes are caught, and re-reading the newly edited file is allowed).
- **`read_file`:**
  - Ignore errors, `ByteOffset > 0`, and non-text files.
  - If in `unblocked_files`, refresh fingerprint with `ranges = []`.
  - Otherwise compute exact returned line range (simulating the harness's line/byte truncation caps), append `(start, end, step_index)`, and merge contiguous/overlapping intervals per `step_index`.

### Compaction & Rewind Sync
- Whenever `effective_compaction_count != state.compaction_count`, clear `state.files` and `state.unblocked_files`.
- On rewind to `cutoff_step`, prune ranges with `step_index >= cutoff_step`, empty-range entries with `last_seen_step >= cutoff_step`, and `unblocked_files` with `step >= cutoff_step`.

---

## 4. Outputs & Side Effects

- `PreToolUse`:
  - `{"decision": "allow"}`
  - `{"decision": "allow", "overwrite": {"StartLine": ..., "EndLine": ...}}`
  - `{"decision": "deny", "reason": "..."}`
- `PostToolUse`: `{}`
- State file: atomic `flock`-locked JSON at `/tmp/agy_read_file_guard_state/<id>.json`.

---

## 5. Porting Guide

- **Portable core:** Fingerprint-bound interval algebra (`_subtract_intervals`, `_merge_intervals`), read-before-overwrite, external-staleness detection, failed-edit unblocking, and JSON-spill heuristics.
- **Must adapt per harness:**
  1. **Tool & parameter mapping:** Map `read_file` (`Path`, `StartLine`, `EndLine`, `ByteOffset`) and `write_file`/`edit_file` (`Path`, `Append`) to native tools (e.g., Claude Code `Read` uses `file_path`/`offset`/`limit` with a 2,000-line cap; OpenCode `read` uses `offset`/`limit`). Skip this hook on harnesses without structured file-read tools (e.g., shell-only Codex).
  2. **Argument trimming (`overwrite`):** Map to Claude Code `updatedInput` or OpenCode `tool.execute.before` mutating `output.args`. If the target harness cannot mutate tool arguments in `PreToolUse`, omit edge trimming and keep full-overlap deny + write/edit staleness checks.
  3. **Spill & artifact paths:** Update spill regex and exempt artifact directory paths to match the target harness's conventions.
  4. **Compaction reset:** Hook directly into the target harness's compaction event (e.g., `SessionStart[compact]`) instead of scanning Antigravity transcripts; omit rewind pruning if the harness has no mid-session branch rewind.
  5. **Ordering:** Always run `read-file-guard` **before** `context-budget` in `PreToolUse` so token estimation uses the trimmed line range.
